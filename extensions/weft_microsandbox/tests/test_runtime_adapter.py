"""Microsandbox SDK adapter contract tests."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from weft_microsandbox import _runtime
from weft_microsandbox._options import MicrosandboxMount, MicrosandboxNetwork
from weft_microsandbox._runtime import (
    FileCopyBack,
    FileCopyIntoGuest,
    MicrosandboxRunSpec,
    MicrosandboxRuntime,
    WorkspaceSpec,
)

pytestmark = [pytest.mark.shared]


def _sdk() -> Any:
    return pytest.importorskip("microsandbox")


def test_timeout_classifier_uses_name_fallback_when_sdk_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExecTimeoutError(Exception):
        pass

    monkeypatch.setattr(
        _runtime,
        "_load_sdk",
        lambda: (_ for _ in ()).throw(
            _runtime.MicrosandboxRuntimeError("SDK unavailable")
        ),
    )

    assert _runtime._is_timeout_error(ExecTimeoutError()) is True


def test_timeout_classifier_uses_name_fallback_when_sdk_type_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExecTimeoutError(Exception):
        pass

    monkeypatch.setattr(_runtime, "_load_sdk", lambda: object())

    assert _runtime._is_timeout_error(ExecTimeoutError()) is True


def test_timeout_classifier_propagates_unexpected_sdk_lookup_defect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        _runtime,
        "_load_sdk",
        lambda: (_ for _ in ()).throw(RuntimeError("SDK lookup defect")),
    )

    with pytest.raises(RuntimeError, match="SDK lookup defect"):
        _runtime._is_timeout_error(TimeoutError())


@pytest.mark.parametrize("installed", [True, False])
def test_preflight_uses_runtime_installation_checker(
    monkeypatch: pytest.MonkeyPatch,
    installed: bool,
) -> None:
    checked = False

    def checker() -> bool:
        nonlocal checked
        checked = True
        return installed

    monkeypatch.setattr(
        _runtime,
        "_load_sdk",
        lambda: SimpleNamespace(is_runtime_installed=checker),
    )
    monkeypatch.setattr(_runtime, "_validate_platform", lambda: None)

    if installed:
        MicrosandboxRuntime().check_preflight()
    else:
        with pytest.raises(
            _runtime.MicrosandboxRuntimeError,
            match="runtime is not installed",
        ):
            MicrosandboxRuntime().check_preflight()

    assert checked is True


def test_preflight_rejects_sdk_without_runtime_installation_checker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_runtime, "_load_sdk", lambda: SimpleNamespace())
    monkeypatch.setattr(_runtime, "_validate_platform", lambda: None)

    with pytest.raises(
        _runtime.MicrosandboxRuntimeError,
        match="does not expose a runtime installation check",
    ):
        MicrosandboxRuntime().check_preflight()


@pytest.mark.parametrize("network", ["none", "allow"])
def test_adapter_calls_bind_to_installed_sdk(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    network: MicrosandboxNetwork,
) -> None:
    """Check consumed calls [AR-5] without launching the external runtime."""
    sdk = _sdk()
    # Public SDK proxies accept *args/**kwargs. Bind against the actual
    # native methods they forward to so a removed method or keyword fails.
    native = sdk._microsandbox
    checked: set[str] = set()

    def binding_call(
        name: str,
        function: Callable[..., Any],
        result: Any = None,
        *,
        instance: bool = False,
    ) -> Callable[..., Awaitable[Any]]:
        async def call(*args: Any, **kwargs: Any) -> Any:
            positional = (object(), *args) if instance else args
            inspect.signature(function).bind(*positional, **kwargs)
            if name == "exec":
                assert kwargs["stdin"] == b"input"
            if name == "kill":
                assert kwargs["timeout"] == 1.5
            checked.add(name)
            return result

        return call

    fs = SimpleNamespace(
        mkdir=binding_call("mkdir", native.SandboxFsOps.mkdir, instance=True),
        copy_from_host=binding_call(
            "copy_from_host", native.SandboxFsOps.copy_from_host, instance=True
        ),
        copy_to_host=binding_call(
            "copy_to_host", native.SandboxFsOps.copy_to_host, instance=True
        ),
    )
    sandbox = SimpleNamespace(
        name="sdk-contract",
        fs=fs,
        exec=binding_call(
            "exec",
            native.Sandbox.exec,
            SimpleNamespace(exit_code=0, stdout_text="sdk-contract", stderr_text=""),
            instance=True,
        ),
        stop=binding_call("sandbox_stop", native.Sandbox.stop, instance=True),
    )
    handle = SimpleNamespace(
        stop=binding_call("handle_stop", native.Sandbox.stop, instance=True),
        kill=binding_call("kill", native.Sandbox.kill, instance=True),
        info=binding_call(
            "info",
            native.Sandbox.info,
            {
                "name": "sdk-contract",
                "status": sdk.SandboxStatus.RUNNING,
                "created_at": None,
                "updated_at": None,
            },
            instance=True,
        ),
        config=binding_call(
            "config", native.Sandbox.config, {"kind": "local"}, instance=True
        ),
    )

    local = SimpleNamespace(
        create=binding_call("create", native.Sandboxes.create, sandbox, instance=True),
        get=binding_call("get", native.Sandboxes.get, handle, instance=True),
        remove=binding_call("remove", native.Sandboxes.remove, instance=True),
    )
    proxy = SimpleNamespace(
        Sandbox=SimpleNamespace(local=lambda: local),
        Network=sdk.Network,
        Volume=sdk.Volume,
        Rlimit=sdk.Rlimit,
        ExecTimeoutError=sdk.ExecTimeoutError,
        MicrosandboxError=sdk.MicrosandboxError,
    )
    sdk_is_runtime_installed = sdk.is_runtime_installed

    def installed() -> bool:
        inspect.signature(sdk_is_runtime_installed).bind()
        checked.add("is_runtime_installed")
        return True

    proxy.is_runtime_installed = installed
    monkeypatch.setattr(_runtime, "_load_sdk", lambda: proxy)
    monkeypatch.setattr(_runtime, "_validate_platform", lambda: None)
    source = tmp_path / "input.txt"
    source.write_text("input", encoding="utf-8")
    runtime = MicrosandboxRuntime()
    result = runtime.run(
        MicrosandboxRunSpec(
            name="sdk-contract",
            image="python:3.12",
            command=("python", "-c", "print('sdk-contract')"),
            env={"INPUT": "value"},
            cwd="/work",
            network=network,
            workspace=WorkspaceSpec("mount-read-only", str(tmp_path), "/work"),
            mounts=(MicrosandboxMount(str(tmp_path), "/input", True),),
            timeout_seconds=1.0,
            stdin_text="input",
            memory_mb=128,
            cpus=1,
            max_fds=64,
            guest_dirs=("/scratch",),
            copy_into_guest=(FileCopyIntoGuest(str(source), "/scratch/input.txt"),),
            copy_back=(FileCopyBack("/scratch/output.txt", str(tmp_path / "output")),),
            labels={"test": "sdk-contract"},
        )
    )
    assert result.exit_code == 0
    assert result.stdout == "sdk-contract"
    assert runtime.stop("sdk-contract", timeout=1.0)
    assert runtime.kill("sdk-contract", timeout=1.5)
    description = runtime.describe("sdk-contract")
    assert description is not None
    assert description.state == "running"
    assert description.metadata["config"] == {"kind": "local"}
    assert runtime.liveness("sdk-contract", timeout=1.0) == "live"
    runtime.check_preflight()
    # Cleanup and control calls can swallow SDK errors. Require successful binding.
    expected_calls = {
        "create",
        "get",
        "remove",
        "exec",
        "sandbox_stop",
        "handle_stop",
        "kill",
        "info",
        "config",
        "mkdir",
        "copy_from_host",
        "copy_to_host",
        "is_runtime_installed",
    }
    assert checked == expected_calls


def test_run_and_stop_use_requested_name_when_sdk_name_is_awaitable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested_name = "canonical-sandbox-name"
    looked_up_names: list[str] = []

    class Sandbox:
        def __init__(self) -> None:
            self.name = asyncio.get_running_loop().create_future()

        async def exec(self, *_args: object, **_kwargs: object) -> object:
            return SimpleNamespace(exit_code=0, stdout_text="done", stderr_text="")

        async def stop(self, *, timeout: float) -> None:
            assert timeout == 2.0

    class Handle:
        async def stop(self, *, timeout: float) -> None:
            assert timeout == 1.0

    class SandboxAPI:
        @staticmethod
        async def create(name: str, **_kwargs: object) -> Sandbox:
            assert name == requested_name
            return Sandbox()

        @staticmethod
        async def get(name: str) -> Handle:
            looked_up_names.append(name)
            return Handle()

        @staticmethod
        async def remove(name: str) -> None:
            assert name == requested_name

    class Network:
        @staticmethod
        def none() -> object:
            return object()

    sdk = SimpleNamespace(
        Sandbox=SimpleNamespace(local=lambda: SandboxAPI), Network=Network
    )
    monkeypatch.setattr(_runtime, "_load_sdk", lambda: sdk)
    started: list[_runtime.MicrosandboxStarted] = []
    runtime = MicrosandboxRuntime()

    result = runtime.run(
        MicrosandboxRunSpec(
            name=requested_name,
            image="python:3.12",
            command=("true",),
            env={},
            cwd="/",
            network="none",
            workspace=WorkspaceSpec(),
        ),
        on_started=started.append,
    )

    assert started == [
        _runtime.MicrosandboxStarted(
            sandbox_id=requested_name,
            sandbox_name=requested_name,
        )
    ]
    assert result.sandbox_id == requested_name
    assert result.sandbox_name == requested_name
    assert runtime.stop(result.sandbox_id, timeout=1.0) is True
    assert looked_up_names == [requested_name]


def test_stop_reports_adapter_failure_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Handle:
        @staticmethod
        async def stop(*, timeout: float) -> None:
            assert timeout == 1.25
            raise RuntimeError("sensitive stop failure")

    class SandboxAPI:
        @staticmethod
        async def get(sandbox_id: str) -> Handle:
            assert sandbox_id == "sensitive-sandbox-id"
            return Handle()

    class SDK:
        Sandbox = SimpleNamespace(local=lambda: SandboxAPI)

    monkeypatch.setattr(_runtime, "_load_sdk", lambda: SDK())
    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    stopped = asyncio.run(
        MicrosandboxRuntime()._stop_async("sensitive-sandbox-id", timeout=1.25)
    )

    assert stopped is False
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to stop Microsandbox"
    ]
    assert caplog.records[0].exc_info is None
    assert "sensitive" not in caplog.text


def test_kill_reports_adapter_lookup_failure_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class SandboxAPI:
        @staticmethod
        async def get(sandbox_id: str) -> object:
            assert sandbox_id == "sensitive-sandbox-id"
            raise ValueError("sensitive kill lookup failure")

    class SDK:
        Sandbox = SimpleNamespace(local=lambda: SandboxAPI)

    monkeypatch.setattr(_runtime, "_load_sdk", lambda: SDK())
    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    killed = asyncio.run(
        MicrosandboxRuntime()._kill_async("sensitive-sandbox-id", timeout=1.25)
    )

    assert killed is False
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to kill Microsandbox"
    ]
    assert caplog.records[0].exc_info is None
    assert "sensitive" not in caplog.text


def test_describe_reports_adapter_failure_and_returns_missing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Handle:
        @staticmethod
        async def info() -> object:
            raise OSError("sensitive FFI info failure")

    class SandboxAPI:
        @staticmethod
        async def get(sandbox_id: str) -> Handle:
            assert sandbox_id == "sensitive-sandbox-id"
            return Handle()

    class SDK:
        Sandbox = SimpleNamespace(local=lambda: SandboxAPI)

    monkeypatch.setattr(_runtime, "_load_sdk", lambda: SDK())
    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    description = asyncio.run(
        MicrosandboxRuntime()._describe_async("sensitive-sandbox-id")
    )

    assert description is not None
    assert description.sandbox_id == "sensitive-sandbox-id"
    assert description.state == "missing"
    assert description.metadata == {}
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to describe Microsandbox; treating it as missing"
    ]
    assert caplog.records[0].exc_info is None
    assert "sensitive" not in caplog.text


def test_describe_reports_optional_configuration_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Handle:
        @staticmethod
        async def info() -> dict[str, str]:
            return {
                "name": "sandbox-name",
                "status": "running",
                "created_at": "created",
                "updated_at": "updated",
            }

        @staticmethod
        async def config() -> object:
            raise RuntimeError("sensitive configuration failure")

    class SandboxAPI:
        @staticmethod
        async def get(sandbox_id: str) -> Handle:
            assert sandbox_id == "sensitive-sandbox-id"
            return Handle()

    class SDK:
        Sandbox = SimpleNamespace(local=lambda: SandboxAPI)

    monkeypatch.setattr(_runtime, "_load_sdk", lambda: SDK())
    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    description = asyncio.run(
        MicrosandboxRuntime()._describe_async("sensitive-sandbox-id")
    )

    assert description is not None
    assert description.state == "running"
    assert description.metadata == {
        "sandbox_name": "sandbox-name",
        "created_at": "created",
        "updated_at": "updated",
    }
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to read Microsandbox configuration metadata"
    ]
    assert caplog.records[0].exc_info is None
    assert "sensitive" not in caplog.text


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("running", "live"),
        ("stopped", "stale"),
        ("crashed", "stale"),
        ("starting", "unknown"),
    ],
)
def test_liveness_maps_runtime_status_with_cooperative_budget(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    expected: str,
) -> None:
    observed_budgets: list[float] = []

    class Handle:
        @staticmethod
        async def info() -> dict[str, str]:
            return {"status": status}

    class SandboxAPI:
        @staticmethod
        async def get(sandbox_id: str) -> Handle:
            assert sandbox_id == "sandbox-id"
            return Handle()

    class SDK:
        Sandbox = SimpleNamespace(local=lambda: SandboxAPI)

    original_wait_for = asyncio.wait_for

    async def recording_wait_for(awaitable: Awaitable[Any], timeout: float) -> Any:
        observed_budgets.append(timeout)
        return await original_wait_for(awaitable, timeout)

    monkeypatch.setattr(_runtime, "_load_sdk", lambda: SDK())
    monkeypatch.setattr(asyncio, "wait_for", recording_wait_for)

    result = asyncio.run(
        MicrosandboxRuntime()._liveness_async("sandbox-id", timeout=0.75)
    )

    assert result == expected
    assert observed_budgets == [0.75]


def test_liveness_distinguishes_missing_runtime_from_query_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SandboxNotFoundError(Exception):
        pass

    class SandboxAPI:
        failure: Exception = SandboxNotFoundError("missing")

        @classmethod
        async def get(cls, sandbox_id: str) -> object:
            assert sandbox_id == "sandbox-id"
            raise cls.failure

    sdk = type(
        "SDK",
        (),
        {
            "Sandbox": SimpleNamespace(local=lambda: SandboxAPI),
            "SandboxNotFoundError": SandboxNotFoundError,
        },
    )()
    monkeypatch.setattr(_runtime, "_load_sdk", lambda: sdk)

    runtime = MicrosandboxRuntime()
    assert asyncio.run(runtime._liveness_async("sandbox-id", timeout=0.75)) == "stale"

    SandboxAPI.failure = OSError("runtime unavailable")
    with pytest.raises(OSError, match="runtime unavailable"):
        asyncio.run(runtime._liveness_async("sandbox-id", timeout=0.75))


def test_liveness_timeout_is_an_incomplete_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SandboxAPI:
        @staticmethod
        async def get(sandbox_id: str) -> object:
            assert sandbox_id == "sandbox-id"
            return object()

    class SDK:
        Sandbox = SimpleNamespace(local=lambda: SandboxAPI)

    async def time_out(awaitable: Coroutine[Any, Any, Any], timeout: float) -> Any:
        assert timeout == 0.75
        awaitable.close()
        raise TimeoutError("probe budget expired")

    monkeypatch.setattr(_runtime, "_load_sdk", lambda: SDK())
    monkeypatch.setattr(asyncio, "wait_for", time_out)

    with pytest.raises(TimeoutError, match="probe budget expired"):
        asyncio.run(MicrosandboxRuntime()._liveness_async("sandbox-id", timeout=0.75))


def test_runtime_builds_network_volume_and_rlimit_from_real_sdk(tmp_path: Path) -> None:
    sdk = _sdk()
    source = tmp_path / "input"
    source.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spec = MicrosandboxRunSpec(
        name="weft-test",
        image="python:3.12",
        command=("python", "-c", "print(1)"),
        env={"A": "B"},
        cwd="/work",
        network="none",
        workspace=WorkspaceSpec(
            mode="mount-read-only",
            source=str(workspace),
            target="/work",
        ),
        mounts=(MicrosandboxMount(str(source), "/input", True),),
        max_fds=64,
    )

    network = _runtime._network_config(sdk, spec.network)
    volumes = _runtime._volume_config(sdk, spec)
    rlimits = _runtime._rlimits(sdk, spec)

    assert isinstance(network, sdk.Network)
    assert network == sdk.Network.none()
    assert set(volumes) == {"/input", "/work"}
    assert volumes["/input"].bind == str(source)
    assert volumes["/input"].readonly is True
    assert volumes["/work"].bind == str(workspace)
    assert volumes["/work"].readonly is True
    assert rlimits is not None
    assert len(rlimits) == 1
    assert isinstance(rlimits[0], sdk.Rlimit)
    assert rlimits[0].soft == 64
    assert rlimits[0].hard == 64


def test_runtime_import_check_uses_installed_sdk() -> None:
    _sdk()

    MicrosandboxRuntime().check_importable()


def test_run_spec_can_request_host_paths_copied_into_guest(tmp_path: Path) -> None:
    source = tmp_path / "provider-inputs"
    source.mkdir()
    copy = FileCopyIntoGuest(host_path=str(source), guest_path="/tmp/provider-inputs")
    spec = MicrosandboxRunSpec(
        name="weft-copy-contract",
        image="python:3.12",
        command=("python", "-c", "print(1)"),
        env={},
        cwd="/",
        network="none",
        workspace=WorkspaceSpec(),
        copy_into_guest=(copy,),
    )

    assert spec.copy_into_guest == (copy,)


def test_copy_into_guest_recursively_copies_directory_contents(tmp_path: Path) -> None:
    host_root = tmp_path / "provider-inputs"
    nested = host_root / "nested"
    nested.mkdir(parents=True)
    config = host_root / "claude-mcp.json"
    config.write_text("{}", encoding="utf-8")
    nested_file = nested / "tool.json"
    nested_file.write_text("{}", encoding="utf-8")

    class Fs:
        def __init__(self) -> None:
            self.mkdirs: list[str] = []
            self.copied: list[tuple[str, str]] = []

        async def mkdir(self, path: str) -> None:
            self.mkdirs.append(path)

        async def copy_from_host(self, host_path: str, guest_path: str) -> None:
            self.copied.append((host_path, guest_path))

    first_fs = Fs()
    second_fs = Fs()
    assert first_fs.mkdirs is not second_fs.mkdirs
    assert first_fs.copied is not second_fs.copied

    class Sandbox:
        fs = Fs()

    sandbox = Sandbox()

    asyncio.run(
        _runtime._copy_into_guest(
            sandbox,
            (
                FileCopyIntoGuest(
                    host_path=str(host_root),
                    guest_path="/tmp/weft-provider",
                ),
            ),
        )
    )

    assert "/tmp/weft-provider" in sandbox.fs.mkdirs
    assert "/tmp/weft-provider/nested" in sandbox.fs.mkdirs
    assert sorted(sandbox.fs.copied) == [
        (str(config), "/tmp/weft-provider/claude-mcp.json"),
        (str(nested_file), "/tmp/weft-provider/nested/tool.json"),
    ]


def test_copy_into_guest_continues_after_guest_mkdir_failure(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = tmp_path / "input.txt"
    source.write_text("payload", encoding="utf-8")
    calls: list[tuple[str, ...]] = []

    class Fs:
        async def mkdir(self, path: str) -> None:
            calls.append(("mkdir", path))
            raise _runtime._load_sdk().FilesystemError("sensitive mkdir failure")

        async def copy_from_host(self, host_path: str, guest_path: str) -> None:
            calls.append(("copy", host_path, guest_path))

    class Sandbox:
        fs = Fs()

    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    asyncio.run(
        _runtime._copy_into_guest(
            Sandbox(),
            (FileCopyIntoGuest(str(source), "/existing/input.txt"),),
        )
    )

    assert calls == [
        ("mkdir", "/existing"),
        ("copy", str(source), "/existing/input.txt"),
    ]
    assert [record.getMessage() for record in caplog.records] == [
        "Microsandbox guest directory creation failed"
    ]
    assert caplog.records[0].exc_info is None
    assert "sensitive" not in caplog.text


def test_copy_into_guest_does_not_hide_unexpected_mkdir_error(
    tmp_path: Path,
) -> None:
    source = tmp_path / "input.txt"
    source.write_text("payload", encoding="utf-8")

    class Fs:
        async def mkdir(self, path: str) -> None:
            del path
            raise RuntimeError("unexpected adapter failure")

        async def copy_from_host(self, host_path: str, guest_path: str) -> None:
            pytest.fail(f"unexpected copy: {host_path} -> {guest_path}")

    class Sandbox:
        fs = Fs()

    with pytest.raises(RuntimeError, match="^unexpected adapter failure$"):
        asyncio.run(
            _runtime._copy_into_guest(
                Sandbox(),
                (FileCopyIntoGuest(str(source), "/existing/input.txt"),),
            )
        )


def test_copy_back_reports_failure_and_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, str]] = []

    class Fs:
        async def copy_to_host(self, guest_path: str, host_path: str) -> None:
            calls.append((guest_path, host_path))
            if guest_path == "/sensitive/first":
                raise RuntimeError("sensitive copy-back failure")

    class Sandbox:
        fs = Fs()

    copy_back = (
        FileCopyBack("/sensitive/first", "/host/sensitive-first"),
        FileCopyBack("/sensitive/second", "/host/sensitive-second"),
    )
    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    asyncio.run(_runtime._copy_back_files(Sandbox(), copy_back))

    assert calls == [
        ("/sensitive/first", "/host/sensitive-first"),
        ("/sensitive/second", "/host/sensitive-second"),
    ]
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to copy Microsandbox output to the host"
    ]
    assert caplog.records[0].exc_info is None
    assert "sensitive" not in caplog.text


def test_exec_with_cancel_maps_cancelled_sdk_exec_task() -> None:
    class CancelOnKillSandbox:
        killed = False
        exec_task: asyncio.Task[object] | None = None

        async def exec(self, *_args: object, **_kwargs: object) -> object:
            self.exec_task = asyncio.current_task()
            while True:
                await asyncio.sleep(60.0)

        async def kill(self) -> None:
            self.killed = True
            assert self.exec_task is not None
            self.exec_task.cancel()

    async def _run() -> tuple[object | None, bool]:
        sandbox = CancelOnKillSandbox()
        result = await _runtime._exec_with_cancel(
            object(),
            sandbox,
            MicrosandboxRunSpec(
                name="weft-cancel",
                image="python:3.12",
                command=("python", "-c", "print(1)"),
                env={},
                cwd="/",
                network="none",
                workspace=WorkspaceSpec(),
            ),
            cancel_requested=lambda: True,
        )
        return result, sandbox.killed

    result, killed = asyncio.run(_run())

    assert result is None
    assert killed is True


def test_exec_with_cancel_accepts_sdk_future() -> None:
    sentinel = object()

    class FutureSandbox:
        def exec(self, *_args: object, **_kwargs: object) -> asyncio.Future[object]:
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            loop.call_soon(future.set_result, sentinel)
            return future

    async def _run() -> object | None:
        return await _runtime._exec_with_cancel(
            object(),
            FutureSandbox(),
            MicrosandboxRunSpec(
                name="weft-future-exec",
                image="python:3.12",
                command=("python", "-c", "print(1)"),
                env={},
                cwd="/",
                network="none",
                workspace=WorkspaceSpec(),
            ),
            cancel_requested=None,
        )

    assert asyncio.run(_run()) is sentinel


def test_exec_with_cancel_maps_post_kill_exec_output_to_cancelled() -> None:
    class CompleteAfterKillSandbox:
        killed = False

        async def exec(self, *_args: object, **_kwargs: object) -> object:
            while not self.killed:
                await asyncio.sleep(0.01)
            return object()

        async def kill(self) -> None:
            self.killed = True

    async def _run() -> tuple[object | None, bool]:
        sandbox = CompleteAfterKillSandbox()
        result = await _runtime._exec_with_cancel(
            object(),
            sandbox,
            MicrosandboxRunSpec(
                name="weft-cancel-output",
                image="python:3.12",
                command=("python", "-c", "print(1)"),
                env={},
                cwd="/",
                network="none",
                workspace=WorkspaceSpec(),
            ),
            cancel_requested=lambda: True,
        )
        return result, sandbox.killed

    result, killed = asyncio.run(_run())

    assert result is None
    assert killed is True


def test_exec_with_cancel_reports_kill_failure_and_cancels_exec_task(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class KillFailureSandbox:
        kill_attempted = False
        exec_task: asyncio.Task[object] | None = None

        async def exec(self, *_args: object, **_kwargs: object) -> object:
            self.exec_task = asyncio.current_task()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def kill(self) -> None:
            self.kill_attempted = True
            raise RuntimeError("sensitive kill failure")

    async def _run() -> tuple[object | None, KillFailureSandbox]:
        sandbox = KillFailureSandbox()
        result = await _runtime._exec_with_cancel(
            object(),
            sandbox,
            MicrosandboxRunSpec(
                name="weft-cancel-kill-failure",
                image="python:3.12",
                command=("python", "-c", "print(1)"),
                env={},
                cwd="/",
                network="none",
                workspace=WorkspaceSpec(),
            ),
            cancel_requested=lambda: True,
        )
        return result, sandbox

    wait_for = asyncio.wait_for

    async def fast_wait_for(awaitable: Awaitable[Any], timeout: float) -> Any:
        assert timeout == 2.0
        return await wait_for(awaitable, timeout=0.01)

    monkeypatch.setattr(_runtime.asyncio, "wait_for", fast_wait_for)
    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    result, sandbox = asyncio.run(_run())

    assert result is None
    assert sandbox.kill_attempted is True
    assert sandbox.exec_task is not None
    assert sandbox.exec_task.done() is True
    assert sandbox.exec_task.cancelled() is True
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to kill Microsandbox during cancellation",
        "Microsandbox execution did not complete cleanly after cancellation",
    ]
    assert all(record.exc_info is None for record in caplog.records)
    assert "sensitive" not in caplog.text


def test_exec_with_cancel_reports_post_kill_provider_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ProviderFailureAfterKillSandbox:
        killed = False

        async def exec(self, *_args: object, **_kwargs: object) -> object:
            while not self.killed:
                await asyncio.sleep(0.01)
            raise RuntimeError("sensitive provider failure")

        async def kill(self) -> None:
            self.killed = True

    async def _run() -> object | None:
        return await _runtime._exec_with_cancel(
            object(),
            ProviderFailureAfterKillSandbox(),
            MicrosandboxRunSpec(
                name="weft-cancel-provider-failure",
                image="python:3.12",
                command=("python", "-c", "print(1)"),
                env={},
                cwd="/",
                network="none",
                workspace=WorkspaceSpec(),
            ),
            cancel_requested=lambda: True,
        )

    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    assert asyncio.run(_run()) is None
    assert [record.getMessage() for record in caplog.records] == [
        "Microsandbox execution did not complete cleanly after cancellation"
    ]
    assert caplog.records[0].exc_info is None
    assert "sensitive" not in caplog.text


def test_exec_with_cancel_propagates_outer_cancellation() -> None:
    class BlockingAfterKillSandbox:
        killed = False
        exec_task: asyncio.Task[object] | None = None

        async def exec(self, *_args: object, **_kwargs: object) -> object:
            self.exec_task = asyncio.current_task()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def kill(self) -> None:
            self.killed = True

    async def _run() -> bool:
        sandbox = BlockingAfterKillSandbox()
        outer_task = asyncio.create_task(
            _runtime._exec_with_cancel(
                object(),
                sandbox,
                MicrosandboxRunSpec(
                    name="weft-outer-cancel",
                    image="python:3.12",
                    command=("python", "-c", "print(1)"),
                    env={},
                    cwd="/",
                    network="none",
                    workspace=WorkspaceSpec(),
                ),
                cancel_requested=lambda: True,
            )
        )
        while not sandbox.killed:
            await asyncio.sleep(0.01)
        outer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer_task
        assert sandbox.exec_task is not None
        return sandbox.exec_task.cancelled()

    assert asyncio.run(_run()) is True


def test_cleanup_sandbox_reports_each_failure_and_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []

    class Sandbox:
        async def stop(self, *, timeout: float) -> None:
            assert timeout == 2.0
            calls.append("stop")
            raise RuntimeError("sensitive stop failure")

    class SandboxAPI:
        @staticmethod
        async def remove(name: str) -> None:
            assert name == "sensitive-sandbox-name"
            calls.append("remove")
            raise RuntimeError("sensitive remove failure")

    class SDK:
        Sandbox = SimpleNamespace(local=lambda: SandboxAPI)

    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    asyncio.run(_runtime._cleanup_sandbox(SDK(), Sandbox(), "sensitive-sandbox-name"))

    assert calls == ["stop", "remove"]
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to stop Microsandbox during cleanup",
        "Failed to remove Microsandbox during cleanup",
    ]
    assert all(record.exc_info is None for record in caplog.records)
    assert "sensitive" not in caplog.text


def test_run_raises_runtime_error_when_copy_back_fails_after_zero_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Fs:
        async def copy_to_host(self, guest_path: str, host_path: str) -> None:
            del guest_path, host_path
            raise FileNotFoundError("guest artifact missing")

    class Sandbox:
        fs = Fs()

        async def exec(self, *_args: object, **_kwargs: object) -> object:
            return SimpleNamespace(exit_code=0, stdout_text="", stderr_text="")

        async def stop(self, *, timeout: float) -> None:
            del timeout

    class SandboxAPI:
        @staticmethod
        async def create(_name: str, **_kwargs: object) -> Sandbox:
            return Sandbox()

        @staticmethod
        async def remove(_name: str) -> None:
            return None

    sdk = SimpleNamespace(
        Sandbox=SimpleNamespace(local=lambda: SandboxAPI),
        Network=SimpleNamespace(none=lambda: object()),
        ExecTimeoutError=TimeoutError,
    )
    monkeypatch.setattr(_runtime, "_load_sdk", lambda: sdk)

    with pytest.raises(
        _runtime.MicrosandboxRuntimeError,
        match="Failed to copy guest output",
    ) as exc_info:
        MicrosandboxRuntime().run(
            MicrosandboxRunSpec(
                name="copy-back-zero-exit",
                image="python:3.12",
                command=("codex", "exec"),
                env={},
                cwd="/workspace",
                network="none",
                workspace=WorkspaceSpec(),
                copy_back=(FileCopyBack("/tmp/out.txt", "/tmp/host-out.txt"),),
            )
        )
    assert isinstance(exc_info.value.__cause__, FileNotFoundError)


def test_run_preserves_nonzero_guest_failure_when_copy_back_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Fs:
        async def copy_to_host(self, guest_path: str, host_path: str) -> None:
            del guest_path, host_path
            raise FileNotFoundError("guest artifact never written")

    class Sandbox:
        fs = Fs()

        async def exec(self, *_args: object, **_kwargs: object) -> object:
            return SimpleNamespace(
                exit_code=2,
                stdout_text="",
                stderr_text="guest CLI authentication error",
            )

        async def stop(self, *, timeout: float) -> None:
            del timeout

    class SandboxAPI:
        @staticmethod
        async def create(_name: str, **_kwargs: object) -> Sandbox:
            return Sandbox()

        @staticmethod
        async def remove(_name: str) -> None:
            return None

    sdk = SimpleNamespace(
        Sandbox=SimpleNamespace(local=lambda: SandboxAPI),
        Network=SimpleNamespace(none=lambda: object()),
        ExecTimeoutError=TimeoutError,
    )
    monkeypatch.setattr(_runtime, "_load_sdk", lambda: sdk)
    caplog.set_level(logging.WARNING, logger="weft_microsandbox._runtime")

    result = MicrosandboxRuntime().run(
        MicrosandboxRunSpec(
            name="copy-back-nonzero-exit",
            image="python:3.12",
            command=("codex", "exec"),
            env={},
            cwd="/workspace",
            network="none",
            workspace=WorkspaceSpec(),
            copy_back=(FileCopyBack("/tmp/out.txt", "/tmp/host-out.txt"),),
        )
    )

    assert result.exit_code == 2
    assert result.stderr == "guest CLI authentication error"
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to copy Microsandbox output to the host"
    ]
