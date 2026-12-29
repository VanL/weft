"""Tests for Manager functionality.

Spec references:
- docs/specifications/01-Core_Components.md [CC-2.2.1]
- docs/specifications/05-Message_Flow_and_State.md [MF-6]
- docs/specifications/07-System_Invariants.md [QUEUE.7], [IMPL.10]
- docs/specifications/08-Testing_Strategy.md [TS-0]
"""

from __future__ import annotations

import itertools
import json
import logging
import multiprocessing
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import closing
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest

import weft.core.manager as manager_mod
import weft.core.manager_runtime as manager_runtime_mod
import weft.core.service_convergence as service_convergence_mod
import weft.core.tasks.base as base_task_mod
import weft.liveness.analysis as liveness_analysis_mod
from simplebroker import BrokerTarget, Queue
from simplebroker.ext import BrokerError, DatabaseError
from tests.helpers.broker_reads import count_queue_calls
from tests.helpers.manager_dispatch import observe_child_exit, pin_host_memory
from tests.helpers.reactor_driver import drive_until
from tests.helpers.test_backend import active_test_backend
from tests.helpers.typing import BrokerEnv, record_and_return
from weft._constants import (
    CONTROL_KILL,
    CONTROL_PING,
    CONTROL_STOP,
    INTERNAL_AUTOSTART_ENABLED_METADATA_KEY,
    INTERNAL_AUTOSTART_SOURCE_METADATA_KEY,
    INTERNAL_HEARTBEAT_ENDPOINT_NAME,
    INTERNAL_RUNTIME_ENDPOINT_NAME_KEY,
    INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY,
    INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
    INTERNAL_RUNTIME_TASK_CLASS_KEY,
    INTERNAL_RUNTIME_TASK_CLASS_LIVENESS_MONITOR,
    INTERNAL_RUNTIME_TASK_CLASS_PIPELINE,
    INTERNAL_RUNTIME_TASK_CLASS_PIPELINE_EDGE,
    INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
    INTERNAL_SERVICE_KEY_HEARTBEAT,
    INTERNAL_SERVICE_KEY_LIVENESS_MONITOR,
    INTERNAL_SERVICE_KEY_METADATA_KEY,
    INTERNAL_SERVICE_KEY_TASK_MONITOR,
    INTERNAL_SERVICE_LIFECYCLE_METADATA_KEY,
    MANAGED_SERVICE_CONVERGENCE_INTERVAL_SECONDS,
    MANAGED_SERVICE_STABLE_AUDIT_INTERVAL_SECONDS,
    MANAGER_CHILD_TERMINAL_PROOF_GRACE_SECONDS,
    MANAGER_DISPATCH_STALL_LOG_INTERVAL_SECONDS,
    MANAGER_EXTERNAL_SUPERVISOR_STALE_AFTER_SECONDS,
    MANAGER_LEADERSHIP_CHECK_INTERVAL_SECONDS,
    MANAGER_PID_LIVENESS_RECHECK_INTERVAL,
    MANAGER_REGISTRY_HEARTBEAT_INTERVAL_SECONDS,
    MANAGER_SERVE_LOG_ACTIVE_CONFIG_KEY,
    PIPELINE_RUNTIME_METADATA_KEY,
    QUEUE_INTERNAL_RESERVED_SUFFIX,
    QUEUE_RESERVED_SUFFIX,
    SERVICE_OWNER_SCHEMA,
    SERVICE_STATUS_ACTIVE,
    SERVICE_STATUS_SUPERSEDED,
    SERVICE_TYPE_MANAGED,
    TASK_CLEANUP_TIMEOUT_SECONDS,
    TASK_INACTIVE_QUEUE_DISCOVERY_INTERVAL_SECONDS,
    TERMINAL_ENVELOPE_TYPE,
    WEFT_ADMISSION_MAX_CONNECTIONS,
    WEFT_ADMISSION_RESERVE_FRACTION,
    WEFT_GLOBAL_LOG_QUEUE,
    WEFT_HEARTBEAT_REGISTRATIONS_QUEUE,
    WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE,
    WEFT_MANAGER_OUTBOX_QUEUE,
    WEFT_SERVICES_REGISTRY_QUEUE,
    WEFT_SPAWN_REQUESTS_QUEUE,
    WEFT_TASK_STATE_QUEUE_PREFIX,
    WRAPPER_LOST_ERROR,
    load_config,
)
from weft.context import WeftContext, build_context
from weft.core.admission import HostMemory
from weft.core.control_messages import encode_control_message
from weft.core.heartbeat import upsert_heartbeat
from weft.core.manager import DispatchOwnership, ManagedChild, Manager
from weft.core.manager_services import ManagedServiceSpec, service_metadata
from weft.core.monitor.task_monitor import TaskMonitor
from weft.core.process_exit import open_process_exit_source
from weft.core.service_convergence import (
    build_manager_service_payload,
    build_service_owner_payload,
    project_manager_service_record,
)
from weft.core.spawn_requests import submit_spawn_request
from weft.core.task_evidence import terminal_record_status
from weft.core.task_state import task_state_queue_name
from weft.core.tasks import (
    Consumer,
    HeartbeatTask,
    PipelineEdgeTask,
    PipelineTask,
)
from weft.core.tasks import multiqueue_watcher as multiqueue_watcher_module
from weft.core.tasks.liveness_monitor import LivenessMonitor
from weft.core.tasks.multiqueue_watcher import QueueMessageContext, QueueMode
from weft.core.tasks.service import ServiceWorkerEvent
from weft.core.taskspec import (
    IOSection,
    ReservedPolicy,
    SpecSection,
    StateSection,
    TaskSpec,
)
from weft.helpers import (
    ContainerRuntimeDetection,
    decode_tid,
    encode_tid,
    process_create_time,
)
from weft.liveness.models import HostProcessObservation

AUTOSTART_PIPELINE_PROGRESS_TIMEOUT = 60.0
"""Maximum wait without new autostart pipeline evidence under Windows CI load."""

AUTOSTART_PIPELINE_RESULT_TIMEOUT = 180.0
"""Overall safety cap for full autostart pipeline completion."""


@pytest.fixture
def unique_tid() -> str:
    return str(time.time_ns())


def drain(queue: Queue) -> list[str]:
    items = []
    while True:
        value = queue.read_one()
        if value is None:
            break
        items.append(value)
    return items


def serve_log_events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in capsys.readouterr().err.splitlines()
        if line.strip()
    ]


def pending_timestamps(queue: Queue) -> list[int]:
    timestamps: list[int] = []
    for entry in queue.peek_generator(with_timestamps=True):
        if not isinstance(entry, tuple) or len(entry) != 2:
            continue
        _body, timestamp = entry
        if isinstance(timestamp, int):
            timestamps.append(timestamp)
    return timestamps


def _host_runtime_handle(pid: int) -> dict[str, object]:
    return {
        "runner": "host",
        "kind": "process",
        "id": str(pid),
        "control": {"authority": "host-pid"},
        "observations": {
            "host_processes": [{"pid": pid, "create_time": process_create_time(pid)}]
        },
        "metadata": {},
    }


def _write_managed_service_owner(
    make_queue: Callable[[str], Any],
    *,
    service_key: str,
    tid: str,
    runtime_handle: dict[str, object] | None = None,
    status: Literal[
        "active", "draining", "stopped", "superseded", "terminal", "uncertain"
    ] = "active",
    ctrl_in: str | None = None,
    ctrl_out: str | None = None,
) -> None:
    make_queue(WEFT_SERVICES_REGISTRY_QUEUE).write(
        json.dumps(
            build_service_owner_payload(
                service_key=service_key,
                service_type=SERVICE_TYPE_MANAGED,
                owner_tid=tid,
                status=status,
                name="managed-service",
                queues={
                    "ctrl_in": ctrl_in or f"T{tid}.ctrl_in",
                    "ctrl_out": ctrl_out or f"T{tid}.ctrl_out",
                },
                runtime_handle=runtime_handle,
            )
        )
    )


def _managed_service_owner_rows(
    make_queue: Callable[[str], Any],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in make_queue(WEFT_SERVICES_REGISTRY_QUEUE).peek_generator():
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            rows.append(payload)
    return rows


def _manager_service_payload(
    manager: Manager,
    *,
    tid: str,
    name: str = "manager",
    status: Literal["active", "draining", "stopped", "superseded"] = "active",
    runtime_handle: dict[str, object] | None = None,
    requests: str = WEFT_SPAWN_REQUESTS_QUEUE,
    ctrl_in: str | None = None,
    ctrl_out: str | None = None,
    outbox: str = WEFT_MANAGER_OUTBOX_QUEUE,
) -> dict[str, object]:
    return build_manager_service_payload(
        context=manager._manager_context(),
        tid=tid,
        name=name,
        status=status,
        queues={
            "requests": requests,
            "ctrl_in": ctrl_in or f"T{tid}.ctrl_in",
            "ctrl_out": ctrl_out or f"T{tid}.ctrl_out",
            "outbox": outbox,
        },
        runtime_handle=runtime_handle or {},
    )


def _manager_service_record(
    manager: Manager,
    **kwargs: Any,
) -> dict[str, Any]:
    payload = _manager_service_payload(manager, **kwargs)
    record = project_manager_service_record(payload, timestamp=time.time_ns())
    assert record is not None
    return record


def _write_manager_pong(
    manager: Manager,
    make_queue: Callable[[str], Any],
    probe: Any,
    *,
    ctrl_in_name: str,
    ctrl_out_name: str,
) -> None:
    make_queue(manager._queue_names["ctrl_in"]).write(
        json.dumps(
            {
                "command": CONTROL_PING,
                "status": "ok",
                "message": "PONG",
                "request_id": probe.request_id,
                "tid": probe.tid,
                "task_status": "running",
                "role": "manager",
                "requests": WEFT_SPAWN_REQUESTS_QUEUE,
                "ctrl_in": ctrl_in_name,
                "ctrl_out": ctrl_out_name,
                "outbox": WEFT_MANAGER_OUTBOX_QUEUE,
                "weft_context": str(manager._manager_context().root),
                "should_stop": False,
            }
        )
    )
    manager._drain_control_queue_first()


def _external_supervisor_runtime_handle() -> dict[str, object]:
    return {
        "runner": "manager-supervisor",
        "kind": "supervised-process",
        "id": "container:weft-manager-1",
        "control": {"authority": "external-supervisor"},
        "observations": {"container_pid": 1, "container_name": "weft-manager-1"},
        "metadata": {},
    }


def make_manager_spec(
    tid: str,
    inbox: str = WEFT_SPAWN_REQUESTS_QUEUE,
    ctrl_in: str | None = None,
    ctrl_out: str | None = None,
    *,
    idle_timeout: float | None = None,
    role: str | None = None,
    weft_context: str | None = None,
    reserved_policy_on_error: ReservedPolicy = ReservedPolicy.KEEP,
) -> TaskSpec:
    metadata: dict[str, object] = {
        "capabilities": ["tests.tasks.sample_targets:large_output"]
    }
    if idle_timeout is not None:
        metadata["idle_timeout"] = idle_timeout
    if role is not None:
        metadata["role"] = role
    return TaskSpec(
        tid=tid,
        name="manager",
        spec=SpecSection(
            type="function",
            function_target="weft.core.manager:Manager",
            timeout=None,
            weft_context=weft_context,
            reserved_policy_on_error=reserved_policy_on_error,
        ),
        io=IOSection(
            inputs={"inbox": inbox},
            outputs={"outbox": WEFT_MANAGER_OUTBOX_QUEUE},
            control={
                "ctrl_in": ctrl_in or f"T{tid}.ctrl_in",
                "ctrl_out": ctrl_out or f"T{tid}.ctrl_out",
            },
        ),
        state=StateSection(),
        metadata=metadata,
    )


def _manager_spec_with_queue_role(
    tid: str,
    role: str,
    queue_name: str,
) -> TaskSpec:
    payload = make_manager_spec(tid).model_dump(mode="json")
    if role == "inbox":
        payload["io"]["inputs"]["inbox"] = queue_name
    elif role == "outbox":
        payload["io"]["outputs"]["outbox"] = queue_name
    else:
        payload["io"]["control"][role] = queue_name
    return TaskSpec.model_validate(payload)


def _manager_type_with_queue_name_overrides(
    overrides: dict[str, str],
) -> type[Manager]:
    class QueueNameOverrideManager(Manager):
        def _resolve_queue_names(self) -> dict[str, str]:
            queue_names = super()._resolve_queue_names()
            queue_names.update(overrides)
            return queue_names

    return QueueNameOverrideManager


@pytest.mark.parametrize(
    "extra_role",
    ("internal_inbox", "internal_reserved", "services_registry"),
)
@pytest.mark.parametrize("base_role", ("inbox", "outbox", "ctrl_in", "ctrl_out"))
def test_manager_rejects_extra_route_collisions_with_configurable_base_roles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_role: str,
    base_role: str,
) -> None:
    """Manager extras cannot alias configured task-local roles [QUEUE.7]."""

    tid = "1778089999999999101"
    internal_reserved = f"T{tid}.{QUEUE_INTERNAL_RESERVED_SUFFIX}"
    extra_values = {
        "internal_inbox": WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE,
        "internal_reserved": internal_reserved,
        "services_registry": WEFT_SERVICES_REGISTRY_QUEUE,
    }
    manager_type: type[Manager] = Manager
    if extra_role == "internal_inbox" and base_role == "inbox":
        duplicate_queue = WEFT_SPAWN_REQUESTS_QUEUE
        monkeypatch.setattr(
            manager_mod,
            "WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE",
            duplicate_queue,
        )
        spec = make_manager_spec(tid)
    elif extra_role == "internal_reserved" and base_role == "inbox":
        duplicate_queue = WEFT_SPAWN_REQUESTS_QUEUE
        manager_type = _manager_type_with_queue_name_overrides(
            {"internal_reserved": duplicate_queue}
        )
        spec = make_manager_spec(tid)
    else:
        duplicate_queue = extra_values[extra_role]
        spec = _manager_spec_with_queue_role(tid, base_role, duplicate_queue)
    db_path = tmp_path / f"manager-{extra_role}-{base_role}-alias.sqlite3"

    with pytest.raises(ValueError) as exc_info:
        manager_type(db_path, spec)

    message = str(exc_info.value)
    assert extra_role in message
    assert base_role in message
    assert duplicate_queue in message
    assert db_path.exists() is False


@pytest.mark.parametrize(
    "extra_role",
    ("internal_inbox", "internal_reserved", "services_registry"),
)
def test_manager_rejects_extra_route_collision_with_derived_reserved_role(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_role: str,
) -> None:
    """The derived base reserved lane remains distinct from Manager extras."""

    tid = "1778089999999999102"
    base_reserved = f"T{tid}.{QUEUE_RESERVED_SUFFIX}"
    manager_type: type[Manager] = Manager
    if extra_role == "internal_inbox":
        monkeypatch.setattr(
            manager_mod,
            "WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE",
            base_reserved,
        )
    elif extra_role == "internal_reserved":
        monkeypatch.setattr(
            manager_mod,
            "QUEUE_INTERNAL_RESERVED_SUFFIX",
            QUEUE_RESERVED_SUFFIX,
        )
    else:
        manager_type = _manager_type_with_queue_name_overrides(
            {"reserved": WEFT_SERVICES_REGISTRY_QUEUE}
        )
    duplicate_queue = (
        WEFT_SERVICES_REGISTRY_QUEUE
        if extra_role == "services_registry"
        else base_reserved
    )
    db_path = tmp_path / f"manager-{extra_role}-reserved-alias.sqlite3"

    with pytest.raises(ValueError) as exc_info:
        manager_type(db_path, make_manager_spec(tid))

    message = str(exc_info.value)
    assert extra_role in message
    assert "reserved" in message
    assert duplicate_queue in message
    assert db_path.exists() is False


@pytest.mark.parametrize(
    ("left_role", "right_role"),
    tuple(
        itertools.combinations(
            ("internal_inbox", "internal_reserved", "services_registry"),
            2,
        )
    ),
)
def test_manager_rejects_pairwise_extra_route_collisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    left_role: str,
    right_role: str,
) -> None:
    """Manager internal and registry routes remain pairwise distinct [QUEUE.7]."""

    tid = "1778089999999999103"
    internal_reserved = f"T{tid}.{QUEUE_INTERNAL_RESERVED_SUFFIX}"
    manager_type: type[Manager] = Manager
    if (left_role, right_role) == ("internal_inbox", "internal_reserved"):
        duplicate_queue = internal_reserved
        monkeypatch.setattr(
            manager_mod,
            "WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE",
            duplicate_queue,
        )
    elif (left_role, right_role) == ("internal_inbox", "services_registry"):
        duplicate_queue = WEFT_SERVICES_REGISTRY_QUEUE
        monkeypatch.setattr(
            manager_mod,
            "WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE",
            duplicate_queue,
        )
    else:
        duplicate_queue = WEFT_SERVICES_REGISTRY_QUEUE
        manager_type = _manager_type_with_queue_name_overrides(
            {"internal_reserved": duplicate_queue}
        )

    db_path = tmp_path / f"manager-{left_role}-{right_role}-alias.sqlite3"

    with pytest.raises(ValueError) as exc_info:
        manager_type(db_path, make_manager_spec(tid))

    message = str(exc_info.value)
    assert left_role in message
    assert right_role in message
    assert duplicate_queue in message
    assert db_path.exists() is False


def make_child_spec(size: int = 2 * 1024 * 1024) -> dict[str, object]:
    return {
        "name": "child",
        "spec": {
            "type": "function",
            "function_target": "tests.tasks.sample_targets:large_output",
            "output_size_limit_mb": 1,
        },
        "inbox_message": {"kwargs": {"size": size}},
    }


def write_autostart_fixture(
    root: Path,
    *,
    task_name: str,
    manifest_name: str,
    mode: str,
    max_restarts: int | None = None,
    backoff_seconds: float | None = None,
    duration: float = 0.0,
) -> tuple[Path, Path]:
    autostart_dir = root / "autostart"
    autostart_dir.mkdir()
    tasks_dir = root / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / f"{task_name}.json").write_text(
        json.dumps(
            {
                "name": task_name,
                "spec": {
                    "type": "function",
                    "function_target": "tests.tasks.sample_targets:simulate_work",
                },
            }
        ),
        encoding="utf-8",
    )
    policy: dict[str, object] = {"mode": mode}
    if max_restarts is not None:
        policy["max_restarts"] = max_restarts
    if backoff_seconds is not None:
        policy["backoff_seconds"] = backoff_seconds
    manifest_path = autostart_dir / f"{manifest_name}.json"
    manifest_path.write_text(
        json.dumps(
            {
                "name": manifest_name,
                "target": {"type": "task", "name": task_name},
                "policy": policy,
                "defaults": {"keyword_args": {"duration": duration}},
            }
        ),
        encoding="utf-8",
    )
    return autostart_dir, manifest_path


def test_manager_autostart_root_dir_uses_configured_weft_directory_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, _ = broker_env
    monkeypatch.setenv("WEFT_DIRECTORY_NAME", ".engram")
    spec = make_manager_spec(unique_tid, weft_context=str(tmp_path / "project"))
    manager = Manager(db_path, spec, config=load_config())
    try:
        assert manager._autostart_root_dir() == (tmp_path / "project" / ".engram")
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_context_is_cached_by_base_task(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env
    calls: list[bool | None] = []
    real_build_context = base_task_mod.build_context

    def counted_build_context(
        spec_context: str | os.PathLike[str] | None = None,
        *,
        config: Mapping[str, Any] | None = None,
        create_dirs: bool = True,
        create_database: bool = True,
        autostart: bool | None = None,
    ) -> WeftContext:
        calls.append(create_database)
        return real_build_context(
            spec_context,
            config=config,
            create_dirs=create_dirs,
            create_database=create_database,
            autostart=autostart,
        )

    monkeypatch.setattr(base_task_mod, "build_context", counted_build_context)
    spec = make_manager_spec(
        unique_tid,
        weft_context=str(tmp_path / "project"),
        idle_timeout=0.0,
    )
    manager = Manager(db_path, spec, config=load_config())
    try:
        context = manager._manager_context()
        assert manager._manager_context() is context
        manager._register_manager()
        assert manager._manager_context() is context
        assert calls == [False]
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_atexit_callback_silences_shutdown_cleanup_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG, logger="weft.core.manager")

    def fail_unregister(_manager: Manager, *args: object, **kwargs: object) -> None:
        del args, kwargs
        raise RuntimeError("sensitive interpreter shutdown failure")

    monkeypatch.setattr(Manager, "_unregister_manager", fail_unregister)
    manager = object.__new__(Manager)

    manager._atexit_unregister()

    assert caplog.records == []
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("unregister_fails", (False, True))
def test_manager_cleanup_unregisters_registered_atexit_callback(
    unregister_fails: bool,
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path, _make_queue = broker_env
    registered: list[Callable[[], None]] = []
    unregistered: list[Callable[[], None]] = []

    def fake_register(callback: Callable[[], None]) -> None:
        registered.append(callback)

    def fake_unregister(callback: Callable[[], None]) -> None:
        unregistered.append(callback)
        if unregister_fails:
            raise RuntimeError("sensitive atexit failure")

    monkeypatch.setattr(manager_mod.atexit, "register", fake_register)
    monkeypatch.setattr(manager_mod.atexit, "unregister", fake_unregister)
    spec = make_manager_spec(
        unique_tid,
        weft_context=str(tmp_path / "project"),
        idle_timeout=0.0,
    )
    manager = Manager(db_path, spec, config=load_config())

    assert len(registered) == 1

    caplog.set_level(logging.WARNING, logger="weft.core.manager")
    manager.cleanup()
    manager.cleanup()

    assert unregistered == registered
    if unregister_fails:
        assert [record.getMessage() for record in caplog.records] == [
            "Failed to unregister manager atexit callback"
        ]
        assert caplog.records[0].exc_info is None
        assert "sensitive atexit failure" not in caplog.text
    else:
        assert caplog.records == []


def write_autostart_pipeline_fixture(
    root: Path,
    *,
    task_name: str,
    pipeline_name: str,
    manifest_name: str,
    mode: str,
    max_restarts: int | None = None,
    backoff_seconds: float | None = None,
    function_target: str = "tests.tasks.sample_targets:simulate_work",
    stage_defaults: dict[str, object] | None = None,
    manifest_input: object | None = None,
    task_bundle: bool = False,
    pipeline_bundle: bool = False,
) -> tuple[Path, Path]:
    autostart_dir = root / "autostart"
    autostart_dir.mkdir()
    tasks_dir = root / "tasks"
    tasks_dir.mkdir()
    pipelines_dir = root / "pipelines"
    pipelines_dir.mkdir()

    task_payload = {
        "name": task_name,
        "spec": {
            "type": "function",
            "function_target": function_target,
        },
    }
    if task_bundle:
        task_entry = tasks_dir / task_name / "taskspec.json"
        task_entry.parent.mkdir()
    else:
        task_entry = tasks_dir / f"{task_name}.json"
    task_entry.write_text(json.dumps(task_payload), encoding="utf-8")

    pipeline_payload = {
        "name": pipeline_name,
        "stages": [
            {
                "name": "stage-one",
                "task": task_name,
                **({"defaults": stage_defaults} if stage_defaults is not None else {}),
            }
        ],
    }
    if pipeline_bundle:
        pipeline_entry = pipelines_dir / pipeline_name / "pipeline.json"
        pipeline_entry.parent.mkdir()
    else:
        pipeline_entry = pipelines_dir / f"{pipeline_name}.json"
    pipeline_entry.write_text(json.dumps(pipeline_payload), encoding="utf-8")

    policy: dict[str, object] = {"mode": mode}
    if max_restarts is not None:
        policy["max_restarts"] = max_restarts
    if backoff_seconds is not None:
        policy["backoff_seconds"] = backoff_seconds

    manifest_payload: dict[str, object] = {
        "name": manifest_name,
        "target": {"type": "pipeline", "name": pipeline_name},
        "policy": policy,
    }
    if manifest_input is not None:
        manifest_payload["defaults"] = {"input": manifest_input}

    manifest_path = autostart_dir / f"{manifest_name}.json"
    manifest_path.write_text(
        json.dumps(manifest_payload),
        encoding="utf-8",
    )
    return autostart_dir, manifest_path


def _decode_queue_payload(raw: str) -> object:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _pipeline_status_queue_name(child_taskspec: dict[str, object]) -> str | None:
    metadata = child_taskspec.get("metadata")
    if not isinstance(metadata, dict):
        return None
    runtime = metadata.get(PIPELINE_RUNTIME_METADATA_KEY)
    if not isinstance(runtime, dict):
        return None
    queues = runtime.get("queues")
    if not isinstance(queues, dict):
        return None
    status = queues.get("status")
    return status if isinstance(status, str) and status else None


def _drain_pipeline_status_tail(
    status_queue: Queue | None,
    status_tail: list[object],
) -> bool:
    if status_queue is None:
        return False
    status_items = drain(status_queue)
    status_tail.extend(_decode_queue_payload(item) for item in status_items)
    del status_tail[:-8]
    return bool(status_items)


def _wait_for_autostart_pipeline_result(
    manager: Manager,
    log_queue: Queue,
    make_queue: Callable[[str], Queue],
    *,
    source: str,
    after_timestamp: int = 0,
    progress_timeout: float = AUTOSTART_PIPELINE_PROGRESS_TIMEOUT,
    timeout: float = AUTOSTART_PIPELINE_RESULT_TIMEOUT,
) -> tuple[dict[str, Any], object, int]:
    start = time.monotonic()
    deadline = start + timeout
    progress_deadline = start + progress_timeout
    spawn_event: dict[str, Any] | None = None
    outbox_queue = None
    status_queue = None
    event_tail: list[dict[str, object]] = []
    status_tail: list[object] = []
    log_timestamp = after_timestamp

    while time.monotonic() < deadline:
        progress = False
        manager.process_once()
        # Keep terminal evidence available to harness cleanup. Carry the cursor
        # between waits so retained spawn rows cannot replay an earlier result.
        with closing(
            log_queue.peek_generator(
                with_timestamps=True,
                after_timestamp=log_timestamp,
            )
        ) as entries:
            for item, timestamp in entries:
                log_timestamp = timestamp
                progress = True
                event: dict[str, Any] = json.loads(item)
                event_tail.append(event)
                event_tail = event_tail[-12:]
                if (
                    event.get("event") == "task_spawned"
                    and event.get("autostart_source") == source
                ):
                    spawn_event = event
                    child_taskspec = event["child_taskspec"]
                    assert isinstance(child_taskspec, dict)
                    outbox_name = child_taskspec["io"]["outputs"]["outbox"]
                    outbox_queue = make_queue(outbox_name)
                    status_name = _pipeline_status_queue_name(child_taskspec)
                    if status_name is not None:
                        status_queue = make_queue(status_name)

        progress = _drain_pipeline_status_tail(status_queue, status_tail) or progress

        if outbox_queue is not None:
            raw = outbox_queue.read_one()
            if raw is not None:
                return spawn_event or {}, _decode_queue_payload(raw), log_timestamp

        if progress:
            progress_deadline = time.monotonic() + progress_timeout
        elif time.monotonic() >= progress_deadline:
            break

        time.sleep(0.05)

    raise AssertionError(
        "Timed out waiting for autostart pipeline result "
        f"after {timeout:.1f}s or {progress_timeout:.1f}s without progress; "
        f"spawn_event={spawn_event!r}; "
        f"event_tail={event_tail!r}; status_tail={status_tail!r}"
    )


@pytest.fixture
def manager_setup(
    broker_env: BrokerEnv, unique_tid: str
) -> Iterator[tuple[Manager, Callable[[str], Queue]]]:
    db_path, make_queue = broker_env
    inbox = f"manager.{unique_tid}.inbox"
    ctrl_in = f"manager.{unique_tid}.ctrl_in"
    ctrl_out = f"manager.{unique_tid}.ctrl_out"
    spec = make_manager_spec(unique_tid, inbox, ctrl_in, ctrl_out)
    manager = Manager(db_path, spec)
    # Most tests using this fixture isolate existing Manager behavior. Tests for
    # the independently enabled LivenessMonitor construct their own Manager.
    manager._liveness_monitor_enabled = False
    yield manager, make_queue
    manager.stop(join=False)
    manager.cleanup()


def wait_for_children(manager: Manager, timeout: float = 5.0) -> None:
    """Reap exited user work as a turn does: drain exit sentinels, then clean up."""
    deadline = time.monotonic() + timeout
    while manager._user_work_children() and time.monotonic() < deadline:
        manager._drain_child_sentinel_events()
        manager._cleanup_children()
        manager._child_sentinel_adapter.wait(
            min(0.05, max(0.0, deadline - time.monotonic()))
        )


def test_manager_idle_probe_uses_newest_pending_timestamp(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """The manager's idle probe must observe its newest pending input."""

    manager, make_queue = manager_setup
    inbox = make_queue(manager._queue_names["inbox"])
    first = inbox.write("first")
    second = inbox.write("second")

    assert first < second
    assert manager._read_broker_timestamp(force=True) == second


def wait_for_log_event(
    manager: Manager,
    log_queue: Queue,
    predicate: Callable[[dict[str, object]], bool],
    *,
    timeout: float = 8.0,
) -> dict[str, Any]:
    # Queue JSON carries nested TaskSpec payloads whose shape is validated by the runtime.
    deadline = time.monotonic() + timeout
    event_tail: list[dict[str, object]] = []
    while time.monotonic() < deadline:
        manager.process_once()
        while True:
            item = log_queue.read_one()
            if item is None:
                break
            event: dict[str, Any] = json.loads(item)
            event_tail.append(event)
            event_tail = event_tail[-10:]
            if predicate(event):
                return event
        time.sleep(0.05)
    child_snapshot = {
        tid: {
            "pid": child.process.pid,
            "exitcode": child.process.exitcode,
            "alive": child.process.is_alive(),
        }
        for tid, child in manager._child_processes.items()
    }
    raise AssertionError(
        "Timed out waiting for matching task-log event; "
        f"children={child_snapshot!r}; event_tail={event_tail!r}"
    )


def preserve_consumed_log_event(log_queue: Any, event: dict[str, object]) -> None:
    """Reinsert a consumed task-log event needed as manager cleanup proof."""

    log_queue.write(json.dumps(event))


def drive_manager_until(
    manager: Manager,
    predicate: Callable[[], bool],
    *,
    timeout: float = 5.0,
) -> None:
    drive_until(
        predicate,
        lambda matched: matched,
        step=manager.process_once,
        wait=manager.wait_for_activity,
        timeout=timeout,
        wait_slice=0.02,
        pending_work=(manager._has_pending_worker_results,),
        diagnostics=lambda: {
            "child_tids": sorted(manager._child_processes),
            "active_child_launches": sorted(manager._active_child_launches),
            "worker_snapshot": manager._worker_activity_snapshot(),
        },
    )


# Partial process doubles below are cast only where injected into ManagedChild.
# They model lifecycle evidence without spawning unrelated operating-system processes.
class FakeLaunchProcess:
    def __init__(self, *, pid: int | None = 424242, alive: bool = True) -> None:
        self.pid = pid
        self.exitcode: int | None = None if alive else 0
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive

    def join(self, timeout: float | None = None) -> None:
        del timeout

    def terminate(self) -> None:
        self._alive = False
        self.exitcode = -signal.SIGTERM

    def kill(self) -> None:
        self._alive = False
        self.exitcode = -getattr(signal, "SIGKILL", signal.SIGTERM)


def _process_running(pid: int | None) -> bool:
    assert pid is not None
    psutil = pytest.importorskip("psutil")
    try:
        process = psutil.Process(pid)
    except psutil.Error:
        return False
    try:
        return bool(process.is_running() and process.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


def _start_service_stand_in() -> BaseProcess:
    """Start a real spawn-context child to stand in for a launched service."""

    process = multiprocessing.get_context("spawn").Process(
        target=time.sleep, args=(120.0,), daemon=False
    )
    process.start()
    return process


def _kill_detached_service(process: BaseProcess) -> None:
    """Reap a service process a Manager left running (test teardown only)."""

    if isinstance(process.pid, int) and process.is_alive():
        manager_mod.kill_process_tree(process.pid, timeout=5.0)
    process.join(timeout=10.0)


def _write_descendant_process_scripts(tmp_path: Path) -> tuple[Path, Path]:
    child_script = tmp_path / "manager_cleanup_child_sleep.py"
    child_script.write_text(
        """
from __future__ import annotations

import time


def main() -> None:
    time.sleep(60)


if __name__ == "__main__":
    main()
""".strip()
        + "\n",
        encoding="utf-8",
    )

    parent_script = tmp_path / "manager_cleanup_spawn_child.py"
    parent_script.write_text(
        """
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path


def main() -> None:
    child = subprocess.Popen([sys.executable, sys.argv[1]])
    Path(sys.argv[2]).write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)


if __name__ == "__main__":
    main()
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return parent_script, child_script


def _write_term_trapping_descendant_scripts(tmp_path: Path) -> tuple[Path, Path]:
    """Like _write_descendant_process_scripts, but the descendant ignores SIGTERM.

    Fires the [IMPL.10] within-budget SIGKILL escalation requirement: a
    TERM-resistant descendant must still die inside the caller's cleanup
    deadline (plan section 13.1 item R-1).
    """

    child_script = tmp_path / "manager_cleanup_term_trapping_child.py"
    child_script.write_text(
        """
from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path


def main() -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(60)


if __name__ == "__main__":
    main()
""".strip()
        + "\n",
        encoding="utf-8",
    )

    parent_script = tmp_path / "manager_cleanup_spawn_term_trapping_child.py"
    parent_script.write_text(
        """
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path


def main() -> None:
    subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
    deadline = time.time() + 10.0
    while time.time() < deadline:
        if Path(sys.argv[2]).exists():
            break
        time.sleep(0.01)
    time.sleep(60)


if __name__ == "__main__":
    main()
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return parent_script, child_script


def _wait_for_pidfile(pidfile: Path, *, timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pidfile.exists():
            raw = pidfile.read_text(encoding="utf-8").strip()
            if raw:
                try:
                    return int(raw)
                except ValueError:
                    pass
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for pid file {pidfile}")


def _wait_for_pid_exit(pid: int, *, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _process_running(pid):
            return True
        time.sleep(0.05)
    return False


def test_manager_spawns_child(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)
    monkeypatch.setenv("BROKER_CACHE_MB", "not-an-integer")

    inbox_queue.write(json.dumps(make_child_spec()))

    spawn_event = wait_for_log_event(
        manager,
        log_queue,
        lambda event: event.get("event") == "task_spawned",
        timeout=8.0,
    )
    wait_for_children(manager)

    # gather log events to find child tid
    events = [spawn_event]
    events.extend(json.loads(item) for item in drain(log_queue))
    spawn_events = [e for e in events if e["event"] == "task_spawned"]
    assert spawn_events, "Expected task_spawned event"
    spawn_event = spawn_events[0]
    child_tid = spawn_event["child_tid"]
    child_taskspec = spawn_event["child_taskspec"]
    outbox_name = child_taskspec["io"]["outputs"].get("outbox", f"T{child_tid}.outbox")
    result_queue = make_queue(outbox_name)
    raw_reference = None
    child_events = [e for e in events if e.get("tid") == child_tid]
    result_timeout = 30.0 if os.name == "nt" else 20.0
    deadline = time.monotonic() + result_timeout
    while time.monotonic() < deadline:
        raw_reference = result_queue.read_one()
        if raw_reference is not None:
            break
        manager._cleanup_children()
        for item in drain(log_queue):
            event: dict[str, Any] = json.loads(item)
            events.append(event)
            if event.get("tid") == child_tid:
                child_events.append(event)
        time.sleep(0.05)

    if raw_reference is None:
        pytest.fail(
            "No output message "
            f"after {result_timeout:.1f}s; child events: {child_events}"
        )

    reference = json.loads(raw_reference)
    assert reference["type"] == "large_output"


def test_manager_reactor_answers_ping_while_draining(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    child_tid = "1777000000000000104"
    manager._child_processes[child_tid] = ManagedChild(
        process=cast(BaseProcess, FakeLaunchProcess(pid=424244)),
        ctrl_queue=f"T{child_tid}.ctrl_in",
        persistent=False,
    )
    manager._begin_graceful_shutdown(message_id=None)
    ctrl_in = make_queue(manager._queue_names["ctrl_in"])
    reply_name = f"T{int(manager.tid) + 1}.ctrl_in"
    reply_queue = make_queue(reply_name)

    ctrl_in.write(
        encode_control_message(
            CONTROL_PING,
            request_id="during-drain",
            reply_to=reply_name,
        )
    )
    manager.process_once()

    response = json.loads(str(reply_queue.read_one()))
    assert response["command"] == CONTROL_PING
    assert response["request_id"] == "during-drain"
    assert response["message"] == "PONG"
    assert response["should_stop"] is True
    assert response["task_status"] == "running"


def test_manager_turn_drains_control_before_registry_cleanup_and_leadership(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    calls: list[str] = []
    monkeypatch.setattr(manager, "_drain_worker_results", lambda: 0)
    monkeypatch.setattr(manager, "_retry_stale_child_launches", lambda: False)
    monkeypatch.setattr(manager, "_emit_manager_loop_summary", lambda: None)
    monkeypatch.setattr(
        manager,
        "_drain_control_queue_first",
        lambda: calls.append("control"),
    )
    monkeypatch.setattr(
        manager,
        "_refresh_manager_registration",
        lambda: calls.append("registration"),
    )
    monkeypatch.setattr(
        manager,
        "_cleanup_stale_internal_reserved_queues",
        lambda: calls.append("reserved_cleanup"),
    )

    def stop_at_leadership() -> bool:
        calls.append("leadership")
        return True

    monkeypatch.setattr(manager, "_maybe_yield_leadership", stop_at_leadership)

    manager._process_manager_reactor_turn()

    assert calls == ["control", "registration", "reserved_cleanup", "leadership"]


def test_manager_child_launch_admission_failure_is_returned_locally(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    child_spec = manager._build_child_spec(make_child_spec(size=1024), time.time_ns())
    assert child_spec is not None

    failure = LookupError("child launch lane unavailable")
    handled: list[manager_mod._ManagerChildLaunchResult] = []

    def fail_start(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(manager, "_start_service_worker", fail_start)
    monkeypatch.setattr(manager, "_handle_child_launch_failure", handled.append)

    assert manager._launch_child_task(child_spec, None) is False
    assert len(handled) == 1
    result = handled[0]
    assert result.request.child_spec is child_spec
    assert result.process is None
    assert result.launched_ns == 0
    assert result.error is failure
    assert child_spec.tid not in manager._active_child_launches
    assert child_spec.tid not in manager._child_launch_started_ns


def test_manager_stale_child_launch_result_never_replays_ambiguous_execution(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost result retains custody rather than starting the accepted task twice."""
    manager, _make_queue = manager_setup
    child_spec = manager._build_child_spec(make_child_spec(size=1024), time.time_ns())
    assert child_spec is not None and child_spec.tid is not None
    starts: list[object] = []
    monkeypatch.setattr(
        manager, "_start_service_worker", lambda *args, **_kwargs: starts.append(args)
    )
    identity = manager_mod.runtime_identity_for_task(
        child_spec, manager._db_path, config=manager._manager_context().config
    )
    assert (
        manager._launch_child_task(child_spec, None, runtime_identity=identity) is True
    )
    assert len(starts) == 1
    manager._child_launch_started_ns[child_spec.tid] = 0
    monkeypatch.setattr(manager, "_has_worker_activity", lambda: False)
    assert manager._retry_stale_child_launches() is True
    assert len(starts) == 1
    assert child_spec.tid in manager._held_launch_feedback
    assert child_spec.tid not in manager._startup_feedback
    assert child_spec.tid not in manager._active_child_launches
    assert child_spec.tid not in manager._child_launch_started_ns
    assert manager._retry_stale_child_launches() is False


def test_manager_child_launch_worker_transports_fatal_exit_identity(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    child_spec = manager._build_child_spec(make_child_spec(size=1024), time.time_ns())
    assert child_spec is not None

    request = manager_mod._ManagerChildLaunchRequest(
        child_spec=child_spec,
        task_cls=Consumer,
        internal_role=None,
        service_key=None,
        autostart_source=None,
        detach_stdio=True,
    )

    class FatalLaunchExit(BaseException):
        pass

    fatal = FatalLaunchExit("fatal launch exit")

    def fail_launch(*_args: object, **_kwargs: object) -> None:
        raise fatal

    monkeypatch.setattr(manager_mod, "launch_task_process", fail_launch)

    result = manager._run_child_launch_worker(request)

    assert result.request is request
    assert result.process is None
    assert result.launched_ns == 0
    assert result.error is fatal


def test_manager_launch_worker_success_commits_once_on_main_thread(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    reserved_queue = make_queue(manager._queue_names["reserved"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)
    launch_calls = 0

    def fake_launch(*_args: object, **_kwargs: object) -> FakeLaunchProcess:
        nonlocal launch_calls
        launch_calls += 1
        return FakeLaunchProcess(pid=424244)

    monkeypatch.setattr(manager_mod, "launch_task_process", fake_launch)
    payload = make_child_spec()
    payload["name"] = "single-commit"
    inbox_queue.write(json.dumps(payload))
    message_id = pending_timestamps(inbox_queue)[0]

    spawn_events: list[dict[str, object]] = []

    def committed_once() -> bool:
        for item in drain(log_queue):
            event: dict[str, Any] = json.loads(item)
            if event.get("event") == "task_spawned":
                spawn_events.append(event)
        return bool(spawn_events)

    drive_manager_until(manager, committed_once)

    assert launch_calls == 1
    assert len(spawn_events) == 1
    assert spawn_events[0]["child_tid"] == str(message_id)
    assert inbox_queue.peek_one(exact_timestamp=message_id) is None
    assert reserved_queue.peek_one(exact_timestamp=message_id) is not None
    assert str(message_id) in manager._scheduler_residents
    # A launch result alone cannot ACK without scoped task handoff or settlement.

    manager.process_once()
    for item in drain(log_queue):
        event = json.loads(item)
        if event.get("event") == "task_spawned":
            spawn_events.append(event)
    assert len(spawn_events) == 1


def test_manager_launch_worker_failure_applies_reserved_policy(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    reserved_queue = make_queue(manager._queue_names["reserved"])

    def failing_launch(*_args: object, **_kwargs: object) -> FakeLaunchProcess:
        raise RuntimeError("launch boom")

    monkeypatch.setattr(manager_mod, "launch_task_process", failing_launch)
    payload = make_child_spec()
    payload["name"] = "failed-launch"
    inbox_queue.write(json.dumps(payload))
    message_id = pending_timestamps(inbox_queue)[0]

    drive_manager_until(
        manager,
        lambda: (
            not manager._active_child_launches
            and reserved_queue.peek_one(exact_timestamp=message_id) is not None
        ),
    )

    assert inbox_queue.peek_one(exact_timestamp=message_id) is None
    assert reserved_queue.peek_one(exact_timestamp=message_id) is not None
    assert manager._child_processes == {}


def test_manager_launches_consumer_when_no_internal_task_class_is_set(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, _make_queue = manager_setup
    child_spec = manager._build_child_spec(make_child_spec(), int(time.time_ns()))
    assert child_spec is not None

    assert manager._resolve_child_task_class(child_spec) is Consumer


def test_manager_resolves_implicit_spawn_from_committed_message_id(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    tmp_path: Path,
) -> None:
    manager, make_queue = manager_setup
    stale_tid = "1777000000000000999"
    bundle_root = tmp_path / "manager-child-bundle"
    bundle_root.mkdir()
    inherited_context = str(tmp_path / "inherited-context")
    taskspec = TaskSpec(
        tid=stale_tid,
        name="implicit-child",
        spec=SpecSection(
            type="function",
            function_target="tests.tasks.sample_targets:echo_payload",
        ),
        io=IOSection(
            inputs={"inbox": f"T{stale_tid}.inbox"},
            outputs={"outbox": f"T{stale_tid}.outbox"},
            control={
                "ctrl_in": f"T{stale_tid}.ctrl_in",
                "ctrl_out": f"T{stale_tid}.ctrl_out",
            },
        ),
        state=StateSection(),
    )
    taskspec.set_bundle_root(bundle_root)

    submitted_id = submit_spawn_request(
        manager._db_path,
        taskspec=taskspec,
        work_payload=None,
        config=manager._weft_config,
        inherited_weft_context=inherited_context,
    )
    spawn_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    row = spawn_queue.read_one(with_timestamps=True)

    assert row is not None
    body, message_id = row
    payload = json.loads(body)
    assert payload["taskspec"]["tid"] == stale_tid
    child_spec = manager._build_child_spec(payload, message_id)

    assert child_spec is not None
    resolved_tid = str(message_id)
    assert submitted_id == message_id
    assert child_spec.tid == resolved_tid
    assert child_spec.io.inputs["inbox"] == f"T{resolved_tid}.inbox"
    assert child_spec.io.outputs["outbox"] == f"T{resolved_tid}.outbox"
    assert child_spec.io.control["ctrl_in"] == f"T{resolved_tid}.ctrl_in"
    assert child_spec.io.control["ctrl_out"] == f"T{resolved_tid}.ctrl_out"
    assert child_spec.get_bundle_root() == str(bundle_root.resolve())
    assert child_spec.spec.weft_context == inherited_context


def test_manager_launches_pipeline_task_for_reserved_internal_class(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, _make_queue = manager_setup
    child_spec = TaskSpec(
        tid=str(time.time_ns()),
        name="pipeline-child",
        spec=SpecSection(
            type="function",
            function_target="weft.core.tasks.pipeline:runtime",
        ),
        io=IOSection(
            inputs={"inbox": "P123.inbox"},
            outputs={"outbox": "P123.outbox"},
            control={"ctrl_in": "P123.ctrl_in", "ctrl_out": "P123.ctrl_out"},
        ),
        state=StateSection(),
        metadata={
            INTERNAL_RUNTIME_TASK_CLASS_KEY: INTERNAL_RUNTIME_TASK_CLASS_PIPELINE
        },
    )

    assert manager._resolve_child_task_class(child_spec) is PipelineTask

    edge_spec = TaskSpec.model_validate(
        {
            **child_spec.model_dump(mode="json"),
            "metadata": {
                **child_spec.metadata,
                INTERNAL_RUNTIME_TASK_CLASS_KEY: INTERNAL_RUNTIME_TASK_CLASS_PIPELINE_EDGE,
            },
        }
    )
    assert manager._resolve_child_task_class(edge_spec) is PipelineEdgeTask

    heartbeat_spec = TaskSpec.model_validate(
        {
            **child_spec.model_dump(mode="json"),
            "name": "heartbeat-child",
            "spec": {
                "type": "function",
                "function_target": "weft.tasks:noop",
                "persistent": True,
            },
            "metadata": {
                INTERNAL_RUNTIME_TASK_CLASS_KEY: INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
            },
        }
    )
    assert manager._resolve_child_task_class(heartbeat_spec) is HeartbeatTask

    monitor_spec = TaskSpec.model_validate(
        {
            **child_spec.model_dump(mode="json"),
            "name": "task-monitor-child",
            "spec": {
                "type": "function",
                "function_target": "weft.tasks:noop",
                "persistent": True,
            },
            "metadata": {
                INTERNAL_RUNTIME_TASK_CLASS_KEY: (
                    INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR
                ),
            },
        }
    )
    assert manager._resolve_child_task_class(monitor_spec) is TaskMonitor

    liveness_spec = TaskSpec.model_validate(
        {
            **child_spec.model_dump(mode="json"),
            "name": "liveness-monitor-child",
            "spec": {
                "type": "function",
                "function_target": "weft.tasks:noop",
                "persistent": True,
            },
            "metadata": {
                INTERNAL_RUNTIME_TASK_CLASS_KEY: (
                    INTERNAL_RUNTIME_TASK_CLASS_LIVENESS_MONITOR
                ),
            },
        }
    )
    assert manager._resolve_child_task_class(liveness_spec) is LivenessMonitor


def test_manager_rejects_unknown_internal_task_class(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    child_spec = TaskSpec(
        tid=str(time.time_ns()),
        name="bad-child",
        spec=SpecSection(
            type="function",
            function_target="tests.tasks.sample_targets:echo_payload",
        ),
        io=IOSection(
            inputs={"inbox": "bad.inbox"},
            outputs={"outbox": "bad.outbox"},
            control={"ctrl_in": "bad.ctrl_in", "ctrl_out": "bad.ctrl_out"},
        ),
        state=StateSection(),
        metadata={INTERNAL_RUNTIME_TASK_CLASS_KEY: "mystery"},
    )

    launched = manager._launch_child_task(child_spec, None)

    assert launched is False
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    events = [json.loads(item) for item in drain(log_queue)]
    assert any(event.get("event") == "task_spawn_rejected" for event in events)


def test_manager_enqueues_one_internal_task_monitor_spawn(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    config = load_config({"WEFT_TASK_MONITOR_ENABLED": "1"})
    spec = make_manager_spec(unique_tid, idle_timeout=0.0)

    manager = Manager(db_path, spec, config=config)
    try:
        inbox_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
        payloads = [json.loads(item) for item in drain(inbox_queue)]
        assert drain(make_queue(WEFT_SPAWN_REQUESTS_QUEUE)) == []
    finally:
        manager.cleanup()

    monitor_payloads = [
        payload
        for payload in payloads
        if payload.get(INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY)
        == INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR
    ]
    assert len(monitor_payloads) == 1
    monitor_payload = monitor_payloads[0]
    assert monitor_payload["taskspec"]["name"] == "task-monitor"
    assert "enable_process_title" not in monitor_payload["taskspec"]["spec"]
    assert (
        INTERNAL_RUNTIME_TASK_CLASS_KEY not in monitor_payload["taskspec"]["metadata"]
    )


def test_manager_enqueues_liveness_monitor_when_independently_enabled(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {
            "WEFT_TASK_MONITOR_ENABLED": "0",
            "WEFT_LIVENESS_MONITOR_ENABLED": "1",
        }
    )
    manager = Manager(
        db_path, make_manager_spec(unique_tid, idle_timeout=0.0), config=config
    )
    try:
        payloads = [
            json.loads(item)
            for item in drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
        ]
    finally:
        manager.cleanup()

    assert {
        payload[INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY] for payload in payloads
    } == {
        INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
        INTERNAL_RUNTIME_TASK_CLASS_LIVENESS_MONITOR,
    }
    payload = next(
        payload
        for payload in payloads
        if payload[INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY]
        == INTERNAL_RUNTIME_TASK_CLASS_LIVENESS_MONITOR
    )
    assert payload["taskspec"]["name"] == "liveness-monitor"
    assert "enable_process_title" not in payload["taskspec"]["spec"]
    assert payload["inbox_message"] is None
    assert (
        payload["taskspec"]["metadata"][INTERNAL_SERVICE_KEY_METADATA_KEY]
        == INTERNAL_SERVICE_KEY_LIVENESS_MONITOR
    )


def test_manager_service_enqueue_forces_next_internal_queue_probe(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    spec = make_manager_spec(unique_tid, idle_timeout=0.0)
    manager = Manager(db_path, spec, config=config)
    seen: list[str] = []

    def record_internal_spawn(
        message: str,
        timestamp: int,
        context: QueueMessageContext,
    ) -> None:
        del timestamp, context
        payload = json.loads(message)
        seen.append(payload["taskspec"]["name"])

    try:
        drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
        manager._queues[
            WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE
        ].handler = record_internal_spawn

        assert manager._enqueue_managed_service_request(
            manager._task_monitor_service_spec()
        )
        manager._drain_queue()
    finally:
        manager.cleanup()

    assert seen == ["task-monitor"]


def test_manager_convergence_drains_pending_internal_spawn_work(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    spec = make_manager_spec(unique_tid, idle_timeout=0.0)
    manager = Manager(db_path, spec, config=config)
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    launched: list[str] = []

    def record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        launched.append(child_spec.name)
        return True

    try:
        drain(internal_queue)
        drain(internal_reserved)
        monkeypatch.setattr(manager, "_reconcile_managed_services", lambda **_: None)
        monkeypatch.setattr(manager, "_launch_child_task", record_launch)
        manager._last_managed_service_convergence_ns = time.time_ns()
        manager._managed_internal_spawn_enqueued = True
        for index in range(5):
            internal_queue.write(
                json.dumps(
                    {
                        "name": f"internal-{index}",
                        "spec": {
                            "type": "function",
                            "function_target": (
                                "tests.tasks.sample_targets:echo_payload"
                            ),
                        },
                    }
                )
            )

        manager._run_managed_service_convergence()
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert launched == [f"internal-{index}" for index in range(5)]
    assert internal_queue.peek_one() is None
    assert internal_reserved.peek_one() is None


def test_manager_operational_log_emits_metadata_and_honors_level(
    broker_env: BrokerEnv,
    unique_tid: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path, _make_queue = broker_env
    config = load_config(
        {
            "WEFT_TASK_MONITOR_ENABLED": "0",
            "WEFT_LIVENESS_MONITOR_ENABLED": "0",
            "WEFT_MANAGER_SERVE_LOG_ACTIVE": True,
            "WEFT_MANAGER_SERVE_LOG_LEVEL": "debug",
            "WEFT_MANAGER_SERVE_LOG_INTERVAL_SECONDS": 0.1,
        }
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    capsys.readouterr()
    try:
        manager._emit_serve_log(
            "manager_loop_summary",
            component="manager",
            required_level="info",
            child_count=0,
        )
        manager._emit_serve_log(
            "trace_only",
            component="manager",
            required_level="trace",
        )
    finally:
        manager.cleanup()

    events = serve_log_events(capsys)
    assert [event["event"] for event in events] == ["manager_loop_summary"]
    event = events[0]
    assert event["schema"] == "weft.manager_serve_log"
    assert event["schema_version"] == 1
    assert event["manager_tid"] == unique_tid
    assert decode_tid(str(event["manager_tid_short"])) == event["manager_tid"]
    assert event["configured_level"] == "debug"
    assert event["required_level"] == "info"
    assert event["component"] == "manager"
    assert isinstance(event["timestamp_ns"], int)


def test_suppressed_loop_summary_reads_no_queues(
    broker_env: BrokerEnv,
    unique_tid: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rate-limited loop summary reads its pending flags only to emit them.

    Every turn offers the summary; the operational log suppresses an unchanged
    one until its interval. Suppression must not cost broker reads, and an
    emitted summary still reports the pending flags it read [WT-4.3].
    """
    db_path, _make_queue = broker_env
    config = load_config(
        {
            "WEFT_TASK_MONITOR_ENABLED": "0",
            "WEFT_LIVENESS_MONITOR_ENABLED": "0",
            "WEFT_MANAGER_SERVE_LOG_ACTIVE": True,
            "WEFT_MANAGER_SERVE_LOG_LEVEL": "info",
            "WEFT_MANAGER_SERVE_LOG_INTERVAL_SECONDS": 3600,
        }
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    capsys.readouterr()
    reads: list[str] = []
    real_has_pending = Queue.has_pending

    def counting_has_pending(queue: Queue, *args: Any, **kwargs: Any) -> bool:
        reads.append(queue.name)
        return real_has_pending(queue, *args, **kwargs)

    try:
        monkeypatch.setattr(Queue, "has_pending", counting_has_pending)
        manager._emit_manager_loop_summary(force=True)
        emitted_reads = len(reads)
        manager._emit_manager_loop_summary()
        suppressed_reads = len(reads) - emitted_reads
        monkeypatch.undo()
        events = serve_log_events(capsys)
    finally:
        monkeypatch.undo()
        manager.cleanup()

    summaries = [event for event in events if event["event"] == "manager_loop_summary"]
    assert len(summaries) == 1
    for field in ("pending_public", "pending_internal", "pending_control"):
        assert isinstance(summaries[0][field], bool)
    assert emitted_reads == 3
    assert suppressed_reads == 0


@pytest.mark.parametrize("level", ["trace", "off"])
def test_manager_turn_timings_are_opt_in_and_correlatable(
    broker_env: BrokerEnv,
    unique_tid: str,
    capsys: pytest.CaptureFixture[str],
    level: str,
) -> None:
    """Operators can locate turn costs without task contents or a timing budget."""
    db_path, _make_queue = broker_env
    config = load_config(
        {
            "WEFT_TASK_MONITOR_ENABLED": "0",
            "WEFT_LIVENESS_MONITOR_ENABLED": "0",
            "WEFT_AUTOSTART_TASKS": "0",
            "WEFT_MANAGER_SERVE_LOG_ACTIVE": True,
            "WEFT_MANAGER_SERVE_LOG_LEVEL": level,
        }
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    capsys.readouterr()
    started = time.time_ns()
    try:
        manager.process_once()
        manager.wait_for_activity(timeout=0)
        finished = time.time_ns()
        events = serve_log_events(capsys)
    finally:
        manager.cleanup()
    timings = [event for event in events if event["event"] == "manager_phase_timing"]
    if level == "off":
        assert timings == []
        return
    assert any(event["phase"] == "turn" for event in timings)
    assert any(event["phase"] == "activity_wait" for event in timings)
    for event in timings:
        assert event["manager_tid"] == unique_tid
        assert isinstance(event["loop_iteration"], int)
        phase_started = event["started_at_ns"]
        published = event["timestamp_ns"]
        elapsed = event["elapsed_seconds"]
        assert isinstance(phase_started, int)
        assert isinstance(published, int)
        assert isinstance(elapsed, float)
        assert started <= phase_started <= published <= finished
        assert elapsed >= 0


def test_manager_operational_log_off_is_silent(
    broker_env: BrokerEnv,
    unique_tid: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path, _make_queue = broker_env
    config = load_config(
        {
            "WEFT_TASK_MONITOR_ENABLED": "0",
            "WEFT_LIVENESS_MONITOR_ENABLED": "0",
            "WEFT_MANAGER_SERVE_LOG_ACTIVE": True,
            "WEFT_MANAGER_SERVE_LOG_LEVEL": "off",
        }
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    try:
        manager._emit_serve_log(
            "manager_loop_summary",
            component="manager",
            required_level="info",
        )
    finally:
        manager.cleanup()

    assert serve_log_events(capsys) == []


def test_manager_operational_log_env_without_serve_active_is_silent(
    broker_env: BrokerEnv,
    unique_tid: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path, _make_queue = broker_env
    config = load_config(
        {
            "WEFT_TASK_MONITOR_ENABLED": "0",
            "WEFT_LIVENESS_MONITOR_ENABLED": "0",
            "WEFT_MANAGER_SERVE_LOG_LEVEL": "debug",
        }
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    try:
        manager._emit_serve_log(
            "manager_loop_summary",
            component="manager",
            required_level="info",
        )
    finally:
        manager.cleanup()

    assert serve_log_events(capsys) == []


def test_manager_service_convergence_operational_log_shows_task_monitor_start(
    broker_env: BrokerEnv,
    unique_tid: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path, _make_queue = broker_env
    config = load_config(
        {
            "WEFT_TASK_MONITOR_ENABLED": "1",
            "WEFT_MANAGER_SERVE_LOG_ACTIVE": True,
            "WEFT_MANAGER_SERVE_LOG_LEVEL": "debug",
        }
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    try:
        events = serve_log_events(capsys)
    finally:
        manager.cleanup()

    decisions = [
        event
        for event in events
        if event.get("event") == "managed_service_decision"
        and event.get("service_key") == INTERNAL_SERVICE_KEY_TASK_MONITOR
    ]
    assert any(event.get("action") == "start_now" for event in decisions)
    assert any(
        event.get("enqueue_queue") == WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE
        for event in decisions
    )
    assert any(
        event.get("event") == "managed_service_enqueue"
        and event.get("service_key") == INTERNAL_SERVICE_KEY_TASK_MONITOR
        and event.get("enqueue_queue") == WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE
        for event in events
    )


def test_manager_does_not_enqueue_task_monitor_when_disabled(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    spec = make_manager_spec(unique_tid, idle_timeout=0.0)

    manager = Manager(db_path, spec, config=config)
    try:
        payloads = [
            json.loads(item)
            for item in drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
        ]
    finally:
        manager.cleanup()
    assert not any(
        payload.get(INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY)
        == INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR
        for payload in payloads
    )
    # The heartbeat is a standing internal service, whatever the flags.
    assert any(
        payload.get(INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY)
        == INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT
        for payload in payloads
    )
    assert not any(
        payload.get(INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY)
        == INTERNAL_RUNTIME_TASK_CLASS_LIVENESS_MONITOR
        for payload in payloads
    )


def test_manager_enqueues_heartbeat_through_service_path(
    broker_env: BrokerEnv,
    workdir: Path,
    unique_tid: str,
) -> None:
    """The canonical Manager starts the heartbeat at startup, unconditionally.

    The registrations queue is empty and both monitors are disabled: the
    heartbeat is a standing internal service [MA-1] item 7. Mutation caught:
    a gated start (registration rows or a monitor flag).
    """

    db_path, make_queue = broker_env
    del workdir
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    spec = make_manager_spec(unique_tid, idle_timeout=0.0)

    manager = Manager(db_path, spec, config=config)
    try:
        payloads = [
            json.loads(item)
            for item in drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
        ]
        assert drain(make_queue(WEFT_SPAWN_REQUESTS_QUEUE)) == []
    finally:
        manager.cleanup()

    heartbeat_payloads = [
        payload
        for payload in payloads
        if payload.get(INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY)
        == INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT
    ]
    assert len(heartbeat_payloads) == 1
    metadata = heartbeat_payloads[0]["taskspec"]["metadata"]
    assert "heartbeat_idle_timeout" not in metadata
    assert metadata[INTERNAL_SERVICE_KEY_METADATA_KEY] == INTERNAL_SERVICE_KEY_HEARTBEAT
    assert metadata[INTERNAL_SERVICE_LIFECYCLE_METADATA_KEY] == "ensure"
    assert INTERNAL_RUNTIME_TASK_CLASS_KEY not in metadata


def _write_admission_snapshot(make_queue: Callable[[str], Any], body: str) -> int:
    """Publish test state to its actual owner's runtime namespace."""
    tid = json.loads(body)["full"]
    return int(make_queue(task_state_queue_name(tid)).write(body))


def test_sqlite_admission_counts_only_live_latest_mappings(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
            }
        ),
    )
    drain(make_queue(task_state_queue_name(unique_tid)))
    _write_admission_snapshot(
        make_queue,
        json.dumps(
            {
                "full": "1700000000000000001",
                "short": "1700000000000000001",
                "runtime_handle": _host_runtime_handle(os.getpid()),
            }
        ),
    )
    _write_admission_snapshot(
        make_queue,
        json.dumps(
            {
                "full": "1700000000000000001",
                "short": "1700000000000000001",
                "runtime_handle": _host_runtime_handle(999_991),
            }
        ),
    )
    _write_admission_snapshot(
        make_queue,
        json.dumps(
            {
                "full": "1700000000000000002",
                "short": "1700000000000000002",
                "runtime_handle": _host_runtime_handle(os.getpid()),
            }
        ),
    )
    _write_admission_snapshot(
        make_queue,
        json.dumps({"full": "1700000000000000003", "short": "1700000000000000003"}),
    )

    try:
        # The latest row per TID decides: "finished" ends on a dead handle
        # and is released, "running" probes live, and a row with no handle
        # is undecidable and stays counted (shared cleanup-probe semantics).
        assert manager._observe_admission_usage() == 2
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_sqlite_admission_unions_launches_and_committed_children_once(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
            }
        ),
    )
    drain(make_queue(task_state_queue_name(unique_tid)))
    _write_admission_snapshot(
        make_queue,
        json.dumps(
            {
                "full": "1700000000000000004",
                "short": "1700000000000000004",
                "runtime_handle": _host_runtime_handle(os.getpid()),
            }
        ),
    )
    manager._active_child_launches["1700000000000000004"] = cast(Any, object())
    manager._active_child_launches["1700000000000000005"] = cast(Any, object())
    manager._child_processes["1700000000000000004"] = ManagedChild(
        process=cast(BaseProcess, FakeLaunchProcess(pid=424210)),
        ctrl_queue=None,
    )
    manager._child_processes["1700000000000000006"] = ManagedChild(
        process=cast(BaseProcess, FakeLaunchProcess(pid=424211)),
        ctrl_queue=None,
    )

    try:
        # "overlap" appears in all three evidence sets but counts once.
        # "pending" and "committed" cover both sides of the launch handoff
        # before either has durable mapping evidence.
        assert manager._observe_admission_usage() == 3
    finally:
        manager._active_child_launches.clear()
        manager._child_processes.clear()
        manager.stop(join=False)
        manager.cleanup()


def test_sqlite_admission_memoizes_probe_verdicts(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
            }
        ),
    )
    drain(make_queue(task_state_queue_name(unique_tid)))
    _write_admission_snapshot(
        make_queue,
        json.dumps(
            {
                "full": "1700000000000000007",
                "short": "1700000000000000007",
                "runtime_handle": _host_runtime_handle(999_991),
            }
        ),
    )
    _write_admission_snapshot(
        make_queue,
        json.dumps(
            {
                "full": "1700000000000000008",
                "short": "1700000000000000008",
                "runtime_handle": _host_runtime_handle(os.getpid()),
            }
        ),
    )
    probes = 0
    real_probe = manager_mod.mapping_row_is_live

    def counting_probe(payload: Any) -> bool:
        nonlocal probes
        probes += 1
        return real_probe(payload)

    monkeypatch.setattr(manager_mod, "mapping_row_is_live", counting_probe)

    try:
        assert manager._observe_admission_usage() == 1
        assert manager._observe_admission_usage() == 1
        # One probe per row on the first pass; the dead verdict is permanent
        # for an unchanged handle and the live verdict is inside its TTL, so
        # the second observation probes nothing.
        assert probes == 2
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_sqlite_admission_memo_invalidates_when_terminal_hint_changes(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
            }
        ),
    )
    drain(make_queue(task_state_queue_name(unique_tid)))
    payload = {
        "full": "1700000000000000009",
        "short": "1700000000000000009",
        "runtime_handle": {
            "runner": "external",
            "kind": "container",
            "id": "job-1",
            "control": {"authority": "external-supervisor"},
            "observations": {},
            "metadata": {},
        },
        "terminal": False,
    }
    _write_admission_snapshot(make_queue, json.dumps(payload))
    probes = 0
    real_probe = manager_mod.mapping_row_is_live

    def counting_probe(mapping: Any) -> bool:
        nonlocal probes
        probes += 1
        return real_probe(mapping)

    monkeypatch.setattr(manager_mod, "mapping_row_is_live", counting_probe)

    try:
        assert manager._observe_admission_usage() == 1
        _write_admission_snapshot(make_queue, json.dumps({**payload, "terminal": True}))
        assert manager._observe_admission_usage() == 0
        assert probes == 2
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_sqlite_admission_reconstructs_terminal_external_release_without_task_log(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, make_queue = broker_env
    task_log = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(make_queue(task_state_queue_name(unique_tid)))
    drain(task_log)
    _write_admission_snapshot(
        make_queue,
        json.dumps(
            {
                "full": "1700000000000000010",
                "short": "1700000000000000009",
                "runtime_handle": {
                    "runner": "external",
                    "kind": "container",
                    "id": "job-complete",
                    "control": {"authority": "external-supervisor"},
                    "observations": {},
                    "metadata": {},
                },
                "terminal": True,
            }
        ),
    )

    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
            }
        ),
    )
    drain(task_log)

    try:
        assert manager._observe_admission_usage() == 1
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_admission_retains_public_while_internal_can_launch(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
                WEFT_ADMISSION_RESERVE_FRACTION: 0.0,
            }
        ),
    )
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    public_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    public_reserved = make_queue(manager._queue_names["reserved"])
    for queue in (internal_queue, internal_reserved, public_queue, public_reserved):
        drain(queue)
    internal_queue.write(json.dumps(make_child_spec()))
    public_queue.write(json.dumps(make_child_spec()))
    manager._mark_pending_messages_prechecked()
    launched: list[str] = []
    monkeypatch.setattr(manager, "_observe_admission_usage", lambda: 2)
    monkeypatch.setattr(
        manager,
        "_launch_child_task",
        lambda child_spec, *_args, **_kwargs: record_and_return(
            launched, child_spec.name, True
        ),
    )

    try:
        manager.process_once()

        assert launched == ["child"]
        # Only the standing heartbeat's own spawn request may remain queued.
        assert all(
            json.loads(row)["taskspec"]["name"] == "heartbeat-service"
            for row in internal_queue.peek_generator()
        )
        assert internal_reserved.peek_one() is not None
        # Mock launch success supplies no process receipt or task-owned handoff.
        assert public_queue.peek_one() is not None
        assert public_reserved.peek_one() is None
        wait_timeout = manager.next_wait_timeout()
        assert wait_timeout is not None
        assert wait_timeout > 0.0
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_admission_retains_both_lanes_at_internal_limit(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
            }
        ),
    )
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    public_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    public_reserved = make_queue(manager._queue_names["reserved"])
    for queue in (internal_queue, internal_reserved, public_queue, public_reserved):
        drain(queue)
    internal_queue.write(json.dumps(make_child_spec()))
    public_queue.write(json.dumps(make_child_spec()))
    manager._mark_pending_messages_prechecked()
    monkeypatch.setattr(manager, "_observe_admission_usage", lambda: 5)

    try:
        manager.process_once()

        assert internal_queue.peek_one() is not None
        assert internal_reserved.peek_one() is None
        assert public_queue.peek_one() is not None
        assert public_reserved.peek_one() is None
        assert (
            manager._queue_counts_as_wait_activity(
                manager._queues[WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE]
            )
            is False
        )
        assert (
            manager._queue_counts_as_wait_activity(
                manager._queues[WEFT_SPAWN_REQUESTS_QUEUE]
            )
            is True
        )
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_admission_rechecks_retained_row_on_deadline_without_activity(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
            }
        ),
    )
    public_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    public_reserved = make_queue(manager._queue_names["reserved"])
    drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
    drain(public_queue)
    drain(public_reserved)
    public_queue.write(json.dumps(make_child_spec()))
    manager._mark_pending_messages_prechecked()
    observations = iter((None, 0))
    observed: list[int | None] = []
    launched: list[str] = []

    def observe() -> int | None:
        value = next(observations)
        observed.append(value)
        return value

    monkeypatch.setattr(manager, "_observe_admission_usage", observe)
    monkeypatch.setattr(
        manager,
        "_launch_child_task",
        lambda child_spec, *_args, **_kwargs: record_and_return(
            launched, child_spec.name, True
        ),
    )

    try:
        manager.process_once()
        manager.process_once()

        assert observed == [None]
        assert public_queue.peek_one() is not None
        assert public_reserved.peek_one() is None

        manager._admission_retry_after_ns = time.time_ns() - 1
        manager.process_once()

        assert observed == [None, 0]
        assert launched == ["child"]
        assert public_queue.peek_one() is None
        assert public_reserved.peek_one() is not None
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_failed_child_launch_restores_source_and_retries_on_admission_deadline(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(
            unique_tid,
            idle_timeout=0.0,
            reserved_policy_on_error=ReservedPolicy.REQUEUE,
        ),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
                WEFT_ADMISSION_RESERVE_FRACTION: 0.0,
            }
        ),
    )
    public_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    public_reserved = make_queue(manager._queue_names["reserved"])
    drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
    drain(public_queue)
    drain(public_reserved)
    public_queue.write(json.dumps(make_child_spec()))
    manager._mark_pending_messages_prechecked()
    monkeypatch.setattr(manager, "_observe_admission_usage", lambda: 0)
    monkeypatch.setattr(
        manager,
        "_start_service_worker",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("launch unavailable")
        ),
    )

    try:
        manager.process_once()

        assert public_queue.peek_one() is not None
        assert public_reserved.peek_one() is None
        assert manager._admission_retry_after_ns > 0

        launched: list[str] = []
        monkeypatch.setattr(
            manager,
            "_launch_child_task",
            lambda child_spec, *_args, **_kwargs: record_and_return(
                launched, child_spec.name, True
            ),
        )
        manager._admission_retry_after_ns = time.time_ns() + 60_000_000_000
        manager.process_once()
        assert launched == []

        manager._admission_retry_after_ns = time.time_ns() - 1
        manager.process_once()

        assert launched == ["child"]
        assert public_queue.peek_one() is None
    finally:
        manager.stop(join=False)
        manager.cleanup()


@pytest.mark.parametrize(
    "failure",
    [BrokerError("unavailable"), OSError("unavailable"), RuntimeError("unavailable")],
)
def test_sqlite_admission_fails_closed_on_expected_observer_errors(
    broker_env: BrokerEnv,
    unique_tid: str,
    failure: Exception,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, _make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config({WEFT_ADMISSION_MAX_CONNECTIONS: 5}),
    )
    monkeypatch.setattr(
        manager_mod,
        "latest_tid_state_entries_for_endpoint_resolution",
        lambda _ctx, **_kwargs: (_ for _ in ()).throw(failure),
    )

    try:
        assert manager._observe_admission_usage() is None
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_sqlite_admission_fails_closed_when_state_namespace_cannot_be_listed(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, _make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config({WEFT_ADMISSION_MAX_CONNECTIONS: 5}),
    )
    with manager._task_context().broker() as broker:
        broker_type = type(broker)
    original_list = broker_type.list_queues

    def fail_state_listing(db: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("prefix") == WEFT_TASK_STATE_QUEUE_PREFIX:
            raise BrokerError("task state namespace unavailable")
        return original_list(db, *args, **kwargs)

    monkeypatch.setattr(broker_type, "list_queues", fail_state_listing)

    try:
        assert manager._observe_admission_usage() is None
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_sqlite_admission_fails_closed_when_mapping_filter_raises(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, _make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config({WEFT_ADMISSION_MAX_CONNECTIONS: 5}),
    )
    monkeypatch.setattr(
        manager_mod,
        "latest_tid_state_entries_for_endpoint_resolution",
        lambda _ctx, **_kwargs: {
            "undecidable": {"full": "undecidable", "short": "undecidable"}
        },
    )
    monkeypatch.setattr(
        manager_mod,
        "mapping_row_is_live",
        lambda _payload: (_ for _ in ()).throw(RuntimeError("probe failed")),
    )

    try:
        assert manager._observe_admission_usage() is None
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_sqlite_admission_does_not_swallow_base_exception(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if active_test_backend() != "sqlite":
        pytest.skip("SQLite-specific usage observation")
    db_path, _make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config({WEFT_ADMISSION_MAX_CONNECTIONS: 5}),
    )
    monkeypatch.setattr(
        manager_mod,
        "latest_tid_state_entries_for_endpoint_resolution",
        lambda _ctx, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    try:
        with pytest.raises(KeyboardInterrupt):
            manager._observe_admission_usage()
    finally:
        manager.stop(join=False)
        manager.cleanup()


@pytest.mark.skipif(
    active_test_backend() == "postgres",
    reason="zero selects native PostgreSQL capacity; only SQLite disables its TID gate",
)
def test_sqlite_disabled_tid_gate_dispatches_without_observing_backend(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite zero capacity disables the TID gate; ample memory admits [MA-1.8]."""
    pin_host_memory(monkeypatch)
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 0,
            }
        ),
    )
    public_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
    drain(public_queue)
    public_queue.write(json.dumps(make_child_spec()))
    manager._mark_pending_messages_prechecked()
    launched: list[str] = []
    monkeypatch.setattr(
        manager,
        "_observe_admission_usage",
        lambda: (_ for _ in ()).throw(
            AssertionError("disabled TID gate observed backend usage")
        ),
    )
    monkeypatch.setattr(
        manager,
        "_launch_child_task",
        lambda child_spec, *_args, **_kwargs: record_and_return(
            launched, child_spec.name, True
        ),
    )

    try:
        manager.process_once()
        assert launched == ["child"]
    finally:
        manager.stop(join=False)
        manager.cleanup()


@pytest.fixture
def pg_admission_setup(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Manager, Callable[[str], Any], dict[str, Any]]]:
    """Keep real queues and Manager policy; control only external PG/time evidence."""
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                "WEFT_MANAGER_SERVE_LOG_ACTIVE": True,
                "WEFT_MANAGER_SERVE_LOG_LEVEL": "info",
                "WEFT_MANAGER_SERVE_LOG_INTERVAL_SECONDS": 60.0,
                WEFT_ADMISSION_MAX_CONNECTIONS: 5,
                WEFT_ADMISSION_RESERVE_FRACTION: 0.0,
            }
        ),
    )
    evidence: dict[str, Any] = {"now": 100.0, "used": 5}

    def connection_stats() -> dict[str, Any]:
        if evidence["used"] is None:
            raise ValueError("statistics unavailable")
        return {"total": int(evidence["used"]), "by_owner": {}}

    manager_clock = SimpleNamespace(
        monotonic=lambda: evidence["now"], time_ns=time.time_ns, sleep=time.sleep
    )
    monkeypatch.setattr(manager, "_admission_backend_name", lambda: "postgres")
    monkeypatch.setattr(manager, "_read_postgres_connection_usage", connection_stats)
    # Replace only Manager's module binding; broker/driver deadlines stay real.
    monkeypatch.setattr(manager_mod, "time", manager_clock)
    for name in manager._queues:
        drain(make_queue(name))
    try:
        yield manager, make_queue, evidence
    finally:
        # Cleanup owns real process/thread deadlines, outside the policy clock.
        monkeypatch.setattr(manager_mod, "time", time)
        manager.stop(join=False)
        manager.cleanup()


def process_primary_candidate(manager: Manager) -> bool:
    """Drive the scheduler discovery boundary before isolated admission dispatch."""
    if not manager._admission_bootstrapped:
        manager._refresh_scheduler_evidence()
    manager._family_repair_due = 0.0
    manager._classify_family_requests()
    return manager._process_queue_message(WEFT_SPAWN_REQUESTS_QUEUE, set())


def test_pg_admission_stall_retains_source_answers_control_and_recovers(
    pg_admission_setup: tuple[Manager, Callable[[str], Any], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, make_queue, evidence = pg_admission_setup
    source = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    reserved = make_queue(manager._queue_names["reserved"])
    source.write(json.dumps(make_child_spec()))
    capsys.readouterr()
    assert process_primary_candidate(manager) is False
    first = serve_log_events(capsys)
    assert first[-1]["wait_phase"] == "waiting"

    evidence["now"] = 130.0
    manager._admission_retry_after_ns = time.time_ns() - 1
    manager._expire_admission_retry_if_due()
    assert process_primary_candidate(manager) is False
    stalled = serve_log_events(capsys)
    assert stalled[-1]["wait_phase"] == "stalled"
    assert stalled[-1]["elapsed_seconds"] == 30.0
    assert source.peek_one() is not None
    assert reserved.peek_one() is None

    reply_name = f"T{int(manager.tid) + 1}.ctrl_in"
    make_queue(manager._queue_names["ctrl_in"]).write(
        encode_control_message(
            CONTROL_PING, request_id="capacity-stall", reply_to=reply_name
        )
    )
    manager._drain_control_queue_first()
    response = json.loads(str(make_queue(reply_name).read_one()))
    assert response["request_id"] == "capacity-stall"
    assert response["message"] == "PONG"

    launched: list[str] = []
    monkeypatch.setattr(
        manager,
        "_launch_child_task",
        lambda child_spec, *_args, **_kwargs: record_and_return(
            launched, child_spec.name, True
        ),
    )
    evidence.update(now=220.0, used=0)
    manager._admission_retry_after_ns = time.time_ns() - 1
    manager._expire_admission_retry_if_due()
    assert process_primary_candidate(manager) is True
    assert launched == ["child"]
    assert source.peek_one() is None
    assert reserved.peek_one() is not None
    assert any(event.get("state") == "open" for event in serve_log_events(capsys))


def test_pg_admission_retry_restoration_and_allowed_internal_do_not_renew_wait(
    pg_admission_setup: tuple[Manager, Callable[[str], Any], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, make_queue, evidence = pg_admission_setup
    public = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    public.write(json.dumps(make_child_spec()))
    evidence["used"] = 2
    capsys.readouterr()
    assert process_primary_candidate(manager) is False
    assert serve_log_events(capsys)[-1]["wait_phase"] == "waiting"

    evidence["now"] = 120.0
    manager._clear_admission_retry()
    make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE).write(json.dumps(make_child_spec()))
    monkeypatch.setattr(manager, "_launch_child_task", lambda *_args, **_kwargs: True)
    assert (
        manager._process_queue_message(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE, set())
        is True
    )
    # The same helpers run when a failed launch restores its source. They own
    # eligibility, not drain history; this does not substitute capacity policy.
    manager._clear_admission_retry()
    manager._schedule_admission_retry_for_source(WEFT_SPAWN_REQUESTS_QUEUE)
    evidence["now"] = 130.0
    manager._admission_retry_after_ns = time.time_ns() - 1
    manager._expire_admission_retry_if_due()
    assert process_primary_candidate(manager) is False
    events = [
        event
        for event in serve_log_events(capsys)
        if event["event"] == "admission_state"
    ]
    assert events[-1]["wait_phase"] == "stalled"
    assert events[-1]["elapsed_seconds"] == 30.0
    assert public.peek_one() is not None
    assert make_queue(manager._queue_names["reserved"]).peek_one() is None


def test_pg_admission_unknown_samples_do_not_log_each_changing_elapsed_second(
    pg_admission_setup: tuple[Manager, Callable[[str], Any], dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, make_queue, evidence = pg_admission_setup
    source = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    source.write(json.dumps(make_child_spec()))
    evidence["used"] = None
    capsys.readouterr()
    for now in (100.0, 101.0, 102.0):
        evidence["now"] = now
        manager._admission_retry_after_ns = time.time_ns() - 1
        manager._expire_admission_retry_if_due()
        assert process_primary_candidate(manager) is False
    events = serve_log_events(capsys)
    assert len(events) == 1
    assert events[0]["state"] == "unavailable"
    assert events[0]["wait_phase"] == "waiting"
    evidence["now"] = 130.0
    manager._clear_admission_retry()
    assert process_primary_candidate(manager) is False
    assert serve_log_events(capsys)[-1]["wait_phase"] == "stalled"
    assert source.peek_one() is not None
    assert make_queue(manager._queue_names["reserved"]).peek_one() is None


def test_pg_admission_real_child_reap_refreshes_progress_once(
    pg_admission_setup: tuple[Manager, Callable[[str], Any], dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, make_queue, evidence = pg_admission_setup
    make_queue(WEFT_SPAWN_REQUESTS_QUEUE).write(json.dumps(make_child_spec()))
    capsys.readouterr()
    process_primary_candidate(manager)
    serve_log_events(capsys)
    evidence["now"] = 130.0
    manager._clear_admission_retry()
    process_primary_candidate(manager)
    assert serve_log_events(capsys)[-1]["wait_phase"] == "stalled"

    process = multiprocessing.get_context("spawn").Process(target=os._exit, args=(1,))
    process.start()
    process.join(timeout=10.0)
    try:
        assert process.exitcode == 1
        manager._child_processes["1777000000000000099"] = ManagedChild(
            process=process, ctrl_queue=None, persistent=False
        )
        observe_child_exit(manager, "1777000000000000099")
        assert manager._cleanup_children() is True
        process_primary_candidate(manager)
        events = [
            event
            for event in serve_log_events(capsys)
            if event["event"] == "admission_state"
        ]
        assert events[-1]["wait_phase"] == "waiting"
        assert events[-1]["idle_seconds"] == 0.0
        evidence["now"] = 160.0
        assert manager._cleanup_children() is False
        manager._clear_admission_retry()
        process_primary_candidate(manager)
        assert serve_log_events(capsys)[-1]["wait_phase"] == "stalled"
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=10.0)
        process.close()


def _record_admission_source_probes(
    manager: Manager,
    sources: list[str],
    scan: str,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Wrap real source reads, injecting only an external failure or stop."""
    probed: list[str] = []
    for name in sources:
        queue = manager._queues[name].queue
        original = queue.has_pending

        def probe(
            *, source_name: str = name, original_probe: Callable[[], bool] = original
        ) -> bool:
            probed.append(source_name)
            if source_name == sources[-1]:
                if scan == "stopped":
                    manager._stop_event.set()
                elif scan == "error":
                    raise BrokerError("source probe unavailable")
            return original_probe()

        monkeypatch.setattr(queue, "has_pending", probe)
    return probed


@pytest.mark.parametrize(
    "scan", ["empty", "later_reserved", "stopped", "error", "skipped", "partial"]
)
def test_pg_admission_idle_reset_requires_all_successful_unstopped_source_probes(
    pg_admission_setup: tuple[Manager, Callable[[str], Any], dict[str, Any]],
    scan: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, make_queue, evidence = pg_admission_setup
    public = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    public.write(json.dumps(make_child_spec()))
    capsys.readouterr()
    process_primary_candidate(manager)
    assert serve_log_events(capsys)[-1]["wait_phase"] == "waiting"
    drain(public)
    # Resolve the missed exact source row before testing idle source probes.
    manager._fetch_next_message(manager._queues[WEFT_SPAWN_REQUESTS_QUEUE])
    manager._clear_admission_retry()
    evidence["now"] = 140.0
    sources = [
        name for name in manager._queues if name in manager._spawn_inbox_queue_names()
    ]
    probed = _record_admission_source_probes(manager, sources, scan, monkeypatch)
    if scan == "skipped":
        manager._schedule_admission_retry_for_source(WEFT_SPAWN_REQUESTS_QUEUE)
    elif scan == "partial":
        make_queue(sources[0]).write(json.dumps(make_child_spec()))
        manager._classify_family_requests()
    elif scan == "later_reserved":
        # Both spawn sources precede reserved recovery in the real scan. Its
        # early return must not discard empty evidence already established.
        make_queue(manager._queue_names["reserved"]).write(
            json.dumps(make_child_spec())
        )
    if scan == "error":
        with pytest.raises(BrokerError, match="source probe unavailable"):
            manager._has_pending_messages()
    else:
        assert manager._has_pending_messages() is (scan == "partial")
    assert len(probed) == (
        len(sources) - 1
        if scan == "skipped"
        else 1
        if scan == "partial"
        else len(sources)
    )
    if scan == "stopped":
        # Stopping is one-way. Inspect the real policy's next decision rather
        # than restarting a stopped Manager merely to expose its history.
        decision = manager._admission_controller.evaluate(
            used=None,
            memory=HostMemory(total=2**34, available=2**33),
            backend="postgres",
            now=evidence["now"],
        )
        assert decision.wait_phase == "stalled"
        assert decision.elapsed_seconds == 40.0
        return
    for name in sources:
        drain(make_queue(name))
    public.write(json.dumps(make_child_spec()))
    # An unavailable observation changes log identity even after a silent idle
    # reset, exposing the next episode without requiring a synthetic open log.
    evidence["used"] = None
    manager._clear_admission_retry()
    process_primary_candidate(manager)
    events = [
        event
        for event in serve_log_events(capsys)
        if event["event"] == "admission_state"
    ]
    reset_expected = scan in {"empty", "later_reserved"}
    assert events[-1]["wait_phase"] == ("waiting" if reset_expected else "stalled")
    assert events[-1]["elapsed_seconds"] == (0.0 if reset_expected else 40.0)


def test_postgres_admission_uses_real_connection_stats_and_retains_tight_row(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    if active_test_backend() != "postgres":
        pytest.skip("requires the real PostgreSQL test backend")
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "0",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
                WEFT_ADMISSION_MAX_CONNECTIONS: 4,
                WEFT_ADMISSION_RESERVE_FRACTION: 0.0,
            }
        ),
    )
    public_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    public_reserved = make_queue(manager._queue_names["reserved"])
    drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
    drain(public_queue)
    drain(public_reserved)
    public_queue.write(json.dumps(make_child_spec()))
    manager._mark_pending_messages_prechecked()

    try:
        manager.process_once()

        assert public_queue.peek_one() is not None
        assert public_reserved.peek_one() is None
    finally:
        manager.stop(join=False)
        manager.cleanup()


@pytest.mark.parametrize(
    "failure",
    [DatabaseError("unavailable"), ValueError("invalid stats")],
)
def test_postgres_admission_fails_closed_on_expected_observer_errors(
    broker_env: BrokerEnv,
    unique_tid: str,
    failure: Exception,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if active_test_backend() != "postgres":
        pytest.skip("requires the real PostgreSQL test backend")
    db_path, _make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config({WEFT_ADMISSION_MAX_CONNECTIONS: 5}),
    )
    monkeypatch.setattr(
        manager,
        "_read_postgres_connection_usage",
        lambda: (_ for _ in ()).throw(failure),
    )

    try:
        assert manager._observe_admission_usage() is None
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_custom_inbox_manager_does_not_consume_internal_spawn_queue(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, inbox="custom.spawn.requests", idle_timeout=0.0),
        config=config,
    )
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    drain(internal_queue)
    internal_queue.write(
        json.dumps(
            {
                "name": "must-not-launch",
                "spec": {
                    "type": "function",
                    "function_target": "tests.tasks.sample_targets:echo_payload",
                },
            }
        )
    )
    launched: list[str] = []
    monkeypatch.setattr(
        manager,
        "_launch_child_task",
        lambda child_spec, *_args, **_kwargs: record_and_return(
            launched, child_spec.name, True
        ),
    )

    try:
        manager.process_once()
    finally:
        manager.cleanup()

    assert launched == []
    assert internal_queue.peek_one() is not None


def test_internal_spawn_launch_failure_keeps_internal_reserved_until_shutdown(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(
        db_path, make_manager_spec(unique_tid, idle_timeout=0.0), config=config
    )
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    public_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(internal_queue)
    drain(public_queue)
    drain(log_queue)
    payload = {
        "name": "internal-fenced",
        "spec": {
            "type": "function",
            "function_target": "tests.tasks.sample_targets:echo_payload",
        },
    }
    internal_queue.write(json.dumps(payload))
    message_id = pending_timestamps(internal_queue)[0]
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: (_ for _ in ()).throw(
            AssertionError("dispatch ownership should not gate internal spawn")
        ),
    )
    monkeypatch.setattr(
        manager,
        "_launch_child_task",
        lambda *_args, **_kwargs: False,
    )

    try:
        manager.process_once()
        assert internal_queue.peek_one(exact_timestamp=message_id) is None
        assert public_queue.peek_one(exact_timestamp=message_id) is None
        assert internal_reserved.peek_one(exact_timestamp=message_id) is not None
    finally:
        manager.cleanup()

    assert internal_reserved.peek_one(exact_timestamp=message_id) is None
    events = [json.loads(item) for item in drain(log_queue)]
    assert not any(
        str(event.get("event", "")).startswith("manager_spawn_fence")
        for event in events
    )


def test_internal_reserved_spawn_counts_as_pending_service(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(
        db_path, make_manager_spec(unique_tid, idle_timeout=0.0), config=config
    )
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    drain(internal_queue)
    drain(internal_reserved)
    internal_reserved.write(json.dumps(manager._build_task_monitor_spawn_payload()))

    try:
        pending = manager._pending_service_keys(
            {INTERNAL_SERVICE_KEY_TASK_MONITOR},
            queue_names=(
                manager._queue_names["internal_inbox"],
                manager._queue_names["internal_reserved"],
            ),
        )
    finally:
        manager.cleanup()

    assert pending == {INTERNAL_SERVICE_KEY_TASK_MONITOR}


def test_terminal_service_child_retries_reserved_spawn_ack(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config({"WEFT_TASK_MONITOR_ENABLED": "1"})
    manager = Manager(
        db_path, make_manager_spec(unique_tid, idle_timeout=0.0), config=config
    )
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    drain(internal_reserved)
    internal_reserved.write(json.dumps(manager._build_heartbeat_spawn_payload()))
    message_id = pending_timestamps(internal_reserved)[0]
    child_tid = "1779000000000000042"
    manager._child_processes[child_tid] = ManagedChild(
        process=cast(BaseProcess, FakeLaunchProcess(pid=4242, alive=False)),
        ctrl_queue=f"T{child_tid}.ctrl_in",
        ctrl_out_queue=f"T{child_tid}.ctrl_out",
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        reserved_queue=manager._queue_names["internal_reserved"],
        message_timestamp=message_id,
        sentinel_observed_ns=time.time_ns(),
    )
    manager._service_state(INTERNAL_SERVICE_KEY_HEARTBEAT).active_tid = child_tid
    monkeypatch.setattr(
        manager, "_child_terminal_proof_still_within_grace", lambda *_args: False
    )
    monkeypatch.setattr(
        manager, "_write_manager_terminal_envelope", lambda *_args: True
    )

    try:
        assert manager._cleanup_children() is True
        assert internal_reserved.peek_one(exact_timestamp=message_id) is None
        pending = manager._pending_service_keys(
            {INTERNAL_SERVICE_KEY_HEARTBEAT},
            queue_names=(manager._queue_names["internal_reserved"],),
        )
    finally:
        manager.cleanup()

    assert pending == set()


def test_task_monitor_spawn_payload_uses_manager_owned_envelope(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, _make_queue = manager_setup
    payload = manager._build_task_monitor_spawn_payload()
    child_spec = manager._build_child_spec(payload, int(time.time_ns()))

    assert child_spec is not None
    assert (
        payload[INTERNAL_RUNTIME_ENVELOPE_TASK_CLASS_KEY]
        == INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR
    )
    assert INTERNAL_RUNTIME_TASK_CLASS_KEY not in payload["taskspec"]["metadata"]
    assert (
        child_spec.metadata[INTERNAL_RUNTIME_TASK_CLASS_KEY]
        == INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR
    )
    assert (
        child_spec.metadata[INTERNAL_SERVICE_KEY_METADATA_KEY]
        == INTERNAL_SERVICE_KEY_TASK_MONITOR
    )
    assert child_spec.metadata[INTERNAL_SERVICE_LIFECYCLE_METADATA_KEY] == "ensure"


def test_manager_task_monitor_supervision_ignores_dispatch_ownership(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: (_ for _ in ()).throw(
            AssertionError("task monitor supervision should not check ownership")
        ),
    )

    manager._tick_internal_services(force=True)

    payloads = [
        json.loads(item) for item in drain(make_queue(WEFT_SPAWN_REQUESTS_QUEUE))
    ]
    service_keys = {
        payload["taskspec"]["metadata"][INTERNAL_SERVICE_KEY_METADATA_KEY]
        for payload in payloads
    }
    assert service_keys == {
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
    }


def test_manager_restarts_dead_task_monitor_after_backoff(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class FakeProcess:
        pid = None
        exitcode = 1

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            del timeout

        def kill(self) -> None:
            pass

    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._task_monitor_tid = "monitor-child"
    manager._task_monitor_restart_backoff_ns = 1_000_000_000
    manager._child_processes["monitor-child"] = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=None,
        persistent=True,
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
        sentinel_observed_ns=time.time_ns(),
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._cleanup_children()
    manager._tick_internal_services()

    assert manager._task_monitor_tid is None
    assert INTERNAL_SERVICE_KEY_TASK_MONITOR not in enqueued

    manager._task_monitor_next_start_allowed_ns = 0
    manager._tick_internal_services()

    assert INTERNAL_SERVICE_KEY_TASK_MONITOR in enqueued


def test_manager_restarts_dead_liveness_monitor_after_backoff(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class FakeProcess:
        pid = None
        exitcode = 1

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            del timeout

    tid = "liveness-monitor-child"
    manager._task_monitor_enabled = False
    manager._liveness_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._liveness_monitor_tid = tid
    manager._task_monitor_restart_backoff_ns = 1_000_000_000
    manager._child_processes[tid] = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=None,
        persistent=True,
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_LIVENESS_MONITOR,
        sentinel_observed_ns=time.time_ns(),
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._cleanup_children()
    manager._tick_internal_services()

    assert manager._liveness_monitor_tid is None
    assert INTERNAL_SERVICE_KEY_LIVENESS_MONITOR not in enqueued

    manager._service_state(INTERNAL_SERVICE_KEY_LIVENESS_MONITOR).next_allowed_ns = 0
    manager._tick_internal_services()

    assert INTERNAL_SERVICE_KEY_LIVENESS_MONITOR in enqueued


def test_task_monitor_terminal_tracked_child_allows_restart(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup

    class FakeLiveProcess:
        pid = None
        exitcode = None

        def __init__(self) -> None:
            self.alive = True

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout: float | None = None) -> None:
            del timeout

        def kill(self) -> None:
            self.alive = False

    old_tid = "1777000000000000050"
    ctrl_out = f"T{old_tid}.ctrl_out"
    make_queue(ctrl_out).write(
        json.dumps(
            {
                "type": TERMINAL_ENVELOPE_TYPE,
                "tid": old_tid,
                "source": "task",
                "status": "killed",
            }
        )
    )
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._task_monitor_tid = old_tid
    manager._task_monitor_restart_backoff_ns = 0
    manager._child_processes[old_tid] = ManagedChild(
        process=cast(BaseProcess, FakeLiveProcess()),
        ctrl_queue=f"T{old_tid}.ctrl_in",
        ctrl_out_queue=ctrl_out,
        persistent=True,
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services()

    assert manager._task_monitor_tid is None
    assert INTERNAL_SERVICE_KEY_TASK_MONITOR in enqueued


def test_stable_managed_service_convergence_uses_audit_interval(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    state = manager._service_state(INTERNAL_SERVICE_KEY_TASK_MONITOR)
    state.active_tid = "1777000000000000051"
    state.launched_once = True
    manager._last_managed_service_convergence_ns = time.time_ns()
    calls: list[str] = []

    monkeypatch.setattr(
        manager,
        "_cleanup_children",
        lambda: record_and_return(calls, "cleanup", None),
    )

    def reconcile(*, include_autostart: bool = True, **_kwargs: object) -> None:
        calls.append(f"reconcile:{include_autostart}")

    monkeypatch.setattr(manager, "_reconcile_managed_services", reconcile)

    manager._run_managed_service_convergence(include_autostart=False)

    assert calls == []

    manager._last_managed_service_convergence_ns = time.time_ns() - 10_000_000_000
    manager._run_managed_service_convergence(include_autostart=False)

    assert calls == ["cleanup", "reconcile:False"]


def test_active_managed_service_convergence_uses_active_interval(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    state = manager._service_state(INTERNAL_SERVICE_KEY_TASK_MONITOR)
    state.active_tid = "1777000000000000051"
    state.launched_once = True
    state.uncertain_attempts = 1
    manager._last_managed_service_convergence_ns = time.time_ns()
    calls: list[str] = []

    monkeypatch.setattr(
        manager,
        "_cleanup_children",
        lambda: record_and_return(calls, "cleanup", None),
    )
    monkeypatch.setattr(
        manager,
        "_reconcile_managed_services",
        lambda **_: calls.append("reconcile"),
    )

    manager._run_managed_service_convergence(include_autostart=False)

    assert calls == []

    manager._last_managed_service_convergence_ns = time.time_ns() - int(
        (MANAGED_SERVICE_CONVERGENCE_INTERVAL_SECONDS + 0.1) * 1_000_000_000
    )
    manager._run_managed_service_convergence(include_autostart=False)

    assert calls == ["cleanup", "reconcile"]


def test_managed_service_convergence_active_reasons_are_stable(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    heartbeat = manager._service_state(INTERNAL_SERVICE_KEY_HEARTBEAT)
    heartbeat.active_tid = None
    task_monitor = manager._service_state(INTERNAL_SERVICE_KEY_TASK_MONITOR)
    task_monitor.spawn_pending = True
    task_monitor.uncertain_attempts = 1
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._managed_internal_spawn_enqueued = True
    manager._managed_service_duplicate_scan_pending.add(
        INTERNAL_SERVICE_KEY_TASK_MONITOR
    )
    monkeypatch.setattr(manager, "_internal_spawn_pending", lambda: True)

    reasons = manager._managed_service_convergence_active_reasons(
        include_autostart=False
    )

    assert reasons == (
        "internal_spawn_enqueued",
        "internal_spawn_pending",
        "duplicate_scan_pending",
        "missing_active_tid",
        "spawn_pending",
        "uncertain_attempts",
    )


def test_spawn_pending_internal_service_with_active_tid_remains_unsettled(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, _make_queue = manager_setup
    manager._managed_service_state.clear()
    task_monitor = manager._service_state(INTERNAL_SERVICE_KEY_TASK_MONITOR)
    task_monitor.spawn_pending = True
    task_monitor.active_tid = "1777000000000000052"
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE

    assert manager._managed_service_convergence_active_reasons(
        include_autostart=False,
        include_broker=False,
    ) == ("spawn_pending", "missing_active_tid")


def test_throttled_managed_service_convergence_skips_broker_work(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    state = manager._service_state(INTERNAL_SERVICE_KEY_TASK_MONITOR)
    state.active_tid = "1777000000000000051"
    state.launched_once = True
    manager._last_managed_service_convergence_ns = time.time_ns()
    calls: list[str] = []

    monkeypatch.setattr(
        manager,
        "_internal_spawn_pending",
        lambda: record_and_return(calls, "internal_pending", False),
    )
    monkeypatch.setattr(
        manager,
        "_cleanup_children",
        lambda: record_and_return(calls, "cleanup", False),
    )
    monkeypatch.setattr(
        manager,
        "_pending_service_keys",
        lambda _keys, **_kwargs: record_and_return(calls, "pending_keys", set()),
    )
    monkeypatch.setattr(
        manager,
        "_observed_service_candidates_by_key",
        lambda _keys, **_kwargs: record_and_return(calls, "observed", {}),
    )

    manager._run_managed_service_convergence(include_autostart=False)

    assert calls == []


def test_managed_service_convergence_reuses_internal_pending_probe_per_pass(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    cleanup_calls = 0
    pending_calls = 0

    def child_exited() -> bool:
        nonlocal cleanup_calls
        cleanup_calls += 1
        return cleanup_calls < 3

    def internal_pending() -> bool:
        nonlocal pending_calls
        pending_calls += 1
        return False

    monkeypatch.setattr(manager, "_cleanup_children", child_exited)
    monkeypatch.setattr(manager, "_internal_spawn_pending", internal_pending)
    monkeypatch.setattr(manager, "_reconcile_managed_services", lambda **_kwargs: None)
    monkeypatch.setattr(
        manager,
        "_drain_internal_spawn_requests",
        lambda: pytest.fail("empty internal inbox should not be drained"),
    )

    manager._run_managed_service_convergence(
        include_autostart=False,
        max_passes=3,
        force=True,
    )

    assert pending_calls == 1


def test_manager_leadership_yield_rate_gate_precedes_actionable_work(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    manager._last_leader_check_ns = time.time_ns()

    monkeypatch.setattr(
        manager,
        "_has_actionable_leadership_work",
        lambda: pytest.fail("actionable work must not run before rate gate"),
    )
    monkeypatch.setattr(
        manager,
        "_read_active_manager_records",
        lambda **_kwargs: pytest.fail("registry read must not run before rate gate"),
    )

    assert manager._maybe_yield_leadership() is False


def test_nonprimary_yields_with_capacity_blocked_shared_internal_work(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {
            "WEFT_AUTOSTART_TASKS": "0",
            WEFT_ADMISSION_MAX_CONNECTIONS: 2,
            WEFT_ADMISSION_RESERVE_FRACTION: 0.0,
            "WEFT_TASK_MONITOR_ENABLED": "0",
            "WEFT_LIVENESS_MONITOR_ENABLED": "0",
        }
    )
    primary = Manager(db_path, make_manager_spec(unique_tid), config=config)
    duplicate: Manager | None = None
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    primary_reserved = make_queue(primary._queue_names["internal_reserved"])
    launched: list[str] = []

    def record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        launched.append(child_spec.name)
        return True

    try:
        drain(internal_queue)
        drain(primary_reserved)
        internal_queue.write(
            json.dumps(
                {
                    "name": "retained-internal",
                    "spec": {
                        "type": "function",
                        "function_target": "tests.tasks.sample_targets:echo_payload",
                    },
                }
            )
        )
        monkeypatch.setattr(primary, "_observe_admission_usage", lambda: 2)

        assert primary._drain_internal_spawn_requests() == 0
        assert internal_queue.peek_one() is not None
        assert primary_reserved.peek_one() is None

        duplicate_tid = str(int(unique_tid) + 1)
        duplicate = Manager(
            db_path,
            make_manager_spec(duplicate_tid),
            config=config,
        )

        assert duplicate.should_stop is True
        assert internal_queue.peek_one() is not None
        assert (
            make_queue(duplicate._queue_names["internal_reserved"]).peek_one() is None
        )

        monkeypatch.setattr(primary, "_observe_admission_usage", lambda: 1)
        monkeypatch.setattr(primary, "_launch_child_task", record_launch)
        primary._admission_retry_after_ns = time.time_ns() - 1
        primary._expire_admission_retry_if_due()

        assert primary._drain_internal_spawn_requests() == 1
        assert launched == ["retained-internal"]
        assert internal_queue.peek_one() is None
        assert primary_reserved.peek_one() is not None
    finally:
        if duplicate is not None:
            duplicate.stop(join=False)
            duplicate.cleanup()
        primary.stop(join=False)
        primary.cleanup()


def _prime_manager_next_wait_baseline(manager: Manager, now_ns: int) -> None:
    # These cases isolate steady-state deadlines, not the initial PG bootstrap.
    manager._refresh_scheduler_evidence()
    # Isolate legacy reactor deadlines from the independent family repair cadence.
    manager._family_repair_due = float("inf")
    manager.should_stop = False
    manager._draining = False
    manager._drain_immediate_work_pending = False
    manager._drain_started_monotonic_ns = None
    manager._drain_stops_children = True
    manager._drain_leader_tid = None
    manager._drain_progress.clear()
    manager._pending_termination_sources.clear()
    manager._managed_internal_spawn_enqueued = False
    manager._stalled_control_retry_after_ns = 0
    manager._child_processes.clear()
    manager._active_child_launches.clear()
    manager._child_launch_started_ns.clear()
    manager._leader_probe_pending.clear()
    manager._managed_service_state.clear()
    manager._managed_service_duplicate_scan_pending.clear()
    manager._autostart_enabled = False
    manager._autostart_dir = None
    manager._last_public_dispatch_stall_log_ns = 0
    manager._idle_timeout = 120.0
    manager._last_activity_ns = now_ns
    far_future_ns = now_ns + 60_000_000_000
    manager._last_managed_service_convergence_ns = far_future_ns
    manager._last_leader_check_ns = far_future_ns
    manager._last_registry_heartbeat_ns = far_future_ns
    manager._last_broker_probe_ns = far_future_ns


def test_manager_next_wait_timeout_returns_nearest_due_source(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._last_managed_service_convergence_ns = now_ns - int(
        (MANAGED_SERVICE_STABLE_AUDIT_INTERVAL_SECONDS - 0.70) * 1_000_000_000
    )
    assert manager.next_wait_timeout() == pytest.approx(0.70)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._last_leader_check_ns = (
        now_ns - manager._leader_check_interval_ns + 50_000_000
    )
    assert manager.next_wait_timeout() == pytest.approx(0.05)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._last_registry_heartbeat_ns = now_ns - int(
        (MANAGER_REGISTRY_HEARTBEAT_INTERVAL_SECONDS - 0.40) * 1_000_000_000
    )
    assert manager.next_wait_timeout() == pytest.approx(0.40)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._last_broker_probe_ns = (
        now_ns - manager._broker_probe_interval_ns + 300_000_000
    )
    assert manager.next_wait_timeout() == pytest.approx(0.30)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._last_activity_ns = now_ns - int(
        (manager._idle_timeout - 0.20) * 1_000_000_000
    )
    assert manager.next_wait_timeout() == pytest.approx(0.20)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._autostart_enabled = True
    manager._autostart_dir = Path("/tmp/weft-autostart-test")
    manager._autostart_last_scan_ns = (
        now_ns - manager._autostart_scan_interval_ns + 250_000_000
    )
    assert manager.next_wait_timeout() == pytest.approx(0.25)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._stalled_control_retry_after_ns = now_ns + 125_000_000
    assert manager.next_wait_timeout() == pytest.approx(0.125)

    _prime_manager_next_wait_baseline(manager, now_ns)
    child = ManagedChild(
        process=cast(BaseProcess, SimpleNamespace(pid=1234)),
        ctrl_queue="Tchild.ctrl_in",
        ctrl_out_queue="Tchild.ctrl_out",
        service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
        sentinel_observed_ns=now_ns,
    )
    manager._child_processes["1777000000000000051"] = child
    try:
        assert manager.next_wait_timeout() == pytest.approx(
            MANAGER_PID_LIVENESS_RECHECK_INTERVAL
        )
    finally:
        manager._child_processes.pop("1777000000000000051", None)

    _prime_manager_next_wait_baseline(manager, now_ns)
    child = ManagedChild(
        process=cast(BaseProcess, SimpleNamespace(pid=1234)),
        ctrl_queue="Tchild.ctrl_in",
        ctrl_out_queue="Tchild.ctrl_out",
        service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
        sentinel_observed_ns=now_ns - 1_000_000_000,
        terminal_proof_missing_since_ns=now_ns,
    )
    manager._child_processes["1777000000000000051"] = child
    try:
        assert manager.next_wait_timeout() == pytest.approx(
            MANAGER_CHILD_TERMINAL_PROOF_GRACE_SECONDS
        )
    finally:
        manager._child_processes.pop("1777000000000000051", None)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._active_child_launches["launch"] = cast(Any, object())
    manager._child_launch_started_ns["launch"] = now_ns - int(
        (manager_mod.MANAGER_CHILD_STARTUP_LIVENESS_GRACE_SECONDS - 0.4) * 1_000_000_000
    )
    monkeypatch.setattr(manager, "_has_worker_activity", lambda: False)
    assert manager.next_wait_timeout() == pytest.approx(0.4)


def test_manager_next_wait_timeout_ignores_broker_probe_when_idle_disabled(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)

    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._idle_timeout = 0.0
    manager._last_broker_probe_ns = now_ns - manager._broker_probe_interval_ns - 1

    wait_timeout = manager.next_wait_timeout()
    assert wait_timeout is not None
    assert wait_timeout > 0.0


def test_manager_pending_leadership_probe_adds_no_private_wait_timeout(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)
    _prime_manager_next_wait_baseline(manager, now_ns)
    baseline = manager.next_wait_timeout()
    manager._leader_probe_pending["leader"] = manager_mod._ManagerPendingPongProbe(
        tid="leader",
        row_timestamp=1,
        request_id="leader-request",
        created_turn=manager._loop_iteration,
    )

    assert manager.next_wait_timeout() == baseline

    monkeypatch.setattr(manager, "_process_manager_reactor_turn", lambda: None)
    manager._process_reactor_turn()
    assert set(manager._leader_probe_pending) == {"leader"}


def test_manager_child_sentinel_adapter_coalesces_level_triggered_exit() -> None:
    notified = threading.Event()
    adapter = manager_mod._ManagerChildSentinelAdapter(notified.set)
    assert adapter._thread.is_alive() is True
    process = multiprocessing.get_context("spawn").Process(
        target=time.sleep,
        args=(0.05,),
    )
    process.start()
    sentinel = process.sentinel
    try:
        adapter.add("child", sentinel)
        assert notified.wait(timeout=2.0)
        results = adapter.drain()
        assert len(results) == 1
        result = results[0]
        assert isinstance(result, manager_mod._ManagerChildSentinelEvent)
        assert (result.tid, result.sentinel) == ("child", sentinel)
        process.join(timeout=2.0)
        assert process.is_alive() is False

        adapter.add("child", sentinel)
        assert adapter.wait(0.05) is False
        adapter.remove("child")
        adapter.close(timeout=1.0)
        adapter.close(timeout=1.0)

        assert adapter._recv_conn.closed is True
        assert adapter._send_conn.closed is True
        assert adapter._thread.is_alive() is False
    finally:
        if process.is_alive():
            process.kill()
        process.join(timeout=2.0)
        adapter.close(timeout=1.0)


def test_manager_child_sentinel_adapter_closes_owned_exit_sources_off_wait() -> None:
    """The adapter owns a handed-over exit source until it retires it [MA-1.6a].

    Replacing or removing a watched source closes it on the observer thread,
    between waits, so no wait holds a closed descriptor or handle; closing the
    adapter releases a source still in use. Each source is a real kernel exit
    source for this (live) test process, so none fires during the test.
    """

    class OwnedSource:
        def __init__(self) -> None:
            source = open_process_exit_source(os.getpid())
            assert source is not None
            self.source = source
            self.closed = threading.Event()
            self.closer: threading.Thread | None = None

        def fileno(self) -> int:
            return self.source.fileno()

        def close(self) -> None:
            self.closer = threading.current_thread()
            self.source.close()
            self.closed.set()

    adapter = manager_mod._ManagerChildSentinelAdapter(lambda: None)
    first, second, third = OwnedSource(), OwnedSource(), OwnedSource()
    try:
        adapter.watch_exit("held", first, os.getpid())
        adapter.watch_exit("held", second, os.getpid())
        assert first.closed.wait(10.0), "replaced source never closed"
        assert first.closer is adapter._thread
        assert not second.closed.is_set()

        adapter.remove("held")
        assert second.closed.wait(10.0), "removed source never closed"
        assert second.closer is adapter._thread

        adapter.watch_exit("other", third, os.getpid())
        adapter.close(timeout=10.0)
        assert third.closed.is_set()
    finally:
        adapter.close(timeout=10.0)
        for owned in (first, second, third):
            if not owned.closed.is_set():
                owned.source.close()


def test_manager_child_sentinel_adapter_reports_a_fired_exit_source_once() -> None:
    """A fired exit source names the PID it watched, once, and is retired.

    The exit source is the kernel's own word that the watched process exited;
    the host process table can lag it. Taking the PID retires the source, so
    it cannot be credited to whatever the TID watches next.

    Spec: [MA-1.6a], [MA-3]
    """

    class OwnedSource:
        def __init__(self, pid: int) -> None:
            source = open_process_exit_source(pid)
            assert source is not None
            self.source = source
            self.closed = threading.Event()
            self.closer: threading.Thread | None = None

        def fileno(self) -> int:
            return self.source.fileno()

        def close(self) -> None:
            self.closer = threading.current_thread()
            self.source.close()
            self.closed.set()

    exiting = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
    )
    adapter = manager_mod._ManagerChildSentinelAdapter(lambda: None)
    fired, unfired = OwnedSource(exiting.pid), OwnedSource(os.getpid())
    try:
        adapter.watch_exit("held", fired, exiting.pid)
        adapter.watch_exit("other", unfired, os.getpid())
        assert adapter.take_exited_pid("held") is None
        assert adapter.take_exited_pid("unknown") is None

        assert exiting.stdin is not None
        exiting.stdin.close()
        assert adapter.wait(15.0), "exit source never fired"

        assert adapter.take_exited_pid("other") is None
        assert adapter.take_exited_pid("held") == exiting.pid
        assert adapter.take_exited_pid("held") is None
        assert fired.closed.wait(10.0), "taken source never closed"
        assert fired.closer is adapter._thread
        assert not unfired.closed.is_set()
    finally:
        if exiting.poll() is None:
            exiting.kill()
        exiting.wait(timeout=15.0)
        adapter.close(timeout=10.0)
        for owned in (fired, unfired):
            if not owned.closed.is_set():
                owned.source.close()


def test_manager_child_sentinel_adapter_chunks_large_windows_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Large child sets must not exceed Windows' per-wait handle limit."""

    wake = object()
    membership = [(str(index), index) for index in range(130)]
    calls: list[list[Any]] = []

    def wait(waitables: list[Any], timeout: float | None = None) -> list[Any]:
        calls.append(waitables)
        assert timeout == manager_mod.MANAGER_CHILD_SENTINEL_WINDOWS_WAIT_SLICE_SECONDS
        assert len(waitables) <= 63
        assert waitables[0] is wake
        return [125] if 125 in waitables else []

    monkeypatch.setattr(manager_mod.os, "name", "nt")
    monkeypatch.setattr(manager_mod, "wait_for_connections", wait)

    assert manager_mod._ManagerChildSentinelAdapter._wait_for_ready(
        cast(Connection, wake), membership
    ) == {125}
    assert len(calls) == 3


def test_manager_child_sentinel_adapter_reports_fatal_observer_failure(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class SentinelFailure(BaseException):
        pass

    failure = SentinelFailure("sentinel observer failed")
    monkeypatch.setattr(
        manager_mod,
        "wait_for_connections",
        lambda _waitables: (_ for _ in ()).throw(failure),
    )
    adapter = manager_mod._ManagerChildSentinelAdapter(lambda: None)
    try:
        adapter.add("child", 123)
        assert adapter.wait(1.0) is True
        results = adapter.drain()
        assert len(results) == 1
        assert isinstance(results[0], manager_mod._ManagerChildSentinelFailure)
        assert results[0].error is failure
    finally:
        adapter.close(timeout=1.0)

    manager._child_sentinel_adapter._results.put(
        manager_mod._ManagerChildSentinelFailure(failure)
    )
    with pytest.raises(SentinelFailure) as exc_info:
        manager._drain_child_sentinel_events()
    assert exc_info.value is failure


def test_manager_sentinel_failure_during_shutdown_still_reaps_children(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fatal sentinel error still reaps user work and detaches services.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 7, [MA-3].
    The error path in ``Manager._cleanup_task_resources`` terminates user
    work under one deadline, detaches the internal service without
    signalling it, and re-raises the original failure. The service child is
    inserted first so an unfiltered termination pass, in table order, would
    kill it first.
    """

    manager, _make_queue = manager_setup

    class SentinelFailure(BaseException):
        pass

    # The forced reap signals each child through the identity-verified helper
    # with the creation time recorded at launch [MA-3], [CC-3.2]; the helper
    # is replaced by a recorder so no host process is signalled.
    launched = {
        "service": (424201, 1_700_000_001.0),
        "child": (424202, 1_700_000_002.0),
    }
    names = {pid: name for name, (pid, _created) in launched.items()}
    for tid, (pid, created) in launched.items():
        manager._scheduler_residents[tid] = {
            "host_processes": [{"pid": pid, "create_time": created}]
        }
    signalled: list[tuple[str, float | None, bool]] = []

    def record_verified_signal(
        pid: int, create_time: float | None, *, kill: bool, timeout: float = 0.5
    ) -> bool:
        del timeout
        signalled.append((names[pid], create_time, kill))
        return True

    class LiveProcess:
        exitcode = None

        def __init__(self, pid: int) -> None:
            self.pid = pid

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            del timeout

    failure = SentinelFailure("sentinel observer failed during shutdown")
    service_process = LiveProcess(launched["service"][0])
    process = LiveProcess(launched["child"][0])
    manager._child_processes["service"] = ManagedChild(
        process=cast(BaseProcess, service_process),
        ctrl_queue="Tservice.ctrl_in",
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
    )
    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, process),
        ctrl_queue="Tchild.ctrl_in",
    )
    monkeypatch.setattr(
        manager_mod, "terminate_verified_process_tree", record_verified_signal
    )
    manager._child_sentinel_adapter._results.put(
        manager_mod._ManagerChildSentinelFailure(failure)
    )
    manager._child_sentinel_adapter._result_event.set()
    monkeypatch.setattr(manager, "_cleanup_children", lambda **_kwargs: False)
    monkeypatch.setattr(manager, "_send_stop_command", lambda _queue: None)
    monkeypatch.setattr(manager, "_managed_processes_for_child", lambda _tid: {})
    monkeypatch.setattr(
        manager, "_drain_active_child_launches_for_cleanup", lambda _: None
    )
    monkeypatch.setattr(manager, "_cleanup_own_internal_reserved_queue", lambda: None)
    monkeypatch.setattr(manager, "_unregister_manager", lambda: None)
    monkeypatch.setattr(
        manager_mod.ServiceTask,
        "_cleanup_task_resources",
        lambda _self, _deadline: None,
    )
    monkeypatch.setattr(manager, "_unregister_atexit_callback", lambda: None)

    try:
        with pytest.raises(SentinelFailure) as exc_info:
            manager._cleanup_task_resources(time.monotonic() + 1.0)
    finally:
        for tid in launched:
            manager._scheduler_residents.pop(tid, None)

    assert exc_info.value is failure
    assert manager._child_processes == {}
    child_created = launched["child"][1]
    assert signalled == [
        ("child", child_created, False),
        ("child", child_created, True),
    ]


def test_manager_sentinel_failure_without_children_is_not_dropped(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, _make_queue = manager_setup

    class SentinelFailure(BaseException):
        pass

    failure = SentinelFailure("sentinel observer failed after final child exit")
    manager._child_sentinel_adapter._results.put(
        manager_mod._ManagerChildSentinelFailure(failure)
    )
    manager._child_sentinel_adapter._result_event.set()

    with pytest.raises(SentinelFailure) as exc_info:
        manager._terminate_children(time.monotonic() + 1.0)

    assert exc_info.value is failure
    assert manager._child_sentinel_adapter.drain() == []


def test_manager_cleanup_surfaces_sentinel_failure_published_after_termination(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class SentinelFailure(BaseException):
        pass

    failure = SentinelFailure("sentinel observer failed before adapter close")

    def terminate_children(_deadline: float, **_kwargs: object) -> None:
        manager._child_sentinel_adapter._results.put(
            manager_mod._ManagerChildSentinelFailure(failure)
        )
        manager._child_sentinel_adapter._result_event.set()

    monkeypatch.setattr(
        manager, "_drain_active_child_launches_for_cleanup", lambda _: None
    )
    monkeypatch.setattr(manager, "_terminate_children", terminate_children)
    monkeypatch.setattr(manager, "_cleanup_own_internal_reserved_queue", lambda: None)
    monkeypatch.setattr(manager, "_unregister_manager", lambda: None)
    monkeypatch.setattr(
        manager_mod.ServiceTask,
        "_cleanup_task_resources",
        lambda _self, _deadline: None,
    )
    monkeypatch.setattr(manager, "_unregister_atexit_callback", lambda: None)

    with pytest.raises(SentinelFailure) as exc_info:
        manager._cleanup_task_resources(time.monotonic() + 1.0)

    assert exc_info.value is failure
    assert manager._child_sentinel_adapter._recv_conn.closed is True
    assert manager._child_sentinel_adapter._send_conn.closed is True
    assert manager._child_sentinel_adapter.drain() == []


def test_manager_cleanup_attempts_every_phase_and_raises_first_failure(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class FirstFailure(BaseException):
        pass

    class LaterFailure(BaseException):
        pass

    first = FirstFailure("first")
    later = LaterFailure("later")
    calls: list[str] = []

    def phase(name: str, failure: BaseException | None = None) -> Callable[..., None]:
        def run(*_args: object, **_kwargs: object) -> None:
            calls.append(name)
            if failure is not None:
                raise failure

        return run

    with monkeypatch.context() as patcher:
        patcher.setattr(
            manager,
            "_drain_active_child_launches_for_cleanup",
            phase("launches", first),
        )
        patcher.setattr(manager, "_detach_launched_services", phase("detach"))
        patcher.setattr(manager, "_terminate_children", phase("children"))
        patcher.setattr(
            manager,
            "_cleanup_own_internal_reserved_queue",
            phase("reserved", later),
        )
        patcher.setattr(manager, "_unregister_manager", phase("registry"))
        patcher.setattr(
            manager._child_sentinel_adapter,
            "close",
            phase("sentinel"),
        )
        patcher.setattr(
            manager_mod.ServiceTask,
            "_cleanup_task_resources",
            phase("service"),
        )
        patcher.setattr(
            manager,
            "_unregister_atexit_callback",
            phase("atexit"),
        )

        with pytest.raises(FirstFailure) as exc_info:
            manager._cleanup_task_resources(time.monotonic() + 1.0)

    manager._draining = False
    assert exc_info.value is first
    # Services are detached before the one user-work termination pass
    # [MA-1] item 7, [MA-3].
    assert calls == [
        "launches",
        "detach",
        "children",
        "reserved",
        "registry",
        "sentinel",
        "service",
        "atexit",
    ]


def test_manager_partial_initialization_cleanup_attempts_both_owners(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class AdapterFailure(BaseException):
        pass

    class BaseFailure(BaseException):
        pass

    adapter_failure = AdapterFailure("adapter")
    base_failure = BaseFailure("base")
    calls: list[str] = []

    def close_adapter(*_args: object, **_kwargs: object) -> None:
        calls.append("adapter")
        raise adapter_failure

    def close_base(*_args: object, **_kwargs: object) -> None:
        calls.append("base")
        raise base_failure

    with monkeypatch.context() as patcher:
        patcher.setattr(manager._child_sentinel_adapter, "close", close_adapter)
        patcher.setattr(
            manager_mod.ServiceTask,
            "_abort_partial_initialization",
            close_base,
        )
        with pytest.raises(AdapterFailure) as exc_info:
            manager._abort_partial_initialization()

    assert exc_info.value is adapter_failure
    assert calls == ["adapter", "base"]


def test_manager_init_skips_initial_broker_probe_when_idle_disabled(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env

    def fail_read_broker_timestamp(
        self: Manager,
        *,
        force: bool = False,
    ) -> int:
        del self, force
        raise AssertionError("idle_timeout=0 managers must not probe broker activity")

    monkeypatch.setattr(Manager, "_read_broker_timestamp", fail_read_broker_timestamp)
    spec = make_manager_spec(unique_tid, idle_timeout=0.0)

    manager = Manager(
        db_path,
        spec,
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        ),
    )
    try:
        assert manager._last_broker_timestamp == 0
        assert manager._last_broker_probe_ns == 0
    finally:
        manager.cleanup()


def test_manager_constructor_anchors_cadence_for_bootstrap_leadership_probe(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env

    def register(manager: Manager) -> None:
        manager._leader_probe_pending["bootstrap-leader"] = (
            manager_mod._ManagerPendingPongProbe(
                tid="bootstrap-leader",
                row_timestamp=1,
                request_id="bootstrap-leader-request",
                created_turn=manager._loop_iteration,
            )
        )

    monkeypatch.setattr(Manager, "_register_manager", register)
    monkeypatch.setattr(
        Manager, "_maybe_yield_leadership", lambda *_args, **_kwargs: False
    )
    monkeypatch.setattr(
        Manager, "_reconcile_managed_services", lambda *_args, **_kwargs: None
    )
    manager = Manager(db_path, make_manager_spec(unique_tid))
    try:
        assert manager._last_leader_check_ns > 0
        assert manager._loop_iteration == 0
    finally:
        manager.cleanup()


def test_manager_next_wait_timeout_does_not_child_poll_supervision_only_services(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)
    _prime_manager_next_wait_baseline(manager, now_ns)
    child = ManagedChild(
        process=cast(BaseProcess, SimpleNamespace(pid=1234)),
        ctrl_queue="Tchild.ctrl_in",
        ctrl_out_queue="Tchild.ctrl_out",
        persistent=True,
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
    )
    manager._child_processes["1777000000000000052"] = child
    try:
        wait_timeout = manager.next_wait_timeout()
        assert wait_timeout is not None
        assert wait_timeout > MANAGER_PID_LIVENESS_RECHECK_INTERVAL
    finally:
        manager._child_processes.pop("1777000000000000052", None)


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("should_stop", True),
        (
            "_pending_termination_sources",
            deque([("signal", signal.SIGTERM)]),
        ),
    ],
)
def test_manager_next_wait_timeout_returns_zero_for_immediate_work(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    attribute: str,
    value: object,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)
    _prime_manager_next_wait_baseline(manager, now_ns)
    setattr(manager, attribute, value)

    assert manager.next_wait_timeout() == 0.0


def test_manager_drain_publishes_only_exact_clocks(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)
    mono_ns = 5_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "monotonic_ns", lambda: mono_ns)
    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._draining = True
    manager._drain_stops_children = True
    manager._drain_started_monotonic_ns = mono_ns
    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, SimpleNamespace(pid=1234)),
        ctrl_queue="Tchild.ctrl_in",
    )
    manager._drain_progress["child"] = manager_mod._StopProgress(
        attempted_at=mono_ns
        - int(
            (manager_mod.MANAGER_CHILD_STOP_ESCALATION_SECONDS - 0.35) * 1_000_000_000
        )
    )

    assert manager.next_wait_timeout() == pytest.approx(0.35)

    manager._drain_progress["child"].term_attempted = True
    assert manager.next_wait_timeout() == pytest.approx(
        manager_mod.MANAGER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS
    )

    manager._drain_stops_children = False
    manager._drain_leader_tid = "leader"
    manager._last_leadership_drain_revalidate_ns = now_ns - int(
        (manager_mod.MANAGER_LEADERSHIP_DRAIN_REVALIDATE_SECONDS - 0.2) * 1_000_000_000
    )
    assert manager.next_wait_timeout() == pytest.approx(0.2)


def test_manager_drain_immediate_continuation_is_one_shot(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)
    mono_ns = 5_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "monotonic_ns", lambda: mono_ns)
    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._draining = True
    manager._drain_immediate_work_pending = True
    manager._drain_started_monotonic_ns = mono_ns
    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, SimpleNamespace(pid=1234)),
        ctrl_queue="Tchild.ctrl_in",
    )
    monkeypatch.setattr(manager, "_revalidate_leadership_drain", lambda: True)
    monkeypatch.setattr(manager, "_cleanup_children", lambda **_kwargs: False)
    monkeypatch.setattr(manager, "_send_stop_command", lambda _queue: None)

    assert manager.next_wait_timeout() == 0.0
    manager._continue_shutdown_drain()
    assert manager._drain_immediate_work_pending is False
    assert manager.next_wait_timeout() == pytest.approx(
        manager_mod.MANAGER_CHILD_STOP_ESCALATION_SECONDS
    )


def test_wall_clock_step_does_not_move_drain_windows(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown and escalation windows measure elapsed time, not wall time [MA-3].

    A wall-clock step during a drain must neither exhaust the shutdown window
    nor fire a rung's SIGTERM early (forward step), nor stretch either window
    (backward step). The monotonic clock runs normally throughout.
    """

    manager, _make_queue = manager_setup
    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, SimpleNamespace(pid=1234)),
        ctrl_queue="Tchild.ctrl_in",
    )
    monkeypatch.setattr(manager, "_revalidate_leadership_drain", lambda: True)
    monkeypatch.setattr(manager, "_cleanup_children", lambda **_kwargs: False)
    signals: list[int] = []
    monkeypatch.setattr(
        manager_mod,
        "terminate_process_tree",
        lambda pid, **_kwargs: signals.append(pid),
    )
    manager._begin_shutdown_drain(
        message_id=None,
        reason="test",
        event=None,
        completion_event="manager_stop_drained",
    )
    manager._continue_shutdown_drain()
    assert manager._drain_immediate_work_pending is False
    real_time_ns = time.time_ns
    hour_ns = 3_600 * 1_000_000_000
    try:
        monkeypatch.setattr(
            manager_mod.time, "time_ns", lambda: real_time_ns() + hour_ns
        )
        assert manager._shutdown_drain_timed_out() is False
        manager._signal_children_to_stop(manager._user_work_children())
        assert signals == []
        monkeypatch.setattr(
            manager_mod.time, "time_ns", lambda: real_time_ns() - hour_ns
        )
        timeouts = manager._manager_drain_timeouts(now_ns=manager_mod.time.time_ns())
        assert len(timeouts) == 2
        shutdown_candidate, escalation_candidate = timeouts
        assert shutdown_candidate <= manager_mod.MANAGER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS
        assert escalation_candidate <= manager_mod.MANAGER_CHILD_STOP_ESCALATION_SECONDS
    finally:
        manager._child_processes.pop("child", None)


@pytest.mark.parametrize("canonical", [True, False])
@pytest.mark.parametrize("task_monitor", [True, False])
@pytest.mark.parametrize("liveness_monitor", [True, False])
def test_desired_internal_service_keys(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    canonical: bool,
    task_monitor: bool,
    liveness_monitor: bool,
) -> None:
    """Internal-service enablement is one rule: canonical inbox plus flags [MA-1] item 7."""

    manager, _make_queue = manager_setup
    if canonical:
        manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._task_monitor_enabled = task_monitor
    manager._liveness_monitor_enabled = liveness_monitor
    expected: set[str] = set()
    if canonical:
        expected.add(INTERNAL_SERVICE_KEY_HEARTBEAT)
        if task_monitor:
            expected.add(INTERNAL_SERVICE_KEY_TASK_MONITOR)
        if liveness_monitor:
            expected.add(INTERNAL_SERVICE_KEY_LIVENESS_MONITOR)
    assert set(manager._desired_internal_service_keys()) == expected


def test_manager_autostart_due_bypasses_convergence_throttle(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, _make_queue = broker_env
    autostart_dir = tmp_path / "autostart"
    autostart_dir.mkdir()
    config = dict(
        load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        )
    )
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=config,
    )
    now_ns = time.time_ns()
    stale_scan_ns = now_ns - manager._autostart_scan_interval_ns - 1
    manager._autostart_last_scan_ns = stale_scan_ns
    manager._last_managed_service_convergence_ns = now_ns

    try:
        assert manager.next_wait_timeout() == 0.0

        manager.process_once()

        assert manager._autostart_last_scan_ns > stale_scan_ns
        assert "autostart_scan_due" not in (
            manager._managed_service_convergence_active_reasons(
                include_autostart=True,
                include_broker=False,
            )
        )
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_failed_autostart_scan_retains_source(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manager, _make_queue = manager_setup
    manager._autostart_enabled = True
    manager._autostart_dir = tmp_path
    source = "/tmp/unreadable-weft-autostart.json"
    manager._autostart_sources = {source}
    monkeypatch.setattr(
        manager,
        "_autostart_manifest_path_snapshot",
        lambda: ([], False),
    )

    manager._reconcile_managed_services(force=True, include_autostart=True)

    assert source in manager._autostart_sources


def test_manager_unscanned_autostart_is_due_without_reading_clock(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manager, _make_queue = manager_setup
    manager._autostart_enabled = True
    manager._autostart_dir = tmp_path
    manager._autostart_last_scan_ns = 0
    monkeypatch.setattr(
        manager_mod.time,
        "time_ns",
        lambda: pytest.fail("unscanned autostart must not read the clock"),
    )

    reasons = manager._managed_service_convergence_active_reasons(
        include_autostart=True,
        include_broker=False,
    )

    assert "autostart_scan_due" in reasons


def test_manager_disabled_autostart_is_not_due_without_reading_clock(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manager, _make_queue = manager_setup
    manager._autostart_enabled = False
    manager._autostart_dir = tmp_path
    manager._autostart_last_scan_ns = 1
    monkeypatch.setattr(
        manager_mod.time,
        "time_ns",
        lambda: pytest.fail("disabled autostart must not read the clock"),
    )

    reasons = manager._managed_service_convergence_active_reasons(
        include_autostart=True,
        include_broker=False,
    )

    assert "autostart_scan_due" not in reasons


def test_manager_clears_dispatch_stall_timer_when_backlog_drains(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)
    _prime_manager_next_wait_baseline(manager, now_ns)
    manager._weft_config[MANAGER_SERVE_LOG_ACTIVE_CONFIG_KEY] = True
    manager._weft_config["MANAGER_SERVE_LOG_LEVEL"] = "info"
    manager._last_public_dispatch_stall_log_ns = now_ns - int(
        (MANAGER_DISPATCH_STALL_LOG_INTERVAL_SECONDS + 1.0) * 1_000_000_000
    )

    assert manager.next_wait_timeout() == 0.0

    manager._maybe_log_public_dispatch_stall(manager._queue_names["inbox"])

    assert manager._last_public_dispatch_stall_log_ns == 0
    wait_timeout = manager.next_wait_timeout()
    assert wait_timeout is not None
    assert wait_timeout > 0.0


def test_manager_local_notification_wakes_unbounded_shared_wait(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    monkeypatch.setattr(manager, "_has_pending_messages", lambda: False)
    manager._strategy.notify_activity()

    started_at = time.monotonic()
    manager._wait_for_reactor_activity(timeout=None)

    assert time.monotonic() - started_at < 0.2


@pytest.mark.parametrize("timeout", [0.0, -0.1])
def test_manager_nonpositive_wait_does_not_probe_or_sleep(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    timeout: float | None,
) -> None:
    manager, _make_queue = manager_setup
    monkeypatch.setattr(
        manager,
        "_ensure_multi_activity_waiter",
        lambda: pytest.fail("nonpositive wait probed backend"),
    )
    monkeypatch.setattr(
        manager,
        "_has_pending_messages",
        lambda: pytest.fail("nonpositive wait scanned queues"),
    )
    monkeypatch.setattr(
        manager._stop_event,
        "wait",
        lambda timeout: pytest.fail("nonpositive wait slept"),
    )
    manager._wait_for_reactor_activity(timeout=timeout)


def test_manager_fallback_pending_work_does_not_sleep(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    monkeypatch.setattr(manager, "_has_pending_messages", lambda: True)
    monkeypatch.setattr(
        manager._stop_event, "wait", lambda timeout: pytest.fail("pending work slept")
    )
    manager._strategy.notify_activity()
    manager._wait_for_reactor_activity(timeout=None)


def test_manager_leadership_self_owner_skips_actionable_scan_per_turn(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    current_ns = {"value": now_ns}
    registry_calls = 0

    def count_registry_reads(**_kwargs: object) -> dict[str, dict[str, object]]:
        nonlocal registry_calls
        registry_calls += 1
        return {manager.tid: {"tid": manager.tid}}

    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: current_ns["value"])
    monkeypatch.setattr(
        manager,
        "_has_actionable_leadership_work",
        lambda: pytest.fail("self-owned leadership should not scan work queues"),
    )
    monkeypatch.setattr(manager, "_read_active_manager_records", count_registry_reads)
    manager._loop_iteration = 42
    manager._leader_check_interval_ns = int(
        MANAGER_LEADERSHIP_CHECK_INTERVAL_SECONDS * 1_000_000_000
    )
    manager._last_leader_check_ns = now_ns - manager._leader_check_interval_ns - 1
    manager._leader_check_turn = None

    assert manager._maybe_yield_leadership() is False
    current_ns["value"] += manager._leader_check_interval_ns + 1
    assert manager._maybe_yield_leadership() is False

    assert registry_calls == 1

    manager._invalidate_leadership_work_cache()
    current_ns["value"] += manager._leader_check_interval_ns + 1

    assert manager._maybe_yield_leadership() is False
    assert registry_calls == 2


def test_manager_leadership_lower_owner_checks_actionable_work_before_yield(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    now_ns = 2_000_000_000_000
    actionable_calls = 0
    lower_tid = str(int(manager.tid) - 1)

    def count_actionable_work() -> bool:
        nonlocal actionable_calls
        actionable_calls += 1
        return True

    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)
    monkeypatch.setattr(
        manager, "_has_actionable_leadership_work", count_actionable_work
    )
    monkeypatch.setattr(
        manager,
        "_read_active_manager_records",
        lambda **_kwargs: {
            lower_tid: {"tid": lower_tid},
            manager.tid: {"tid": manager.tid},
        },
    )
    manager._leader_check_interval_ns = int(
        MANAGER_LEADERSHIP_CHECK_INTERVAL_SECONDS * 1_000_000_000
    )
    manager._last_leader_check_ns = now_ns - manager._leader_check_interval_ns - 1
    manager._leader_check_turn = None

    assert manager._maybe_yield_leadership() is False
    assert actionable_calls == 1
    assert manager.should_stop is False


def test_tracked_service_candidate_uses_live_child_without_terminal_scan(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    child = ManagedChild(
        process=cast(BaseProcess, SimpleNamespace(pid=1234)),
        ctrl_queue="Tchild.ctrl_in",
        ctrl_out_queue="Tchild.ctrl_out",
        service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
    )
    manager._child_processes["1777000000000000051"] = child
    monkeypatch.setattr(manager, "_child_has_exited", lambda _child: False)
    monkeypatch.setattr(
        manager,
        "_child_terminal_proof_visible",
        lambda *_args: pytest.fail("live child should not scan terminal proof"),
    )

    try:
        candidate = manager._tracked_service_candidate(
            INTERNAL_SERVICE_KEY_TASK_MONITOR
        )
    finally:
        manager._child_processes.pop("1777000000000000051", None)

    assert candidate is not None
    assert candidate.state == "live"
    assert candidate.source == "manager-child"


def test_reconcile_reuses_tracked_service_candidates(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._task_monitor_enabled = True
    calls: list[str] = []

    def tracked(
        service_key: str,
        *,
        scan_terminal_proof: bool = False,
    ) -> manager_mod.ServiceCandidate:
        del scan_terminal_proof
        calls.append(service_key)
        return manager_mod.ServiceCandidate(
            key=service_key,
            tid=f"17770000000000000{len(calls)}",
            state="live",
            source="manager-child",
        )

    monkeypatch.setattr(
        manager, "_pending_service_keys", lambda _keys, **_kwargs: set()
    )
    monkeypatch.setattr(manager, "_tracked_service_candidate", tracked)
    monkeypatch.setattr(
        manager,
        "_observed_service_candidates_by_key",
        lambda _keys, **_kwargs: pytest.fail("live tracked services need no replay"),
    )

    manager._reconcile_managed_services(include_autostart=False)

    assert calls == [
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
    ]


def test_reconcile_clears_duplicate_scan_after_live_tracked_evidence(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._task_monitor_enabled = True
    service_keys = {
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
    }
    candidates = {
        key: manager_mod.ServiceCandidate(
            key=key,
            tid=f"17770000000000000{index}",
            state="live",
            source="manager-child",
        )
        for index, key in enumerate(sorted(service_keys), start=1)
    }
    manager._managed_service_duplicate_scan_pending.update(service_keys)

    monkeypatch.setattr(
        manager, "_pending_service_keys", lambda _keys, **_kwargs: set()
    )
    monkeypatch.setattr(
        manager,
        "_tracked_service_candidate",
        lambda service_key, **_kwargs: candidates[service_key],
    )
    monkeypatch.setattr(
        manager,
        "_observed_service_candidates_by_key",
        lambda keys, **_kwargs: {key: [candidates[key]] for key in keys},
    )
    monkeypatch.setattr(
        manager, "_tick_managed_service", lambda *_args, **_kwargs: None
    )

    manager._reconcile_managed_services(include_autostart=False)

    assert manager._managed_service_duplicate_scan_pending.isdisjoint(service_keys)


def test_managed_service_progress_reasons_are_coarse_and_stable() -> None:
    before = {
        INTERNAL_SERVICE_KEY_TASK_MONITOR: {
            "spawn_pending": True,
            "active_tid": None,
            "next_allowed_ns": 0,
            "launched_once": False,
            "restarts": 0,
            "uncertain_attempts": 1,
            "uncertain_since_ns": 100,
            "last_uncertain_reason": "old",
        }
    }
    after = {
        INTERNAL_SERVICE_KEY_TASK_MONITOR: {
            "spawn_pending": False,
            "active_tid": "1777000000000000051",
            "next_allowed_ns": 1,
            "launched_once": True,
            "restarts": 0,
            "uncertain_attempts": 0,
            "uncertain_since_ns": None,
            "last_uncertain_reason": None,
        }
    }

    reasons = Manager._managed_service_progress_reasons(
        before=before,
        after=after,
        child_exited=True,
        service_request_enqueued=True,
        internal_spawn_drained=True,
    )

    assert reasons == (
        "child_exited",
        "service_request_enqueued",
        "internal_spawn_drained",
        "active_tid_changed",
        "spawn_pending_changed",
        "uncertain_state_changed",
        "service_state_changed",
    )


def test_task_monitor_terminal_log_overrides_tracked_live_child(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup

    class FakeLiveProcess:
        pid = None
        exitcode = None

        def __init__(self) -> None:
            self.alive = True

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout: float | None = None) -> None:
            del timeout

        def kill(self) -> None:
            self.alive = False

    old_tid = "1777000000000000052"
    metadata = {
        "internal": True,
        "role": "task_monitor",
        INTERNAL_RUNTIME_TASK_CLASS_KEY: INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
        INTERNAL_SERVICE_KEY_METADATA_KEY: INTERNAL_SERVICE_KEY_TASK_MONITOR,
    }
    make_queue(WEFT_GLOBAL_LOG_QUEUE).write(
        json.dumps(
            {
                "tid": old_tid,
                "status": "killed",
                "event": "control_kill",
                "taskspec": {
                    "metadata": metadata,
                    "io": {
                        "control": {
                            "ctrl_in": f"T{old_tid}.ctrl_in",
                            "ctrl_out": f"T{old_tid}.ctrl_out",
                        }
                    },
                },
            }
        )
    )
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._task_monitor_tid = old_tid
    manager._task_monitor_restart_backoff_ns = 0
    manager._child_processes[old_tid] = ManagedChild(
        process=cast(BaseProcess, FakeLiveProcess()),
        ctrl_queue=f"T{old_tid}.ctrl_in",
        ctrl_out_queue=f"T{old_tid}.ctrl_out",
        persistent=True,
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert manager._task_monitor_tid is None
    assert INTERNAL_SERVICE_KEY_TASK_MONITOR in enqueued


def test_task_monitor_manager_spawned_pid_counts_as_live_owner(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    child_tid = "1777000000000000053"
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
        tid=child_tid,
        runtime_handle=_host_runtime_handle(os.getpid()),
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services()

    assert manager._task_monitor_tid == child_tid
    assert INTERNAL_SERVICE_KEY_TASK_MONITOR not in enqueued


def test_task_monitor_terminal_tracked_child_does_not_hide_new_live_owner(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup

    class FakeLiveProcess:
        pid = None
        exitcode = None

        def __init__(self) -> None:
            self.alive = True

        def is_alive(self) -> bool:
            return self.alive

        def join(self, timeout: float | None = None) -> None:
            del timeout

        def kill(self) -> None:
            self.alive = False

    old_tid = "1777000000000000051"
    new_tid = "1777000000000000052"
    old_ctrl_out = f"T{old_tid}.ctrl_out"
    make_queue(old_ctrl_out).write(
        json.dumps(
            {
                "type": TERMINAL_ENVELOPE_TYPE,
                "tid": old_tid,
                "source": "task",
                "status": "killed",
            }
        )
    )
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._task_monitor_tid = new_tid
    manager._child_processes[old_tid] = ManagedChild(
        process=cast(BaseProcess, FakeLiveProcess()),
        ctrl_queue=f"T{old_tid}.ctrl_in",
        ctrl_out_queue=old_ctrl_out,
        persistent=True,
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
    )
    manager._child_processes[new_tid] = ManagedChild(
        process=cast(BaseProcess, FakeLiveProcess()),
        ctrl_queue=f"T{new_tid}.ctrl_in",
        ctrl_out_queue=f"T{new_tid}.ctrl_out",
        persistent=True,
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services()

    assert manager._task_monitor_tid == new_tid
    assert INTERNAL_SERVICE_KEY_TASK_MONITOR not in enqueued


def test_task_monitor_stale_log_without_liveness_does_not_block_restart(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    old_tid = "1777000000000000100"
    make_queue(WEFT_GLOBAL_LOG_QUEUE).write(
        json.dumps(
            {
                "tid": old_tid,
                "status": "running",
                "taskspec": {
                    "metadata": {
                        "internal": True,
                        "role": "task_monitor",
                        INTERNAL_RUNTIME_TASK_CLASS_KEY: (
                            INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR
                        ),
                        INTERNAL_SERVICE_KEY_METADATA_KEY: (
                            INTERNAL_SERVICE_KEY_TASK_MONITOR
                        ),
                    },
                    "io": {
                        "control": {
                            "ctrl_in": f"T{old_tid}.ctrl_in",
                            "ctrl_out": f"T{old_tid}.ctrl_out",
                        }
                    },
                },
            }
        )
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert enqueued == [
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
    ]


def test_task_monitor_recent_log_without_liveness_blocks_duplicate_restart(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    recent_tid = str(time.time_ns())
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
        tid=recent_tid,
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert enqueued == [INTERNAL_SERVICE_KEY_HEARTBEAT]


def _desired_internal_service_keys(
    manager: Manager,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Return the internal service keys one reconcile pass wants to launch."""

    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )
    manager._tick_internal_services(force=True)
    return enqueued


@pytest.mark.parametrize(
    ("task_monitor_enabled", "liveness_enabled", "expected"),
    [
        (
            True,
            False,
            [INTERNAL_SERVICE_KEY_HEARTBEAT, INTERNAL_SERVICE_KEY_TASK_MONITOR],
        ),
        (False, False, [INTERNAL_SERVICE_KEY_HEARTBEAT]),
        (
            False,
            True,
            [INTERNAL_SERVICE_KEY_HEARTBEAT, INTERNAL_SERVICE_KEY_LIVENESS_MONITOR],
        ),
    ],
    ids=["task-monitor", "monitors-off", "liveness-only"],
)
def test_canonical_manager_always_desires_heartbeat(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    task_monitor_enabled: bool,
    liveness_enabled: bool,
    expected: list[str],
) -> None:
    """The heartbeat is a standing internal service, whatever the flags [MA-1].

    Mutation caught: heartbeat desire tied to a monitor flag or to rows.
    """

    manager, _make_queue = manager_setup
    manager._task_monitor_enabled = task_monitor_enabled
    manager._liveness_monitor_enabled = liveness_enabled

    assert _desired_internal_service_keys(manager, monkeypatch) == expected


def test_missing_heartbeat_keeps_convergence_active(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing standing heartbeat keeps convergence active, flags aside."""

    manager, _make_queue = manager_setup
    manager._task_monitor_enabled = False
    manager._liveness_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._service_state(INTERNAL_SERVICE_KEY_HEARTBEAT).active_tid = None
    manager._service_state(
        INTERNAL_SERVICE_KEY_LIVENESS_MONITOR
    ).active_tid = "1777000000000000450"
    monkeypatch.setattr(manager, "_internal_spawn_pending", lambda: False)

    assert manager._managed_service_convergence_active_reasons(
        include_autostart=False
    ) == ("missing_active_tid",)


MANAGER_HEARTBEAT_QUIET_WINDOW_SECONDS = 30.0
# The quiet window is the measured quantity, not a synchronization sleep.


@pytest.mark.slow
@pytest.mark.parametrize("rows", [0, 1, 10])
def test_manager_never_reads_or_deletes_heartbeat_registrations(
    broker_env: BrokerEnv,
    workdir: Path,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
    rows: int,
) -> None:
    """The Manager neither reads nor deletes weft.state.heartbeats [MA-1].

    Counts calls on the broker connection class (the broker boundary, found
    from a live connection's MRO, not imported) that name the registrations
    queue, in the Manager's process, over a quiet
    window with 0, 1 and 10 rows; the heartbeat child runs in its own process
    and is not counted. Mutation caught: any Manager-side read or delete.
    """

    db_path, make_queue = broker_env
    context = build_context(spec_context=workdir)
    for index in range(rows):
        upsert_heartbeat(
            context,
            registrant_tid=str(int(unique_tid) + 1),
            heartbeat_id=f"probe-{index}",
            interval_seconds=60,
            lease_seconds=3600,
            destination_queue=f"probe.dest.{index}",
            message="tick",
        )
    counts = count_queue_calls(
        monkeypatch,
        make_queue(WEFT_HEARTBEAT_REGISTRATIONS_QUEUE),
        WEFT_HEARTBEAT_REGISTRATIONS_QUEUE,
    )
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        ),
    )
    thread = threading.Thread(target=manager.run_until_stopped)
    thread.start()
    try:
        time.sleep(MANAGER_HEARTBEAT_QUIET_WINDOW_SECONDS)
        assert thread.is_alive()
        assert counts["reads"] == 0 and counts["deletes"] == 0, counts
    finally:
        manager.stop(join=False)
        thread.join(timeout=30.0)
        manager.cleanup()


def test_manager_malformed_pong_is_consumed_without_resolving_probe(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    lower_tid = str(int(manager.tid) - 1)
    record = _manager_service_record(
        manager,
        tid=lower_tid,
        runtime_handle=_external_supervisor_runtime_handle(),
        ctrl_in=f"T{lower_tid}.ctrl_in",
        ctrl_out=f"T{lower_tid}.ctrl_out",
    )
    assert (
        manager._manager_pong_dispatch_proof(record, now_ns=time.time_ns()).reason
        == "ping_pending"
    )
    probe = manager._leader_probe_pending[lower_tid]
    manager_ctrl_in = make_queue(manager._queue_names["ctrl_in"])
    manager_ctrl_in.write(
        json.dumps(
            {
                "command": CONTROL_PING,
                "status": "ok",
                "message": "PONG",
                "request_id": probe.request_id,
                "tid": lower_tid,
            }
        )
    )
    manager._drain_control_queue_first()

    assert manager_ctrl_in.peek_one() is None
    assert manager._leader_probe_pending[lower_tid].pong is None


def test_managed_service_observation_preserves_other_owner_history(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    first_tid = "1777000000000000600"
    second_tid = "1777000000000000601"
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        tid=first_tid,
    )
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        tid=first_tid,
        status="terminal",
    )
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        tid=second_tid,
    )

    manager._observed_service_candidates_by_key({INTERNAL_SERVICE_KEY_HEARTBEAT})

    rows = [
        payload
        for payload in _managed_service_owner_rows(make_queue)
        if payload.get("service_key") == INTERNAL_SERVICE_KEY_HEARTBEAT
    ]
    assert [(row.get("owner_tid"), row.get("status")) for row in rows] == [
        (first_tid, "active"),
        (first_tid, "terminal"),
        (second_tid, "active"),
    ]


def test_managed_service_dead_registered_pid_is_terminal_without_recent_grace(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    recent_tid = str(time.time_ns())
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        tid=recent_tid,
        runtime_handle=_host_runtime_handle(15251),
    )
    monkeypatch.setattr(
        manager_mod,
        "handle_has_live_host_process",
        lambda handle: False,
    )

    candidates = manager._observed_service_candidates_by_key(
        {INTERNAL_SERVICE_KEY_HEARTBEAT}
    )[INTERNAL_SERVICE_KEY_HEARTBEAT]

    stale = next(candidate for candidate in candidates if candidate.tid == recent_tid)
    assert stale.state == "terminal"
    assert stale.reason == "registered host pid is not live"


def test_task_monitor_duplicate_live_candidates_get_kill_signal(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    canonical_tid = "1777000000000000200"
    duplicate_tid = "1777000000000000300"
    for tid in (canonical_tid, duplicate_tid):
        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
            tid=tid,
            runtime_handle=_host_runtime_handle(os.getpid()),
        )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    killed: list[int] = []
    monkeypatch.setattr(
        manager_mod,
        "kill_process_tree",
        lambda pid, *, timeout=0.5: record_and_return(killed, pid, {pid}),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert make_queue(f"T{canonical_tid}.ctrl_in").read_one() is None
    assert make_queue(f"T{duplicate_tid}.ctrl_in").read_one() == encode_control_message(
        CONTROL_KILL
    )
    assert killed == []
    assert INTERNAL_SERVICE_KEY_TASK_MONITOR not in enqueued


def test_liveness_monitor_duplicate_live_candidates_converge(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = False
    manager._liveness_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    canonical_tid = "1777000000000000250"
    duplicate_tid = "1777000000000000350"
    for tid in (canonical_tid, duplicate_tid):
        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_LIVENESS_MONITOR,
            tid=tid,
            runtime_handle=_host_runtime_handle(os.getpid()),
        )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert make_queue(f"T{canonical_tid}.ctrl_in").read_one() is None
    assert make_queue(f"T{duplicate_tid}.ctrl_in").read_one() == encode_control_message(
        CONTROL_KILL
    )
    assert INTERNAL_SERVICE_KEY_LIVENESS_MONITOR not in enqueued


def test_internal_service_trust_preserves_endpoint_asymmetry() -> None:
    def metadata(key: str, role: str, endpoint: str | None) -> dict[str, object]:
        result: dict[str, object] = {
            "internal": True,
            "role": role,
            INTERNAL_SERVICE_KEY_METADATA_KEY: key,
        }
        if endpoint is not None:
            result[INTERNAL_RUNTIME_ENDPOINT_NAME_KEY] = endpoint
        return result

    heartbeat = metadata(
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        "heartbeat_service",
        INTERNAL_HEARTBEAT_ENDPOINT_NAME,
    )
    assert (
        Manager._trusted_internal_service_key(
            heartbeat,
            runtime_class=INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
        )
        == INTERNAL_SERVICE_KEY_HEARTBEAT
    )
    heartbeat[INTERNAL_RUNTIME_ENDPOINT_NAME_KEY] = "wrong"
    assert (
        Manager._trusted_internal_service_key(
            heartbeat,
            runtime_class=INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
        )
        is None
    )

    task_monitor = metadata(
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
        "task_monitor",
        "legacy-compatible-endpoint",
    )
    assert (
        Manager._trusted_internal_service_key(
            task_monitor,
            runtime_class=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
        )
        == INTERNAL_SERVICE_KEY_TASK_MONITOR
    )

    liveness_monitor = metadata(
        INTERNAL_SERVICE_KEY_LIVENESS_MONITOR,
        "liveness_monitor",
        None,
    )
    assert (
        Manager._trusted_internal_service_key(
            liveness_monitor,
            runtime_class=INTERNAL_RUNTIME_TASK_CLASS_LIVENESS_MONITOR,
        )
        == INTERNAL_SERVICE_KEY_LIVENESS_MONITOR
    )
    liveness_monitor[INTERNAL_RUNTIME_ENDPOINT_NAME_KEY] = "forbidden"
    assert (
        Manager._trusted_internal_service_key(
            liveness_monitor,
            runtime_class=INTERNAL_RUNTIME_TASK_CLASS_LIVENESS_MONITOR,
        )
        is None
    )


def test_task_monitor_duplicate_manager_spawned_candidates_do_not_force_kill_raw_pid(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    canonical_tid = "1777000000000000400"
    duplicate_tid = "1777000000000000500"
    canonical_pid = 424200
    duplicate_pid = 424201
    for tid, _pid in (
        (canonical_tid, canonical_pid),
        (duplicate_tid, duplicate_pid),
    ):
        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
            tid=tid,
            runtime_handle=_host_runtime_handle(os.getpid()),
        )
    monkeypatch.setattr(manager_mod, "pid_is_live", lambda pid: pid is not None)
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    killed: list[tuple[int, float]] = []

    def _record_kill(pid: int, *, timeout: float = 0.5) -> set[int]:
        killed.append((pid, timeout))
        return {pid}

    monkeypatch.setattr(manager_mod, "kill_process_tree", _record_kill)
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert make_queue(f"T{canonical_tid}.ctrl_in").read_one() is None
    assert make_queue(f"T{duplicate_tid}.ctrl_in").read_one() == encode_control_message(
        CONTROL_KILL
    )
    assert killed == []
    assert INTERNAL_SERVICE_KEY_TASK_MONITOR not in enqueued


def test_task_monitor_duplicate_tracked_child_force_kills_owned_process(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    canonical_tid = "1777000000000000600"
    duplicate_tid = "1777000000000000700"
    duplicate_pid = 424701
    duplicate_created = 1_700_000_701.0

    class FakeLiveProcess:
        exitcode = None

        def __init__(self, pid: int) -> None:
            self.pid = pid

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            del timeout

        def kill(self) -> None:
            pass

    manager._child_processes[duplicate_tid] = ManagedChild(
        process=cast(BaseProcess, FakeLiveProcess(duplicate_pid)),
        ctrl_queue=f"T{duplicate_tid}.ctrl_in",
        ctrl_out_queue=f"T{duplicate_tid}.ctrl_out",
        persistent=True,
        internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
    )
    manager._scheduler_residents[duplicate_tid] = {
        "host_processes": [{"pid": duplicate_pid, "create_time": duplicate_created}]
    }
    killed: list[tuple[int, float | None, bool, float]] = []

    def _record_verified_kill(
        pid: int,
        create_time: float | None,
        *,
        kill: bool,
        timeout: float = 0.5,
    ) -> bool:
        killed.append((pid, create_time, kill, timeout))
        return True

    monkeypatch.setattr(
        manager_mod, "terminate_verified_process_tree", _record_verified_kill
    )

    try:
        manager._terminate_duplicate_service_candidates(
            INTERNAL_SERVICE_KEY_TASK_MONITOR,
            canonical_tid=canonical_tid,
            candidates=[
                manager_mod.ServiceCandidate(
                    key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
                    tid=canonical_tid,
                    state="live",
                    source="service-registry",
                ),
                manager_mod.ServiceCandidate(
                    key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
                    tid=duplicate_tid,
                    state="live",
                    source="manager-child",
                ),
            ],
        )
    finally:
        manager._scheduler_residents.pop(duplicate_tid, None)

    assert make_queue(f"T{duplicate_tid}.ctrl_in").read_one() == encode_control_message(
        CONTROL_KILL
    )
    assert killed == [(duplicate_pid, duplicate_created, True, 0.2)]


def test_task_monitor_duplicate_runtime_handle_force_kills_scoped_host_pid(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    canonical_tid = "1777000000000000800"
    duplicate_tid = "1777000000000000900"
    duplicate_pid = 424901
    duplicate_created = 1_700_000_901.0
    for tid in (canonical_tid, duplicate_tid):
        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
            tid=tid,
            runtime_handle=_host_runtime_handle_with_create_time(
                duplicate_pid, duplicate_created
            )
            if tid == duplicate_tid
            else _host_runtime_handle_with_create_time(424900, 1_700_000_900.0),
        )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    monkeypatch.setattr(
        manager_mod, "handle_has_live_host_process", lambda handle: True
    )
    monkeypatch.setattr(
        manager_mod,
        "live_host_processes_from_handle",
        lambda handle: handle.scoped_host_processes(),
    )
    killed: list[tuple[int, float | None, bool, float]] = []

    def _record_verified_kill(
        pid: int,
        create_time: float | None,
        *,
        kill: bool,
        timeout: float = 0.5,
    ) -> bool:
        killed.append((pid, create_time, kill, timeout))
        return True

    monkeypatch.setattr(
        manager_mod, "terminate_verified_process_tree", _record_verified_kill
    )

    manager._tick_internal_services(force=True)

    assert make_queue(f"T{canonical_tid}.ctrl_in").read_one() is None
    assert make_queue(f"T{duplicate_tid}.ctrl_in").read_one() == encode_control_message(
        CONTROL_KILL
    )
    assert killed == [(duplicate_pid, duplicate_created, True, 0.2)]


def test_duplicate_service_runtime_handle_without_create_time_does_not_kill_real_process(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host-pid handle with create_time=None (host_processes=()) never authorizes SIGKILL."""
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    canonical_tid = "1777000000000000810"
    duplicate_tid = "1777000000000000910"
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )

    live_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        live_pid = live_proc.pid
        assert live_pid > 0
        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
            tid=canonical_tid,
            runtime_handle=_host_runtime_handle(os.getpid()),
        )
        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
            tid=duplicate_tid,
            runtime_handle={
                "runner": "host",
                "kind": "process",
                "id": str(live_pid),
                "control": {"authority": "host-pid"},
                "observations": {"host_pids": [live_pid]},
                "metadata": {},
            },
        )

        manager._tick_internal_services(force=True)

        assert make_queue(f"T{canonical_tid}.ctrl_in").read_one() is None
        assert make_queue(
            f"T{duplicate_tid}.ctrl_in"
        ).read_one() == encode_control_message(CONTROL_KILL)
        assert live_proc.poll() is None
    finally:
        if live_proc.poll() is None:
            live_proc.terminate()
        live_proc.wait(timeout=5.0)


def test_duplicate_service_runtime_handle_verified_create_time_kills_only_matching_real_process(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verified (pid, create_time) terminates duplicate service process while stale create_time survives."""
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    canonical_tid = "1777000000000000820"
    verified_duplicate_tid = "1777000000000000920"
    stale_duplicate_tid = "1777000000000000930"
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )

    verified_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    stale_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        verified_pid = verified_proc.pid
        verified_ct = process_create_time(verified_pid)
        stale_pid = stale_proc.pid
        stale_ct = process_create_time(stale_pid)
        assert verified_ct is not None
        assert stale_ct is not None

        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
            tid=canonical_tid,
            runtime_handle=_host_runtime_handle(os.getpid()),
        )
        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
            tid=verified_duplicate_tid,
            runtime_handle=_host_runtime_handle_with_create_time(
                verified_pid, verified_ct
            ),
        )
        _write_managed_service_owner(
            make_queue,
            service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
            tid=stale_duplicate_tid,
            runtime_handle=_host_runtime_handle_with_create_time(
                stale_pid, stale_ct - 100.0
            ),
        )

        manager._tick_internal_services(force=True)

        assert verified_proc.wait(timeout=5.0) != 0
        assert stale_proc.poll() is None
        assert not hasattr(Manager, "_candidate_force_kill_pids")
        assert not hasattr(Manager, "_runtime_handle_force_kill_pids")
    finally:
        for proc in (verified_proc, stale_proc):
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5.0)


def test_task_monitor_internal_pending_spawn_request_blocks_duplicate_restart(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._queue_names["internal_inbox"] = WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE
    manager._queue_names["internal_reserved"] = f"T{manager.tid}.internal_reserved"
    make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE).write(
        json.dumps(manager._build_task_monitor_spawn_payload())
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert enqueued == [INTERNAL_SERVICE_KEY_HEARTBEAT]
    assert manager._task_monitor_spawn_pending is True


def test_task_monitor_public_pending_spawn_request_does_not_block_internal_restart(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    manager._queue_names["internal_inbox"] = WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE
    manager._queue_names["internal_reserved"] = f"T{manager.tid}.internal_reserved"
    make_queue(WEFT_SPAWN_REQUESTS_QUEUE).write(
        json.dumps(manager._build_task_monitor_spawn_payload())
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert enqueued == [
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
    ]
    assert manager._task_monitor_spawn_pending is True


def test_task_monitor_spoofed_pending_spawn_without_internal_envelope_does_not_block(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    make_queue(WEFT_SPAWN_REQUESTS_QUEUE).write(
        json.dumps(
            {
                "taskspec": {
                    "name": "spoofed-public-monitor",
                    "spec": {"type": "function", "persistent": True},
                    "metadata": {
                        "internal": True,
                        "role": "task_monitor",
                        INTERNAL_SERVICE_KEY_METADATA_KEY: (
                            INTERNAL_SERVICE_KEY_TASK_MONITOR
                        ),
                        INTERNAL_SERVICE_LIFECYCLE_METADATA_KEY: "ensure",
                    },
                },
                "inbox_message": None,
            }
        )
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert enqueued == [
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
    ]
    assert manager._task_monitor_spawn_pending is True


def test_process_once_reconciles_internal_services_before_user_spawn_work(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": False, "WEFT_LIVENESS_MONITOR_ENABLED": False}
        ),
    )
    # The startup enqueue of the standing heartbeat is not this test's subject.
    drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
    try:

        class FakeDeadProcess:
            pid = None
            exitcode = 1

            def is_alive(self) -> bool:
                return False

            def join(self, timeout: float | None = None) -> None:
                del timeout

        old_tid = "1777000000000000250"
        manager._task_monitor_enabled = True
        manager._task_monitor_tid = old_tid
        manager._task_monitor_restart_backoff_ns = 0
        manager._child_processes[old_tid] = ManagedChild(
            process=cast(BaseProcess, FakeDeadProcess()),
            ctrl_queue=f"T{old_tid}.ctrl_in",
            ctrl_out_queue=f"T{old_tid}.ctrl_out",
            persistent=True,
            internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
            sentinel_observed_ns=time.time_ns(),
        )
        make_queue(WEFT_GLOBAL_LOG_QUEUE).write(
            json.dumps(
                {
                    "tid": old_tid,
                    "status": "killed",
                    "taskspec": {
                        "metadata": {
                            "internal": True,
                            "role": "task_monitor",
                            INTERNAL_RUNTIME_TASK_CLASS_KEY: (
                                INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR
                            ),
                            INTERNAL_SERVICE_KEY_METADATA_KEY: (
                                INTERNAL_SERVICE_KEY_TASK_MONITOR
                            ),
                        },
                        "io": {
                            "control": {
                                "ctrl_in": f"T{old_tid}.ctrl_in",
                                "ctrl_out": f"T{old_tid}.ctrl_out",
                            }
                        },
                    },
                }
            )
        )
        make_queue(WEFT_SPAWN_REQUESTS_QUEUE).write("{}")
        monkeypatch.setattr(
            manager,
            "_evaluate_dispatch_ownership",
            lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
        )

        order: list[str] = []

        def record_service_enqueue(service: ManagedServiceSpec) -> bool:
            order.append(f"service:{service.key}")
            return True

        def record_user_work(
            message: str,
            timestamp: int,
            context: QueueMessageContext,
        ) -> None:
            del message, timestamp, context
            order.append("user-work")

        monkeypatch.setattr(
            manager,
            "_enqueue_managed_service_request",
            record_service_enqueue,
        )
        manager._queues[WEFT_SPAWN_REQUESTS_QUEUE].handler = record_user_work

        manager.process_once()

        assert order.index(f"service:{INTERNAL_SERVICE_KEY_TASK_MONITOR}") < (
            order.index("user-work")
        )
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_process_once_launches_service_spawn_after_shared_self_write_wake(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": False, "WEFT_LIVENESS_MONITOR_ENABLED": False}
        ),
    )
    drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
    manager._task_monitor_enabled = True
    manager._task_monitor_restart_backoff_ns = 0
    manager._last_managed_service_convergence_ns = 0
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    launched: list[str] = []

    def record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        launched.append(child_spec.name)
        return True

    monkeypatch.setattr(manager, "_launch_child_task", record_launch)

    # Only the self-write wake may activate these requests in this test;
    # periodic inactive discovery can otherwise launch them in the first turn.
    manager._next_inactive_probe_at = float("inf")
    try:
        manager.process_once()
        assert launched == []
        for _ in range(3):
            manager.wait_for_activity(timeout=None)
            manager.process_once()
            if "task-monitor" in launched:
                break
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert "task-monitor" in launched


def test_task_monitor_spoofed_public_metadata_does_not_claim_singleton(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    old_tid = "1777000000000000300"
    make_queue(WEFT_GLOBAL_LOG_QUEUE).write(
        json.dumps(
            {
                "tid": old_tid,
                "status": "running",
                "taskspec": {
                    "metadata": {
                        "internal": True,
                        "role": "task_monitor",
                        INTERNAL_SERVICE_KEY_METADATA_KEY: (
                            INTERNAL_SERVICE_KEY_TASK_MONITOR
                        ),
                        INTERNAL_SERVICE_LIFECYCLE_METADATA_KEY: "ensure",
                    },
                    "io": {
                        "control": {
                            "ctrl_in": f"T{old_tid}.ctrl_in",
                            "ctrl_out": f"T{old_tid}.ctrl_out",
                        }
                    },
                },
            }
        )
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert enqueued == [
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
    ]
    assert manager._task_monitor_tid is None


def test_task_monitor_latest_terminal_log_overrides_older_running_evidence(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    old_tid = "1777000000000000400"
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    metadata = {
        "internal": True,
        "role": "task_monitor",
        INTERNAL_RUNTIME_TASK_CLASS_KEY: INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
        INTERNAL_SERVICE_KEY_METADATA_KEY: INTERNAL_SERVICE_KEY_TASK_MONITOR,
    }
    log_queue.write(
        json.dumps(
            {
                "tid": old_tid,
                "status": "running",
                "taskspec": {
                    "metadata": metadata,
                    "io": {
                        "control": {
                            "ctrl_in": f"T{old_tid}.ctrl_in",
                            "ctrl_out": f"T{old_tid}.ctrl_out",
                        }
                    },
                },
            }
        )
    )
    log_queue.write(
        json.dumps(
            {
                "tid": old_tid,
                "status": "completed",
                "taskspec": {
                    "metadata": metadata,
                    "io": {
                        "control": {
                            "ctrl_in": f"T{old_tid}.ctrl_in",
                            "ctrl_out": f"T{old_tid}.ctrl_out",
                        }
                    },
                },
            }
        )
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert enqueued == [
        INTERNAL_SERVICE_KEY_HEARTBEAT,
        INTERNAL_SERVICE_KEY_TASK_MONITOR,
    ]
    assert manager._task_monitor_tid is None


def test_task_monitor_live_owner_row_blocks_duplicate_restart(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    manager._task_monitor_enabled = True
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    old_tid = "1777000000000000200"
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
        tid=old_tid,
        runtime_handle=_host_runtime_handle(os.getpid()),
    )
    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
    )
    enqueued: list[str] = []
    monkeypatch.setattr(
        manager,
        "_enqueue_managed_service_request",
        lambda service: record_and_return(enqueued, service.key, True),
    )

    manager._tick_internal_services(force=True)

    assert enqueued == [INTERNAL_SERVICE_KEY_HEARTBEAT]
    assert manager._task_monitor_tid == old_tid


def test_internal_task_monitor_child_does_not_block_idle_shutdown(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env
    spec = make_manager_spec(
        unique_tid,
        f"manager.{unique_tid}.inbox",
        f"manager.{unique_tid}.ctrl_in",
        f"manager.{unique_tid}.ctrl_out",
        idle_timeout=0.01,
    )
    manager = Manager(db_path, spec)

    class FakeProcess:
        pid = None
        exitcode = None

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            del timeout

    try:
        manager._child_processes["monitor-child"] = ManagedChild(
            process=cast(BaseProcess, FakeProcess()),
            ctrl_queue=None,
            persistent=True,
            internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
        )
        manager._last_activity_ns = time.time_ns() - 1_000_000_000
        monkeypatch.setattr(
            manager,
            "_update_idle_activity_from_broker",
            lambda *, force=False: None,
        )

        manager.process_once()

        assert manager.should_stop is True
        assert manager.taskspec.state.status == "completed"
    finally:
        manager._child_processes.clear()
        manager.cleanup()


def test_manager_idle_exit_detaches_launched_service(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An idle exit leaves a launched service running, untracked.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 7,
    [MA-3]. Plan 2026-11-04-context-level-service-singletons Task 3 (d).
    Named mutation: final cleanup terminating everything still tracked
    kills the service after an idle exit.
    """

    db_path, make_queue = broker_env
    spec = make_manager_spec(
        unique_tid,
        f"manager.{unique_tid}.inbox",
        f"manager.{unique_tid}.ctrl_in",
        f"manager.{unique_tid}.ctrl_out",
        idle_timeout=0.01,
    )
    manager = Manager(db_path, spec)
    service = _start_service_stand_in()
    service_tid = "monitor-service"
    try:
        manager._child_processes[service_tid] = ManagedChild(
            process=service,
            ctrl_queue=f"T{service_tid}.ctrl_in",
            persistent=True,
            internal_role=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR,
        )
        manager._last_activity_ns = time.time_ns() - 1_000_000_000
        monkeypatch.setattr(
            manager,
            "_update_idle_activity_from_broker",
            lambda *, force=False: None,
        )

        manager.process_once()
        assert manager.should_stop is True
        manager.cleanup()

        assert service.is_alive()
        manager_mod._discard_live_detached_services()
        assert service not in multiprocessing.active_children()
        assert service_tid not in manager._child_processes
        assert make_queue(f"T{service_tid}.ctrl_in").peek_one() is None
    finally:
        manager.cleanup()
        _kill_detached_service(service)


def test_manager_idle_shutdown_does_not_wait_for_missing_internal_service(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing internal service is supervision and never holds an idle Manager.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 5,
    [MA-1.5]. Plan 2026-11-09-manager-idle-clock-and-adopted-service-proof
    Task 1 (C1, owner decision 2026-11-09) inverts the earlier contract, under
    which a missing internal service was convergence work that held the
    Manager.
    """

    db_path, _make_queue = broker_env
    spec = make_manager_spec(unique_tid, idle_timeout=0.01)
    manager = Manager(
        db_path,
        spec,
        config=load_config({"WEFT_TASK_MONITOR_ENABLED": True}),
    )
    manager._queue_names["inbox"] = WEFT_SPAWN_REQUESTS_QUEUE
    state = manager._service_state(INTERNAL_SERVICE_KEY_HEARTBEAT)
    state.launched_once = True
    state.active_tid = None
    manager._last_activity_ns = time.time_ns() - 1_000_000_000
    manager._last_managed_service_convergence_ns = time.time_ns()
    monkeypatch.setattr(
        manager,
        "_update_idle_activity_from_broker",
        lambda *, force=False: None,
    )

    try:
        manager.process_once()
        assert manager.should_stop is True
        assert manager.taskspec.state.status == "completed"
    finally:
        manager.cleanup()


def test_service_cycle_does_not_reset_manager_idle_clock(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cycling internal service cannot hold an idle Manager alive.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] items 5 and 7,
    [MA-1.5]. Plan 2026-11-09-manager-idle-clock-and-adopted-service-proof
    Task 1 (C1). After the last real work the only events are one heartbeat
    exit and the Manager's relaunch of it: reap, internal request, drain,
    launch and commit. None of them moves the idle clock, and the Manager then
    reaches idle shutdown on that clock. Named mutation: counting any of those
    supervision events as activity.
    """

    db_path, _make_queue = broker_env
    idle_timeout = 60.0
    half_window_ns = int(idle_timeout / 2 * 1_000_000_000)
    launches: list[FakeLaunchProcess] = []

    def fake_launch(*_args: object, **_kwargs: object) -> FakeLaunchProcess:
        process = FakeLaunchProcess(pid=None)
        launches.append(process)
        return process

    monkeypatch.setattr(manager_mod, "launch_task_process", fake_launch)
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=idle_timeout),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        ),
    )

    def heartbeat_tids() -> list[str]:
        return [
            tid
            for tid, child in manager._child_processes.items()
            if child.internal_role == INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT
        ]

    try:
        drive_manager_until(manager, lambda: len(heartbeat_tids()) == 1)
        (first_tid,) = heartbeat_tids()
        idle_since = time.time_ns() - half_window_ns
        manager._last_activity_ns = idle_since

        launches[0].kill()
        # The fake has no sentinel, so record the exit the sentinel adapter
        # would report; it is the Manager's only exit evidence [MA-1.6a].
        manager._child_processes[first_tid].sentinel_observed_ns = time.time_ns()
        drive_manager_until(
            manager,
            lambda: len(heartbeat_tids()) == 1 and heartbeat_tids() != [first_tid],
        )

        assert len(launches) == 2
        assert manager.should_stop is False
        assert manager._last_activity_ns == idle_since, (
            "service supervision moved the idle clock by "
            f"{(manager._last_activity_ns - idle_since) / 1e9:.3f}s"
        )

        manager._last_activity_ns = idle_since - half_window_ns - 1_000_000_000
        manager.process_once()

        assert manager.should_stop is True
        assert manager.taskspec.state.status == "completed"
    finally:
        manager.cleanup()
        manager_mod._discard_live_detached_services()


def test_manager_owned_work_excludes_only_service_requests_on_internal_lane(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    """A pending service request is supervision; other internal work is owned.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 5,
    [MA-1.5]. Plan 2026-11-09-manager-idle-clock-and-adopted-service-proof
    Task 1 (C1). A canonical Manager enqueues its heartbeat request at
    construction, and drains launch one child at a time, so a service request
    can wait pending at the idle verdict. It must not hold the Manager, while a
    pipeline-owned internal request still must. Named mutation: counting every
    pending internal row as owned work, or none.
    """

    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=60.0),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        ),
    )
    internal_inbox = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    try:
        assert internal_inbox.has_pending()
        assert manager._manager_owned_work_pending() is False

        internal_inbox.write(json.dumps({"taskspec": make_child_spec(size=1)}))

        assert manager._manager_owned_work_pending() is True
    finally:
        manager.cleanup()


def test_due_autostart_scan_alone_does_not_hold_an_idle_manager(
    broker_env: BrokerEnv,
    unique_tid: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A due autostart scan is a check for work, not work.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 5,
    [MA-1.5]. Plan 2026-11-09-manager-idle-clock-and-adopted-service-proof
    Task 1 (C1). The one-second scan can fall due between a turn's
    convergence pass and its idle verdict; the 2026-11-09 handoff probe saw
    that reset the idle clock every few seconds once PING traffic gave the
    Manager unaligned wakes. Holding this turn's convergence pass reproduces
    the ordering. Named mutation: counting ``autostart_scan_due`` at the idle
    verdict.
    """

    db_path, _make_queue = broker_env
    autostart_dir = tmp_path / "autostart"
    autostart_dir.mkdir()
    config = dict(
        load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        )
    )
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)
    manager = Manager(
        db_path,
        make_manager_spec(
            unique_tid,
            f"manager.{unique_tid}.inbox",
            f"manager.{unique_tid}.ctrl_in",
            f"manager.{unique_tid}.ctrl_out",
            idle_timeout=60.0,
        ),
        config=config,
    )
    monkeypatch.setattr(
        manager, "_run_managed_service_convergence", lambda **_kwargs: None
    )
    try:
        manager._autostart_last_scan_ns = (
            time.time_ns() - manager._autostart_scan_interval_ns - 1
        )
        manager._last_activity_ns = time.time_ns() - 61_000_000_000
        assert "autostart_scan_due" in (
            manager._managed_service_convergence_active_reasons(
                include_autostart=True, include_broker=False
            )
        )

        manager.process_once()

        assert manager.should_stop is True
        assert manager.taskspec.state.status == "completed"
    finally:
        manager.cleanup()


def _owner_row_timestamps(make_queue: Callable[[str], Any], tid: str) -> list[int]:
    """Return the registry message IDs of every owner row naming ``tid``."""

    return [
        timestamp
        for body, timestamp in make_queue(WEFT_SERVICES_REGISTRY_QUEUE).peek_generator(
            with_timestamps=True
        )
        if json.loads(body).get("owner_tid") == tid
    ]


def _age_registry_rows(
    monkeypatch: pytest.MonkeyPatch, aged_timestamps: Collection[int]
) -> None:
    """Treat exactly these registry rows as past the 300 s retention window."""

    aged = frozenset(aged_timestamps)
    real_is_expired = service_convergence_mod.timestamp_is_expired
    monkeypatch.setattr(
        service_convergence_mod,
        "timestamp_is_expired",
        lambda timestamp, now_ns, ttl_ns: (
            timestamp in aged or real_is_expired(timestamp, now_ns, ttl_ns)
        ),
    )


def _service_owner_task(
    db_path: BrokerTarget, *, tid: str, metadata: dict[str, Any], name: str
) -> Consumer:
    """Build the in-process stand-in for a launched managed service."""

    return Consumer(
        db_path,
        TaskSpec(
            tid=tid,
            name=name,
            spec=SpecSection(
                type="function",
                function_target="tests.tasks.sample_targets:echo_payload",
            ),
            io=IOSection(
                inputs={"inbox": f"T{tid}.inbox"},
                outputs={"outbox": f"T{tid}.outbox"},
                control={"ctrl_in": f"T{tid}.ctrl_in", "ctrl_out": f"T{tid}.ctrl_out"},
            ),
            state=StateSection(),
            metadata=metadata,
        ),
    )


def _force_owner_row_refresh(task: Consumer) -> None:
    """Make the task's owner-row refresh due now, then run one turn."""

    task._service_owner_refreshed_ns = time.monotonic_ns() - int(
        (MANAGER_EXTERNAL_SUPERVISOR_STALE_AFTER_SECONDS / 3 + 1) * 1_000_000_000
    )
    task.process_once()


def test_adopted_service_keeps_live_proof_by_refreshing_its_owner_row(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An adopted service keeps live proof past 300 s by refreshing its row.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] items 5 and 7.
    Plan 2026-11-09-manager-idle-clock-and-adopted-service-proof Task 2
    (owner decision B). A successor Manager adopts a live heartbeat from its
    predecessor's owner row. Once that row is past the retention window and
    not refreshed, the successor has no live proof and sends no PING: the row
    ages out as before. The service then re-stamps its own row on its own
    clock; the successor sees it live again with no PING, the refresh moves
    no idle clock, and the successor idle-exits normally. Named mutations: a
    PING to the service; a refresh that leaves the aged row in place.
    """

    db_path, make_queue = broker_env
    idle_timeout = 60.0
    owner_tid = str(int(unique_tid) + 1)
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        tid=owner_tid,
        runtime_handle=_host_runtime_handle(os.getpid()),
    )
    (original_row,) = _owner_row_timestamps(make_queue, owner_tid)
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=idle_timeout),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        ),
    )
    service = _service_owner_task(
        db_path,
        tid=owner_tid,
        name="heartbeat-service",
        metadata=service_metadata(
            key=INTERNAL_SERVICE_KEY_HEARTBEAT,
            lifecycle="ensure",
            extra={"internal": True, "role": "heartbeat_service"},
        ),
    )
    state = manager._service_state(INTERNAL_SERVICE_KEY_HEARTBEAT)
    internal_inbox = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    owner_ctrl_in = make_queue(f"T{owner_tid}.ctrl_in")
    try:
        assert state.active_tid == owner_tid
        idle_since = manager._last_activity_ns

        _age_registry_rows(monkeypatch, [original_row])
        manager._run_managed_service_convergence(force=True)

        assert owner_ctrl_in.peek_one() is None
        assert state.active_tid == owner_tid
        assert state.uncertain_attempts == 1
        assert internal_inbox.peek_one() is None

        _force_owner_row_refresh(service)
        manager._run_managed_service_convergence(force=True)

        (refreshed_row,) = _owner_row_timestamps(make_queue, owner_tid)
        assert refreshed_row > original_row
        assert owner_ctrl_in.peek_one() is None
        assert state.active_tid == owner_tid
        assert state.uncertain_attempts == 0
        assert internal_inbox.peek_one() is None
        manager.process_once()
        assert manager._last_activity_ns == idle_since

        manager._last_activity_ns = time.time_ns() - int(
            (idle_timeout + 1) * 1_000_000_000
        )
        manager.process_once()

        assert manager.should_stop is True
        assert manager.taskspec.state.status == "completed"
    finally:
        service.stop(join=False)
        service.cleanup()
        manager.cleanup()


def test_adopted_autostart_service_after_launcher_crash_is_live_not_duplicated(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refreshing autostart service is adopted live, not launched twice.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] items 6 and 7.
    Plan 2026-11-09-manager-idle-clock-and-adopted-service-proof Task 2
    (owner decision B). The launcher of an ``ensure`` autostart service
    crashed; the service keeps running and re-stamps its own owner row; a
    successor starts after the original row would be past the retention
    window. The successor sees the service live from the refreshed row,
    sends no PING, and enqueues no second launch. Named mutation: an
    autostart task that does not refresh its row (the successor then has no
    live owner and starts a duplicate).
    """

    db_path, make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="adopted-ensure",
        manifest_name="adopted-ensure",
        mode="ensure",
        duration=0.0,
    )
    source = str(manifest_path.resolve())
    owner_tid = str(int(unique_tid) + 1)
    _write_managed_service_owner(
        make_queue,
        service_key=source,
        tid=owner_tid,
        runtime_handle=_host_runtime_handle(os.getpid()),
    )
    (original_row,) = _owner_row_timestamps(make_queue, owner_tid)
    service = _service_owner_task(
        db_path,
        tid=owner_tid,
        name="adopted-ensure",
        metadata={
            **service_metadata(key=source, lifecycle="ensure"),
            INTERNAL_AUTOSTART_SOURCE_METADATA_KEY: source,
            INTERNAL_AUTOSTART_ENABLED_METADATA_KEY: True,
        },
    )
    owner_ctrl_in = make_queue(f"T{owner_tid}.ctrl_in")
    manager: Manager | None = None
    try:
        _force_owner_row_refresh(service)
        _age_registry_rows(monkeypatch, [original_row])
        config = dict(load_config())
        config["AUTOSTART_TASKS"] = False
        config["AUTOSTART_DIR"] = str(autostart_dir)
        manager = Manager(
            db_path, make_manager_spec(unique_tid, idle_timeout=60.0), config=config
        )
        manager._autostart_enabled = True
        enqueued: list[str] = []
        monkeypatch.setattr(
            manager,
            "_enqueue_managed_service_request",
            lambda service_spec: record_and_return(enqueued, service_spec.key, True),
        )

        manager._tick_autostart(force=True)

        assert enqueued == []
        assert manager._service_state(source).active_tid == owner_tid
        assert owner_ctrl_in.peek_one() is None
        assert [
            candidate.state
            for candidate in manager._observed_service_candidates_by_key({source})[
                source
            ]
        ] == ["live"]
    finally:
        service.stop(join=False)
        service.cleanup()
        if manager is not None:
            manager.cleanup()


@pytest.mark.parametrize("refreshed", [True, False])
def test_owner_row_without_host_proof_is_live_only_while_its_task_refreshes_it(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
    refreshed: bool,
) -> None:
    """The owner's own fresh row is its live proof; the Manager sends no PING.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 7.
    Plan 2026-11-09-manager-idle-clock-and-adopted-service-proof, owner
    decision on review F2 ("the self-refreshed row is the proof"). The
    launcher's row names no runtime handle, so no host check applies, and it
    is past the retention window. When the service has re-stamped its own
    row, a successor Manager sees it live and adopts it; when it never did,
    the aged row is no proof, as before. Either way no PING reaches the
    owner's ``ctrl_in``. Named mutation: the service-candidate PING fallback
    (the refreshed row then reads ``ping_pending`` and a PING is written).
    """

    db_path, make_queue = broker_env
    owner_tid = str(int(unique_tid) + 1)
    _write_managed_service_owner(
        make_queue,
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        tid=owner_tid,
    )
    (launcher_row,) = _owner_row_timestamps(make_queue, owner_tid)
    service = _service_owner_task(
        db_path,
        tid=owner_tid,
        name="heartbeat-service",
        metadata=service_metadata(
            key=INTERNAL_SERVICE_KEY_HEARTBEAT,
            lifecycle="ensure",
            extra={"internal": True, "role": "heartbeat_service"},
        ),
    )
    owner_ctrl_in = make_queue(f"T{owner_tid}.ctrl_in")
    manager: Manager | None = None
    try:
        if refreshed:
            _force_owner_row_refresh(service)
            (self_row,) = _owner_row_timestamps(make_queue, owner_tid)
            assert self_row > launcher_row
        _age_registry_rows(monkeypatch, [launcher_row])
        manager = Manager(
            db_path,
            make_manager_spec(unique_tid, idle_timeout=60.0),
            config=load_config(
                {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
            ),
        )

        candidates = manager._observed_service_candidates_by_key(
            {INTERNAL_SERVICE_KEY_HEARTBEAT}
        )[INTERNAL_SERVICE_KEY_HEARTBEAT]
        active_tid = manager._service_state(INTERNAL_SERVICE_KEY_HEARTBEAT).active_tid

        if refreshed:
            assert [(c.tid, c.state) for c in candidates] == [(owner_tid, "live")]
            assert active_tid == owner_tid
        else:
            assert candidates == []
            assert active_tid != owner_tid
        assert owner_ctrl_in.peek_one() is None
    finally:
        service.stop(join=False)
        service.cleanup()
        if manager is not None:
            manager.cleanup()


def test_manager_process_once_skips_idle_broker_probe_when_idle_disabled(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env
    spec = make_manager_spec(
        unique_tid,
        f"manager.{unique_tid}.inbox",
        f"manager.{unique_tid}.ctrl_in",
        f"manager.{unique_tid}.ctrl_out",
        idle_timeout=0.0,
    )
    manager = Manager(
        db_path,
        spec,
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": False, "WEFT_LIVENESS_MONITOR_ENABLED": False}
        ),
    )
    try:
        now_ns = time.time_ns()
        manager._autostart_enabled = False
        manager._last_managed_service_convergence_ns = now_ns
        manager._last_leader_check_ns = now_ns
        manager._last_registry_heartbeat_ns = now_ns
        monkeypatch.setattr(
            manager,
            "_update_idle_activity_from_broker",
            lambda *, force=False: pytest.fail(
                "disabled idle timeout should not probe broker activity"
            ),
        )

        manager.process_once()
    finally:
        manager.cleanup()


def test_manager_seeded_child_inbox_does_not_enter_queue_cache(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup

    class FakeProcess:
        pid = None
        exitcode = 0

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            del timeout

    monkeypatch.setattr(
        manager_mod,
        "launch_task_process",
        lambda *args, **kwargs: FakeProcess(),
    )
    child_spec = TaskSpec(
        tid=str(time.time_ns()),
        name="seeded-child",
        spec=SpecSection(
            type="function",
            function_target="tests.tasks.sample_targets:echo_payload",
        ),
        io=IOSection(
            inputs={"inbox": "seeded.inbox"},
            outputs={"outbox": "seeded.outbox"},
            control={"ctrl_in": "seeded.ctrl_in", "ctrl_out": "seeded.ctrl_out"},
        ),
        state=StateSection(),
        metadata={},
    )

    assert manager._launch_child_task(child_spec, {"args": ["payload"]}) is True
    assert "seeded.inbox" not in manager._queue_cache
    with make_queue("seeded.inbox") as reader:
        assert drain(reader) == [json.dumps({"args": ["payload"]})]


def _witness_event_wait(
    monkeypatch: pytest.MonkeyPatch,
    event: threading.Event,
    caller: threading.Thread,
) -> threading.Event:
    """Signal when ``caller`` enters ``event.wait``; the real wait still runs."""

    entered = threading.Event()
    real_wait = event.wait

    def wait(timeout: float | None = None) -> bool:
        if threading.current_thread() is caller:
            entered.set()
        return real_wait(timeout)

    monkeypatch.setattr(event, "wait", wait)
    return entered


def test_manager_cleanup_waits_for_active_child_launch_worker(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    broker_session = manager._broker_session
    assert broker_session is not None
    child_spec = manager._build_child_spec(make_child_spec(size=1024), time.time_ns())
    assert child_spec is not None

    launch_entered = threading.Event()
    release_launch = threading.Event()
    cleanup_returned = threading.Event()
    cleanup_errors: list[BaseException] = []
    original_stop_worker_lanes = manager._stop_worker_lanes
    original_base_cleanup = manager._cleanup_base_task_resources

    def blocked_launch(*args: object, **kwargs: object) -> FakeLaunchProcess:
        del args, kwargs
        launch_entered.set()
        assert release_launch.wait(timeout=10.0)
        return FakeLaunchProcess(alive=False)

    def fast_stop_worker_lanes(deadline: float) -> None:
        original_stop_worker_lanes(min(deadline, time.monotonic() + 0.05))

    def skip_full_queue_resource_cleanup(deadline: float) -> None:
        del deadline

    def run_cleanup() -> None:
        try:
            manager.cleanup()
        except BaseException as exc:  # noqa: BLE001 approved [TS-3.1] [RUFF-SUP-338] exception
            cleanup_errors.append(exc)
        finally:
            cleanup_returned.set()

    class CleanupSignal(BaseException):
        pass

    signal = CleanupSignal("cleanup interrupted")
    real_cleanup = manager.cleanup

    def fail_cleanup() -> None:
        raise signal

    monkeypatch.setattr(manager, "cleanup", fail_cleanup)
    sentinel_thread = threading.Thread(target=run_cleanup)
    sentinel_thread.start()
    sentinel_thread.join(timeout=1.0)
    assert not sentinel_thread.is_alive()
    assert cleanup_errors == [signal]
    cleanup_errors.clear()
    cleanup_returned.clear()
    monkeypatch.setattr(manager, "cleanup", real_cleanup)

    monkeypatch.setattr(manager_mod, "launch_task_process", blocked_launch)
    monkeypatch.setattr(manager, "_stop_worker_lanes", fast_stop_worker_lanes)
    monkeypatch.setattr(
        manager,
        "_cleanup_base_task_resources",
        skip_full_queue_resource_cleanup,
    )

    cleanup_thread = threading.Thread(target=run_cleanup, daemon=True)
    # Entry witness on the dependency primitive cleanup's launch drain waits
    # on; the real Event.wait still runs (testing-patterns Pattern 12).
    drain_wait_entered = _witness_event_wait(
        monkeypatch, manager._worker_result_event, cleanup_thread
    )
    try:
        assert manager._launch_child_task(child_spec, None) is True
        assert launch_entered.wait(timeout=3.0)
        cleanup_thread.start()
        assert drain_wait_entered.wait(timeout=3.0)
        assert not cleanup_returned.is_set(), (
            "Manager.cleanup() returned while a child launch worker was still active"
        )
    finally:
        release_launch.set()
        if cleanup_thread.ident is not None:
            cleanup_thread.join(timeout=5.0)
        if cleanup_thread.is_alive():
            assert cleanup_thread.ident is not None
            frame = sys._current_frames().get(cleanup_thread.ident)
            stack = (
                "".join(traceback.format_stack(frame, limit=24))
                if frame is not None
                else "<no frame>"
            )
            pytest.fail(f"cleanup thread did not exit:\n{stack}")
        # The background finalizer deliberately skipped this phase. CLOSED
        # prevents fixture cleanup from retrying it, so release on its owner.
        manager.cleanup()
        original_base_cleanup(time.monotonic() + TASK_CLEANUP_TIMEOUT_SECONDS)
    assert not cleanup_errors
    with pytest.raises(RuntimeError, match="closed"), broker_session.connection():
        pass


def _remove_reaped_tree(path: Path) -> None:
    # Windows can retain a process's working-directory handle briefly
    # after exit. Keep the process assertions and require actual removal.
    for delay in (0.02, 0.05, 0.1, 0.25, 0.5, 0):
        try:
            shutil.rmtree(path)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) != 32 or not delay:
                raise
            time.sleep(delay)


@pytest.mark.parametrize(
    ("code", "failures", "expected_calls"), [(32, 1, 2), (32, 10, 6), (5, 1, 1)]
)
def test_reaped_tree_retries_only_transient_sharing_violations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    failures: int,
    expected_calls: int,
) -> None:
    class WindowsPermissionError(PermissionError):
        winerror = code

    path = tmp_path / "reaped"
    path.mkdir()
    remove = shutil.rmtree
    calls = 0

    def locked(target: Path) -> None:
        nonlocal calls
        calls += 1
        if calls <= failures:
            raise WindowsPermissionError
        remove(target)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", locked)
        if expected_calls > failures:
            _remove_reaped_tree(path)
            assert not path.exists()
        else:
            with pytest.raises(PermissionError):
                _remove_reaped_tree(path)
    assert calls == expected_calls


def test_manager_late_child_launch_self_reaps_after_cleanup_deadline(  # noqa: C901 approved [TS-3.1] [RUFF-SUP-009] exception
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    psutil = pytest.importorskip("psutil")
    manager, _make_queue = manager_setup
    broker_session = manager._broker_session
    assert broker_session is not None
    original_base_cleanup = manager._cleanup_base_task_resources
    child_spec = manager._build_child_spec(make_child_spec(size=1024), time.time_ns())
    assert child_spec is not None

    locked_dir = tmp_path / "late-launch-tree"
    locked_dir.mkdir()
    parent_script, child_script = _write_descendant_process_scripts(locked_dir)
    child_pidfile = locked_dir / "late-launch-child.pid"
    launch_entered = threading.Event()
    release_launch = threading.Event()
    termination_entered = threading.Event()
    allow_termination = threading.Event()
    stop_errors: list[BaseException] = []
    tree_kills: list[tuple[int, float]] = []
    process_start_timeout = 20.0 if os.name == "nt" else 10.0

    class RealLaunchProcess:
        def __init__(self, process: subprocess.Popen[bytes]) -> None:
            self._process = process
            self.pid = process.pid

        @property
        def exitcode(self) -> int | None:
            return self._process.poll()

        def is_alive(self) -> bool:
            return self._process.poll() is None

        def kill(self) -> None:
            if self._process.poll() is None:
                self._process.kill()

        def join(self, timeout: float | None = None) -> None:
            try:
                self._process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass

    launched: dict[str, RealLaunchProcess] = {}

    def blocked_launch(*args: object, **kwargs: object) -> RealLaunchProcess:
        del args, kwargs
        process = RealLaunchProcess(
            subprocess.Popen(
                [
                    sys.executable,
                    str(parent_script),
                    str(child_script),
                    str(child_pidfile),
                ],
                cwd=locked_dir,
            )
        )
        launched["process"] = process
        launch_entered.set()
        release_launch.wait()
        return process

    monkeypatch.setattr(manager_mod, "launch_task_process", blocked_launch)
    monkeypatch.setattr(manager_mod, "terminate_process_tree", lambda *a, **k: set())
    real_kill_process_tree = manager_mod.kill_process_tree

    def record_tree_kill(pid: int, *, timeout: float) -> set[int]:
        tree_kills.append((pid, timeout))
        return real_kill_process_tree(pid, timeout=timeout)

    monkeypatch.setattr(manager_mod, "kill_process_tree", record_tree_kill)

    def block_termination(
        _deadline: float, *, tids: Collection[str] | None = None
    ) -> None:
        del tids
        termination_entered.set()
        allow_termination.wait()

    def skip_full_queue_resource_cleanup(deadline: float) -> None:
        del deadline

    def run_stop() -> None:
        try:
            manager.stop(timeout=0.05)
        except BaseException as exc:  # noqa: BLE001 approved [TS-3.1] [RUFF-SUP-338] exception
            stop_errors.append(exc)

    class StopSignal(BaseException):
        pass

    signal = StopSignal("stop interrupted")
    real_stop = manager.stop

    def fail_stop(*, timeout: float) -> None:
        del timeout
        raise signal

    monkeypatch.setattr(manager, "stop", fail_stop)
    sentinel_thread = threading.Thread(target=run_stop)
    sentinel_thread.start()
    sentinel_thread.join(timeout=process_start_timeout)
    assert not sentinel_thread.is_alive()
    assert stop_errors == [signal]
    stop_errors.clear()
    monkeypatch.setattr(manager, "stop", real_stop)

    monkeypatch.setattr(manager, "_terminate_children", block_termination)
    monkeypatch.setattr(
        manager,
        "_cleanup_base_task_resources",
        skip_full_queue_resource_cleanup,
    )

    process: RealLaunchProcess | None = None
    worker_pid: int | None = None
    stop_thread: threading.Thread | None = None
    try:
        assert manager._launch_child_task(child_spec, None) is True
        assert launch_entered.wait(timeout=process_start_timeout)
        process = launched["process"]
        worker_pid = _wait_for_pidfile(
            child_pidfile,
            timeout=process_start_timeout,
        )
        assert _process_running(worker_pid)

        stop_thread = threading.Thread(target=run_stop)
        stop_thread.start()
        assert termination_entered.wait(timeout=process_start_timeout)
        assert process.is_alive() is True

        release_launch.set()
        deadline = time.monotonic() + (20.0 if os.name == "nt" else 5.0)
        while time.monotonic() < deadline:
            if not process.is_alive() and not _process_running(worker_pid):
                break
            time.sleep(0.01)

        assert process.is_alive() is False
        assert not _process_running(worker_pid)
        assert tree_kills == [(process.pid, 0.0)]
        assert child_spec.tid not in manager._child_processes
    finally:
        release_launch.set()
        allow_termination.set()
        if stop_thread is not None:
            stop_thread.join(timeout=process_start_timeout)
        try:
            process = process or launched.get("process")
            if process is not None and process.is_alive():
                real_kill_process_tree(process.pid, timeout=2.0)
            if process is not None:
                process.join(timeout=2.0)
            if worker_pid is not None and _process_running(worker_pid):
                try:
                    psutil.Process(worker_pid).kill()
                except psutil.Error:
                    pass
            if worker_pid is not None:
                try:
                    psutil.Process(worker_pid).wait(timeout=2.0)
                except psutil.NoSuchProcess:
                    pass
            _remove_reaped_tree(locked_dir)
            if stop_thread is not None and stop_thread.is_alive():
                assert stop_thread.ident is not None
                frame = sys._current_frames().get(stop_thread.ident)
                stack = (
                    "".join(traceback.format_stack(frame, limit=24))
                    if frame is not None
                    else "<no frame>"
                )
                pytest.fail(f"stop thread did not exit:\n{stack}")
        finally:
            if stop_thread is None or not stop_thread.is_alive():
                # Complete the shared phase skipped by the stop thread even
                # when process or directory cleanup fails. CLOSED cannot retry.
                manager.cleanup()
                original_base_cleanup(time.monotonic() + TASK_CLEANUP_TIMEOUT_SECONDS)

    assert stop_thread is not None
    assert not stop_errors
    assert not locked_dir.exists()
    with pytest.raises(RuntimeError, match="closed"), broker_session.connection():
        pass


def _active_service_owner_rows(
    make_queue: Callable[[str], Queue], *, service_key: str, tid: str
) -> list[dict[str, Any]]:
    """Return the registry's active owner rows for one service TID."""

    rows: list[dict[str, Any]] = []
    for body in make_queue(WEFT_SERVICES_REGISTRY_QUEUE).peek_many(limit=1000):
        payload = json.loads(body)
        if (
            isinstance(payload, dict)
            and payload.get("service_key") == service_key
            and payload.get("owner_tid") == tid
            and payload.get("status") == SERVICE_STATUS_ACTIVE
        ):
            rows.append(payload)
    return rows


def _start_blocked_service_launch(
    manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> tuple[TaskSpec, FakeLaunchProcess, threading.Event, threading.Event]:
    """Submit one heartbeat launch whose process creation waits for a release."""

    child_spec = manager._build_child_spec(
        manager._build_heartbeat_spawn_payload(), time.time_ns()
    )
    assert child_spec is not None and child_spec.tid is not None
    process = FakeLaunchProcess(pid=None)
    entered = threading.Event()
    release = threading.Event()

    def blocked_launch(*args: object, **kwargs: object) -> FakeLaunchProcess:
        del args, kwargs
        entered.set()
        release.wait()
        return process

    monkeypatch.setattr(manager_mod, "launch_task_process", blocked_launch)
    assert (
        manager._launch_child_task(
            child_spec, None, service_key=INTERNAL_SERVICE_KEY_HEARTBEAT
        )
        is True
    )
    assert entered.wait(timeout=10.0)
    return child_spec, process, entered, release


def test_manager_late_service_launch_before_cleanup_deadline_is_detached(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service launch landing during cleanup is registered and left running.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 7;
    docs/specifications/07-System_Invariants.md [IMPL.10]. Plan
    2026-11-04-context-level-service-singletons Task 3 (e), difference A8.
    The result lands while ``_drain_active_child_launches_for_cleanup``
    waits, before the deadline and before any stop request: the reactor
    commits it (registry row written) and cleanup detaches it. Named
    mutation: the worker reaping any result that lands once cleanup has
    begun kills the service and writes no registry row.
    """

    manager, make_queue = manager_setup
    child_spec, process, _entered, release = _start_blocked_service_launch(
        manager, monkeypatch
    )
    assert child_spec.tid is not None
    # Finalize directly: ``stop()`` and ``cleanup()`` set the task stop event,
    # which is the worker's stop request, not the case under test.
    cleanup_thread = threading.Thread(
        target=lambda: manager._finalize_task_once(time.monotonic() + 10.0),
        daemon=True,
    )
    drain_wait_entered = _witness_event_wait(
        monkeypatch, manager._worker_result_event, cleanup_thread
    )
    try:
        cleanup_thread.start()
        assert drain_wait_entered.wait(timeout=10.0)
        release.set()
        cleanup_thread.join(timeout=15.0)
        assert not cleanup_thread.is_alive()
    finally:
        release.set()
        cleanup_thread.join(timeout=15.0)

    assert manager._cleanup_errors == ()
    assert process.is_alive()
    assert child_spec.tid not in manager._child_processes
    assert _active_service_owner_rows(
        make_queue, service_key=INTERNAL_SERVICE_KEY_HEARTBEAT, tid=child_spec.tid
    )


def test_manager_cleanup_final_pass_commits_result_published_before_the_deadline(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A result published before the deadline is committed by the final pass.

    Spec: docs/specifications/07-System_Invariants.md [IMPL.10]; plan
    2026-11-04-context-level-service-singletons ruling 10.5. The worker
    publishes a launch result before the cleanup deadline, after the drain
    loop's last pass (here: the deadline has already passed when the drain
    runs, so the loop body never runs). The reactor still owns the result:
    one final drain commits it, so the process is neither orphaned nor
    unregistered. Named mutation: returning from the drain as soon as the
    deadline has passed leaves the launch active and the service untracked.
    """

    manager, make_queue = manager_setup
    child_spec, process, _entered, release = _start_blocked_service_launch(
        manager, monkeypatch
    )
    assert child_spec.tid is not None
    release.set()
    deadline = time.monotonic() + 10.0
    while not any(
        isinstance(queued.value, ServiceWorkerEvent) and queued.value.kind == "result"
        for queued in list(manager._worker_result_queue.queue)
    ):
        assert time.monotonic() < deadline, "launch result was not published"
        manager._worker_result_event.wait(timeout=0.05)
    assert manager._has_active_child_launches()

    try:
        manager._drain_active_child_launches_for_cleanup(time.monotonic() - 1.0)

        assert not manager._has_active_child_launches()
        assert child_spec.tid in manager._child_processes
        assert process.is_alive()
        assert _active_service_owner_rows(
            make_queue, service_key=INTERNAL_SERVICE_KEY_HEARTBEAT, tid=child_spec.tid
        )
    finally:
        child = manager._child_processes.get(child_spec.tid)
        if child is not None:
            # The stand-in is no process: retire its registry row so harness
            # cleanup does not wait on a service that cannot be stopped.
            manager._register_terminal_managed_service_owner(
                child_spec.tid, child, service_key=INTERNAL_SERVICE_KEY_HEARTBEAT
            )


def test_manager_launch_result_after_acceptance_close_is_reaped(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A launch that reaches the handoff after acceptance closed is reaped.

    Spec: docs/specifications/07-System_Invariants.md [IMPL.10]; plan
    2026-11-04-context-level-service-singletons ruling 10.5 (review R2).
    The worker finishes its launch and pauses just before the handoff lock;
    meanwhile the reactor's cleanup drain gives up and closes acceptance.
    No cleanup deadline is set and no stop is requested, so only the closed
    acceptance can send the worker to its reap. Named mutation: a worker
    that publishes its result without the synchronized acceptance check
    leaves the process alive, uncommitted and unregistered.
    """

    manager, make_queue = manager_setup
    reactor = threading.current_thread()
    at_handoff = threading.Event()
    resume = threading.Event()
    real_lock = manager._launch_handoff_lock

    class PausingLock:
        """The real lock; the worker pauses before acquiring it."""

        def __enter__(self) -> bool:
            if threading.current_thread() is not reactor:
                at_handoff.set()
                resume.wait()
            return real_lock.__enter__()

        def __exit__(self, *exc_info: object) -> None:
            real_lock.__exit__(None, None, None)

    monkeypatch.setattr(manager, "_launch_handoff_lock", PausingLock())
    child_spec, process, _entered, release = _start_blocked_service_launch(
        manager, monkeypatch
    )
    assert child_spec.tid is not None
    try:
        release.set()
        assert at_handoff.wait(timeout=10.0)
        manager._drain_active_child_launches_for_cleanup(time.monotonic() + 0.2)
        assert manager._launch_acceptance_closed is True
        assert process.is_alive()
        resume.set()
        reap_deadline = time.monotonic() + 10.0
        while process.is_alive() and time.monotonic() < reap_deadline:
            time.sleep(0.01)
        assert not process.is_alive()
    finally:
        release.set()
        resume.set()
    assert child_spec.tid not in manager._child_processes
    assert not _active_service_owner_rows(
        make_queue, service_key=INTERNAL_SERVICE_KEY_HEARTBEAT, tid=child_spec.tid
    )


def test_manager_late_service_launch_after_cleanup_deadline_is_reaped(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service launch landing after the cleanup deadline is undone.

    Spec: docs/specifications/07-System_Invariants.md [IMPL.10]; plan
    2026-11-04-context-level-service-singletons owner ruling 10.5. Once the
    deadline has passed the reactor no longer consumes launch results, so
    the worker reaps the process whatever its role and no registry row is
    written. Named mutation: exempting service-role results from the
    after-deadline reap leaves an unregistered, undiscoverable service.
    """

    manager, make_queue = manager_setup
    child_spec, process, _entered, release = _start_blocked_service_launch(
        manager, monkeypatch
    )
    assert child_spec.tid is not None
    termination_entered = threading.Event()
    allow_termination = threading.Event()
    real_terminate_children = manager._terminate_children

    def block_termination(
        deadline: float, *, tids: Collection[str] | None = None
    ) -> None:
        termination_entered.set()
        allow_termination.wait()
        real_terminate_children(deadline, tids=tids)

    monkeypatch.setattr(manager, "_terminate_children", block_termination)

    cleanup_thread = threading.Thread(
        target=lambda: manager._finalize_task_once(time.monotonic() + 0.05),
        daemon=True,
    )
    try:
        cleanup_thread.start()
        assert termination_entered.wait(timeout=10.0)
        assert process.is_alive()
        release.set()
        reap_deadline = time.monotonic() + 10.0
        while process.is_alive() and time.monotonic() < reap_deadline:
            time.sleep(0.01)
        assert not process.is_alive()
    finally:
        release.set()
        allow_termination.set()
        cleanup_thread.join(timeout=15.0)

    assert not cleanup_thread.is_alive()
    assert manager._cleanup_errors == ()
    assert child_spec.tid not in manager._child_processes
    assert not _active_service_owner_rows(
        make_queue, service_key=INTERNAL_SERVICE_KEY_HEARTBEAT, tid=child_spec.tid
    )


def test_manager_terminal_envelope_does_not_cache_child_ctrl_out_queue(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    child_tid = str(time.time_ns())
    child_ctrl_out = f"T{child_tid}.ctrl_out"

    class FakeProcess:
        pid = None
        exitcode = 1

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            del timeout

    child = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=None,
        ctrl_out_queue=child_ctrl_out,
    )

    manager._write_manager_terminal_envelope(child_tid, child)

    assert child_ctrl_out not in manager._queue_cache
    with make_queue(child_ctrl_out) as reader:
        messages = drain(reader)
    assert len(messages) == 1
    payload = json.loads(messages[0])
    assert payload["type"] == TERMINAL_ENVELOPE_TYPE
    assert payload["source"] == "manager"
    assert payload["tid"] == child_tid
    assert payload["status"] == "failed"
    assert payload["error"] == WRAPPER_LOST_ERROR
    assert payload["return_code"] == 1


def test_manager_terminal_envelope_skips_when_task_terminal_proof_exists(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    child_tid = str(time.time_ns())
    child_ctrl_out = f"T{child_tid}.ctrl_out"
    terminal_payload = json.dumps(
        {
            "type": TERMINAL_ENVELOPE_TYPE,
            "source": "task",
            "tid": child_tid,
            "status": "completed",
            "timestamp": time.time_ns(),
            "return_code": 0,
        }
    )

    class FakeProcess:
        pid = None
        exitcode = 1

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            del timeout

    child = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=None,
        ctrl_out_queue=child_ctrl_out,
    )

    with make_queue(child_ctrl_out) as queue:
        queue.write(terminal_payload)
        manager._write_manager_terminal_envelope(child_tid, child)
        assert drain(queue) == [terminal_payload]
    assert child_ctrl_out not in manager._queue_cache


def test_manager_registry_entries(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    entries = [json.loads(item) for item in drain(registry_queue)]
    relevant = [entry for entry in entries if entry.get("owner_tid") == manager.tid]
    assert len(relevant) == 1
    assert relevant[0]["status"] == "active"
    manager.cleanup()
    entries = [json.loads(item) for item in drain(registry_queue)]
    relevant = [entry for entry in entries if entry.get("owner_tid") == manager.tid]
    assert len(relevant) == 1
    assert relevant[0]["status"] == "stopped"


def test_manager_bootstrap_discards_v1_registry_rows(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    registry = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    registry.write(json.dumps({"schema": "weft.service_owner.v1"}))
    config = dict(load_config())
    config["AUTOSTART_TASKS"] = False

    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    try:
        rows = [json.loads(body) for body in registry.peek_generator()]
        assert all(row.get("schema") != "weft.service_owner.v1" for row in rows)
        assert any(
            row.get("schema") == SERVICE_OWNER_SCHEMA
            and row.get("owner_tid") == manager.tid
            for row in rows
        )
    finally:
        manager.cleanup()


def test_manager_bootstrap_rejects_future_schema_before_v1_discard(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    registry = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    v1_id = registry.write(json.dumps({"schema": "weft.service_owner.v1"}))
    future_id = registry.write(json.dumps({"schema": "weft.service_owner.v3"}))
    config = dict(load_config())
    config["AUTOSTART_TASKS"] = False

    with pytest.raises(ValueError, match="future service-owner schema"):
        Manager(db_path, make_manager_spec(unique_tid), config=config)

    rows = list(registry.peek_generator(with_timestamps=True, include_claimed=True))
    assert {message_id for _body, message_id in rows} == {v1_id, future_id}


def test_manager_refreshes_active_registry_heartbeat(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    before = pending_timestamps(registry_queue)

    monkeypatch.setattr(manager_mod, "MANAGER_REGISTRY_HEARTBEAT_INTERVAL_SECONDS", 0.0)
    manager._refresh_manager_registration()

    after = pending_timestamps(registry_queue)
    entries = [json.loads(item) for item in drain(registry_queue)]
    relevant = [entry for entry in entries if entry.get("owner_tid") == manager.tid]
    assert len(before) == 1
    assert len(after) == 1
    assert after != before
    assert len(relevant) == 1
    assert relevant[0]["status"] == "active"


def test_manager_supersedes_fresh_higher_tid_active_refresh(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    higher_tid = str(int(manager.tid) + 1)
    first_higher_payload = _manager_service_payload(
        manager,
        tid=higher_tid,
        runtime_handle=_host_runtime_handle(os.getpid()),
    )
    registry_queue.write(json.dumps(first_higher_payload))
    first_observed_timestamp = pending_timestamps(registry_queue)[-1]

    active = manager._active_dispatch_manager_records()

    assert active is not None
    assert higher_tid not in active
    rows = _managed_service_owner_rows(make_queue)
    higher_rows = [row for row in rows if row.get("owner_tid") == higher_tid]
    assert [row["status"] for row in higher_rows] == [
        SERVICE_STATUS_ACTIVE,
        SERVICE_STATUS_SUPERSEDED,
    ]
    assert (
        higher_rows[-1]["metadata"]["supersession_observed_timestamp"]
        == first_observed_timestamp
    )

    active = manager._active_dispatch_manager_records()
    assert active is not None
    rows = _managed_service_owner_rows(make_queue)
    higher_rows = [row for row in rows if row.get("owner_tid") == higher_tid]
    assert [row["status"] for row in higher_rows] == [
        SERVICE_STATUS_ACTIVE,
        SERVICE_STATUS_SUPERSEDED,
    ]

    second_higher_payload = _manager_service_payload(
        manager,
        tid=higher_tid,
        runtime_handle=_host_runtime_handle(os.getpid()),
    )
    registry_queue.write(json.dumps(second_higher_payload))
    observed_timestamp = pending_timestamps(registry_queue)[-1]

    active = manager._active_dispatch_manager_records()

    assert active is not None
    assert higher_tid not in active
    rows = _managed_service_owner_rows(make_queue)
    higher_rows = [row for row in rows if row.get("owner_tid") == higher_tid]
    assert [row["status"] for row in higher_rows] == [
        SERVICE_STATUS_ACTIVE,
        SERVICE_STATUS_SUPERSEDED,
        SERVICE_STATUS_ACTIVE,
        SERVICE_STATUS_SUPERSEDED,
    ]
    superseded = higher_rows[-1]
    assert superseded["metadata"]["superseded_by"] == manager.tid
    assert (
        superseded["metadata"]["supersession_reason"]
        == "higher_tid_active_refresh_seen"
    )
    assert (
        superseded["metadata"]["supersession_observed_timestamp"] == observed_timestamp
    )


@pytest.mark.parametrize(
    "history",
    [("active", "stopped"), ("active", "active"), ("active", "stopped", "active")],
)
def test_registry_supersession_uses_latest_peer_record(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    history: tuple[Literal["active", "stopped"], ...],
) -> None:
    manager, make_queue = manager_setup
    registry = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    higher_tid = str(int(manager.tid) + 1)
    assert manager._update_manager_registry_snapshot()
    for status in history:
        registry.write(
            json.dumps(
                _manager_service_payload(
                    manager,
                    tid=higher_tid,
                    status=status,
                    runtime_handle=_host_runtime_handle(os.getpid()),
                )
            )
        )
    latest = pending_timestamps(registry)[-1]

    assert manager._update_manager_registry_snapshot()
    rows = [
        row
        for row in _managed_service_owner_rows(make_queue)
        if row.get("owner_tid") == higher_tid
    ]
    expected: list[str] = list(history)
    if history[-1] == "active":
        expected.append(SERVICE_STATUS_SUPERSEDED)
        assert rows[-1]["metadata"]["supersession_observed_timestamp"] == latest
    assert [row["status"] for row in rows] == expected


def test_manager_registry_refresh_preserves_expired_peer_and_malformed_rows(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    drain(registry_queue)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=str(int(manager.tid) - 10),
                name="old-manager",
                runtime_handle=_host_runtime_handle(os.getpid()),
            )
        )
    )
    managed_payload = build_service_owner_payload(
        service_key=INTERNAL_SERVICE_KEY_TASK_MONITOR,
        service_type=SERVICE_TYPE_MANAGED,
        owner_tid=str(int(manager.tid) - 9),
        status="active",
        name="task-monitor",
    )
    registry_queue.write(json.dumps(managed_payload))
    registry_queue.write(
        json.dumps(
            {
                "schema": SERVICE_OWNER_SCHEMA,
                "service_key": "bad",
                "service_type": "manager",
                "owner_tid": "not-a-tid",
                "status": "active",
            }
        )
    )

    monkeypatch.setattr(manager_mod, "MANAGER_REGISTRY_HEARTBEAT_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        manager_mod,
        "MANAGER_EXTERNAL_SUPERVISOR_STALE_AFTER_SECONDS",
        60.0,
    )
    observed_now_ns = time.time_ns() + 120_000_000_000
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: observed_now_ns)
    manager._refresh_manager_registration()

    entries = [json.loads(item) for item in drain(registry_queue)]
    assert any(entry.get("name") == "old-manager" for entry in entries)
    assert any(entry.get("name") == "task-monitor" for entry in entries)
    assert any(entry.get("owner_tid") == "not-a-tid" for entry in entries)
    assert [
        entry["owner_tid"] for entry in entries if entry.get("owner_tid") == manager.tid
    ] == [manager.tid]


def test_manager_publishes_inactive_when_recent_lower_canonical_manager_exists(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    drain(registry_queue)
    lower_tid = str(int(manager.tid) - 1)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_tid,
                runtime_handle=_host_runtime_handle(os.getpid()),
            )
        )
    )

    monkeypatch.setattr(manager_mod, "MANAGER_REGISTRY_HEARTBEAT_INTERVAL_SECONDS", 0.0)
    manager._refresh_manager_registration()

    entries = [json.loads(item) for item in drain(registry_queue)]
    assert [entry["owner_tid"] for entry in entries] == [lower_tid, manager.tid]
    own_entry = entries[-1]
    assert own_entry["status"] == "draining"


def test_manager_registers_when_lower_canonical_manager_is_stale(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    drain(registry_queue)
    lower_tid = str(int(manager.tid) - 1)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_tid,
                runtime_handle=_host_runtime_handle(999_999_999),
            )
        )
    )

    monkeypatch.setattr(manager_mod, "MANAGER_REGISTRY_HEARTBEAT_INTERVAL_SECONDS", 0.0)
    manager._refresh_manager_registration()

    pending = manager._leader_probe_pending.get(lower_tid)
    assert pending is not None
    manager._loop_iteration += 1
    manager._active_dispatch_manager_records(
        consume_stored=True,
        resolve_unanswered=True,
        retire_absent=True,
    )
    manager._refresh_manager_registration()

    entries = [json.loads(item) for item in drain(registry_queue)]
    tids = {entry["owner_tid"] for entry in entries}
    assert lower_tid in tids
    assert manager.tid in tids


def test_manager_leadership_ping_probe_is_event_routed_and_cadence_owned(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    lower_tid = str(int(manager.tid) - 1)
    ctrl_in_name = f"T{lower_tid}.ctrl_in"
    ctrl_out_name = f"T{lower_tid}.ctrl_out"
    record = _manager_service_record(
        manager,
        tid=lower_tid,
        runtime_handle=_external_supervisor_runtime_handle(),
        ctrl_in=ctrl_in_name,
        ctrl_out=ctrl_out_name,
    )

    proof = manager._manager_pong_dispatch_proof(record, now_ns=time.time_ns())

    assert proof.liveness == "unknown"
    assert proof.reason == "ping_pending"
    pending = manager._leader_probe_pending[lower_tid]
    ping_messages = [json.loads(item) for item in drain(make_queue(ctrl_in_name))]
    assert ping_messages == [
        {
            "command": CONTROL_PING,
            "request_id": pending.request_id,
            "reply_to": manager._queue_names["ctrl_in"],
        }
    ]

    same_turn = manager._manager_pong_dispatch_proof(
        record,
        now_ns=time.time_ns(),
        consume_stored=True,
        resolve_unanswered=True,
    )
    assert same_turn.reason == "ping_pending"
    assert lower_tid in manager._leader_probe_pending

    manager._loop_iteration += 1
    unanswered = manager._manager_pong_dispatch_proof(
        record,
        now_ns=time.time_ns(),
        consume_stored=True,
        resolve_unanswered=True,
    )
    assert unanswered.liveness == "unknown"
    assert unanswered.reason == "ping_unanswered"
    assert lower_tid not in manager._leader_probe_pending


@pytest.mark.parametrize("peer_claims_ping", [False, True])
def test_manager_leadership_retracts_an_unanswered_ping(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    peer_claims_ping: bool,
) -> None:
    """A leadership PING that ends unanswered leaves the peer's queue clean [MF-3].

    Pending or claimed, the PING is deleted by exact ID. A late PONG reaches
    this Manager's own ``ctrl_in``, where it matches no probe and is consumed;
    the leadership result stays ``ping_unanswered`` ([MA-1]).
    """

    manager, make_queue = manager_setup
    lower_tid = str(int(manager.tid) - 1)
    ctrl_in_name = f"T{lower_tid}.ctrl_in"
    ctrl_out_name = f"T{lower_tid}.ctrl_out"
    record = _manager_service_record(
        manager,
        tid=lower_tid,
        runtime_handle=_external_supervisor_runtime_handle(),
        ctrl_in=ctrl_in_name,
        ctrl_out=ctrl_out_name,
    )
    peer_ctrl_in = make_queue(ctrl_in_name)

    proof = manager._manager_pong_dispatch_proof(record, now_ns=time.time_ns())
    assert proof.reason == "ping_pending"
    pending = manager._leader_probe_pending[lower_tid]
    if peer_claims_ping:
        assert peer_ctrl_in.read_one() is not None

    manager._loop_iteration += 1
    unanswered = manager._manager_pong_dispatch_proof(
        record,
        now_ns=time.time_ns(),
        consume_stored=True,
        resolve_unanswered=True,
    )

    assert unanswered.liveness == "unknown"
    assert unanswered.reason == "ping_unanswered"
    assert peer_ctrl_in.peek_many(limit=10, include_claimed=True) == []

    _write_manager_pong(
        manager,
        make_queue,
        pending,
        ctrl_in_name=ctrl_in_name,
        ctrl_out_name=ctrl_out_name,
    )
    assert make_queue(manager._queue_names["ctrl_in"]).peek_many(limit=10) == []
    assert lower_tid not in manager._leader_probe_pending
    cached = manager._manager_pong_dispatch_proof(record, now_ns=time.time_ns())
    assert cached.reason == "ping_unanswered"


@pytest.mark.parametrize("abandon", ["row_changed", "peer_absent"])
def test_manager_leadership_retracts_an_abandoned_ping(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    abandon: str,
) -> None:
    """A pending leadership PING dropped without a PONG is deleted [MF-3], [MA-1].

    The probe is abandoned when the peer's registry row changes or when a
    complete scan no longer observes the peer.
    """

    manager, make_queue = manager_setup
    lower_tid = str(int(manager.tid) - 1)
    ctrl_in_name = f"T{lower_tid}.ctrl_in"
    record = _manager_service_record(
        manager,
        tid=lower_tid,
        runtime_handle=_external_supervisor_runtime_handle(),
        ctrl_in=ctrl_in_name,
        ctrl_out=f"T{lower_tid}.ctrl_out",
    )
    peer_ctrl_in = make_queue(ctrl_in_name)
    proof = manager._manager_pong_dispatch_proof(record, now_ns=time.time_ns())
    assert proof.reason == "ping_pending"
    pending = manager._leader_probe_pending[lower_tid]
    assert pending.ping_id is not None

    if abandon == "row_changed":
        changed_timestamp = int(record["timestamp"]) + 1
        manager._manager_pong_dispatch_proof(
            {**record, "timestamp": changed_timestamp, "_timestamp": changed_timestamp},
            now_ns=time.time_ns(),
        )
    else:
        manager._active_dispatch_manager_records(
            consume_stored=False,
            resolve_unanswered=False,
            retire_absent=True,
        )
        assert lower_tid not in manager._leader_probe_pending

    assert (
        peer_ctrl_in.peek_one(exact_timestamp=pending.ping_id, include_claimed=True)
        is None
    )


def test_manager_leadership_stores_pong_until_owning_reducer_runs(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    lower_tid = str(int(manager.tid) - 1)
    ctrl_in_name = f"T{lower_tid}.ctrl_in"
    ctrl_out_name = f"T{lower_tid}.ctrl_out"
    record = _manager_service_record(
        manager,
        tid=lower_tid,
        runtime_handle=_external_supervisor_runtime_handle(),
        ctrl_in=ctrl_in_name,
        ctrl_out=ctrl_out_name,
    )
    initial = manager._manager_pong_dispatch_proof(record, now_ns=time.time_ns())
    assert initial.reason == "ping_pending"
    pending = manager._leader_probe_pending[lower_tid]
    _write_manager_pong(
        manager,
        make_queue,
        pending,
        ctrl_in_name=ctrl_in_name,
        ctrl_out_name=ctrl_out_name,
    )

    stored = manager._leader_probe_pending[lower_tid]
    assert stored.pong is not None
    nonowning = manager._manager_pong_dispatch_proof(
        record,
        now_ns=time.time_ns(),
    )
    assert nonowning.reason == "ping_pending"
    assert manager._leader_probe_pending[lower_tid].pong is not None

    proof = manager._manager_pong_dispatch_proof(
        record,
        now_ns=time.time_ns(),
        consume_stored=True,
    )
    assert proof.liveness == "live"
    assert proof.dispatch_eligible is True
    assert proof.source == "control-pong"
    assert lower_tid not in manager._leader_probe_pending


def test_complete_leadership_scan_retires_absent_probe_but_failed_scan_retains_it(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    missing_tid = str(int(manager.tid) - 100)

    def add_pending() -> None:
        manager._leader_probe_pending[missing_tid] = (
            manager_mod._ManagerPendingPongProbe(
                tid=missing_tid,
                row_timestamp=1,
                request_id="missing-manager",
                created_turn=manager._loop_iteration,
            )
        )

    manager._manager_registry_snapshot = {}
    add_pending()
    monkeypatch.setattr(manager, "_update_manager_registry_snapshot", lambda: True)

    manager._active_dispatch_manager_records(retire_absent=True)

    assert missing_tid not in manager._leader_probe_pending

    add_pending()
    monkeypatch.setattr(manager, "_update_manager_registry_snapshot", lambda: False)

    assert manager._active_dispatch_manager_records(retire_absent=True) is None
    assert missing_tid in manager._leader_probe_pending


def test_manager_forced_leadership_pass_does_not_manufacture_no_pong(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    lower_tid = str(int(manager.tid) - 1)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_tid,
                runtime_handle=_host_runtime_handle(987654321),
            )
        )
    )
    monkeypatch.setattr(
        manager_runtime_mod,
        "detect_container_runtime",
        lambda: ContainerRuntimeDetection(
            runtime="docker",
            markers=("dockerenv",),
            identifier="container123",
        ),
    )
    monkeypatch.setattr(
        manager_runtime_mod,
        "inspect_host_process",
        lambda pid, create_time: HostProcessObservation("stale", "process_absent"),
    )

    assert manager._maybe_yield_leadership(force=True) is False
    pending = manager._leader_probe_pending[lower_tid]
    manager._loop_iteration += 1

    assert manager._maybe_yield_leadership(force=True) is False
    assert manager._leader_probe_pending[lower_tid] == pending
    assert manager.should_stop is False
    rows = _managed_service_owner_rows(make_queue)
    assert any(row.get("owner_tid") == lower_tid for row in rows)


def test_manager_unknown_lower_owner_does_not_suppress_or_yield(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    drain(registry_queue)
    lower_tid = str(int(manager.tid) - 1)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_tid,
                runtime_handle=_external_supervisor_runtime_handle(),
            )
        )
    )
    lower_timestamp = pending_timestamps(registry_queue)[0]

    monkeypatch.setattr(
        manager_runtime_mod,
        "runtime_liveness_from_registered_probe",
        lambda handle: "unknown",
    )
    monkeypatch.setattr(manager, "_manager_registry_retention_ns", lambda: 1_000)

    assert not manager._recent_lower_canonical_manager_exists(
        registry_queue,
        now_ns=lower_timestamp + 499,
    )
    assert not manager._recent_lower_canonical_manager_exists(
        registry_queue,
        now_ns=lower_timestamp + 500,
    )
    assert manager._maybe_yield_leadership(force=True) is False
    assert manager.should_stop is False


def test_manager_strong_live_lower_owner_can_trigger_immediate_yield(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    lower_tid = str(int(manager.tid) - 1)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_tid,
                runtime_handle=_external_supervisor_runtime_handle(),
            )
        )
    )

    monkeypatch.setattr(
        manager_runtime_mod,
        "runtime_liveness_from_registered_probe",
        lambda handle: "live",
    )

    assert manager._maybe_yield_leadership(force=True) is True
    assert manager.should_stop is True


def test_manager_pong_from_draining_candidate_is_not_dispatch_eligible(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, _make_queue = manager_setup
    record = _manager_service_record(
        manager,
        tid=str(int(manager.tid) - 1),
        runtime_handle=_external_supervisor_runtime_handle(),
    )
    payload = {
        "tid": str(int(manager.tid) - 1),
        "task_status": "draining",
        "message": "PONG",
        "role": "manager",
        "requests": WEFT_SPAWN_REQUESTS_QUEUE,
        "ctrl_in": "weft.manager.ctrl_in",
        "ctrl_out": "weft.manager.ctrl_out",
        "weft_context": str(manager._manager_context().root),
    }

    assert not manager._pong_dispatch_eligible(
        payload,
        record=record,
        ctrl_in_name="weft.manager.ctrl_in",
        ctrl_out_name="weft.manager.ctrl_out",
    )


def test_manager_leadership_drain_resumes_when_leader_proof_disappears(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    lower_tid = str(int(manager.tid) - 1)
    manager._begin_leadership_drain(leader_tid=lower_tid)
    monkeypatch.setattr(manager, "_active_dispatch_manager_records", dict)

    manager._continue_shutdown_drain()

    assert manager._draining is False
    assert manager.should_stop is False
    assert manager._unregistered is False


def test_manager_liveness_keeps_expired_external_supervisor_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        manager_mod,
        "MANAGER_EXTERNAL_SUPERVISOR_STALE_AFTER_SECONDS",
        60.0,
    )
    record = {
        "tid": "1761000000000000010",
        "status": "active",
        "runtime_handle": _external_supervisor_runtime_handle(),
        "_timestamp": time.time_ns() - 120_000_000_000,
        "role": "manager",
        "requests": WEFT_SPAWN_REQUESTS_QUEUE,
    }

    assert Manager._manager_record_liveness(record) == "unknown"
    assert Manager._manager_record_is_live(record) is False


def test_manager_liveness_rejects_missing_docker_supervisor_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        manager_runtime_mod,
        "runtime_liveness_from_registered_probe",
        lambda handle: "stale",
    )
    record = {
        "tid": "1761000000000000012",
        "status": "active",
        "runtime_handle": {
            "runner": "manager-supervisor",
            "kind": "supervised-process",
            "id": "docker:container123",
            "control": {"authority": "external-supervisor"},
            "observations": {
                "container_runtime": "docker",
                "container_pid": 1,
                "container_id": "container123",
            },
            "metadata": {},
        },
        "_timestamp": time.time_ns(),
        "role": "manager",
        "requests": WEFT_SPAWN_REQUESTS_QUEUE,
    }

    assert Manager._manager_record_is_live(record) is False


def test_manager_liveness_uses_supervisor_probe_before_host_pid_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        manager_runtime_mod,
        "runtime_liveness_from_registered_probe",
        lambda handle: "live",
    )
    monkeypatch.setattr(
        manager_mod,
        "handle_has_live_host_process",
        lambda handle: (_ for _ in ()).throw(
            AssertionError("supervised manager used host PID identity")
        ),
    )
    record = {
        "tid": "1761000000000013",
        "status": "active",
        "runtime_handle": {
            "runner": "manager-supervisor",
            "kind": "supervised-process",
            "id": "docker:container123",
            "control": {"authority": "external-supervisor"},
            "observations": {
                "container_runtime": "docker",
                "container_id": "container123",
                "host_processes": [{"pid": 57, "create_time": 111.0}],
            },
            "metadata": {},
        },
        "_timestamp": time.time_ns(),
        "role": "manager",
        "requests": WEFT_SPAWN_REQUESTS_QUEUE,
    }

    assert Manager._manager_record_is_live(record) is True


def test_manager_liveness_rejects_host_pid_identity_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        manager_runtime_mod,
        "inspect_host_process",
        lambda pid, create_time: HostProcessObservation("stale", "identity_mismatch"),
    )
    record = {
        "tid": "1761000000000000011",
        "status": "active",
        "runtime_handle": {
            "runner": "host",
            "kind": "process",
            "id": "1",
            "control": {"authority": "host-pid"},
            "observations": {
                "host_pids": [1],
                "host_processes": [{"pid": 1, "create_time": 111.0}],
            },
            "metadata": {},
        },
        "_timestamp": time.time_ns(),
        "role": "manager",
        "requests": WEFT_SPAWN_REQUESTS_QUEUE,
    }

    assert Manager._manager_record_liveness(record) == "stale"
    assert Manager._manager_record_is_live(record) is False


def test_manager_liveness_treats_host_pid_miss_as_unknown_inside_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        manager_runtime_mod,
        "detect_container_runtime",
        lambda: ContainerRuntimeDetection(
            runtime="docker",
            markers=("dockerenv",),
            identifier="container123",
        ),
    )
    monkeypatch.setattr(
        manager_runtime_mod,
        "inspect_host_process",
        lambda pid, create_time: HostProcessObservation("stale", "process_absent"),
    )
    record = {
        "tid": "1761000000000000011",
        "status": "active",
        "runtime_handle": {
            "runner": "host",
            "kind": "process",
            "id": "1",
            "control": {"authority": "host-pid"},
            "observations": {
                "host_pids": [1],
                "host_processes": [{"pid": 1, "create_time": 111.0}],
            },
            "metadata": {},
        },
        "_timestamp": time.time_ns(),
        "role": "manager",
        "requests": WEFT_SPAWN_REQUESTS_QUEUE,
    }

    assert Manager._manager_record_liveness(record) == "unknown"
    assert Manager._manager_record_is_live(record) is False


def test_manager_runtime_handle_uses_external_supervisor_in_container(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    monkeypatch.setattr(
        manager_mod,
        "detect_container_runtime",
        lambda: ContainerRuntimeDetection(
            runtime="docker",
            markers=("dockerenv",),
            identifier="container123",
        ),
    )

    handle = manager._manager_runtime_handle()

    assert handle.runner == "manager-supervisor"
    assert handle.kind == "supervised-process"
    assert handle.id == "docker:container123"
    assert handle.control == {"authority": "external-supervisor"}
    assert handle.observations["container_runtime"] == "docker"
    assert handle.observations["container_markers"] == ["dockerenv"]
    assert handle.observations["container_id"] == "container123"
    assert isinstance(handle.observations["container_pid"], int)
    assert not handle.scoped_host_pids()


def test_manager_unregister_registry_broker_error_is_best_effort(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    registry_queue = manager._queue(WEFT_SERVICES_REGISTRY_QUEUE)
    deleted_ids: list[int | None] = []
    written_payloads: list[str] = []

    def fail_delete(*, message_id: int | None = None) -> bool:
        deleted_ids.append(message_id)
        raise BrokerError("registry delete failed")

    def fail_write(payload: str) -> None:
        written_payloads.append(payload)
        raise BrokerError("registry write failed")

    manager._unregistered = False
    manager._registry_message_id = 456
    with monkeypatch.context() as patch:
        patch.setattr(registry_queue, "delete", fail_delete)
        patch.setattr(registry_queue, "write", fail_write)
        patch.setattr(manager, "_latest_registry_entry", lambda _queue, _tid: None)

        manager._unregister_manager()

    assert deleted_ids == [456]
    assert len(written_payloads) == 1
    assert manager._unregistered is True
    assert manager._registry_message_id is None


def test_manager_tid_state_forces_role_manager(
    broker_env: BrokerEnv, unique_tid: str
) -> None:
    db_path, make_queue = broker_env
    spec = make_manager_spec(
        unique_tid,
        f"manager.{unique_tid}.inbox",
        f"manager.{unique_tid}.ctrl_in",
        f"manager.{unique_tid}.ctrl_out",
        role="task",
    )
    manager = Manager(db_path, spec)
    try:
        mapping_queue = make_queue(task_state_queue_name(manager.tid))
        entries = [json.loads(item) for item in drain(mapping_queue)]
        relevant = [entry for entry in entries if entry.get("full") == manager.tid]
        assert relevant
        assert relevant[-1]["role"] == "manager"
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_tid_state_defaults_role_manager(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    mapping_queue = make_queue(task_state_queue_name(manager.tid))
    entries = [json.loads(item) for item in drain(mapping_queue)]
    relevant = [entry for entry in entries if entry.get("full") == manager.tid]
    assert relevant
    assert relevant[-1]["role"] == "manager"


def test_manager_cleanup_reaps_running_children(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    pytest.importorskip("psutil")
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)

    inbox_queue.write(
        json.dumps(
            {
                "name": "long-running",
                "spec": {
                    "type": "function",
                    "function_target": "tests.tasks.sample_targets:simulate_work",
                    "keyword_args": {"duration": 5.0},
                },
            }
        )
    )

    manager.process_once()
    drive_manager_until(
        manager,
        lambda: bool(manager._child_processes),
        timeout=20.0 if os.name == "nt" else 10.0,
    )

    assert manager._child_processes, "child process should be running"
    child_info = next(iter(manager._child_processes.values()))
    assert child_info.process.is_alive()

    manager.cleanup()

    assert not _process_running(child_info.process.pid)


def test_manager_cleanup_terminates_worker_descendants(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    tmp_path: Path,
) -> None:
    psutil = pytest.importorskip("psutil")
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)
    parent_script, child_script = _write_descendant_process_scripts(tmp_path)
    child_pidfile = tmp_path / "manager-cleanup-child.pid"

    inbox_queue.write(
        json.dumps(
            {
                "name": "long-running-command-with-descendant",
                "spec": {
                    "type": "command",
                    "process_target": sys.executable,
                    "args": [
                        str(parent_script),
                        str(child_script),
                        str(child_pidfile),
                    ],
                },
            }
        )
    )

    child_info: ManagedChild | None = None
    worker_pid: int | None = None
    try:
        drive_manager_until(
            manager,
            lambda: bool(manager._child_processes),
            timeout=20.0 if os.name == "nt" else 10.0,
        )

        assert manager._child_processes, "child process should be running"
        child_tid, child_info = next(iter(manager._child_processes.items()))

        worker_pid = _wait_for_pidfile(
            child_pidfile,
            timeout=20.0 if os.name == "nt" else 10.0,
        )
        assert _process_running(worker_pid), (
            f"expected worker descendant for {child_tid}"
        )

        manager.cleanup()

        deadline = time.time() + (20.0 if os.name == "nt" else 5.0)
        while time.time() < deadline:
            root_alive = _process_running(child_info.process.pid)
            worker_alive = _process_running(worker_pid)
            if not root_alive and not worker_alive:
                break
            time.sleep(0.05)

        assert not _process_running(child_info.process.pid)
        assert not _process_running(worker_pid)
    finally:
        try:
            manager.cleanup()
        finally:
            if child_info is not None:
                root_pid = child_info.process.pid
                if isinstance(root_pid, int) and _process_running(root_pid):
                    manager_mod.kill_process_tree(root_pid, timeout=2.0)
            if worker_pid is not None and _process_running(worker_pid):
                try:
                    psutil.Process(worker_pid).kill()
                except psutil.Error:
                    pass
                _wait_for_pid_exit(worker_pid, timeout=2.0)


def _spawn_sigterm_trapping_process(ready_file: Path) -> subprocess.Popen[bytes]:
    """Spawn a real process that ignores SIGTERM, signal readiness, and sleep."""

    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import signal, sys, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "open(sys.argv[1], 'w').write('ready'); "
                "time.sleep(60)"
            ),
            str(ready_file),
        ]
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if ready_file.exists():
            return process
        time.sleep(0.01)
    raise AssertionError("SIGTERM-trapping helper process never became ready")


def test_manager_terminate_children_kills_sigterm_trapping_managed_pid(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TERM-resistant managed pid dies within the cleanup deadline [IMPL.10].

    Fires the within-budget SIGKILL escalation on the managed-pids rung:
    `kill_after=False` alone leaves a SIGTERM-ignoring worker alive forever
    (plan section 13.1 item R-1).
    """

    psutil = pytest.importorskip("psutil")
    manager, _make_queue = manager_setup
    trapping = _spawn_sigterm_trapping_process(tmp_path / "trapping-ready.txt")

    class ExitedChild:
        pid = trapping.pid + 100000
        exitcode = 0

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            return None

    manager._child_processes["trapping"] = ManagedChild(
        process=cast(BaseProcess, ExitedChild()),
        ctrl_queue=None,
        persistent=False,
    )
    trapping_created = process_create_time(trapping.pid)
    assert trapping_created is not None
    monkeypatch.setattr(
        manager,
        "_managed_processes_for_child",
        lambda tid: {trapping.pid: trapping_created} if tid == "trapping" else {},
    )

    try:
        manager._terminate_children(time.monotonic() + 2.0)
        assert trapping.wait(timeout=3.0) is not None
        assert not _process_running(trapping.pid), (
            "SIGTERM-trapping managed pid survived _terminate_children: "
            "KILL escalation did not run within the deadline"
        )
    finally:
        if trapping.poll() is None:
            try:
                psutil.Process(trapping.pid).kill()
            except psutil.Error:
                pass
            trapping.wait(timeout=2.0)


def test_manager_terminate_children_kills_sigterm_trapping_descendant_tree(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The direct-child tree rung escalates to SIGKILL within budget [IMPL.10].

    A live direct child whose descendant traps SIGTERM: the tree pass must
    still remove the descendant inside the caller deadline (plan 13.1 R-1).
    """

    psutil = pytest.importorskip("psutil")
    manager, _make_queue = manager_setup
    parent_script, child_script = _write_term_trapping_descendant_scripts(tmp_path)
    pidfile = tmp_path / "trapping-descendant.pid"
    parent = subprocess.Popen(
        [sys.executable, str(parent_script), str(child_script), str(pidfile)]
    )
    worker_pid = _wait_for_pidfile(pidfile, timeout=10.0)
    assert _process_running(worker_pid)

    class PopenChild:
        pid = parent.pid
        exitcode = None

        def is_alive(self) -> bool:
            return parent.poll() is None

        def join(self, timeout: float | None = None) -> None:
            try:
                parent.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass

    manager._child_processes["tree"] = ManagedChild(
        process=cast(BaseProcess, PopenChild()),
        ctrl_queue=None,
        persistent=False,
    )
    # Every launched child carries its launch identity; the forced reap
    # signals the PID only while it verifies [MA-3], [LIVENESS.R5].
    parent_created = process_create_time(parent.pid)
    assert parent_created is not None
    manager._scheduler_residents["tree"] = {
        "host_processes": [{"pid": parent.pid, "create_time": parent_created}]
    }
    monkeypatch.setattr(manager, "_managed_processes_for_child", lambda tid: {})
    monkeypatch.setattr(manager, "_send_stop_command", lambda *a, **k: None)

    try:
        manager._terminate_children(time.monotonic() + 2.0)

        deadline = time.time() + 3.0
        while time.time() < deadline:
            if parent.poll() is not None and not _process_running(worker_pid):
                break
            time.sleep(0.05)
        assert parent.poll() is not None
        assert not _process_running(worker_pid), (
            "SIGTERM-trapping descendant survived the direct-child tree rung"
        )
    finally:
        manager._scheduler_residents.pop("tree", None)
        for pid in (worker_pid,):
            if _process_running(pid):
                try:
                    psutil.Process(pid).kill()
                except psutil.Error:
                    pass
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=2.0)


def test_manager_cleanup_terminates_reaped_child_managed_pids(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class FakeProcess:
        pid = 424242
        exitcode = 0

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            return None

    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=None,
        persistent=False,
    )
    managed_created = 1_700_000_003.0
    monkeypatch.setattr(
        manager,
        "_managed_processes_for_child",
        lambda tid: {515151: managed_created} if tid == "child" else {},
    )

    terminated: list[tuple[int, float | None, float, bool]] = []

    def _record_terminate(
        pid: int,
        create_time: float | None,
        *,
        kill: bool,
        timeout: float = 0.5,
    ) -> bool:
        terminated.append((pid, create_time, timeout, kill))
        return True

    monkeypatch.setattr(
        manager_mod, "terminate_verified_process_tree", _record_terminate
    )

    cleanup_budget = 5.0 if os.name == "nt" else 1.0
    deadline = time.monotonic() + cleanup_budget
    manager._terminate_children(deadline)

    assert manager._child_processes == {}
    assert len(terminated) == 1
    # The recorded creation time reaches the verified helper [MA-3], [CC-3.2].
    assert terminated[0][:2] == (515151, managed_created)
    # Split budget: TERM wait consumes at most half the remaining deadline so
    # the helper's SIGKILL reap wait fits inside the same budget.
    assert 0.0 < terminated[0][2] <= cleanup_budget / 2.0
    assert terminated[0][3] is False


def test_manager_cleanup_retains_live_managed_pid_after_wrapper_exit(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed survivors remain diagnosable after their wrapper exits [IMPL.10]."""

    manager, _make_queue = manager_setup

    class ExitedProcess:
        pid = 424242
        exitcode = 0

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            return None

    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, ExitedProcess()),
        ctrl_queue=None,
        persistent=False,
    )
    monkeypatch.setattr(
        manager,
        "_managed_processes_for_child",
        lambda tid: {515151: None} if tid == "child" else {},
    )
    monkeypatch.setattr(manager_mod, "pid_is_live", lambda pid: pid == 515151)
    monkeypatch.setattr(
        manager_mod,
        "terminate_process_tree",
        lambda *args, **kwargs: set(),
    )

    manager._terminate_children(time.monotonic())

    assert manager._child_processes == {}
    assert manager._last_child_cleanup_survivors == (
        {
            "tid": "child",
            "pid": 424242,
            "managed_pids": [515151],
            "surviving_managed_pids": [515151],
            "kill_issued": False,
        },
    )


def test_manager_child_termination_uses_one_deadline_for_multiple_children(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    clock = {"now": 100.0}
    join_timeouts: list[float] = []

    class StubbornProcess(FakeLaunchProcess):
        def join(self, timeout: float | None = None) -> None:
            allocated = float(timeout or 0.0)
            join_timeouts.append(allocated)
            clock["now"] += allocated

    for index in range(3):
        manager._child_processes[f"child-{index}"] = ManagedChild(
            process=cast(BaseProcess, StubbornProcess(pid=424240 + index, alive=True)),
            ctrl_queue=None,
            persistent=False,
        )

    monkeypatch.setattr(manager_mod, "pid_is_live", lambda _pid: True)
    monkeypatch.setattr(manager, "_managed_processes_for_child", lambda _tid: {})
    monkeypatch.setattr(manager_mod, "terminate_process_tree", lambda *a, **k: set())
    real_time = manager_mod.time

    class FakeTimeModule:
        def monotonic(self) -> float:
            return clock["now"]

        def sleep(self, seconds: float) -> None:
            clock["now"] += seconds

        def __getattr__(self, name: str) -> object:
            return getattr(real_time, name)

    fake_time = FakeTimeModule()
    monkeypatch.setattr(manager_mod, "time", fake_time)
    monkeypatch.setattr(base_task_mod, "time", fake_time)

    def advance_sentinel_wait(timeout: float) -> bool:
        clock["now"] += timeout
        return False

    monkeypatch.setattr(
        manager._child_sentinel_adapter,
        "wait",
        advance_sentinel_wait,
    )

    deadline = clock["now"] + 0.08
    manager._terminate_children(deadline)

    assert clock["now"] <= deadline
    assert manager._child_processes == {}
    assert join_timeouts
    assert sum(join_timeouts) <= 0.12


def test_manager_stop_command_drains_nonpersistent_children(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    pytest.importorskip("psutil")
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    ctrl_in_queue = make_queue(manager._queue_names["ctrl_in"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)

    inbox_queue.write(
        json.dumps(
            {
                "name": "long-running",
                "spec": {
                    "type": "function",
                    "function_target": "tests.tasks.sample_targets:simulate_work",
                    "keyword_args": {"duration": 5.0},
                },
            }
        )
    )

    start = time.time()
    while not manager._child_processes and time.time() - start < 5.0:
        manager.process_once()
        time.sleep(0.05)

    assert manager._child_processes, "child process should be running"
    _child_tid, child_info = next(iter(manager._child_processes.items()))
    assert child_info.process.is_alive()
    wait_for_log_event(
        manager,
        log_queue,
        lambda event: (
            event.get("tid") == _child_tid and event.get("event") == "work_started"
        ),
        timeout=30.0 if os.name == "nt" else 20.0,
    )

    ctrl_in_queue.write(encode_control_message(CONTROL_STOP))

    deadline = time.time() + 8.0
    while time.time() < deadline and not manager.should_stop:
        manager.process_once()
        time.sleep(0.05)

    assert manager.should_stop
    assert manager.taskspec.state.status == "cancelled"
    assert not _process_running(child_info.process.pid)

    events = [json.loads(item) for item in drain(log_queue)]
    assert any(event.get("event") == "control_stop" for event in events)
    assert any(event.get("event") == "manager_stop_drained" for event in events)


def _task_log_entries(log_queue: Queue) -> list[tuple[dict[str, Any], int]]:
    """Peek every task-log row with its broker message ID, consuming none."""

    return [
        (json.loads(body), int(timestamp))
        for body, timestamp in cast(
            list[tuple[str, int]],
            log_queue.peek_many(
                limit=100_000, with_timestamps=True, include_claimed=True
            )
            or [],
        )
    ]


def _summarize_task_log(entries: list[tuple[dict[str, Any], int]]) -> str:
    """Render task-log rows as ``id tid event type status`` for a failure message."""

    return "; ".join(
        f"{timestamp} {payload.get('tid')} {payload.get('event')} "
        f"{payload.get('type')} {payload.get('status')}"
        for payload, timestamp in entries
    )


def _first_terminal_log_id(
    entries: list[tuple[dict[str, Any], int]], tid: str
) -> int | None:
    for payload, timestamp in entries:
        if payload.get("tid") != tid:
            continue
        if terminal_record_status(payload) is not None:
            return timestamp
    return None


def _first_event_log_id(
    entries: list[tuple[dict[str, Any], int]], tid: str, event: str
) -> int | None:
    return next(
        (
            timestamp
            for payload, timestamp in entries
            if payload.get("tid") == tid and payload.get("event") == event
        ),
        None,
    )


def test_manager_stop_drains_user_work_then_manager_leaving_services(
    broker_env: BrokerEnv,
    unique_tid: str,
    tmp_path: Path,
) -> None:
    """A system STOP drains user work, then the Manager; services run on.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 7,
    [MA-3]; docs/program-theory.md [WT-2a.13] (owner, 2026-11-04).

    Check 1: STOP goes to user work only. While the drain runs and at
    ``should_stop``, every service process this Manager launched is alive,
    and no service has a ``control_stop`` event. Fires on the mutation
    "keep phase 2" (services signalled once user work is gone).
    Check 2: the drained event follows the user task's terminal event and
    is the last event of the Manager and the user task after the STOP.
    Check 3: final cleanup detaches the services: still alive, no longer
    tracked, and dropped from ``multiprocessing.active_children()`` by the
    exit-time discard (they stay reapable until then). Fires
    on the mutation "final cleanup terminates everything still tracked".
    """

    pytest.importorskip("psutil")
    db_path, make_queue = broker_env
    _parent_script, term_trapping_script = _write_term_trapping_descendant_scripts(
        tmp_path
    )
    marker = tmp_path / "user-task-ready.pid"
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": "1",
                # The default mode deletes each task-log row it ingests, and
                # this test reads the raw log: the monitor's first cycle can
                # land between the user task's terminal record and the read.
                "WEFT_TASK_MONITOR_MODE": "report_only",
                "WEFT_LIVENESS_MONITOR_ENABLED": "0",
            }
        ),
    )
    services: dict[str, BaseProcess] = {}
    try:
        log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
        make_queue(manager._queue_names["inbox"]).write(
            json.dumps(
                {
                    "name": "term-trapping-user-work",
                    "spec": {
                        "type": "command",
                        "process_target": sys.executable,
                        "args": [str(term_trapping_script), str(marker)],
                    },
                }
            )
        )

        def ready() -> bool:
            return (
                marker.exists()
                and bool(marker.read_text(encoding="utf-8").strip())
                and any(
                    manager._child_is_supervision_only(child)
                    for child in manager._child_processes.values()
                )
                and bool(manager._user_work_children())
                and not manager._has_active_child_launches()
            )

        deadline = time.monotonic() + (60.0 if os.name == "nt" else 30.0)
        while not ready() and time.monotonic() < deadline:
            manager.process_once()
            time.sleep(0.05)
        assert ready(), (
            "readiness not reached: "
            f"marker={marker.exists()} children={sorted(manager._child_processes)}"
        )

        services = {
            tid: child.process
            for tid, child in manager._child_processes.items()
            if manager._child_is_supervision_only(child)
        }
        (user_tid,) = tuple(manager._user_work_children())
        user_process = manager._child_processes[user_tid].process

        stop_id = make_queue(manager._queue_names["ctrl_in"]).write(
            encode_control_message(CONTROL_STOP)
        )
        user_tracked_turns = 0
        deadline = time.monotonic() + 40.0
        while not manager.should_stop and time.monotonic() < deadline:
            manager.process_once()
            if user_tid in manager._child_processes:
                user_tracked_turns += 1
            for service_tid, process in services.items():
                assert _process_running(process.pid), (
                    f"service {service_tid} exited during the Manager drain"
                )
            time.sleep(0.05)
        assert manager.should_stop
        assert user_tracked_turns > 0

        # Check 1: user work stopped; services alive and never stopped.
        entries = _task_log_entries(log_queue)
        assert not _process_running(user_process.pid)
        for service_tid, process in services.items():
            assert _process_running(process.pid), (
                f"service {service_tid} not alive at should_stop"
            )
            assert _first_event_log_id(entries, service_tid, "control_stop") is None

        # Check 2: the drained event follows user work and ends the stop.
        user_terminal_id = _first_terminal_log_id(entries, user_tid)
        # This failed once on CI (ubuntu, 2026-11-12) with nothing to say why;
        # the message records what the task log held and how the wrapper exited.
        assert user_terminal_id is not None, (
            f"no terminal record for user task {user_tid} at should_stop "
            f"(wrapper exitcode={user_process.exitcode}); task log: "
            f"{_summarize_task_log(entries)}"
        )
        drained_id = _first_event_log_id(entries, manager.tid, "manager_stop_drained")
        assert drained_id is not None
        assert user_terminal_id < drained_id
        stop_ids = [
            timestamp
            for payload, timestamp in entries
            if timestamp > stop_id and payload.get("tid") in {manager.tid, user_tid}
        ]
        assert max(stop_ids) == drained_id

        # Check 3: final cleanup detaches the services, unsignalled.
        manager.cleanup()
        manager_mod._discard_live_detached_services()
        tracked = multiprocessing.active_children()
        for service_tid, process in services.items():
            assert _process_running(process.pid), (
                f"service {service_tid} not alive after Manager cleanup"
            )
            assert service_tid not in manager._child_processes
            assert process not in tracked
        entries = _task_log_entries(log_queue)
        for service_tid in services:
            assert _first_event_log_id(entries, service_tid, "control_stop") is None
    finally:
        manager.stop(join=False)
        manager.cleanup()
        for process in services.values():
            _kill_detached_service(process)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals required")
def test_manager_sigterm_drains_nonpersistent_children(
    manager_setup: tuple[Manager, Callable[[str], Queue]], tmp_path: Path
) -> None:
    pytest.importorskip("psutil")
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    ready = tmp_path / "worker-ready"
    release = tmp_path / "worker-release"

    inbox_queue.write(
        json.dumps(
            {
                "name": "long-running",
                "spec": {
                    "type": "function",
                    "function_target": (
                        "tests.tasks.sample_targets:signal_ready_and_wait_for_release"
                    ),
                    "args": [str(ready), str(release)],
                },
            }
        )
    )

    def diagnostics() -> dict[str, object]:
        return {
            "ready": ready.exists(),
            "released": release.exists(),
            "draining": manager._draining,
            "children": {
                tid: {"pid": child.process.pid, "exitcode": child.process.exitcode}
                for tid, child in manager._child_processes.items()
            },
        }

    try:
        drive_until(
            ready.exists,
            bool,
            step=manager.process_once,
            wait=manager.wait_for_activity,
            timeout=20.0,
            diagnostics=diagnostics,
        )
        child_tid, child_info = next(iter(manager._child_processes.items()))
        assert child_info.process.is_alive()
        assert not release.exists()
        manager.note_termination_signal(signal.SIGTERM)

        assert list(manager._pending_termination_sources) == [
            ("signal", signal.SIGTERM)
        ]
        assert manager._draining is False
        assert manager.should_stop is False
        assert manager.taskspec.state.status == "running"

        manager.process_once()
        assert manager._draining
        assert child_tid in manager._drain_progress
        release.touch()
        drive_until(
            lambda: manager.should_stop,
            bool,
            step=manager.process_once,
            wait=manager.wait_for_activity,
            timeout=5.0,
            diagnostics=diagnostics,
        )

        assert manager.taskspec.state.status == "cancelled"
        assert not _process_running(child_info.process.pid)
        events = [json.loads(item) for item in log_queue.peek_generator()]
        assert any(event.get("event") == "task_signal_stop" for event in events)
        assert not any(event.get("event") == "task_signal_kill" for event in events)
        assert any(
            event.get("tid") == child_tid and event.get("event") == "work_started"
            for event in events
        ), "observing readiness must preserve child lifecycle history"
    finally:
        release.touch()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals required")
def test_foreground_serve_sigterm_uses_async_drain_path(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """Foreground serve SIGTERM must not do broker work in the signal handler."""

    manager, _make_queue = manager_setup
    manager.taskspec.metadata["foreground_serve"] = True
    drain_started = False
    original_terminate_children = manager._terminate_children
    original_begin_shutdown_drain = manager._begin_shutdown_drain

    def fail_if_signal_handler_starts_drain(*args: object, **kwargs: object) -> None:
        nonlocal drain_started
        drain_started = True
        raise AssertionError("signal handler must not synchronously start draining")

    def fail_if_signal_handler_terminates_children(
        deadline: float, **_kwargs: object
    ) -> None:
        raise AssertionError("signal handler must not synchronously terminate children")

    try:
        manager._begin_shutdown_drain = fail_if_signal_handler_starts_drain  # type: ignore[method-assign]
        manager._terminate_children = fail_if_signal_handler_terminates_children  # type: ignore[method-assign]

        manager.note_termination_signal(signal.SIGTERM)

        assert drain_started is False
        assert list(manager._pending_termination_sources) == [
            ("signal", signal.SIGTERM)
        ]
        assert manager._draining is False
        assert manager.should_stop is False
        assert manager.taskspec.state.status == "running"
    finally:
        manager._terminate_children = original_terminate_children  # type: ignore[method-assign]
        manager._begin_shutdown_drain = original_begin_shutdown_drain  # type: ignore[method-assign]

    manager.process_once()

    assert manager._has_pending_termination_request() is False
    assert manager.should_stop is True
    assert manager.taskspec.state.status == "cancelled"


def test_manager_drain_timeout_force_finishes_stubborn_children(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    ctrl_queue_name = "manager.stubborn-child.ctrl_in"
    ctrl_queue = make_queue(ctrl_queue_name)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)

    class StubbornProcess:
        pid = os.getpid()
        exitcode = None

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            return None

    manager._child_processes["stubborn-child"] = ManagedChild(
        process=cast(BaseProcess, StubbornProcess()),
        ctrl_queue=ctrl_queue_name,
        persistent=False,
    )
    terminated = False

    def finish_stubborn_child(_deadline: float, **_kwargs: object) -> None:
        nonlocal terminated
        terminated = True
        manager._child_processes.clear()

    monkeypatch.setattr(manager_mod, "MANAGER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(manager, "_terminate_children", finish_stubborn_child)

    manager._begin_graceful_shutdown(message_id=None)
    manager.process_once()

    assert ctrl_queue.read_one() == encode_control_message(CONTROL_STOP)
    assert terminated is True
    assert manager.should_stop is True
    assert manager.taskspec.state.status == "cancelled"

    events = [json.loads(item) for item in drain(log_queue)]
    assert any(event.get("event") == "control_stop" for event in events)
    assert any(event.get("event") == "manager_stop_drained" for event in events)


def test_manager_stop_does_not_hold_past_window_for_stuck_launch(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Phase 1 holds for an in-flight launch only until its window expires.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-3].

    Guard. Named mutations: ending phase 1 only when launches settle
    (removing the window bound) makes STOP hold while the launch worker is
    blocked, and the test fails at its outer bound; releasing the launch at
    once (an immediate expiry that keeps the warning) fails the lower bound.
    """

    manager, make_queue = manager_setup
    window = 0.5
    monkeypatch.setattr(manager_mod, "MANAGER_SHUTDOWN_DRAIN_TIMEOUT_SECONDS", window)
    release = threading.Event()

    def blocked_launch(*_args: object, **_kwargs: object) -> FakeLaunchProcess:
        release.wait(timeout=60.0)
        return FakeLaunchProcess(pid=None, alive=False)

    monkeypatch.setattr(manager_mod, "launch_task_process", blocked_launch)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)
    try:
        payload = make_child_spec()
        payload["name"] = "stuck-launch"
        launch_id = make_queue(manager._queue_names["inbox"]).write(json.dumps(payload))
        drive_manager_until(manager, manager._has_active_child_launches)

        stop_written = time.monotonic()
        make_queue(manager._queue_names["ctrl_in"]).write(
            encode_control_message(CONTROL_STOP)
        )
        caplog.set_level(logging.WARNING, logger="weft.core.manager")
        outer_bound = time.monotonic() + 6 * window + 5.0
        while not manager.should_stop and time.monotonic() < outer_bound:
            manager.process_once()
            manager.wait_for_activity(0.05)
        released_after = time.monotonic() - stop_written

        assert manager.should_stop
        # Lower bound: the hold lasts the phase-1 window; the drain began
        # after the STOP was written, so release cannot precede the window.
        assert released_after >= window
        assert not release.is_set()
        assert manager._has_active_child_launches()
        events = [json.loads(item) for item in drain(log_queue)]
        assert any(event.get("event") == "manager_stop_drained" for event in events)
        assert any(
            "unsettled child launch" in record.getMessage()
            and str(launch_id) in record.getMessage()
            for record in caplog.records
        )
    finally:
        release.set()


def _drain_snapshot_payload(
    tid: str,
    *,
    pid: int | None = None,
    created: float | None = None,
    terminal: bool = False,
    runtime_class: str | None = None,
    role: str | None = None,
    resolvable: bool = True,
    residents: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build a task-owned snapshot row in the shape BaseTask publishes [OBS.6]."""

    processes = [{"pid": pid, "create_time": created}] if pid is not None else []
    payload: dict[str, object] = {
        "short": tid[-10:],
        "full": tid,
        "runner": "host",
        "runtime_handle": {
            "runner": "host",
            "kind": "process",
            "id": str(pid or 0),
            "control": {"authority": "host-pid"},
            "observations": {
                "host_pids": [pid] if pid is not None else [],
                "host_processes": processes,
            },
            "metadata": {},
        },
        "terminal": terminal,
        "name": "drain-target",
        "role": role,
        "hostname": socket.gethostname(),
        "projection": {
            "version": 1,
            "status": "cancelled" if terminal else "running",
            "event": "control_stop" if terminal else "work_started",
            "metadata": (
                {INTERNAL_RUNTIME_TASK_CLASS_KEY: runtime_class}
                if runtime_class is not None
                else {}
            ),
        },
        "observation": (
            {
                "version": 1,
                "mode": "one_shot",
                "stream_output": False,
                "routes": {
                    "inbox": f"T{tid}.inbox",
                    "outbox": f"T{tid}.outbox",
                    "ctrl_in": f"T{tid}.ctrl_in",
                    "ctrl_out": f"T{tid}.ctrl_out",
                    "pipeline_status": None,
                },
            }
            if resolvable
            else None
        ),
        "host_processes": processes,
    }
    if residents is not None:
        payload["scheduler_frontiers"] = {"residents": residents}
    return payload


def _remove_drain_snapshots(
    make_queue: Callable[[str], Queue], tids: Iterable[str]
) -> None:
    """Remove fabricated snapshot rows so harness cleanup does not stop them."""

    for tid in tids:
        make_queue(task_state_queue_name(tid)).delete()


def test_manager_stop_skips_terminal_and_internal_adopted_snapshots(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """System STOP coverage reads task-owned snapshots at the real seam [MA-3].

    Members: a live uncovered user task, a pipeline stage, and a resident of
    another live Manager's checkpoint. Excluded: a terminal snapshot, an
    internal service, and a snapshot without a resolvable control route.
    The covered resident and the uncovered task share one verified,
    same-host, ``host-pid`` identity shape; only the uncovered task may be
    escalated. Named mutation: dropping the covered-member exclusion from
    the escalation predicate fails the covered resident's assertion.
    """

    manager, make_queue = manager_setup
    base = time.time_ns()
    uncovered, stage, covered, terminal, service, unresolved, peer = (
        str(base + offset * 4096) for offset in range(1, 8)
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
    )
    try:
        created = process_create_time(worker.pid)
        assert created is not None
        own_created = process_create_time(os.getpid())
        rows = {
            uncovered: _drain_snapshot_payload(
                uncovered, pid=worker.pid, created=created
            ),
            stage: _drain_snapshot_payload(
                stage, runtime_class=INTERNAL_RUNTIME_TASK_CLASS_PIPELINE
            ),
            covered: _drain_snapshot_payload(covered, pid=worker.pid, created=created),
            terminal: _drain_snapshot_payload(terminal, terminal=True),
            service: _drain_snapshot_payload(
                service, runtime_class=INTERNAL_RUNTIME_TASK_CLASS_TASK_MONITOR
            ),
            unresolved: _drain_snapshot_payload(unresolved, resolvable=False),
            peer: _drain_snapshot_payload(
                peer,
                pid=os.getpid(),
                created=own_created,
                role="manager",
                residents={covered: {}},
            ),
        }
        for tid, payload in rows.items():
            make_queue(task_state_queue_name(tid)).write(json.dumps(payload))
        for tid in (uncovered, stage, terminal, service, unresolved):
            manager._scheduler_residents[tid] = {}

        targets = manager._collect_drain_stop_targets()

        assert set(targets) == {uncovered, stage, covered}
        assert targets[uncovered].ctrl_in == f"T{uncovered}.ctrl_in"
        assert targets[uncovered].escalate is True
        assert targets[covered].escalate is False
        assert targets[covered].identity == targets[uncovered].identity
        assert covered not in manager._scheduler_residents
        assert targets[stage].escalate is False
    finally:
        manager._scheduler_residents.clear()
        _remove_drain_snapshots(
            make_queue,
            (uncovered, stage, covered, terminal, service, unresolved, peer),
        )
        worker.kill()
        worker.wait(timeout=10.0)


def test_collect_drain_stop_targets_names_snapshot_only_task(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """A live user task no checkpoint lists is a STOP-drain member [MA-3].

    Membership comes from the task's own snapshot, not from this Manager's
    residents or a live peer's checkpoint; with no covering peer the target
    is escalation-eligible once its same-host identity verifies.
    """

    manager, make_queue = manager_setup
    tid = str(time.time_ns())
    own_created = process_create_time(os.getpid())
    assert own_created is not None
    make_queue(task_state_queue_name(tid)).write(
        json.dumps(_drain_snapshot_payload(tid, pid=os.getpid(), created=own_created))
    )
    try:
        assert tid not in manager._scheduler_residents
        targets = manager._collect_drain_stop_targets()
        assert tid in targets
        assert targets[tid].ctrl_in == f"T{tid}.ctrl_in"
        assert targets[tid].escalate is True
    finally:
        _remove_drain_snapshots(make_queue, (tid,))


@pytest.mark.parametrize("reused", [True, False], ids=["reused-pid", "same-process"])
def test_drain_sigterm_rung_signals_a_child_pid_only_while_its_identity_matches(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    reused: bool,
) -> None:
    """The child SIGTERM rung re-verifies the launch identity first [MA-3].

    The rung signals a tracked child by PID. Once a wrapper has exited and been
    reaped, that PID may name another process, so host SIGTERM applies only
    while the PID's ``(pid, create_time)`` still matches the identity the
    Manager recorded when it launched the child (LIVENESS.R5). A live process
    recorded with an older creation time stands in for the reused PID; the
    same-process case shows the rung still signals the child it launched.
    """

    manager, _make_queue = manager_setup
    tid = str(time.time_ns())
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = process_create_time(process.pid)
        assert created is not None
        manager._scheduler_residents[tid] = {
            "host_processes": [
                {
                    "pid": process.pid,
                    "create_time": created - 5.0 if reused else created,
                }
            ]
        }
        child = ManagedChild(
            process=cast(BaseProcess, SimpleNamespace(pid=process.pid)),
            ctrl_queue=f"T{tid}.ctrl_in",
        )
        escalation_ns = int(
            (manager_mod.MANAGER_CHILD_STOP_ESCALATION_SECONDS + 1.0) * 1_000_000_000
        )
        manager._drain_progress[tid] = manager_mod._StopProgress(
            attempted_at=time.monotonic_ns() - escalation_ns
        )

        manager._signal_children_to_stop({tid: child})

        assert manager._drain_progress[tid].term_attempted is True
        if reused:
            assert process.poll() is None, "signalled a process it never launched"
        else:
            process.wait(timeout=15.0)
    finally:
        manager._scheduler_residents.pop(tid, None)
        manager._drain_progress.pop(tid, None)
        if process.poll() is None:
            process.kill()
            process.wait(timeout=15.0)


def test_drain_sigterm_rung_reaches_a_child_this_manager_launched(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    """A real launch records the identity the child SIGTERM rung verifies [MA-3].

    The rung signals a tracked child only when its launch-time
    ``(pid, create_time)`` still matches, so a launch commit that stopped
    recording that identity would silently disable the rung. A child launched
    through the Manager's own path must still receive SIGTERM and exit.
    """

    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        ),
    )
    try:
        make_queue(manager._queue_names["inbox"]).write(
            json.dumps(
                {
                    "name": "escalation-target",
                    "spec": {
                        "type": "command",
                        "process_target": sys.executable,
                        "args": ["-c", "import time; time.sleep(60)"],
                    },
                }
            )
        )
        drive_manager_until(
            manager, lambda: bool(manager._user_work_children()), timeout=30.0
        )
        tid, child = next(iter(manager._user_work_children().items()))
        escalation_ns = int(
            (manager_mod.MANAGER_CHILD_STOP_ESCALATION_SECONDS + 1.0) * 1_000_000_000
        )
        manager._drain_progress[tid] = manager_mod._StopProgress(
            attempted_at=time.monotonic_ns() - escalation_ns
        )

        manager._signal_children_to_stop({tid: child})

        assert manager._drain_progress[tid].term_attempted is True
        child.process.join(timeout=30.0)
        assert not _process_running(child.process.pid)
    finally:
        manager.stop(join=False)
        manager.cleanup()


class _ReapedWrapperView:
    """The Manager's handle on a wrapper that another waiter reaped.

    Once ``psutil.wait_procs`` (the SIGTERM rung's wait) reaps a direct child,
    ``multiprocessing`` gets ``ECHILD``: ``is_alive()`` keeps returning True
    and ``exitcode`` stays None. ``pid`` here is the PID it remembers, now held
    by another process.
    """

    exitcode = None

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def is_alive(self) -> bool:
        return True

    def join(self, timeout: float | None = None) -> None:
        del timeout


def test_forced_reap_never_kills_a_reused_child_pid(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """The forced reap re-verifies a tracked child's launch identity [MA-3].

    At drain-window expiry and in final cleanup the Manager force-reaps a
    tracked child its process view still reports alive. That view lags once
    another waiter reaped the wrapper, so the PID may already name another
    process. Host forced reap applies only while ``(pid, create_time)``
    matches the identity recorded at launch (LIVENESS.R5); a mismatch is
    proof the launched wrapper is gone, so it is not reported as a survivor.
    """

    manager, _make_queue = manager_setup
    tid = str(time.time_ns())
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = process_create_time(victim.pid)
        assert created is not None
        manager._scheduler_residents[tid] = {
            "host_processes": [{"pid": victim.pid, "create_time": created - 5.0}]
        }
        manager._child_processes[tid] = ManagedChild(
            process=cast(BaseProcess, _ReapedWrapperView(victim.pid)),
            ctrl_queue=f"T{tid}.ctrl_in",
        )

        manager._terminate_children(time.monotonic() + 2.0, tids=(tid,))

        assert tid not in manager._child_processes
        assert victim.poll() is None, "force-reaped a process it never launched"
        assert manager._last_child_cleanup_survivors == ()
    finally:
        manager._scheduler_residents.pop(tid, None)
        manager._child_processes.pop(tid, None)
        if victim.poll() is None:
            victim.kill()
            victim.wait(timeout=15.0)


def test_forced_reap_still_kills_a_child_this_manager_launched(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    """A real launch that ignores STOP is still force-reaped [MA-3], [IMPL.10].

    The forced reap now checks the launch identity first; a child launched
    through the Manager's own path must still verify and be killed inside
    the cleanup deadline. Its STOP goes to a queue it does not read, so only
    the forced reap can end it.
    """

    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        ),
    )
    try:
        make_queue(manager._queue_names["inbox"]).write(
            json.dumps(
                {
                    "name": "forced-reap-target",
                    "spec": {
                        "type": "command",
                        "process_target": sys.executable,
                        "args": ["-c", "import time; time.sleep(60)"],
                    },
                }
            )
        )
        drive_manager_until(
            manager, lambda: bool(manager._user_work_children()), timeout=30.0
        )
        tid, child = next(iter(manager._user_work_children().items()))
        pid = child.process.pid
        child.ctrl_queue = f"T{tid}.unread"

        manager._terminate_children(time.monotonic() + 4.0, tids=(tid,))

        assert tid not in manager._child_processes
        assert not _process_running(pid)
    finally:
        manager.stop(join=False)
        manager.cleanup()


class _ExitedWrapper:
    """A tracked wrapper that has exited; only its managed processes remain."""

    pid = None
    exitcode = 0

    def is_alive(self) -> bool:
        return False

    def join(self, timeout: float | None = None) -> None:
        del timeout


def test_forced_reap_never_kills_a_managed_pid_reused_during_the_wait(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed PIDs are re-verified right before the forced reap signals [MA-3].

    The forced reap collects a child's managed processes from its task
    snapshot, waits up to half its deadline for a graceful exit, then signals
    them. A managed process can exit during that wait and its PID be reused,
    so the reap signals a PID only while the creation time recorded for it
    still matches (LIVENESS.R5). Collection is stubbed to report the identity
    as it verified before the wait; the process now holding that PID was
    created later, and must neither be signalled nor reported as a survivor.
    """

    manager, make_queue = manager_setup
    tid = str(time.time_ns())
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = process_create_time(victim.pid)
        assert created is not None
        make_queue(task_state_queue_name(tid)).write(
            json.dumps(
                _drain_snapshot_payload(tid, pid=victim.pid, created=created - 5.0)
            )
        )
        monkeypatch.setattr(
            manager_mod,
            "live_host_processes_from_handle",
            lambda handle: handle.scoped_host_processes(),
        )
        manager._child_processes[tid] = ManagedChild(
            process=cast(BaseProcess, _ExitedWrapper()),
            ctrl_queue=f"T{tid}.ctrl_in",
        )

        manager._terminate_children(time.monotonic() + 2.0, tids=(tid,))

        assert tid not in manager._child_processes
        assert victim.poll() is None, "force-reaped a reused managed PID"
        assert manager._last_child_cleanup_survivors == ()
    finally:
        manager._child_processes.pop(tid, None)
        _remove_drain_snapshots(make_queue, (tid,))
        if victim.poll() is None:
            victim.kill()
            victim.wait(timeout=15.0)


def test_forced_reap_still_kills_a_live_managed_survivor(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """A managed process that is still the one recorded is force-reaped [MA-3].

    Positive control for the re-verification: the task snapshot names a real
    live process with its real creation time, the wrapper has exited, and the
    forced reap must still kill that process inside its deadline.
    """

    manager, make_queue = manager_setup
    tid = str(time.time_ns())
    survivor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = process_create_time(survivor.pid)
        assert created is not None
        make_queue(task_state_queue_name(tid)).write(
            json.dumps(_drain_snapshot_payload(tid, pid=survivor.pid, created=created))
        )
        manager._child_processes[tid] = ManagedChild(
            process=cast(BaseProcess, _ExitedWrapper()),
            ctrl_queue=f"T{tid}.ctrl_in",
        )

        manager._terminate_children(time.monotonic() + 2.0, tids=(tid,))

        assert survivor.wait(timeout=15.0) is not None
        assert manager._last_child_cleanup_survivors == ()
    finally:
        manager._child_processes.pop(tid, None)
        _remove_drain_snapshots(make_queue, (tid,))
        if survivor.poll() is None:
            survivor.kill()
            survivor.wait(timeout=15.0)


def test_first_stop_rung_is_one_broadcast_over_pending_targets(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 1 sends its first STOP rung as one exact-name broadcast [MA-3].

    Two snapshot-only tasks with distinct routes receive one STOP envelope
    each from a single ``broadcast(queue_names=..., create_missing=True)``
    call, share one signalled timestamp, and a second signalling turn before
    the escalation window writes nothing more ([SB-BCAST-2], [SB-BCAST-4]).
    """

    manager, make_queue = manager_setup
    base = time.time_ns()
    first, second = str(base + 4096), str(base + 8192)
    for tid in (first, second):
        make_queue(task_state_queue_name(tid)).write(
            json.dumps(_drain_snapshot_payload(tid))
        )
    routes = {f"T{first}.ctrl_in", f"T{second}.ctrl_in"}
    with manager._get_connected_queue().get_connection() as broker:
        broker_type = type(broker)
    original_broadcast = broker_type.broadcast
    original_write = broker_type.write
    broadcasts: list[tuple[tuple[str, ...], bool]] = []
    writes: list[str] = []

    def forwarding_broadcast(self: Any, message: str, **kwargs: Any) -> Any:
        broadcasts.append(
            (tuple(kwargs.get("queue_names") or ()), bool(kwargs.get("create_missing")))
        )
        return original_broadcast(self, message, **kwargs)

    def forwarding_write(self: Any, queue_name: str, *args: Any, **kwargs: Any) -> Any:
        writes.append(queue_name)
        return original_write(self, queue_name, *args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(broker_type, "broadcast", forwarding_broadcast)
            patch.setattr(broker_type, "write", forwarding_write)
            manager._begin_shutdown_drain(
                message_id=None,
                reason="test",
                event=None,
                completion_event="manager_stop_drained",
            )
            assert set(manager._drain_stop_targets) == {first, second}
            assert len(broadcasts) == 1
            names, create_missing = broadcasts[0]
            assert set(names) == routes and len(names) == 2
            assert create_missing is True
            assert not routes.intersection(writes)
            stamps = {
                manager._drain_progress[tid].attempted_at for tid in (first, second)
            }
            assert len(stamps) == 1
            manager._signal_children_to_stop({})
            assert len(broadcasts) == 1
            assert not routes.intersection(writes)
        for route in routes:
            rows = make_queue(route).peek_many(limit=5)
            assert [str(row) for row in rows] == [encode_control_message(CONTROL_STOP)]
    finally:
        _remove_drain_snapshots(make_queue, (first, second))
        for route in routes:
            make_queue(route).delete()


def test_manager_stop_keeps_target_whose_identity_probe_fails(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable identity probe is unknown, never verified exit [WT-2a.13].

    Spec: docs/specifications/03-Manager_Architecture.md [MA-3]. A
    non-terminal target whose live process denies its creation-time probe
    stays a drain member, and the drain does not end. Named mutation:
    settling exit with ``pid_matches_create_time`` (False on a failed
    probe) instead of the tri-state ``inspect_host_process`` releases the
    target and ends the drain.
    """

    psutil = pytest.importorskip("psutil")
    manager, make_queue = manager_setup
    tid = str(time.time_ns() + 4096)
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = process_create_time(worker.pid)
        assert created is not None
        make_queue(task_state_queue_name(tid)).write(
            json.dumps(_drain_snapshot_payload(tid, pid=worker.pid, created=created))
        )
        manager._scheduler_residents[tid] = {}
        manager._drain_stop_targets = manager._collect_drain_stop_targets()
        assert tid in manager._drain_stop_targets
        assert manager._drain_stop_targets[tid].identity

        def denied(self: Any) -> float:
            raise psutil.AccessDenied(self.pid)

        monkeypatch.setattr(psutil.Process, "create_time", denied)
        manager._draining = True
        manager._drain_started_monotonic_ns = time.monotonic_ns()
        assert worker.poll() is None

        assert manager._drain_user_work_phase_holds() is True
        assert tid in manager._drain_stop_targets
        assert manager.should_stop is False
    finally:
        manager._drain_stop_targets.clear()
        manager._scheduler_residents.clear()
        manager._draining = False
        monkeypatch.undo()
        _remove_drain_snapshots(make_queue, [tid])
        worker.kill()
        worker.wait(timeout=10.0)


def test_manager_stop_releases_target_on_terminal_log_event(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """A target's terminal envelope in ``weft.log.tasks`` is terminal proof.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-3]. The task
    broadcasts its terminal event before its best-effort snapshot append;
    here the append never happens and the target has no host identity, so
    only the terminal event can release it. Named mutation: observing
    completion from the snapshot queue alone keeps the target until window
    expiry.
    """

    manager, make_queue = manager_setup
    tid = str(time.time_ns() + 4096)
    make_queue(task_state_queue_name(tid)).write(
        json.dumps(_drain_snapshot_payload(tid))
    )
    manager._scheduler_residents[tid] = {}
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    log_queue.write(json.dumps({"tid": "1" * 19, "event": "unrelated"}))
    manager._drain_stop_targets = manager._collect_drain_stop_targets()
    try:
        assert tid in manager._drain_stop_targets
        assert manager._drain_stop_targets[tid].identity == ()
        manager._drain_stop_target_queues()
        log_handle = manager._drain_stop_log_queue
        assert log_handle is not None
        closed: list[bool] = []
        original_close = log_handle.close

        def record_close() -> None:
            closed.append(True)
            original_close()

        log_handle.close = record_close  # type: ignore[method-assign]
        assert manager._has_pending_drain_stop_observation() is False

        log_queue.write(
            json.dumps(
                {
                    "tid": tid,
                    "event": "control_stop",
                    "status": "cancelled",
                    "type": TERMINAL_ENVELOPE_TYPE,
                    "source": "task",
                }
            )
        )
        assert manager._has_pending_drain_stop_observation() is True
        manager._settle_drain_stop_targets()

        assert tid not in manager._drain_stop_targets
        assert closed == [True]
        assert manager._drain_stop_log_queue is None
    finally:
        manager._clear_drain_stop_targets()
        manager._scheduler_residents.clear()
        _remove_drain_snapshots(make_queue, [tid])


def _terminal_envelope(tid: str) -> str:
    return json.dumps(
        {
            "tid": tid,
            "event": "control_stop",
            "status": "cancelled",
            "type": TERMINAL_ENVELOPE_TYPE,
            "source": "task",
        }
    )


def test_manager_stop_releases_target_on_terminal_event_before_collection(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """Terminal proof published before the drain began still releases a target.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-3]. The task's
    terminal broadcast succeeded and its snapshot append failed, so its
    retained snapshot is non-terminal and it has no host identity. Named
    mutation: starting the settlement cursor at the newest log row skips
    the earlier envelope and holds the target until window expiry.
    """

    manager, make_queue = manager_setup
    tid = str(time.time_ns() + 4096)
    make_queue(task_state_queue_name(tid)).write(
        json.dumps(_drain_snapshot_payload(tid))
    )
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    log_queue.write(_terminal_envelope(tid))
    log_queue.write(json.dumps({"tid": "1" * 19, "event": "unrelated"}))
    manager._scheduler_residents[tid] = {}
    manager._drain_stop_targets = manager._collect_drain_stop_targets()
    try:
        assert tid in manager._drain_stop_targets
        assert manager._drain_stop_targets[tid].identity == ()

        manager._settle_drain_stop_targets()

        assert tid not in manager._drain_stop_targets
    finally:
        manager._clear_drain_stop_targets()
        manager._scheduler_residents.clear()
        _remove_drain_snapshots(make_queue, [tid])


@pytest.mark.skipif(
    os.name == "nt" or getattr(signal, "SIGUSR1", None) is None,
    reason="SIGUSR1 not available",
)
def test_manager_sigusr1_keeps_kill_semantics(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """SIGUSR1 should stay on the immediate kill path and emit task_signal_kill."""

    pytest.importorskip("psutil")
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)

    inbox_queue.write(
        json.dumps(
            {
                "name": "long-running",
                "spec": {
                    "type": "function",
                    "function_target": "tests.tasks.sample_targets:simulate_work",
                    "keyword_args": {"duration": 5.0},
                },
            }
        )
    )

    start = time.time()
    while not manager._child_processes and time.time() - start < 5.0:
        manager.process_once()
        time.sleep(0.05)

    assert manager._child_processes, "child process should be running"
    _child_tid, child_info = next(iter(manager._child_processes.items()))

    manager.note_termination_signal(signal.SIGUSR1)
    assert list(manager._pending_termination_sources) == [("signal", signal.SIGUSR1)]

    manager.process_once()

    assert manager.should_stop is True
    assert manager.taskspec.state.status == "killed"
    assert not _process_running(child_info.process.pid)

    events = [json.loads(item) for item in drain(log_queue)]
    assert any(event.get("event") == "task_signal_kill" for event in events)


@pytest.mark.skipif(
    getattr(signal, "SIGUSR1", None) is None,
    reason="SIGUSR1 not available",
)
def test_manager_sigusr1_outranks_pending_parent_loss(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    termination_deadlines: list[float] = []

    monkeypatch.setattr(
        manager,
        "_terminate_children",
        lambda deadline: termination_deadlines.append(deadline),
    )
    manager.note_parent_loss()
    manager.note_termination_signal(signal.SIGUSR1)

    manager.process_once()

    assert termination_deadlines
    assert manager._has_pending_termination_request() is False
    assert manager.taskspec.state.status == "killed"
    assert manager._draining is False


def test_manager_parent_loss_enters_graceful_drain_with_live_children(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parent loss alone drains gracefully, never generic-cancels [IMPL.10].

    Fires the first half of plan red test 27 (plan section 13.1 item R-3):
    ``note_parent_loss()`` with a live child enters ``_begin_shutdown_drain``
    with the parent-loss reason, sends the child a STOP control command, and
    neither terminates children nor publishes a terminal manager state on
    that owner turn.
    """

    manager, make_queue = manager_setup
    live_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    class LiveChild:
        pid = live_child.pid
        exitcode = None

        def is_alive(self) -> bool:
            return live_child.poll() is None

        def join(self, timeout: float | None = None) -> None:
            try:
                live_child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass

    child_ctrl_queue = "T616161.ctrl_in"
    manager._child_processes["616161"] = ManagedChild(
        process=cast(BaseProcess, LiveChild()),
        ctrl_queue=child_ctrl_queue,
        persistent=False,
    )
    termination_deadlines: list[float] = []
    monkeypatch.setattr(
        manager,
        "_terminate_children",
        lambda deadline: termination_deadlines.append(deadline),
    )

    try:
        manager.note_parent_loss()
        manager.process_once()

        assert manager._draining is True
        assert manager._drain_reason == "Parent process exited"
        assert manager._drain_stops_children is True
        assert termination_deadlines == []
        assert "616161" in manager._child_processes
    finally:
        live_child.kill()
        live_child.wait(timeout=5.0)
    assert manager.taskspec.state.status not in {
        "completed",
        "failed",
        "timeout",
        "cancelled",
        "killed",
    }
    stop_commands = drain(make_queue(child_ctrl_queue))
    assert encode_control_message(CONTROL_STOP) in stop_commands, (
        f"child did not receive STOP during graceful drain: {stop_commands!r}"
    )


@pytest.mark.skipif(
    getattr(signal, "SIGUSR1", None) is None,
    reason="SIGUSR1 not available",
)
def test_manager_sigusr1_arriving_during_parent_snapshot_is_not_lost(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    termination_deadlines: list[float] = []

    monkeypatch.setattr(
        manager,
        "_terminate_children",
        lambda deadline: termination_deadlines.append(deadline),
    )
    manager.note_parent_loss()

    class InjectingDeque(deque[tuple[Literal["signal", "parent_loss"], int | None]]):
        injected = False

        def popleft(self) -> tuple[Literal["signal", "parent_loss"], int | None]:
            source = super().popleft()
            if not self.injected:
                self.injected = True
                manager.note_termination_signal(signal.SIGUSR1)
            return source

    manager._pending_termination_sources = InjectingDeque(
        manager._pending_termination_sources
    )

    manager.process_once()

    assert list(manager._pending_termination_sources) == [("signal", signal.SIGUSR1)]
    assert termination_deadlines == []

    manager.process_once()

    assert termination_deadlines
    assert manager._kill_requested is True
    assert manager._has_pending_termination_request() is False


def test_manager_drain_reissues_stop_for_child_added_after_stop(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    ctrl_queue_name = "manager.late-child.ctrl_in"
    ctrl_queue = make_queue(ctrl_queue_name)

    class FakeProcess:
        pid = 424245
        exitcode = None

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            return None

    manager._begin_graceful_shutdown(message_id=None)
    manager._child_processes["late-child"] = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=ctrl_queue_name,
        persistent=False,
    )

    manager.process_once()

    assert ctrl_queue.read_one() == encode_control_message(CONTROL_STOP)


def test_manager_stop_mid_handler_requeues_reserved_work_unlaunched(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    ctrl_in_queue = make_queue(manager._queue_names["ctrl_in"])
    reserved_queue = make_queue(manager._queue_names["reserved"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)

    payload = {
        "name": "queued-stop",
        "spec": {
            "type": "function",
            "function_target": "tests.tasks.sample_targets:simulate_work",
            "keyword_args": {"duration": 0.5, "result": "ok"},
        },
    }
    inbox_queue.write(json.dumps(payload))

    original_build_child_spec = manager._build_child_spec

    def inject_stop(payload: dict[str, object], timestamp: int) -> TaskSpec | None:
        child_spec = original_build_child_spec(payload, timestamp)
        ctrl_in_queue.write(encode_control_message(CONTROL_STOP))
        return child_spec

    monkeypatch.setattr(manager, "_build_child_spec", inject_stop)

    manager.process_once()

    assert manager._child_processes == {}
    assert reserved_queue.peek_one() is None
    assert inbox_queue.peek_one() is not None
    assert manager.taskspec.state.status == "cancelled"

    events = [json.loads(item) for item in drain(log_queue)]
    assert any(event.get("event") == "control_stop" for event in events)
    assert not any(event.get("event") == "task_spawned" for event in events)


def _reserve_spawn_request(
    manager: Manager, make_queue: Callable[[str], Queue]
) -> tuple[str, int, QueueMessageContext]:
    """Reserve one real spawn request exactly as delivery does [MF-6]."""
    inbox = make_queue(manager._queue_names["inbox"])
    reserved_name = manager._queue_names["reserved"]
    body = json.dumps(
        {
            "spec": {
                "type": "function",
                "function_target": "tests.tasks.sample_targets:echo_payload",
            }
        }
    )
    timestamp = inbox.write(body)
    assert inbox.move_one(reserved_name, exact_timestamp=timestamp) is not None
    context = QueueMessageContext(
        queue_name=inbox.name,
        queue=inbox,
        mode=QueueMode.RESERVE,
        timestamp=timestamp,
        reserved_queue_name=reserved_name,
    )
    return body, timestamp, context


def test_spawn_handler_checks_control_once_before_launch(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One control read guards a reserved request's launch [MA-3].

    The check runs after validation, immediately before the launch, so it
    covers everything that happened since the reservation.
    """
    manager, make_queue = manager_setup
    body, timestamp, context = _reserve_spawn_request(manager, make_queue)
    counts = count_queue_calls(
        monkeypatch, context.queue, manager._queue_names["ctrl_in"]
    )
    manager._handle_work_message(body, timestamp, context)
    control_reads = counts["reads"]
    monkeypatch.undo()

    tid = str(timestamp)
    assert control_reads == 1
    assert tid in manager._active_child_launches
    drive_until(
        lambda: (
            tid in manager._active_child_launches or tid in manager._child_processes
        ),
        lambda present: not present,
        step=manager.process_once,
        wait=manager.wait_for_activity,
        timeout=30.0,
    )


def test_stop_pending_at_reservation_releases_request_unlaunched(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """A STOP that lands after reservation still prevents the launch [MA-3]."""
    manager, make_queue = manager_setup
    body, timestamp, context = _reserve_spawn_request(manager, make_queue)
    make_queue(manager._queue_names["ctrl_in"]).write(
        encode_control_message(CONTROL_STOP)
    )

    manager._handle_work_message(body, timestamp, context)

    assert manager._active_child_launches == {}
    assert manager._child_processes == {}
    reserved = make_queue(manager._queue_names["reserved"])
    assert reserved.peek_one(exact_timestamp=timestamp) is None
    assert context.queue.peek_one(exact_timestamp=timestamp) is not None
    assert manager._draining or manager.should_stop


@pytest.mark.parametrize("active_records", [None, {}])
def test_manager_public_dispatch_steals_work_when_registry_ownership_is_unproved(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
    active_records: dict[str, dict[str, object]] | None,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    spawn_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    reserved_queue = make_queue(manager._queue_names["reserved"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(spawn_queue)
    drain(log_queue)

    payload = {
        "name": "work-steal",
        "spec": {
            "type": "function",
            "function_target": "tests.tasks.sample_targets:echo_payload",
        },
    }
    spawn_queue.write(json.dumps(payload))
    message_id = pending_timestamps(spawn_queue)[0]
    launched: list[str] = []

    def _record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        assert child_spec.tid is not None
        # The standing heartbeat launches through the internal lane; only
        # public spawn work is the subject here.
        if child_spec.name != "heartbeat-service":
            launched.append(child_spec.tid)
        return True

    monkeypatch.setattr(
        manager,
        "_read_active_manager_records",
        lambda **_kwargs: active_records,
    )
    monkeypatch.setattr(manager, "_launch_child_task", _record_launch)

    try:
        manager.process_once()
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert launched == [str(message_id)]
    assert spawn_queue.peek_one(exact_timestamp=message_id) is None
    assert reserved_queue.peek_one(exact_timestamp=message_id) is not None
    events = [json.loads(item) for item in drain(log_queue)]
    assert not any(
        str(event.get("event", "")).startswith("manager_spawn_fence")
        for event in events
    )


def test_manager_leadership_yields_when_only_public_backlog_is_pending(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    spawn_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    reserved_queue = make_queue(manager._queue_names["reserved"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(spawn_queue)
    drain(log_queue)

    payload = {
        "name": "unowned-public-backlog",
        "spec": {
            "type": "function",
            "function_target": "tests.tasks.sample_targets:echo_payload",
        },
    }
    spawn_queue.write(json.dumps(payload))
    message_id = pending_timestamps(spawn_queue)[0]
    lower_leader_tid = str(int(manager.tid) - 1)
    launched: list[str] = []

    def _record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        assert child_spec.tid is not None
        launched.append(child_spec.tid)
        return True

    monkeypatch.setattr(
        manager,
        "_read_active_manager_records",
        lambda **_kwargs: {lower_leader_tid: {"tid": lower_leader_tid}},
    )
    monkeypatch.setattr(
        manager,
        "_active_dispatch_manager_records",
        lambda **_kwargs: {lower_leader_tid: {"tid": lower_leader_tid}},
    )
    monkeypatch.setattr(manager, "_launch_child_task", _record_launch)

    try:
        yielded = manager._maybe_yield_leadership(force=True)
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert yielded is True
    assert launched == []
    assert manager.should_stop is True
    assert spawn_queue.peek_one(exact_timestamp=message_id) is not None
    assert reserved_queue.peek_one(exact_timestamp=message_id) is None
    events = [json.loads(item) for item in drain(log_queue)]
    yield_event = next(
        event for event in events if event.get("event") == "manager_leadership_yielded"
    )
    assert yield_event["leader_tid"] == lower_leader_tid


def test_manager_leadership_requeues_reserved_public_work_before_yield(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    spawn_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    reserved_queue = make_queue(manager._queue_names["reserved"])
    drain(spawn_queue)
    drain(reserved_queue)

    payload = {
        "name": "owned-public-reserved",
        "spec": {
            "type": "function",
            "function_target": "tests.tasks.sample_targets:echo_payload",
        },
    }
    spawn_queue.write(json.dumps(payload))
    message_id = pending_timestamps(spawn_queue)[0]
    moved = spawn_queue.move_one(
        reserved_queue.name,
        exact_timestamp=message_id,
        with_timestamps=True,
    )
    lower_leader_tid = str(int(manager.tid) - 1)

    monkeypatch.setattr(
        manager,
        "_read_active_manager_records",
        lambda **_kwargs: {lower_leader_tid: {"tid": lower_leader_tid}},
    )

    try:
        yielded = manager._maybe_yield_leadership(force=True)
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert moved == (json.dumps(payload), message_id)
    assert yielded is True
    assert manager.should_stop is True
    assert reserved_queue.peek_one(exact_timestamp=message_id) is None
    assert spawn_queue.peek_one(exact_timestamp=message_id) is not None


def test_manager_leadership_waits_while_child_launch_is_in_flight(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    manager._active_child_launches["pending-child"] = object()  # type: ignore[assignment]

    def fail_read_active_records(**_kwargs: object) -> dict[str, dict[str, Any]]:
        raise AssertionError("active child launch should block leadership yield check")

    monkeypatch.setattr(
        manager, "_read_active_manager_records", fail_read_active_records
    )

    yielded = manager._maybe_yield_leadership(force=True)

    assert yielded is False
    assert manager.should_stop is False


def test_manager_services_successfully_reserved_public_work(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    spawn_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    reserved_queue = make_queue(manager._queue_names["reserved"])
    drain(spawn_queue)
    drain(reserved_queue)

    payload = {
        "name": "owned-public-reserved",
        "spec": {
            "type": "function",
            "function_target": "tests.tasks.sample_targets:echo_payload",
        },
    }
    spawn_queue.write(json.dumps(payload))
    message_id = pending_timestamps(spawn_queue)[0]
    moved = spawn_queue.move_one(
        reserved_queue.name,
        exact_timestamp=message_id,
        with_timestamps=True,
    )
    launched: list[str] = []

    def _record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        assert child_spec.tid is not None
        launched.append(child_spec.tid)
        return True

    monkeypatch.setattr(manager, "_launch_child_task", _record_launch)

    try:
        manager._handle_work_message(
            json.dumps(payload),
            message_id,
            QueueMessageContext(
                queue_name=WEFT_SPAWN_REQUESTS_QUEUE,
                queue=make_queue(WEFT_SPAWN_REQUESTS_QUEUE),
                mode=QueueMode.RESERVE,
                timestamp=message_id,
                reserved_queue_name=reserved_queue.name,
            ),
        )
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert moved == (json.dumps(payload), message_id)
    assert launched == [str(message_id)]
    assert reserved_queue.peek_one(exact_timestamp=message_id) is not None


_INACTIVE_QUEUE_SPAWN_PAYLOAD: dict[str, Any] = {
    "name": "inactive-public-queue",
    "spec": {
        "type": "function",
        "function_target": "tests.tasks.sample_targets:echo_payload",
    },
}


class _WatcherClock:
    """Module-owned clock seam for the watcher's broad-discovery cadence.

    Replaces the ``time`` binding of ``weft.core.tasks.multiqueue_watcher``
    (its only use is ``time.monotonic``) with a clock that runs at the real
    rate plus a test-controlled offset, so wait deadlines still expire while
    discovery can be held not due or made due (testing-patterns Pattern 12).
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._offset = 0.0
        monkeypatch.setattr(multiqueue_watcher_module, "time", self)

    def monotonic(self) -> float:
        return time.monotonic() + self._offset

    def hold_discovery_not_due(self) -> None:
        self._offset -= 3600.0

    def make_discovery_due(self) -> None:
        self._offset += 3600.0 + TASK_INACTIVE_QUEUE_DISCOVERY_INTERVAL_SECONDS


def _discovery_manager(
    db_path: BrokerTarget,
    tid: str,
    make_queue: Callable[[str], Queue],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Manager, Queue, Queue, list[str]]:
    """Return a leader Manager whose child launches are recorded, not run."""

    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(tid), config=config)
    spawn_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    reserved_queue = make_queue(manager._queue_names["reserved"])
    drain(spawn_queue)
    launched: list[str] = []

    def _record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        assert child_spec.tid is not None
        # The standing heartbeat launches through the internal lane; only
        # public spawn work is the subject here.
        if child_spec.name != "heartbeat-service":
            launched.append(child_spec.tid)
        return True

    monkeypatch.setattr(manager, "_leader_tid", lambda: manager.tid)
    monkeypatch.setattr(manager, "_launch_child_task", _record_launch)
    return manager, spawn_queue, reserved_queue, launched


def test_manager_does_not_probe_inactive_public_spawn_queue(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quiet Manager leaves a spawn request until broad discovery is due."""

    db_path, make_queue = broker_env
    clock = _WatcherClock(monkeypatch)
    manager, spawn_queue, reserved_queue, launched = _discovery_manager(
        db_path, unique_tid, make_queue, monkeypatch
    )

    try:
        manager.process_once()  # the initial broad discovery: nothing pending
        spawn_queue.write(json.dumps(_INACTIVE_QUEUE_SPAWN_PAYLOAD))
        message_id = pending_timestamps(spawn_queue)[0]
        clock.hold_discovery_not_due()

        # No activity wake and no due discovery: the turn must not claim.
        manager.process_once()
        assert launched == []
        assert spawn_queue.peek_one(exact_timestamp=message_id) is not None
        assert reserved_queue.peek_one(exact_timestamp=message_id) is None

        # The same turn claims it once discovery is due, so the decision above
        # was reached and could have claimed.
        clock.make_discovery_due()
        manager.process_once()
        assert launched == [str(message_id)]
        assert spawn_queue.peek_one(exact_timestamp=message_id) is None
        assert reserved_queue.peek_one(exact_timestamp=message_id) is not None
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_pending_precheck_activates_public_spawn_queue(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real activity wake claims a spawn request before discovery is due."""

    db_path, make_queue = broker_env
    clock = _WatcherClock(monkeypatch)
    manager, spawn_queue, reserved_queue, launched = _discovery_manager(
        db_path, unique_tid, make_queue, monkeypatch
    )

    try:
        manager.process_once()  # the initial broad discovery: nothing pending
        clock.hold_discovery_not_due()
        spawn_queue.write(json.dumps(_INACTIVE_QUEUE_SPAWN_PAYLOAD))
        message_id = pending_timestamps(spawn_queue)[0]

        drive_until(
            lambda: list(launched),
            bool,
            step=manager.process_once,
            wait=manager.wait_for_activity,
            timeout=5.0,
        )

        assert launched == [str(message_id)]
        assert spawn_queue.peek_one(exact_timestamp=message_id) is None
        assert reserved_queue.peek_one(exact_timestamp=message_id) is not None
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_idle_discovery_skips_reserved_queues(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Broad discovery never probes reserved custody queues as spawn sources."""

    db_path, _make_queue = broker_env
    clock = _WatcherClock(monkeypatch)
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    reserved_names = {
        reserved_queue
        for reserved_queue, _source_queue in manager._spawn_reserved_queue_pairs()
    }
    probed: list[str] = []
    real_probe = manager._queue_has_pending

    def recording_probe(queue: Queue) -> bool:
        probed.append(queue.name)
        return real_probe(queue)

    monkeypatch.setattr(manager, "_queue_has_pending", recording_probe)

    try:
        clock.make_discovery_due()
        manager.process_once()
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert WEFT_SPAWN_REQUESTS_QUEUE in probed  # broad discovery ran
    assert reserved_names
    assert reserved_names.isdisjoint(probed)


def test_manager_spawn_drains_require_pending_evidence(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    spawn_queue = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    reserved_queue = make_queue(manager._queue_names["reserved"])
    drain(internal_queue)
    drain(internal_reserved)
    drain(spawn_queue)
    drain(reserved_queue)
    launched: list[str] = []

    def _record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        launched.append(child_spec.name)
        return True

    def _missing_pending_hint(_queue: object) -> bool:
        return False

    monkeypatch.setattr(manager, "_queue_has_pending", _missing_pending_hint)
    monkeypatch.setattr(manager, "_launch_child_task", _record_launch)
    internal_queue.write(
        json.dumps(
            {
                "name": "internal-first",
                "spec": {
                    "type": "function",
                    "function_target": "tests.tasks.sample_targets:echo_payload",
                },
            }
        )
    )
    for index in range(5):
        spawn_queue.write(
            json.dumps(
                {
                    "name": f"public-{index}",
                    "spec": {
                        "type": "function",
                        "function_target": "tests.tasks.sample_targets:echo_payload",
                    },
                }
            )
        )

    try:
        manager.process_once()
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert launched == []
    assert internal_queue.peek_one() is not None
    assert internal_reserved.peek_one() is None
    assert spawn_queue.peek_one() is not None
    assert reserved_queue.peek_one() is None


def test_manager_cleanup_clears_own_internal_reserved_even_without_cleanup_on_exit(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    drain(internal_reserved)
    internal_reserved.write("stale-internal-spawn")

    cleaned = False
    try:
        manager.stop(join=False)
        manager.cleanup()
        cleaned = True
    finally:
        if not cleaned:
            manager.stop(join=False)
            manager.cleanup()

    assert internal_reserved.peek_one() is None


def test_manager_deletes_stale_internal_reserved_for_inactive_manager(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    stale_tid = str(int(unique_tid) - 100)
    active_tid = str(int(unique_tid) + 100)
    stale_reserved = make_queue(f"T{stale_tid}.internal_reserved")
    active_reserved = make_queue(f"T{active_tid}.internal_reserved")
    own_reserved = make_queue(manager._queue_names["internal_reserved"])
    drain(stale_reserved)
    drain(active_reserved)
    drain(own_reserved)
    stale_reserved.write("stale")
    active_reserved.write("active")
    own_reserved.write("own")
    manager._manager_registry_snapshot = {
        active_tid: {"tid": active_tid, "status": SERVICE_STATUS_ACTIVE},
    }
    monkeypatch.setattr(
        manager,
        "_read_active_manager_records",
        lambda **_kwargs: {
            manager.tid: {"tid": manager.tid},
            active_tid: {"tid": active_tid},
        },
    )

    try:
        manager._cleanup_stale_internal_reserved_queues(force=True)
        assert stale_reserved.peek_one() is None
        assert active_reserved.peek_one() == "active"
        assert own_reserved.peek_one() == "own"
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_keeps_internal_reserved_when_manager_liveness_unknown(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    stale_tid = str(int(unique_tid) - 100)
    stale_reserved = make_queue(f"T{stale_tid}.internal_reserved")
    drain(stale_reserved)
    stale_reserved.write("unknown")
    monkeypatch.setattr(
        manager,
        "_read_active_manager_records",
        lambda **_kwargs: None,
    )

    try:
        manager._cleanup_stale_internal_reserved_queues(force=True)
        assert stale_reserved.peek_one() == "unknown"
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_preserves_draining_peer_internal_reserved_and_marks_draining_diagnostic_ineligible(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    """A live draining Manager keeps its .internal_reserved queue and is never dispatch_eligible ([WT-2a.7], [MA-1.4])."""
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    draining_tid = str(int(unique_tid) - 200)
    stale_tid = str(int(unique_tid) - 300)
    draining_reserved = make_queue(f"T{draining_tid}.internal_reserved")
    stale_reserved = make_queue(f"T{stale_tid}.internal_reserved")
    drain(draining_reserved)
    drain(stale_reserved)
    draining_reserved.write("draining-internal")
    stale_reserved.write("stale-internal")

    ctx = manager._manager_context()
    registry = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    drain(registry)
    manager._register_manager()
    registry.write(
        json.dumps(
            service_convergence_mod.build_manager_service_payload(
                context=ctx,
                tid=draining_tid,
                status="draining",
                name="manager",
                queues={
                    "ctrl_in": f"T{draining_tid}.ctrl_in",
                    "ctrl_out": f"T{draining_tid}.ctrl_out",
                    "outbox": "weft.manager.outbox",
                    "requests": WEFT_SPAWN_REQUESTS_QUEUE,
                },
                runtime_handle=_host_runtime_handle(os.getpid()),
            )
        )
    )

    try:
        manager._cleanup_stale_internal_reserved_queues(force=True)
        assert draining_reserved.peek_one() == "draining-internal"
        assert stale_reserved.peek_one() is None

        diagnostics = {
            str(row["tid"]): row
            for row in manager_runtime_mod.manager_diagnostic_records(ctx)
        }
        assert diagnostics[draining_tid]["status"] == "draining"
        assert diagnostics[draining_tid]["dispatch_eligible"] is False
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_manager_service_convergence_advances_without_dispatch_ownership(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=config,
    )
    manager._task_monitor_enabled = True
    internal_queue = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
    internal_reserved = make_queue(manager._queue_names["internal_reserved"])
    drain(internal_queue)
    drain(internal_reserved)
    launched: list[str] = []

    def _record_launch(child_spec: TaskSpec, *_args: object, **_kwargs: object) -> bool:
        service_key = child_spec.metadata.get(INTERNAL_SERVICE_KEY_METADATA_KEY)
        assert isinstance(service_key, str)
        state = manager._service_state(service_key)
        state.active_tid = child_spec.tid
        state.spawn_pending = False
        state.launched_once = True
        launched.append(service_key)
        return True

    monkeypatch.setattr(
        manager,
        "_evaluate_dispatch_ownership",
        lambda: (_ for _ in ()).throw(
            AssertionError("service convergence must not require dispatch ownership")
        ),
    )
    monkeypatch.setattr(manager, "_launch_child_task", _record_launch)

    try:
        manager._run_managed_service_convergence(force=True)
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert INTERNAL_SERVICE_KEY_HEARTBEAT in launched
    assert INTERNAL_SERVICE_KEY_TASK_MONITOR in launched
    assert internal_queue.peek_one() is None
    assert internal_reserved.peek_one() is None


def test_manager_self_registry_record_is_live_without_external_liveness_probe(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env
    config = load_config(
        {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
    )
    manager = Manager(db_path, make_manager_spec(unique_tid), config=config)
    monkeypatch.setattr(
        manager_mod,
        "handle_has_live_host_process",
        lambda _handle: (_ for _ in ()).throw(
            AssertionError("self liveness must not use external probes")
        ),
    )

    try:
        active = manager._read_active_manager_records()
    finally:
        manager.stop(join=False)
        manager.cleanup()

    assert active is not None
    assert manager.tid in active


def test_manager_leadership_yield_drains_nonpersistent_children(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    ctrl_queue_name = "manager.leadership-child.ctrl_in"
    ctrl_queue = make_queue(ctrl_queue_name)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)

    class FakeProcess:
        pid = None
        exitcode = None

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            return None

        def kill(self) -> None:
            return None

    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=ctrl_queue_name,
        persistent=False,
    )

    lower_leader_tid = str(int(manager.tid) - 1)
    unregister_calls: list[str] = []

    monkeypatch.setattr(
        manager,
        "_read_active_manager_records",
        lambda **_kwargs: {lower_leader_tid: {"tid": lower_leader_tid}},
    )
    monkeypatch.setattr(
        manager,
        "_active_dispatch_manager_records",
        lambda: {lower_leader_tid: {"tid": lower_leader_tid}},
    )
    monkeypatch.setattr(
        manager,
        "_unregister_manager",
        lambda *, status="stopped": unregister_calls.append(status),
    )

    yielded = manager._maybe_yield_leadership(force=True)

    assert yielded is True
    assert manager._draining is True
    assert manager.should_stop is False
    assert unregister_calls == ["draining"]
    assert manager.taskspec.state.status == "running"

    events = [json.loads(item) for item in drain(log_queue)]
    yield_events = [
        event for event in events if event.get("event") == "manager_leadership_yielded"
    ]
    assert len(yield_events) == 1
    assert yield_events[0]["leader_tid"] == lower_leader_tid
    assert yield_events[0]["draining"] is True
    assert yield_events[0]["status"] == "running"

    manager.process_once()

    assert ctrl_queue.peek_one() is None
    assert manager.should_stop is False
    assert manager._child_processes

    manager._child_processes.clear()
    manager.process_once()

    assert manager.should_stop is True
    assert manager.taskspec.state.status == "cancelled"

    events = [json.loads(item) for item in drain(log_queue)]
    drained_events = [
        event for event in events if event.get("event") == "manager_leadership_drained"
    ]
    assert len(drained_events) == 1
    assert drained_events[0]["status"] == "cancelled"


def test_manager_leadership_yield_waits_while_persistent_children_exist(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class FakeProcess:
        pid = 424244
        exitcode = None

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            return None

    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=None,
        persistent=True,
    )

    lower_leader_tid = str(int(manager.tid) - 1)
    monkeypatch.setattr(manager, "_leader_tid", lambda: lower_leader_tid)

    yielded = manager._maybe_yield_leadership(force=True)

    assert yielded is False
    assert manager._draining is False
    assert manager.should_stop is False
    assert manager.taskspec.state.status == "running"
    manager._child_processes.clear()


def test_manager_lower_leader_blocks_active_heartbeat_with_persistent_child(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    lower_leader_tid = str(int(manager.tid) - 1)

    class FakeProcess:
        pid = 424245
        exitcode = None

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            return None

    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_leader_tid,
                runtime_handle=_host_runtime_handle(os.getpid()),
            )
        )
    )
    manager._child_processes["persistent-child"] = ManagedChild(
        process=cast(BaseProcess, FakeProcess()),
        ctrl_queue=None,
        persistent=True,
    )

    try:
        manager._refresh_manager_registration(force=True)
    finally:
        manager._child_processes.clear()

    rows = _managed_service_owner_rows(make_queue)
    own_rows = [row for row in rows if row.get("owner_tid") == manager.tid]
    assert own_rows
    assert own_rows[-1]["status"] == "draining"
    assert not any(row.get("status") == "active" for row in own_rows)

    active = manager._active_dispatch_manager_records()
    assert active is not None
    assert manager.tid not in active
    assert lower_leader_tid in active


def test_manager_leadership_ignores_noncanonical_lower_manager(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    lower_tid = str(int(manager.tid) - 1)
    payload = _manager_service_payload(
        manager,
        tid=lower_tid,
        name="custom-manager",
        runtime_handle=_host_runtime_handle(os.getpid()),
        requests="custom.requests",
        ctrl_in="custom.ctrl_in",
        ctrl_out="custom.ctrl_out",
        outbox="custom.outbox",
    )
    payload["service_key"] = "manager:custom.requests:test"
    registry_queue.write(json.dumps(payload))

    yielded = manager._maybe_yield_leadership(force=True)

    assert yielded is False
    assert manager._draining is False
    assert manager.should_stop is False
    assert manager.taskspec.state.status == "running"


def test_manager_leadership_yields_to_canonical_lower_manager(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)
    lower_tid = str(int(manager.tid) - 1)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_tid,
                runtime_handle=_host_runtime_handle(os.getpid()),
            )
        )
    )

    yielded = manager._maybe_yield_leadership(force=True)

    assert yielded is True
    assert manager.should_stop is True
    assert manager.taskspec.state.status == "cancelled"

    events = [json.loads(item) for item in drain(log_queue)]
    yield_event = next(
        event for event in events if event.get("event") == "manager_leadership_yielded"
    )
    assert yield_event["leader_tid"] == lower_tid


def test_manager_leadership_can_rescue_unreachable_host_pid_with_pong(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    lower_tid = str(int(manager.tid) - 1)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_tid,
                runtime_handle=_host_runtime_handle(987654321),
            )
        )
    )
    monkeypatch.setattr(
        manager_mod,
        "handle_has_live_host_process",
        lambda _handle: False,
    )

    assert manager._maybe_yield_leadership(force=True) is False
    pending = manager._leader_probe_pending[lower_tid]
    _write_manager_pong(
        manager,
        make_queue,
        pending,
        ctrl_in_name=f"T{lower_tid}.ctrl_in",
        ctrl_out_name=f"T{lower_tid}.ctrl_out",
    )

    yielded = manager._maybe_yield_leadership(force=True)
    assert yielded is True
    assert manager.should_stop is True


def test_active_child_launch_preserves_stored_leadership_pong_and_policy_clock(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    lower_tid = str(int(manager.tid) - 1)
    ctrl_in_name = f"T{lower_tid}.ctrl_in"
    ctrl_out_name = f"T{lower_tid}.ctrl_out"
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=lower_tid,
                runtime_handle=_host_runtime_handle(987654321),
            )
        )
    )
    monkeypatch.setattr(
        manager_mod,
        "handle_has_live_host_process",
        lambda _handle: False,
    )
    assert manager._maybe_yield_leadership(force=True) is False
    pending = manager._leader_probe_pending[lower_tid]
    _write_manager_pong(
        manager,
        make_queue,
        pending,
        ctrl_in_name=ctrl_in_name,
        ctrl_out_name=ctrl_out_name,
    )
    previous_policy_ns = time.time_ns()
    manager._last_leader_check_ns = previous_policy_ns
    manager._active_child_launches["pending-child"] = cast(Any, object())

    assert manager._maybe_yield_leadership() is False
    assert manager._leader_probe_pending[lower_tid].pong is not None
    assert manager._last_leader_check_ns == previous_policy_ns

    manager._active_child_launches.clear()
    assert manager._maybe_yield_leadership() is True
    assert lower_tid not in manager._leader_probe_pending
    assert manager._last_leader_check_ns == previous_policy_ns


def test_manager_superseded_self_record_stops_without_republishing_active(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    registry_queue.write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=manager.tid,
                status=SERVICE_STATUS_SUPERSEDED,
                runtime_handle=_host_runtime_handle(os.getpid()),
            )
        )
    )

    manager._refresh_manager_registration(force=True)

    assert manager.should_stop is True
    assert manager.taskspec.state.status == "cancelled"
    rows = _managed_service_owner_rows(make_queue)
    own_rows = [row for row in rows if row.get("owner_tid") == manager.tid]
    assert own_rows
    assert own_rows[-1]["status"] == SERVICE_STATUS_SUPERSEDED


def test_manager_superseded_self_record_drains_children_without_stopping(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup
    monkeypatch.setattr(manager, "_user_work_children", lambda: {"child-tid": object()})
    monkeypatch.setattr(
        manager,
        "_signal_children_to_stop",
        lambda: pytest.fail("superseded manager must not stop launched user work"),
    )

    manager._begin_superseded_shutdown()

    assert manager._draining is True
    assert manager._drain_stops_children is False
    assert manager.should_stop is False
    assert manager.taskspec.state.status == "running"


def test_manager_superseded_without_user_work_exits_leaving_service_running(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """A superseded Manager with only a service exits; the service runs on.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 7,
    [MA-3]; docs/program-theory.md [ALT-WT-007]. Plan
    2026-11-04-context-level-service-singletons Task 3 (a). Named mutation:
    final cleanup terminating every tracked child kills the heartbeat; not
    removing it from the ``multiprocessing`` children set leaves it listed
    in ``active_children()`` (the Windows exit-join hazard, plan section 6b).
    """

    manager, make_queue = manager_setup
    service = _start_service_stand_in()
    service_tid = "heartbeat-service"
    try:
        manager._child_processes[service_tid] = ManagedChild(
            process=service,
            ctrl_queue=f"T{service_tid}.ctrl_in",
            internal_role=INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
            service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        )

        manager._begin_superseded_shutdown()

        assert manager.should_stop is True
        assert manager._draining is False
        manager.cleanup()

        assert service.is_alive()
        manager_mod._discard_live_detached_services()
        assert service not in multiprocessing.active_children()
        assert service_tid not in manager._child_processes
        assert make_queue(f"T{service_tid}.ctrl_in").peek_one() is None
    finally:
        _kill_detached_service(service)


def test_manager_superseded_drain_waits_on_user_work_not_services(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The non-stopping drain ends when user work ends, services or not.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1] item 7,
    [MA-3]; docs/program-theory.md [ALT-WT-007]. Plan
    2026-11-04-context-level-service-singletons Task 3 (b); the CI defect of
    2026-11-04 (run 41917203345). Named mutation: finishing the drain only
    when ``_child_processes`` is empty keeps the Manager draining for as
    long as the heartbeat lives.
    """

    manager, make_queue = manager_setup
    service = _start_service_stand_in()
    service_tid = "heartbeat-service"
    user = FakeLaunchProcess(pid=None)
    monkeypatch.setattr(
        manager, "_child_terminal_proof_still_within_grace", lambda *_args: False
    )
    monkeypatch.setattr(
        manager, "_write_manager_terminal_envelope", lambda *_args, **_kw: True
    )
    try:
        manager._child_processes["user-work"] = ManagedChild(
            process=cast(BaseProcess, user),
            ctrl_queue="Tuser-work.ctrl_in",
        )
        manager._child_processes[service_tid] = ManagedChild(
            process=service,
            ctrl_queue=f"T{service_tid}.ctrl_in",
            internal_role=INTERNAL_RUNTIME_TASK_CLASS_HEARTBEAT,
            service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
        )

        manager._begin_superseded_shutdown()
        assert manager._draining is True
        assert manager._drain_stops_children is False

        manager._continue_shutdown_drain()
        assert manager.should_stop is False

        user._alive = False
        user.exitcode = 0
        # A turn drains the user child's exit sentinel before the drain step.
        manager._child_processes["user-work"].sentinel_observed_ns = time.time_ns()
        manager._continue_shutdown_drain()

        assert manager.should_stop is True
        assert manager.taskspec.state.status == "cancelled"
        assert service.is_alive()
        manager_mod._discard_live_detached_services()
        assert service not in multiprocessing.active_children()
        assert manager._child_processes == {}
        assert make_queue(f"T{service_tid}.ctrl_in").peek_one() is None
        assert make_queue("Tuser-work.ctrl_in").peek_one() is None
    finally:
        _kill_detached_service(service)


def test_manager_leadership_observes_superseded_services_row_without_spawn_probe(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    make_queue(WEFT_SERVICES_REGISTRY_QUEUE).write(
        json.dumps(
            _manager_service_payload(
                manager,
                tid=manager.tid,
                status=SERVICE_STATUS_SUPERSEDED,
                runtime_handle=_host_runtime_handle(os.getpid()),
            )
        )
    )
    monkeypatch.setattr(
        manager,
        "_has_actionable_leadership_work",
        lambda: pytest.fail("superseded registry proof must not inspect spawn work"),
    )
    monkeypatch.setattr(
        manager,
        "_internal_spawn_pending",
        lambda: pytest.fail("superseded registry proof must not inspect spawn queues"),
    )

    yielded = manager._maybe_yield_leadership(force=True)

    assert yielded is True
    assert manager.should_stop is True
    assert manager.taskspec.state.status == "cancelled"


def test_manager_active_heartbeat_race_preserves_superseded_record(  # noqa: C901 approved [TS-3.1] [RUFF-SUP-231] exception
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    registry_queue = make_queue(WEFT_SERVICES_REGISTRY_QUEUE)
    original_queue = manager._queue
    superseded_payload = json.dumps(
        _manager_service_payload(
            manager,
            tid=manager.tid,
            status=SERVICE_STATUS_SUPERSEDED,
            runtime_handle=_host_runtime_handle(os.getpid()),
        )
    )

    class InterleavingRegistryQueue:
        def __init__(self) -> None:
            self.injected = False

        def write(self, payload: str) -> int | None:
            if not self.injected:
                self.injected = True
                for raw, timestamp in list(
                    registry_queue.peek_generator(with_timestamps=True)
                ):
                    try:
                        existing = json.loads(raw)
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if (
                        isinstance(existing, dict)
                        and existing.get("owner_tid") == manager.tid
                    ):
                        registry_queue.delete(message_id=timestamp)
                registry_queue.write(superseded_payload)
            return registry_queue.write(payload)

        def peek_generator(
            self,
            *,
            with_timestamps: bool = False,
            after_timestamp: int | None = None,
            before_timestamp: int | None = None,
        ) -> Iterator[str | tuple[str, int]]:
            return registry_queue.peek_generator(
                with_timestamps=with_timestamps,
                after_timestamp=after_timestamp,
                before_timestamp=before_timestamp,
            )

        def delete(self, *args: object, **kwargs: object) -> object:
            return registry_queue.delete(*args, **kwargs)

    interleaving_queue = InterleavingRegistryQueue()

    def fake_queue(name: str, *args: object, **kwargs: object) -> object:
        if name == WEFT_SERVICES_REGISTRY_QUEUE:
            return interleaving_queue
        return original_queue(name, *args, **kwargs)

    monkeypatch.setattr(manager, "_queue", fake_queue)

    manager._refresh_manager_registration(force=True)

    rows = _managed_service_owner_rows(make_queue)
    own_rows = [row for row in rows if row.get("owner_tid") == manager.tid]
    assert [row["status"] for row in own_rows] == [SERVICE_STATUS_SUPERSEDED]
    assert manager.should_stop is True
    assert manager.taskspec.state.status == "cancelled"


def _launch_waiting_child(
    manager: Manager, make_queue: Callable[[str], Queue], tmp_path: Path
) -> tuple[str, Path]:
    """Launch one real child through the Manager's spawn inbox and await its entry.

    Return the child TID and the release path that lets the child finish.
    """

    ready = tmp_path / "waiting-child.ready"
    release = tmp_path / "waiting-child.release"
    inbox = make_queue(manager._queue_names["inbox"])
    message_id = inbox.write(
        json.dumps(
            {
                "spec": {
                    "type": "function",
                    "function_target": (
                        "tests.tasks.sample_targets:signal_ready_and_wait_for_release"
                    ),
                },
                "inbox_message": {
                    "kwargs": {
                        "ready_path": str(ready),
                        "release_path": str(release),
                    }
                },
            }
        )
    )
    tid = str(message_id)
    drive_until(
        lambda: ready.exists() and tid in manager._child_processes,
        bool,
        step=manager.process_once,
        wait=manager.wait_for_activity,
        timeout=30.0,
    )
    return tid, release


def _await_os_exit_status(process: BaseProcess) -> None:
    """Block until the OS reports a child's exit after its sentinel fired.

    Linux can make a child's sentinel ready (its files are closed) before the
    child is waitable, so for a short window ``exitcode`` is still ``None`` and
    its PID still looks live. [MA-1.6a] confirms that exit on the published
    PID-liveness recheck instead. A test whose claim starts once the exit is
    visible closes that window first with a blocking join.
    """

    process.join(timeout=30.0)
    assert process.exitcode is not None


def test_manager_turns_do_not_probe_a_live_child(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A running child costs the Manager reactor no OS probe per turn.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1.6a]. Child exit
    reaches the reactor as the child's sentinel event, so turns taken while the
    child runs neither ``waitpid`` it nor probe its host PID. The stdlib's own
    ``Process.start`` bookkeeping on launch-worker threads is not a reactor
    probe and is not counted.
    """

    manager, make_queue = manager_setup
    tid, release = _launch_waiting_child(manager, make_queue, tmp_path)
    child = manager._child_processes[tid]
    child_pid = child.process.pid
    assert isinstance(child_pid, int)
    reactor_thread = threading.get_ident()
    probes: list[str] = []
    real_waitpid = os.waitpid
    real_pid_is_live = manager_mod.pid_is_live

    def counting_waitpid(pid: int, options: int) -> tuple[int, int]:
        if pid == child_pid and threading.get_ident() == reactor_thread:
            probes.append("waitpid")
        return real_waitpid(pid, options)

    def counting_pid_is_live(pid: int | None) -> bool:
        if pid == child_pid:
            probes.append("pid_is_live")
        return real_pid_is_live(pid)

    try:
        monkeypatch.setattr(os, "waitpid", counting_waitpid)
        monkeypatch.setattr(manager_mod, "pid_is_live", counting_pid_is_live)
        # Span several host-PID recheck intervals so a throttled probe would fire.
        observe_until = time.monotonic() + 3 * MANAGER_PID_LIVENESS_RECHECK_INTERVAL
        turns = 0
        while time.monotonic() < observe_until:
            manager.process_once()
            turns += 1
            manager.wait_for_activity(MANAGER_PID_LIVENESS_RECHECK_INTERVAL / 5)
        observed = list(probes)
        monkeypatch.undo()

        assert turns >= 5
        assert observed == []
        assert manager._child_processes.get(tid) is child
        assert child.process.is_alive()
    finally:
        monkeypatch.undo()
        release.touch()
        drive_until(
            lambda: tid in manager._child_processes,
            lambda present: not present,
            step=manager.process_once,
            wait=manager.wait_for_activity,
            timeout=30.0,
        )


def test_manager_reaps_exited_child_on_its_sentinel_turn(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The turn that drains a child's exit sentinel reaps that child.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1.6a], [MA-1.8].
    With task-owned terminal proof published, exit needs no timer: the
    sentinel wakes the reactor and the next turn retires the child. Refreshing
    the reaped resident's admission evidence reads through the Manager's own
    broker connection, so that turn opens no broker.
    """

    manager, make_queue = manager_setup
    tid, release = _launch_waiting_child(manager, make_queue, tmp_path)
    adapter = manager._child_sentinel_adapter
    while adapter.wait(0):
        manager.process_once()
    assert tid in manager._child_processes
    assert tid in manager._scheduler_residents

    release.touch()
    assert adapter.wait(30.0)
    _await_os_exit_status(manager._child_processes[tid].process)
    opened: list[str] = []
    real_broker = WeftContext.broker

    def counting_broker(context: WeftContext) -> Any:
        opened.append("broker")
        return real_broker(context)

    monkeypatch.setattr(WeftContext, "broker", counting_broker)
    manager.process_once()
    monkeypatch.undo()

    assert tid not in manager._child_processes
    assert tid not in manager._scheduler_residents
    assert opened == []
    terminal = json.loads(str(make_queue(f"T{tid}.ctrl_out").peek_one()))
    assert terminal["type"] == TERMINAL_ENVELOPE_TYPE
    assert terminal["source"] == "task"
    assert terminal["status"] == "completed"


def test_reaped_wrapper_exit_proof_retires_resident_the_host_still_lists(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reap turn retires a resident on the wrapper's local exit proof.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1.6a], [MA-1.8].
    Windows keeps an exited process in the host process table, and host-PID
    liveness reads it as live, while any handle to it is open (psutil's
    Windows backend checks the process table, not only the exit code). The
    Manager's own ``Process`` object holds the reaped wrapper's handle during
    the reap, so asking the host left the resident held after the reap turn
    (Windows CI, 2026-11-09). The reap's known exit code is the wrapper's exit
    proof; only the task's other recorded processes are asked of the host.
    The double applies the Windows rule on every platform: the wrapper's PID
    reads live while the Manager's ``Process`` object for it is open.
    """

    manager, make_queue = manager_setup
    tid, release = _launch_waiting_child(manager, make_queue, tmp_path)
    wrapper = manager._child_processes[tid].process
    wrapper_pid = wrapper.pid
    adapter = manager._child_sentinel_adapter
    while adapter.wait(0):
        manager.process_once()
    assert tid in manager._scheduler_residents

    def handle_open() -> bool:
        try:
            _ = wrapper.pid
        except ValueError:  # "process object is closed"
            return False
        return True

    real_inspect = liveness_analysis_mod.inspect_host_process
    inspected: list[int] = []

    def host_with_open_handles(
        pid: int, create_time: float | None
    ) -> HostProcessObservation:
        inspected.append(pid)
        if pid == wrapper_pid and handle_open():
            return HostProcessObservation("live", "identity_match")
        return real_inspect(pid, create_time)

    monkeypatch.setattr(
        liveness_analysis_mod, "inspect_host_process", host_with_open_handles
    )
    release.touch()
    assert adapter.wait(30.0)
    _await_os_exit_status(wrapper)
    # Positive control: the ordinary host check consults the double and reads
    # the exited wrapper as live, so only the reap's exit proof can retire the
    # resident.
    assert manager._scheduler_evidence_live(tid, manager._scheduler_residents[tid])
    assert wrapper_pid in inspected
    manager.process_once()

    assert tid not in manager._child_processes
    assert tid not in manager._scheduler_residents


def test_handed_off_child_reap_reads_proof_once_and_acknowledges_nothing_again(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Reaping a cleanly exited, handed-off child costs one proof read, no ack.

    Spec: docs/specifications/03-Manager_Architecture.md [MA-1.6a], [MA-1.8].
    The task's snapshot handoff already acknowledged its reservation with
    confirmed absence, so the reap acknowledges nothing again; the one
    ctrl_out read that finds task-owned proof also settles the failsafe
    decision, and no ``wrapper_lost`` envelope is written.
    """

    manager, make_queue = manager_setup
    tid, release = _launch_waiting_child(manager, make_queue, tmp_path)
    reserved_name = manager._queue_names["reserved"]
    drive_until(
        lambda: manager._scheduler_residents.get(tid, {}),
        lambda resident: "reserved_queue" not in resident,
        step=manager.process_once,
        wait=manager.wait_for_activity,
        timeout=30.0,
    )
    reserved = make_queue(reserved_name)
    assert reserved.peek_one(exact_timestamp=int(tid)) is None
    adapter = manager._child_sentinel_adapter
    while adapter.wait(0):
        manager.process_once()
    assert tid in manager._child_processes

    release.touch()
    assert adapter.wait(30.0)
    _await_os_exit_status(manager._child_processes[tid].process)
    ctrl_out_name = f"T{tid}.ctrl_out"
    ctrl_out_calls = count_queue_calls(monkeypatch, reserved, ctrl_out_name)
    reserved_calls = count_queue_calls(monkeypatch, reserved, reserved_name)
    manager.process_once()
    monkeypatch.undo()

    assert tid not in manager._child_processes
    assert tid not in manager._scheduler_residents
    assert ctrl_out_calls["reads"] == 1
    assert reserved_calls["deletes"] == 0
    assert reserved.peek_one(exact_timestamp=int(tid)) is None
    envelopes = [
        json.loads(str(body))
        for body in make_queue(ctrl_out_name).peek_generator()
        if json.loads(str(body)).get("type") == TERMINAL_ENVELOPE_TYPE
    ]
    assert [(row["source"], row["status"]) for row in envelopes] == [
        ("task", "completed")
    ]


def test_cleanup_children_reaps_os_dead_child_without_mapping_scan(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class FakeProcess:
        pid = 424242
        exitcode = None

        def __init__(self) -> None:
            self.join_calls: list[float] = []

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            self.join_calls.append(0.0 if timeout is None else float(timeout))

    fake_process = FakeProcess()
    # The exit sentinel fired, but the Process view still reports a live child.
    manager._child_processes["child"] = ManagedChild(
        process=cast(BaseProcess, fake_process),
        ctrl_queue=None,
        persistent=False,
        sentinel_observed_ns=time.time_ns(),
    )

    monkeypatch.setattr(manager_mod, "pid_is_live", lambda pid: False)

    def _unexpected_mapping_scan(_tid: str) -> set[int]:
        raise AssertionError("normal dead-child cleanup should not scan tid mappings")

    monkeypatch.setattr(manager, "_managed_pids_for_child", _unexpected_mapping_scan)

    manager._cleanup_children()

    assert manager._child_processes == {}
    assert fake_process.join_calls == [0.0, 0.1]


def test_shutdown_cleanup_retains_exited_wrapper_until_managed_pids_exit(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class ExitedProcess:
        pid = 424242
        exitcode = 0

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            del timeout

    child = ManagedChild(
        process=cast(BaseProcess, ExitedProcess()),
        ctrl_queue=None,
        persistent=False,
        sentinel_observed_ns=time.time_ns(),
    )
    manager._child_processes["child"] = child
    managed_pid_live = [True]
    # The hold watches the managed process's exit, so it must be a real
    # process; only its reported liveness is scripted.
    managed_pid = os.getpid()
    monkeypatch.setattr(
        manager,
        "_managed_pids_for_child",
        lambda tid: {managed_pid} if tid == "child" else set(),
    )
    monkeypatch.setattr(
        manager_mod,
        "pid_is_live",
        lambda pid: pid == managed_pid and managed_pid_live[0],
    )

    assert manager._cleanup_children(retain_managed_survivors=True) is False
    assert manager._child_processes == {"child": child}

    managed_pid_live[0] = False
    assert manager._cleanup_children(retain_managed_survivors=True) is True
    assert manager._child_processes == {}


class _ShiftedClock:
    """The real ``time`` module with an adjustable wall-clock offset."""

    def __init__(self) -> None:
        self.offset_ns = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)

    def time_ns(self) -> int:
        return time.time_ns() + self.offset_ns


def test_stopping_drain_survivor_hold_publishes_no_due_clock_and_wakes_on_exit(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held wrapper's survivor wakes the drain; nothing spins meanwhile.

    The stopping drain holds an exited wrapper while a managed process its
    task snapshot names is live. Long after the wrapper's own sentinel fired,
    that hold must publish no due child clock (a zero wait timeout is a busy
    spin), and the survivor's exit must wake the reactor through the
    child-sentinel adapter rather than a polling deadline ([WT-4.3],
    [ALT-WT-002]). The Manager's wall clock is shifted, not slept.

    Spec: [MA-1.6a], [MA-3]
    """

    manager, make_queue = manager_setup
    clock = _ShiftedClock()
    monkeypatch.setattr(manager_mod, "time", clock)
    tid = str(time.time_ns())
    survivor = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
    )
    wrapper = multiprocessing.get_context("spawn").Process(target=os._exit, args=(0,))
    try:
        created = process_create_time(survivor.pid)
        assert created is not None
        make_queue(task_state_queue_name(tid)).write(
            json.dumps(_drain_snapshot_payload(tid, pid=survivor.pid, created=created))
        )
        # The task published its terminal proof; only its descendant remains.
        make_queue(f"T{tid}.ctrl_out").write(
            json.dumps(
                {
                    "type": TERMINAL_ENVELOPE_TYPE,
                    "source": "task",
                    "tid": tid,
                    "status": "cancelled",
                }
            )
        )
        wrapper.start()
        child = ManagedChild(
            wrapper,
            f"T{tid}.ctrl_in",
            ctrl_out_queue=f"T{tid}.ctrl_out",
            launched_ns=time.time_ns(),
        )
        manager._child_processes[tid] = child
        manager._register_child_sentinel(tid, child)
        manager._begin_shutdown_drain(
            message_id=None,
            reason="test",
            event=None,
            completion_event="manager_stop_drained",
        )

        assert manager._child_sentinel_adapter.wait(15.0), "wrapper exit not observed"
        _await_os_exit_status(wrapper)
        manager._drain_child_sentinel_events()
        manager._continue_shutdown_drain()
        assert manager._child_processes == {tid: child}

        clock.offset_ns = int(10 * MANAGER_PID_LIVENESS_RECHECK_INTERVAL * 1e9)
        wait_timeout = manager.next_wait_timeout()
        assert wait_timeout is not None and wait_timeout > 0, wait_timeout
        clock.offset_ns = 0

        assert survivor.stdin is not None
        survivor.stdin.close()
        assert manager._child_sentinel_adapter.wait(15.0), "survivor exit not observed"
        survivor.wait(timeout=15.0)
        manager._drain_child_sentinel_events()
        manager._continue_shutdown_drain()

        assert manager._child_processes == {}
        assert manager.should_stop is True
    finally:
        if survivor.poll() is None:
            survivor.kill()
            survivor.wait(timeout=15.0)
        wrapper.join(timeout=15.0)
        _remove_drain_snapshots(make_queue, (tid,))


def test_survivor_hold_releases_on_exit_wake_while_host_still_lists_the_pid(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fired exit source settles its survivor even if the host lags.

    Windows can signal a process handle while the system process list still
    carries the PID, and psutil reads a listed PID as running. The turn that
    the survivor's exit wake causes then sees the survivor as live. The exit
    source is one-shot and a held child publishes no deadline, so a hold that
    trusts the host reading on that turn is never woken for this child again.

    That lag cannot be produced on POSIX, where an exited child is a zombie,
    so the two host readings the hold consults report the exited survivor
    live for that one turn. The wrapper, survivor, exit source and adapter
    are real.

    Spec: [MA-1.6a], [MA-3]
    """

    manager, make_queue = manager_setup
    tid = str(time.time_ns())
    survivor = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
    )
    wrapper = multiprocessing.get_context("spawn").Process(target=os._exit, args=(0,))

    host_still_lists_survivor = [False]
    lagging_evaluations = [0]
    real_pid_is_live = manager_mod.pid_is_live
    real_managed_pids = manager._managed_pids_for_child

    def lagging_pid_is_live(pid: int | None) -> bool:
        if host_still_lists_survivor[0] and pid == survivor.pid:
            return True
        return real_pid_is_live(pid)

    def lagging_managed_pids(child_tid: str) -> set[int]:
        pids = real_managed_pids(child_tid)
        if host_still_lists_survivor[0] and child_tid == tid:
            lagging_evaluations[0] += 1
            pids = pids | {survivor.pid}
        return pids

    monkeypatch.setattr(manager_mod, "pid_is_live", lagging_pid_is_live)
    monkeypatch.setattr(manager, "_managed_pids_for_child", lagging_managed_pids)
    try:
        created = process_create_time(survivor.pid)
        assert created is not None
        make_queue(task_state_queue_name(tid)).write(
            json.dumps(_drain_snapshot_payload(tid, pid=survivor.pid, created=created))
        )
        make_queue(f"T{tid}.ctrl_out").write(
            json.dumps(
                {
                    "type": TERMINAL_ENVELOPE_TYPE,
                    "source": "task",
                    "tid": tid,
                    "status": "cancelled",
                }
            )
        )
        wrapper.start()
        child = ManagedChild(
            wrapper,
            f"T{tid}.ctrl_in",
            ctrl_out_queue=f"T{tid}.ctrl_out",
            launched_ns=time.time_ns(),
        )
        manager._child_processes[tid] = child
        manager._register_child_sentinel(tid, child)
        manager._begin_shutdown_drain(
            message_id=None,
            reason="test",
            event=None,
            completion_event="manager_stop_drained",
        )

        assert manager._child_sentinel_adapter.wait(15.0), "wrapper exit not observed"
        _await_os_exit_status(wrapper)
        manager._drain_child_sentinel_events()
        manager._continue_shutdown_drain()
        assert manager._child_processes == {tid: child}
        assert child.survivor_hold_pid == survivor.pid

        # The survivor exits and its exit source wakes the reactor. It stays
        # unreaped so its PID cannot be recycled while it is reported live.
        assert survivor.stdin is not None
        survivor.stdin.close()
        assert manager._child_sentinel_adapter.wait(15.0), "survivor exit not observed"

        # The turn that wake causes, with the host still listing the PID.
        host_still_lists_survivor[0] = True
        manager._drain_child_sentinel_events()
        manager._continue_shutdown_drain()
        assert lagging_evaluations[0] >= 1, "the lagging evaluation was not forced"

        assert manager._child_processes == {}, (
            "the survivor's exit source fired, but the wrapper is still held "
            f"for pid {child.survivor_hold_pid}; nothing is armed to wake it"
        )
        assert manager.should_stop is True
    finally:
        if survivor.poll() is None:
            survivor.kill()
        survivor.wait(timeout=15.0)
        wrapper.join(timeout=15.0)
        _remove_drain_snapshots(make_queue, (tid,))


def test_survivor_hold_does_not_credit_a_fired_exit_source_to_an_unwatched_survivor(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One survivor's fired exit source is not exit evidence for another.

    The wrapper names two managed processes. The first is watched and exits;
    no exit source can be opened for the second. The first survivor's source
    stays this TID's fired input, and the second survivor must still be held
    on every later turn until the host reports it gone.

    Spec: [MA-1.6a], [MA-3]
    """

    manager, make_queue = manager_setup
    tid = str(time.time_ns())
    survivors = [
        subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
        )
        for _ in range(2)
    ]
    # The hold watches the lowest live PID first.
    watched, unwatched = sorted(survivors, key=lambda process: process.pid)
    wrapper = multiprocessing.get_context("spawn").Process(target=os._exit, args=(0,))
    real_open = manager_mod.open_process_exit_source
    refused: list[int] = []

    def open_unless_unwatched(pid: int) -> Any:
        if pid == unwatched.pid:
            refused.append(pid)
            raise OSError("exit source unavailable")
        return real_open(pid)

    monkeypatch.setattr(manager_mod, "open_process_exit_source", open_unless_unwatched)
    try:
        payload = _drain_snapshot_payload(
            tid, pid=watched.pid, created=process_create_time(watched.pid)
        )
        # host_processes is one list shared by the row and its runtime handle.
        cast(list[dict[str, object]], payload["host_processes"]).append(
            {"pid": unwatched.pid, "create_time": process_create_time(unwatched.pid)}
        )
        handle = cast(dict[str, Any], payload["runtime_handle"])
        handle["observations"]["host_pids"].append(unwatched.pid)
        make_queue(task_state_queue_name(tid)).write(json.dumps(payload))
        make_queue(f"T{tid}.ctrl_out").write(
            json.dumps(
                {
                    "type": TERMINAL_ENVELOPE_TYPE,
                    "source": "task",
                    "tid": tid,
                    "status": "cancelled",
                }
            )
        )
        wrapper.start()
        child = ManagedChild(
            wrapper,
            f"T{tid}.ctrl_in",
            ctrl_out_queue=f"T{tid}.ctrl_out",
            launched_ns=time.time_ns(),
        )
        manager._child_processes[tid] = child
        manager._register_child_sentinel(tid, child)
        manager._begin_shutdown_drain(
            message_id=None,
            reason="test",
            event=None,
            completion_event="manager_stop_drained",
        )

        assert manager._child_sentinel_adapter.wait(15.0), "wrapper exit not observed"
        _await_os_exit_status(wrapper)
        manager._drain_child_sentinel_events()
        manager._continue_shutdown_drain()
        assert child.survivor_hold_pid == watched.pid
        assert refused == []

        assert watched.stdin is not None
        watched.stdin.close()
        assert manager._child_sentinel_adapter.wait(15.0), "survivor exit not observed"
        manager._drain_child_sentinel_events()
        manager._continue_shutdown_drain()
        assert refused == [unwatched.pid]
        assert manager._child_processes == {tid: child}
        assert child.survivor_hold_pid == unwatched.pid

        # A later turn: the first survivor's source is still the fired input.
        manager._drain_child_sentinel_events()
        manager._continue_shutdown_drain()
        assert manager._child_processes == {tid: child}
        assert child.survivor_hold_pid == unwatched.pid

        assert unwatched.stdin is not None
        unwatched.stdin.close()
        unwatched.wait(timeout=15.0)
        # Nothing watches this survivor, so its release rests on the host
        # reading, which can trail the exit (Windows).
        deadline = time.monotonic() + 15.0
        while manager_mod.pid_is_live(unwatched.pid):
            assert time.monotonic() < deadline, "host still lists the exited survivor"
            time.sleep(0.01)
        manager._continue_shutdown_drain()
        assert manager._child_processes == {}
        assert manager.should_stop is True
    finally:
        for survivor in survivors:
            if survivor.poll() is None:
                survivor.kill()
            survivor.wait(timeout=15.0)
        wrapper.join(timeout=15.0)
        _remove_drain_snapshots(make_queue, (tid,))


def test_cleanup_children_waits_for_terminal_proof_after_clean_exit(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, make_queue = manager_setup
    tid = "1777000000000000061"
    ctrl_out = f"T{tid}.ctrl_out"

    class FakeProcess:
        pid = 424245
        exitcode = 0

        def __init__(self) -> None:
            self.join_calls: list[float] = []

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            self.join_calls.append(0.0 if timeout is None else float(timeout))

    now_ns = 2_000_000_000_000
    fake_process = FakeProcess()
    child = ManagedChild(
        process=cast(BaseProcess, fake_process),
        ctrl_queue=None,
        ctrl_out_queue=ctrl_out,
        launched_ns=now_ns - 1,
        sentinel_observed_ns=now_ns,
    )
    manager._child_processes[tid] = child
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: now_ns)
    monkeypatch.setattr(manager, "_child_terminal_proof_visible", lambda *_args: False)

    manager._cleanup_children()

    assert manager._child_processes[tid] is child
    assert child.terminal_proof_missing_since_ns == now_ns
    assert fake_process.join_calls == []
    assert make_queue(ctrl_out).peek_one() is None

    later_ns = now_ns + int(
        (MANAGER_CHILD_TERMINAL_PROOF_GRACE_SECONDS + 0.1) * 1_000_000_000
    )
    monkeypatch.setattr(manager_mod.time, "time_ns", lambda: later_ns)

    manager._cleanup_children()

    assert tid not in manager._child_processes
    assert fake_process.join_calls == [0.1]
    payload = json.loads(str(make_queue(ctrl_out).read_one()))
    assert payload["status"] == "failed"
    assert payload["error"] == WRAPPER_LOST_ERROR


def test_cleanup_children_retires_due_retry_before_clean_exit_proof_grace(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Recovery replaces an expired retry with proof grace, retaining custody.

    Spec: [MA-1.6a]. The real exited wrapper and exact reservation are staged at
    the cleanup owner. Unlike the killed-wrapper retry case, an unavailable
    proof read has not started clean-exit grace before the write failure.
    """
    manager, make_queue = manager_setup
    reserved = make_queue(manager._queue_names["reserved"])
    timestamp = reserved.write(
        json.dumps(
            {
                "spec": {
                    "type": "function",
                    "function_target": "tests.tasks.sample_targets:abrupt_exit",
                }
            }
        )
    )
    tid = str(timestamp)
    ctrl_out = make_queue(f"T{tid}.ctrl_out")
    process = multiprocessing.get_context("spawn").Process(target=os._exit, args=(0,))
    now_ns = time.time_ns()
    child = ManagedChild(
        process,
        None,
        ctrl_out_queue=ctrl_out.name,
        reserved_queue=reserved.name,
        message_timestamp=timestamp,
        launched_ns=now_ns,
    )
    ready = tmp_path / "retry-recovery-child.ready"
    release = tmp_path / "retry-recovery-child.release"
    manager_clock = SimpleNamespace(
        time=time.time,
        time_ns=lambda: now_ns,
        monotonic=time.monotonic,
        perf_counter=time.perf_counter,
        sleep=time.sleep,
    )
    with manager._get_connected_queue().get_connection() as broker:
        broker_type = type(broker)
    real_peek = broker_type.peek_generator
    real_write = broker_type.write
    proof_reads_failed = 0
    failsafe_writes_failed = 0
    outage = True

    def peek(db: Any, queue: str, **kwargs: Any) -> Any:
        nonlocal proof_reads_failed
        if outage and queue == ctrl_out.name:
            proof_reads_failed += 1
            raise RuntimeError("named clean-exit terminal-proof read outage")
        return real_peek(db, queue, **kwargs)

    def write(db: Any, queue: str, body: str, **kwargs: Any) -> int:
        nonlocal failsafe_writes_failed
        if outage and queue == ctrl_out.name:
            failsafe_writes_failed += 1
            raise RuntimeError("named clean-exit failsafe write outage")
        return int(real_write(db, queue, body, **kwargs))

    monkeypatch.setattr(broker_type, "peek_generator", peek)
    monkeypatch.setattr(broker_type, "write", write)
    # Replace only Manager's clock binding; broker and process waits remain real.
    monkeypatch.setattr(manager_mod, "time", manager_clock)
    try:
        process.start()
        manager._child_processes[tid] = child
        manager._register_child_sentinel(tid, child)
        process.join(timeout=15.0)
        assert not process.is_alive()
        assert process.exitcode == 0
        observe_child_exit(manager, tid)

        assert manager._cleanup_children() is False
        assert proof_reads_failed > 0 and failsafe_writes_failed > 0
        assert child.terminal_proof_missing_since_ns == 0
        retry_after_ns = child.terminal_retry_after_ns
        assert retry_after_ns > now_ns
        assert reserved.peek_one(exact_timestamp=timestamp) is not None

        failed_operations = (proof_reads_failed, failsafe_writes_failed)
        now_ns = retry_after_ns - 1
        assert manager._cleanup_children() is False
        assert child.terminal_retry_after_ns == retry_after_ns
        assert (proof_reads_failed, failsafe_writes_failed) == failed_operations

        outage = False
        now_ns = retry_after_ns + 1
        assert manager._cleanup_children() is False
        grace_started_ns = child.terminal_proof_missing_since_ns
        assert grace_started_ns == now_ns
        timeouts = manager._manager_child_timeouts(now_ns=now_ns)
        assert timeouts and min(timeouts) > 0, timeouts
        assert max(timeouts) <= MANAGER_CHILD_TERMINAL_PROOF_GRACE_SECONDS
        assert child.terminal_retry_after_ns == 0
        assert manager._child_processes[tid] is child
        assert reserved.peek_one(exact_timestamp=timestamp) is not None
        assert ctrl_out.peek_one() is None

        now_ns += 1_000_000_000
        assert manager._cleanup_children() is False
        assert child.terminal_proof_missing_since_ns == grace_started_ns
        assert min(manager._manager_child_timeouts(now_ns=now_ns)) > 0

        inbox = make_queue(manager._queue_names["inbox"])
        witness_id = inbox.write(
            json.dumps(
                {
                    "spec": {
                        "type": "function",
                        "function_target": (
                            "tests.tasks.sample_targets:signal_ready_and_wait_for_release"
                        ),
                    },
                    "inbox_message": {
                        "kwargs": {
                            "ready_path": str(ready),
                            "release_path": str(release),
                        }
                    },
                }
            )
        )
        witness_tid = str(witness_id)
        manager.process_once()
        assert inbox.peek_one(exact_timestamp=witness_id) is None
        assert (
            reserved.peek_one(exact_timestamp=witness_id) is not None
            or witness_tid in manager._active_child_launches
            or witness_tid in manager._child_processes
        )
        drive_until(
            ready.exists,
            bool,
            step=manager.process_once,
            wait=manager.wait_for_activity,
            timeout=30.0,
        )
        release.touch()
        outbox = make_queue(f"T{witness_tid}.outbox")
        drive_until(
            outbox.peek_one,
            lambda body: body is not None,
            step=manager.process_once,
            wait=manager.wait_for_activity,
            timeout=30.0,
        )
        assert outbox.peek_one() == "done"
        assert manager._child_processes[tid] is child
        assert reserved.peek_one(exact_timestamp=timestamp) is not None
        assert ctrl_out.peek_one() is None

        now_ns = (
            grace_started_ns
            + int(MANAGER_CHILD_TERMINAL_PROOF_GRACE_SECONDS * 1_000_000_000)
            + 1
        )
        assert manager._cleanup_children() is True
        assert tid not in manager._child_processes
        assert reserved.peek_one(exact_timestamp=timestamp) is None
        terminal = json.loads(str(ctrl_out.peek_one()))
        assert terminal["source"] == "manager"
        assert terminal["error"] == WRAPPER_LOST_ERROR
        assert terminal["return_code"] == 0
    finally:
        outage = False
        release.touch()
        if process.is_alive():
            process.kill()
            process.join(timeout=10.0)
        now_ns = max(
            now_ns, child.terminal_retry_after_ns, child.terminal_proof_missing_since_ns
        ) + int((MANAGER_CHILD_TERMINAL_PROOF_GRACE_SECONDS + 1) * 1_000_000_000)
        try:
            manager._cleanup_children()
        finally:
            monkeypatch.setattr(manager_mod, "time", time)
            manager.stop(join=False)
            manager.cleanup()
            assert not process.is_alive()
            process.close()


def test_child_has_exited_trusts_live_host_pid_before_process_view(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class FakeProcess:
        pid = 424243
        exitcode = None

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            del timeout

    monkeypatch.setattr(manager_mod, "pid_is_live", lambda pid: pid == 424243)
    child = ManagedChild(
        cast(BaseProcess, FakeProcess()), None, sentinel_observed_ns=time.time_ns()
    )

    assert manager._child_has_exited(child) is False


def test_child_has_exited_allows_startup_liveness_visibility_grace(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    class FakeProcess:
        pid = 424244
        exitcode = None

        def is_alive(self) -> bool:
            return False

        def join(self, timeout: float | None = None) -> None:
            del timeout

    monkeypatch.setattr(manager_mod, "pid_is_live", lambda pid: False)

    now_ns = time.time_ns()
    child = ManagedChild(
        cast(BaseProcess, FakeProcess()),
        None,
        launched_ns=now_ns,
        sentinel_observed_ns=now_ns,
    )

    assert manager._child_has_exited(child) is False


def test_manager_autostart_templates(
    tmp_path: Path, broker_env: BrokerEnv, unique_tid: str
) -> None:
    db_path, make_queue = broker_env

    autostart_dir, template_path = write_autostart_fixture(
        tmp_path,
        task_name="simulate",
        manifest_name="watcher",
        mode="once",
        duration=0.2,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    inbox = f"manager.{unique_tid}.inbox"
    ctrl_in = f"manager.{unique_tid}.ctrl_in"
    ctrl_out = f"manager.{unique_tid}.ctrl_out"
    spec = make_manager_spec(unique_tid, inbox, ctrl_in, ctrl_out)

    manager = Manager(db_path, spec, config=config)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    try:
        drive_until(
            lambda: manager._child_processes,
            bool,
            step=manager.process_once,
            wait=manager.wait_for_activity,
            timeout=30.0,
        )
        child_info = next(iter(manager._child_processes.values()))
        assert child_info.autostart_source == str(template_path.resolve())

        events = [json.loads(item) for item in drain(log_queue)]
        assert any(
            event.get("autostart_source") == str(template_path.resolve())
            for event in events
        ), "autostart launch should be logged"
    finally:
        manager.cleanup()


def test_manager_control_drain_yields_when_peek_message_does_not_advance(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real retained control custody yields; observed emptiness clears its retry."""
    manager, make_queue = manager_setup
    ctrl_name = manager._queue_names["ctrl_in"]
    ctrl_queue = make_queue(ctrl_name)
    reply_name = f"T{int(manager.tid) + 1}.ctrl_in"
    reply_queue = make_queue(reply_name)
    stamp = int(
        ctrl_queue.write(
            encode_control_message(
                CONTROL_PING, request_id="stuck-control", reply_to=reply_name
            )
        )
    )
    real_delete = Queue.delete
    delete_attempts: list[int] = []

    def delete(queue: Queue, *args: Any, **kwargs: Any) -> Any:
        if queue.name == ctrl_name:
            delete_attempts.append(kwargs["message_id"])
            return False
        return real_delete(queue, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Queue, "delete", delete)
        manager._drain_control_queue_first()
        assert delete_attempts == [stamp]
        assert ctrl_queue.peek_one(exact_timestamp=stamp) is not None
        raw_response = reply_queue.read_one()
        assert raw_response is not None
        response = json.loads(raw_response)
        assert response["command"] == CONTROL_PING
        assert response["request_id"] == "stuck-control"
        assert manager._stalled_control_message_id == stamp
        manager._drain_control_queue_first()
        assert delete_attempts == [stamp]
        assert reply_queue.read_one() is None
        assert manager._has_pending_messages() is False
        assert manager._control_allows_child_launch() is True
        # Let the same retained row retry after its actual owner deadline.
        # After the handler deletes the row, the next empty-queue peek must
        # clear stalled state before the control drain returns.
        retry_at = manager._stalled_control_retry_after_ns
        patch.setattr(Queue, "delete", real_delete)
        patch.setattr(
            manager_mod,
            "time",
            SimpleNamespace(
                time_ns=lambda: retry_at + 1,
                time=time.time,
                monotonic=time.monotonic,
                perf_counter=time.perf_counter,
                sleep=time.sleep,
            ),
        )
        manager._drain_control_queue_first()
        assert ctrl_queue.peek_one(exact_timestamp=stamp) is None
        assert manager._stalled_control_message_id is None
        assert manager._stalled_control_retry_after_ns == 0


def test_manager_idle_shutdown(broker_env: BrokerEnv, unique_tid: str) -> None:
    db_path, _make_queue = broker_env
    inbox = f"manager.{unique_tid}.inbox"
    ctrl_in = f"manager.{unique_tid}.ctrl_in"
    ctrl_out = f"manager.{unique_tid}.ctrl_out"
    spec = make_manager_spec(
        unique_tid,
        inbox,
        ctrl_in,
        ctrl_out,
        idle_timeout=0.2,
    )
    manager = Manager(db_path, spec)
    try:
        start = time.time()
        while not manager.should_stop and time.time() - start < 2.0:
            manager.process_once()
            time.sleep(0.05)
        assert manager.should_stop is True
        assert manager.taskspec.state.status == "completed"
    finally:
        manager.cleanup()


def test_manager_control_replies_do_not_reset_idle_clock(
    broker_env: BrokerEnv, unique_tid: str
) -> None:
    """Only canonical control requests count as idle activity [MA-1.5].

    Verifies:
    - a PONG-shaped reply on the manager's own ctrl_in is consumed without
      resetting the idle clock
    - an unparseable control row is consumed without resetting it
    - a canonical control request still resets it
    """
    db_path, make_queue = broker_env
    inbox = f"manager.{unique_tid}.inbox"
    ctrl_in = f"manager.{unique_tid}.ctrl_in"
    ctrl_out = f"manager.{unique_tid}.ctrl_out"
    spec = make_manager_spec(unique_tid, inbox, ctrl_in, ctrl_out, idle_timeout=60.0)
    manager = Manager(db_path, spec)
    ctrl_queue = make_queue(ctrl_in)
    try:
        manager._last_activity_ns = 1
        ctrl_queue.write(
            json.dumps(
                {
                    "command": "PING",
                    "status": "ok",
                    "message": "PONG",
                    "tid": "1",
                    "task_status": "running",
                    "request_id": "unmatched-probe",
                }
            )
        )
        ctrl_queue.write("not-a-control-envelope")
        manager._drain_control_queue_first()

        assert ctrl_queue.peek_one() is None
        assert manager._last_activity_ns == 1

        ctrl_queue.write(
            encode_control_message(
                "STATUS", request_id="idle-status", reply_to="T1.ctrl_in"
            )
        )
        manager._drain_control_queue_first()

        assert ctrl_queue.peek_one() is None
        assert manager._last_activity_ns > 1
    finally:
        manager.cleanup()


def test_build_child_spec_propagates_unexpected_resolution_error(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, _make_queue = manager_setup

    def _unexpected_validation_error(*args: object, **kwargs: object) -> TaskSpec:
        del args, kwargs
        raise RuntimeError("unexpected resolution bug")

    monkeypatch.setattr(
        "weft.core.manager.validate_taskspec_payload",
        _unexpected_validation_error,
    )

    with pytest.raises(RuntimeError, match="unexpected resolution bug"):
        manager._build_child_spec(make_child_spec(), int(time.time_ns()))


def test_manager_idle_timeout_ignores_unrelated_broker_activity(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    inbox = f"manager.{unique_tid}.inbox"
    ctrl_in = f"manager.{unique_tid}.ctrl_in"
    ctrl_out = f"manager.{unique_tid}.ctrl_out"
    spec = make_manager_spec(
        unique_tid,
        inbox,
        ctrl_in,
        ctrl_out,
        idle_timeout=0.2,
    )
    manager = Manager(db_path, spec)
    try:
        manager._last_activity_ns = time.time_ns() - 1_000_000_000

        activity_queue = make_queue("manager.activity")
        activity_queue.write("ping")

        start = time.time()
        while not manager.should_stop and time.time() - start < 2.0:
            manager.process_once()
            time.sleep(0.05)

        assert manager.should_stop is True
    finally:
        manager.cleanup()


def test_manager_idle_pending_work_excludes_retained_reserved_custody(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    # A scoped Manager supervises no internal services; a canonical one always
    # runs the heartbeat, whose settling is not this test's subject.
    spec = make_manager_spec(
        unique_tid,
        f"manager.{unique_tid}.inbox",
        f"manager.{unique_tid}.ctrl_in",
        f"manager.{unique_tid}.ctrl_out",
        idle_timeout=0.2,
    )
    manager = Manager(
        db_path,
        spec,
        config=load_config(
            {
                "WEFT_TASK_MONITOR_ENABLED": False,
                "WEFT_LIVENESS_MONITOR_ENABLED": False,
                "WEFT_HEARTBEAT_ENABLED": False,
                "WEFT_AUTOSTART_TASKS": False,
            }
        ),
    )
    try:
        reserved_queue = make_queue(manager._queue_names["reserved"])
        reserved_queue.write(json.dumps({"taskspec": make_child_spec(size=1)}))

        assert manager._manager_owned_work_pending() is False

        manager.process_once()
        manager._update_idle_activity_from_broker(force=True)
        manager._last_activity_ns = time.time_ns() - 1_000_000_000
        manager.process_once()

        assert manager.should_stop is True, {
            "pending": manager._manager_owned_work_pending(),
            "children": manager._user_work_children(),
            "convergence": manager._managed_service_convergence_active_reasons(
                include_autostart=True
            ),
            "idle_ns": time.time_ns() - manager._last_activity_ns,
            "draining": manager._draining,
        }
    finally:
        manager.cleanup()


def test_manager_overrides_supplied_tid(
    manager_setup: tuple[Manager, Callable[[str], Queue]], unique_tid: str
) -> None:
    manager, make_queue = manager_setup
    inbox_queue = make_queue(manager._queue_names["inbox"])
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)

    supplied_tid = unique_tid
    child_spec = {
        "tid": supplied_tid,
        "name": "child-explicit",
        "version": "1.0",
        "spec": {
            "type": "function",
            "function_target": "tests.tasks.sample_targets:provide_payload",
        },
        "io": {
            "inputs": {"inbox": f"T{supplied_tid}.inbox"},
            "outputs": {"outbox": f"T{supplied_tid}.outbox"},
            "control": {
                "ctrl_in": f"T{supplied_tid}.ctrl_in",
                "ctrl_out": f"T{supplied_tid}.ctrl_out",
            },
        },
        "state": {},
        "metadata": {},
    }

    inbox_queue.write(json.dumps({"taskspec": child_spec}))
    message_id = getattr(inbox_queue, "last_ts", None)
    assert isinstance(message_id, int)

    spawn_event = wait_for_log_event(
        manager,
        log_queue,
        lambda event: event.get("event") == "task_spawned",
        timeout=8.0,
    )
    wait_for_children(manager)

    events = [spawn_event]
    events.extend(json.loads(item) for item in drain(log_queue))
    spawn_events = [e for e in events if e["event"] == "task_spawned"]
    assert spawn_events, "Expected spawn event"
    assert spawn_events[-1]["child_tid"] == str(message_id)
    assert spawn_events[-1]["child_taskspec"]["tid"] == str(message_id)
    assert isinstance(spawn_events[-1]["child_pid"], int)
    assert (
        spawn_events[-1]["child_taskspec"]["state"]["pid"]
        == (spawn_events[-1]["child_pid"])
    )


def test_manager_idle_timeout_waits_for_active_child_to_finish(
    broker_env: BrokerEnv, unique_tid: str, tmp_path: Path
) -> None:
    db_path, make_queue = broker_env
    inbox = f"manager.{unique_tid}.inbox"
    ctrl_in = f"manager.{unique_tid}.ctrl_in"
    ctrl_out = f"manager.{unique_tid}.ctrl_out"
    spec = make_manager_spec(
        unique_tid,
        inbox,
        ctrl_in,
        ctrl_out,
        idle_timeout=0.2,
    )
    manager = Manager(db_path, spec)
    try:
        release_file = tmp_path / "release-child"
        inbox_queue = make_queue(manager._queue_names["inbox"])
        log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
        drain(log_queue)
        inbox_queue.write(
            json.dumps(
                {
                    "spec": {
                        "type": "function",
                        "function_target": "tests.tasks.sample_targets:wait_for_file",
                        "args": [str(release_file)],
                        "keyword_args": {"timeout": 30.0},
                    },
                }
            )
        )

        start = time.monotonic()
        while not manager._child_processes and time.monotonic() - start < 2.0:
            manager.process_once()
            time.sleep(0.05)
        assert manager._child_processes
        child_tid = next(iter(manager._child_processes))
        wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("tid") == child_tid and event.get("event") == "work_started"
            ),
            timeout=30.0 if os.name == "nt" else 20.0,
        )

        start = time.monotonic()
        while time.monotonic() - start < 0.35:
            manager.process_once()
            time.sleep(0.05)
        if not manager._child_processes:
            events = [json.loads(item) for item in drain(log_queue)]
            pytest.fail(
                "child exited before idle-timeout assertion; "
                f"manager_should_stop={manager.should_stop!r}; "
                f"events={events!r}"
            )
        assert manager.should_stop is False
        assert manager._child_processes

        release_file.touch()
        wait_for_children(manager, timeout=20.0)
        assert not manager._user_work_children()

        start = time.time()
        while not manager.should_stop and time.time() - start < 2.0:
            manager.process_once()
            time.sleep(0.05)
        assert manager.should_stop is True
    finally:
        manager.cleanup()


def test_manager_does_not_launch_child_when_initial_inbox_seed_fails(
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, _make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(unique_tid, idle_timeout=0.0),
        config=load_config({"WEFT_MAX_MESSAGE_SIZE": 32768}),
    )
    child_tid = str(int(unique_tid) + 1)
    child = TaskSpec(
        tid=child_tid,
        name="manager-child",
        spec=SpecSection(
            type="function",
            function_target="tests.tasks.sample_targets:simulate_work",
        ),
        io=IOSection(
            inputs={"inbox": f"T{child_tid}.inbox"},
            outputs={"outbox": f"T{child_tid}.outbox"},
            control={
                "ctrl_in": f"T{child_tid}.ctrl_in",
                "ctrl_out": f"T{child_tid}.ctrl_out",
            },
        ),
        state=StateSection(),
    )

    try:
        # The real broker rejects oversized input before any launch can occur.
        launched = manager._launch_child_task(child, "x" * 32769)

        assert launched is False
        assert manager._child_processes == {}
    finally:
        manager.cleanup()


def test_manager_idle_timeout_does_not_kill_persistent_child(
    broker_env: BrokerEnv, unique_tid: str
) -> None:
    db_path, make_queue = broker_env
    inbox = f"manager.{unique_tid}.inbox"
    ctrl_in = f"manager.{unique_tid}.ctrl_in"
    ctrl_out = f"manager.{unique_tid}.ctrl_out"
    spec = make_manager_spec(
        unique_tid,
        inbox,
        ctrl_in,
        ctrl_out,
        idle_timeout=0.2,
    )
    manager = Manager(db_path, spec)
    try:
        inbox_queue = make_queue(manager._queue_names["inbox"])
        child_tid = str(int(unique_tid) + 1)
        inbox_queue.write(
            json.dumps(
                {
                    "taskspec": {
                        "tid": child_tid,
                        "name": "persistent-child",
                        "version": "1.0",
                        "spec": {
                            "type": "function",
                            "persistent": True,
                            "function_target": "tests.tasks.sample_targets:echo_payload",
                        },
                        "io": {
                            "inputs": {"inbox": f"T{child_tid}.inbox"},
                            "outputs": {"outbox": f"T{child_tid}.outbox"},
                            "control": {
                                "ctrl_in": f"T{child_tid}.ctrl_in",
                                "ctrl_out": f"T{child_tid}.ctrl_out",
                            },
                        },
                        "state": {},
                        "metadata": {},
                    },
                    "inbox_message": None,
                }
            )
        )

        start = time.time()
        startup_timeout = 20.0 if os.name == "nt" else 5.0
        while not manager._child_processes and time.time() - start < startup_timeout:
            manager.process_once()
            time.sleep(0.05)
        assert manager._child_processes

        manager._last_activity_ns = time.time_ns() - 5_000_000_000
        for _ in range(5):
            manager.process_once()

        assert manager.should_stop is False
        assert manager._child_processes
    finally:
        manager.cleanup()


def test_manager_autostart_skips_active_templates(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env

    autostart_dir, template_path = write_autostart_fixture(
        tmp_path,
        task_name="observer",
        manifest_name="observer",
        mode="once",
        duration=0.1,
    )

    active_tid = str(int(unique_tid) - 1)
    _write_managed_service_owner(
        make_queue,
        service_key=str(template_path.resolve()),
        tid=active_tid,
        runtime_handle=_host_runtime_handle(os.getpid()),
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    inbox = f"manager.{unique_tid}.inbox"
    ctrl_in = f"manager.{unique_tid}.ctrl_in"
    ctrl_out = f"manager.{unique_tid}.ctrl_out"
    spec = make_manager_spec(unique_tid, inbox, ctrl_in, ctrl_out)

    manager = Manager(db_path, spec, config=config)
    try:
        manager.process_once()
        assert not manager._user_work_children()
        assert (
            manager._service_state(str(template_path.resolve())).launched_once is False
        )
    finally:
        manager.cleanup()


def test_manager_autostart_active_sources_include_tracked_children(
    tmp_path: Path, broker_env: BrokerEnv, unique_tid: str
) -> None:
    db_path, make_queue = broker_env
    autostart_dir, _manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="tracked-autostart",
        manifest_name="tracked-autostart",
        mode="ensure",
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=0.0)
    manager = Manager(db_path, spec, config=config)
    source = str((autostart_dir / "tracked-autostart.json").resolve())
    inbox_queue = make_queue(manager._queue_names["inbox"])

    class FakeProcess:
        pid = None
        exitcode = None

        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float | None = None) -> None:
            return None

    try:
        tracked_tid = str(int(unique_tid) + 1)
        manager._child_processes[tracked_tid] = ManagedChild(
            process=cast(BaseProcess, FakeProcess()),
            ctrl_queue=None,
            persistent=False,
            autostart_source=source,
        )

        assert source in manager._active_autostart_sources()
        drain(inbox_queue)
        manager._tick_autostart(force=True)
        assert drain(inbox_queue) == []
    finally:
        inbox_queue.close()
        manager._child_processes.clear()
        manager.cleanup()


def test_manager_autostart_prunes_deleted_manifest_state(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, _make_queue = broker_env
    autostart_dir = tmp_path / "autostart"
    autostart_dir.mkdir()

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    stale_source = str((autostart_dir / "deleted.json").resolve())
    try:
        state = manager._service_state(stale_source)
        state.restarts = 2
        state.next_allowed_ns = time.time_ns()
        state.launched_once = True
        manager._autostart_sources.add(stale_source)

        manager._tick_autostart(force=True)

        assert stale_source not in manager._managed_service_state
        assert stale_source not in manager._autostart_sources
    finally:
        manager.cleanup()


def test_manager_autostart_ensure_restarts(
    tmp_path: Path, broker_env: BrokerEnv, unique_tid: str
) -> None:
    db_path, make_queue = broker_env

    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="restart",
        manifest_name="restart",
        mode="ensure",
        max_restarts=2,
        backoff_seconds=0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    drain(log_queue)
    try:
        source = str(manifest_path.resolve())
        first_spawn = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("event") == "task_spawned"
                and event.get("autostart_source") == source
            ),
        )
        first_child_tid = first_spawn.get("child_tid")
        assert isinstance(first_child_tid, str)
        completed_event = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("tid") == first_child_tid
                and event.get("event") == "work_completed"
            ),
            timeout=30.0 if os.name == "nt" else 20.0,
        )
        preserve_consumed_log_event(log_queue, completed_event)
        wait_for_children(manager, timeout=20.0 if os.name == "nt" else 10.0)
        assert not manager._user_work_children()
        second_spawn = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("event") == "task_spawned"
                and event.get("autostart_source") == source
            ),
        )
        assert first_spawn["child_tid"] != second_spawn["child_tid"]
    finally:
        manager.cleanup()


def test_manager_autostart_ensure_restarts_after_child_exit_without_scan_wait(
    tmp_path: Path, broker_env: BrokerEnv, unique_tid: str
) -> None:
    db_path, _make_queue = broker_env

    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="restart",
        manifest_name="restart",
        mode="ensure",
        max_restarts=2,
        backoff_seconds=0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    try:
        ctx = multiprocessing.get_context("spawn")
        child = ctx.Process(target=time.sleep, args=(0.0,))
        child.start()
        child.join(timeout=2.0)
        assert child.is_alive() is False

        manager._child_processes["child"] = ManagedChild(
            process=cast(BaseProcess, child),
            ctrl_queue=None,
            persistent=False,
            autostart_source=str(manifest_path.resolve()),
        )
        manager._autostart_last_scan_ns = 123_456_789
        observe_child_exit(manager, "child")

        manager._cleanup_children()

        assert manager._child_processes == {}
        assert manager._autostart_last_scan_ns == 0
    finally:
        manager.cleanup()


def test_manager_idle_shutdown_waits_for_autostart_ensure_restart_budget(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, _make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="restart-budget",
        manifest_name="restart-budget",
        mode="ensure",
        max_restarts=1,
        backoff_seconds=1.0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=0.2)
    manager = Manager(db_path, spec, config=config)
    source = str(manifest_path.resolve())
    try:
        state = manager._service_state(source)
        state.restarts = 0
        state.next_allowed_ns = time.time_ns() + 1_000_000_000
        state.launched_once = True
        manager._last_activity_ns = time.time_ns() - 1_000_000_000
        manager._autostart_last_scan_ns = time.time_ns()
        manager._last_managed_service_convergence_ns = time.time_ns()

        manager.process_once()

        assert manager.should_stop is False
    finally:
        manager.cleanup()


def test_manager_autostart_stale_active_log_without_liveness_is_not_active(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env

    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="restart",
        manifest_name="restart",
        mode="ensure",
        max_restarts=2,
        backoff_seconds=0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    source = str(manifest_path.resolve())
    child_tid = str(int(unique_tid) - 1)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    try:
        ctx = multiprocessing.get_context("spawn")
        child = ctx.Process(target=time.sleep, args=(0.0,))
        child.start()
        child.join(timeout=2.0)
        assert child.is_alive() is False

        manager._child_processes[child_tid] = ManagedChild(
            process=cast(BaseProcess, child),
            ctrl_queue=None,
            persistent=False,
            autostart_source=source,
            service_key=source,
        )
        observe_child_exit(manager, child_tid)
        log_queue.write(
            json.dumps(
                {
                    "event": "task_started",
                    "tid": child_tid,
                    "status": "running",
                    "taskspec": {
                        "metadata": {
                            "autostart": True,
                            "autostart_source": source,
                        }
                    },
                }
            )
        )

        assert source not in manager._active_autostart_sources()

        manager._cleanup_children()

        assert manager._child_processes == {}
        assert source not in manager._active_autostart_sources()
    finally:
        log_queue.close()
        manager.cleanup()


def test_manager_autostart_pipeline_target_launches_pipeline_run(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_pipeline_fixture(
        tmp_path,
        task_name="simulate-bundle",
        pipeline_name="autostart-pipeline",
        manifest_name="autostart-pipeline",
        mode="once",
        function_target="tests.tasks.sample_targets:echo_payload",
        manifest_input="autostart-pipeline",
        task_bundle=True,
        pipeline_bundle=True,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    source = str(manifest_path.resolve())
    try:
        spawn_event, result_payload, _ = _wait_for_autostart_pipeline_result(
            manager,
            log_queue,
            make_queue,
            source=source,
        )
        child_taskspec = spawn_event["child_taskspec"]
        assert child_taskspec["metadata"]["role"] == "pipeline"
        assert (
            child_taskspec["metadata"][INTERNAL_RUNTIME_TASK_CLASS_KEY]
            == INTERNAL_RUNTIME_TASK_CLASS_PIPELINE
        )
        assert result_payload == "autostart-pipeline"
    finally:
        manager.cleanup()


def test_manager_autostart_pipeline_compile_broker_error_is_retryable(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env
    autostart_dir, _manifest_path = write_autostart_pipeline_fixture(
        tmp_path,
        task_name="pipeline-broker-error-task",
        pipeline_name="pipeline-broker-error",
        manifest_name="pipeline-broker-error",
        mode="ensure",
        max_restarts=1,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    def fail_compile(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise BrokerError("disk I/O error")

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    try:
        monkeypatch.setattr(manager_mod, "compile_linear_pipeline", fail_compile)

        assert manager._load_autostart_pipeline("pipeline-broker-error") is None
    finally:
        manager.cleanup()


def test_manager_autostart_pipeline_ensure_restarts(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_pipeline_fixture(
        tmp_path,
        task_name="pipeline-restart-task",
        pipeline_name="pipeline-restart",
        manifest_name="pipeline-restart",
        mode="ensure",
        max_restarts=1,
        backoff_seconds=0,
        function_target="tests.tasks.sample_targets:echo_payload",
        manifest_input="restart-me",
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    source = str(manifest_path.resolve())
    try:
        original_log_rows = set(log_queue.peek_generator(with_timestamps=True))
        assert original_log_rows
        first_spawn, first_result, log_timestamp = _wait_for_autostart_pipeline_result(
            manager,
            log_queue,
            make_queue,
            source=source,
        )
        first_log_rows = set(log_queue.peek_generator(with_timestamps=True))
        assert original_log_rows <= first_log_rows
        second_spawn, second_result, _ = _wait_for_autostart_pipeline_result(
            manager,
            log_queue,
            make_queue,
            source=source,
            after_timestamp=log_timestamp,
        )

        assert first_spawn["child_tid"] != second_spawn["child_tid"]
        assert first_result == "restart-me"
        assert second_result == "restart-me"
        assert manager._service_state(source).restarts == 1
        assert first_log_rows <= set(log_queue.peek_generator(with_timestamps=True))
    finally:
        manager.cleanup()


def test_manager_autostart_ensure_enqueue_failure_does_not_advance_state(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="retry-on-failure",
        manifest_name="retry-on-failure",
        mode="ensure",
        max_restarts=2,
        backoff_seconds=1.0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = False
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    source = str(manifest_path.resolve())
    try:
        manager._autostart_enabled = True
        monkeypatch.setattr(
            manager,
            "_enqueue_managed_service_request",
            lambda service: False,
        )

        manager._tick_autostart(force=True)

        state = manager._service_state(source)
        assert state.launched_once is False
        assert state.restarts == 0
        assert state.next_allowed_ns == 0
    finally:
        manager.cleanup()


def test_manager_autostart_pending_spawn_blocks_duplicate_restart(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="pending-restart",
        manifest_name="pending-restart",
        mode="ensure",
        max_restarts=2,
        backoff_seconds=0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = False
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    source = str(manifest_path.resolve())
    enqueued: list[Any] = []
    try:
        manifest = manager._load_autostart_manifest(manifest_path)
        assert manifest is not None
        spawn_payload = manager._build_autostart_spawn_payload(manifest, source)
        assert spawn_payload is not None
        taskspec_payload, inbox_message = spawn_payload
        make_queue(WEFT_SPAWN_REQUESTS_QUEUE).write(
            json.dumps(
                {
                    "taskspec": taskspec_payload,
                    "inbox_message": inbox_message,
                }
            )
        )
        manager._autostart_enabled = True
        monkeypatch.setattr(
            manager,
            "_enqueue_managed_service_request",
            lambda service: record_and_return(enqueued, service, True),
        )

        manager._tick_autostart(force=True)

        assert enqueued == []
        assert manager._service_state(source).spawn_pending is True
    finally:
        manager.cleanup()


def test_manager_autostart_active_launch_blocks_duplicate_restart(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="active-launch-restart",
        manifest_name="active-launch-restart",
        mode="ensure",
        max_restarts=1,
        backoff_seconds=0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = False
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    source = str(manifest_path.resolve())
    enqueued: list[Any] = []
    try:
        manager._autostart_enabled = True
        state = manager._service_state(source)
        state.restarts = 0
        state.next_allowed_ns = 0
        state.launched_once = True
        manager._active_child_launches["active-launch-child"] = (
            manager_mod._ManagerChildLaunchRequest(
                child_spec=manager.taskspec,
                task_cls=Consumer,
                internal_role=None,
                service_key=source,
                autostart_source=source,
                detach_stdio=True,
            )
        )
        monkeypatch.setattr(
            manager,
            "_enqueue_managed_service_request",
            lambda service: record_and_return(enqueued, service, True),
        )

        manager._tick_autostart(force=True)

        assert enqueued == []
        assert manager._service_state(source).spawn_pending is True
        assert manager._service_state(source).restarts == 0
    finally:
        manager.cleanup()


def test_manager_autostart_spoofed_public_metadata_does_not_claim_manifest(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="spoofed-autostart",
        manifest_name="spoofed-autostart",
        mode="ensure",
        max_restarts=2,
        backoff_seconds=0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = False
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    source = str(manifest_path.resolve())
    spoof_tid = str(int(unique_tid) + 1)
    make_queue(WEFT_GLOBAL_LOG_QUEUE).write(
        json.dumps(
            {
                "tid": spoof_tid,
                "status": "running",
                "taskspec": {
                    "metadata": {
                        INTERNAL_AUTOSTART_ENABLED_METADATA_KEY: True,
                        INTERNAL_AUTOSTART_SOURCE_METADATA_KEY: source,
                        INTERNAL_SERVICE_KEY_METADATA_KEY: source,
                        INTERNAL_SERVICE_LIFECYCLE_METADATA_KEY: "ensure",
                    },
                    "io": {
                        "control": {
                            "ctrl_in": f"T{spoof_tid}.ctrl_in",
                            "ctrl_out": f"T{spoof_tid}.ctrl_out",
                        }
                    },
                },
            }
        )
    )
    try:
        monkeypatch.setattr(
            manager,
            "_evaluate_dispatch_ownership",
            lambda: DispatchOwnership(state="self", leader_tid=manager.tid),
        )
        enqueued: list[Any] = []
        monkeypatch.setattr(
            manager,
            "_enqueue_managed_service_request",
            lambda service: record_and_return(enqueued, service, True),
        )
        manager._autostart_enabled = True

        manager._tick_autostart(force=True)

        assert [service.key for service in enqueued] == [source]
    finally:
        manager.cleanup()


def test_manager_autostart_ensure_allows_one_restart_after_initial_launch(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="restart-limit",
        manifest_name="restart-limit",
        mode="ensure",
        max_restarts=1,
        backoff_seconds=0,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    source = str(manifest_path.resolve())
    drain(log_queue)
    try:
        first_spawn = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("event") == "task_spawned"
                and event.get("autostart_source") == source
            ),
            timeout=30.0 if os.name == "nt" else 20.0,
        )
        first_child_tid = first_spawn.get("child_tid")
        assert isinstance(first_child_tid, str)
        completed_event = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("tid") == first_child_tid
                and event.get("event") == "work_completed"
            ),
            timeout=30.0 if os.name == "nt" else 20.0,
        )
        preserve_consumed_log_event(log_queue, completed_event)
        wait_for_children(manager, timeout=20.0 if os.name == "nt" else 10.0)

        second_spawn = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("event") == "task_spawned"
                and event.get("autostart_source") == source
            ),
            timeout=30.0 if os.name == "nt" else 20.0,
        )
        assert first_spawn["child_tid"] != second_spawn["child_tid"]
        assert manager._service_state(source).restarts == 1

        spawn_events = [first_spawn, second_spawn]
        extra_deadline = time.time() + 1.0
        while time.time() < extra_deadline:
            manager.process_once()
            time.sleep(0.05)
            for item in drain(log_queue):
                event: dict[str, Any] = json.loads(item)
                if (
                    event.get("event") == "task_spawned"
                    and event.get("autostart_source") == source
                ):
                    spawn_events.append(event)

        assert len(spawn_events) == 2
    finally:
        manager.cleanup()


def test_manager_autostart_ensure_applies_backoff_to_restart_only(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="restart-backoff",
        manifest_name="restart-backoff",
        mode="ensure",
        max_restarts=1,
        backoff_seconds=0.5,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    source = str(manifest_path.resolve())
    drain(log_queue)
    try:
        first_spawn = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("event") == "task_spawned"
                and event.get("autostart_source") == source
            ),
            timeout=8.0,
        )
        first_child_tid = first_spawn.get("child_tid")
        assert isinstance(first_child_tid, str)
        initial_restart_due_ns = manager._service_state(source).next_allowed_ns
        assert isinstance(initial_restart_due_ns, int)
        assert initial_restart_due_ns > 0
        completed_event = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("tid") == first_child_tid
                and event.get("event") == "work_completed"
            ),
            timeout=30.0 if os.name == "nt" else 20.0,
        )
        preserve_consumed_log_event(log_queue, completed_event)
        wait_for_children(manager, timeout=20.0 if os.name == "nt" else 10.0)
        assert not manager._user_work_children()

        restart_events: list[dict[str, object]] = []
        deadline = time.time() + 8.0
        while not restart_events and time.time() < deadline:
            manager.process_once()
            time.sleep(0.05)
            for item in drain(log_queue):
                event: dict[str, Any] = json.loads(item)
                if (
                    event.get("event") == "task_spawned"
                    and event.get("autostart_source") == source
                ):
                    restart_events.append(event)

        assert len(restart_events) == 1
        restart_timestamp = restart_events[0].get("timestamp")
        assert isinstance(restart_timestamp, int)
        assert restart_timestamp >= initial_restart_due_ns
    finally:
        manager.cleanup()


def test_manager_autostart_backoff_rescan_uses_due_time(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, _make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="restart-backoff-due",
        manifest_name="restart-backoff-due",
        mode="ensure",
        max_restarts=1,
        backoff_seconds=0.5,
        duration=0.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = False
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    manager._autostart_enabled = True
    source = str(manifest_path.resolve())
    enqueued: list[Any] = []

    now_ns = 1_000_000_000
    fake_time = SimpleNamespace(
        time=time.time,
        time_ns=lambda: now_ns,
        monotonic=time.monotonic,
        sleep=time.sleep,
    )
    monkeypatch.setattr(manager_mod, "time", fake_time)

    def enqueue(service: Any) -> bool:
        enqueued.append(service)
        return True

    monkeypatch.setattr(manager, "_enqueue_managed_service_request", enqueue)

    try:
        manager._tick_autostart(force=True)
        assert len(enqueued) == 1
        assert manager._service_state(source).next_allowed_ns == 1_500_000_000
        manager._autostart_last_scan_ns = 0

        now_ns = 1_250_000_000
        manager._tick_autostart()
        assert len(enqueued) == 1

        now_ns = 1_499_999_999
        manager._tick_autostart()
        assert len(enqueued) == 1

        now_ns = 1_500_000_000
        manager._tick_autostart()
        assert len(enqueued) == 2
        assert manager._service_state(source).restarts == 1
    finally:
        manager.cleanup()


def test_manager_autostart_ensure_restarts_after_abrupt_child_kill(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    db_path, make_queue = broker_env
    autostart_dir, manifest_path = write_autostart_fixture(
        tmp_path,
        task_name="restart-after-kill",
        manifest_name="restart-after-kill",
        mode="ensure",
        max_restarts=2,
        backoff_seconds=0,
        duration=10.0,
    )

    config = dict(load_config())
    config["AUTOSTART_TASKS"] = True
    config["AUTOSTART_DIR"] = str(autostart_dir)

    spec = make_manager_spec(unique_tid, idle_timeout=1.5)
    manager = Manager(db_path, spec, config=config)
    log_queue = make_queue(WEFT_GLOBAL_LOG_QUEUE)
    source = str(manifest_path.resolve())
    try:
        spawn_events: list[dict[str, object]] = []
        event_tail: list[dict[str, object]] = []
        child_tid: str | None = None
        start = time.monotonic()
        while not spawn_events and time.monotonic() - start < 5.0:
            manager.process_once()
            time.sleep(0.05)
            for item in drain(log_queue):
                event: dict[str, Any] = json.loads(item)
                event_tail.append(event)
                event_tail = event_tail[-10:]
                if (
                    event.get("event") == "task_spawned"
                    and event.get("autostart_source") == source
                ):
                    spawn_events.append(event)
                    event_child_tid = event.get("child_tid")
                    if isinstance(event_child_tid, str):
                        child_tid = event_child_tid

        assert spawn_events, f"expected autostart spawn event; tail={event_tail!r}"
        assert child_tid is not None, (
            f"spawn event missing child tid: {spawn_events[-1]!r}"
        )
        assert child_tid in manager._child_processes
        child = manager._child_processes[child_tid].process
        child_pid = child.pid
        assert isinstance(child_pid, int) and child_pid > 0
        live_deadline = time.monotonic() + 2.0
        while not _process_running(child_pid) and time.monotonic() < live_deadline:
            time.sleep(0.05)
        assert _process_running(child_pid) is True
        assert len(spawn_events) == 1

        child.kill()
        child.join(timeout=2.0)

        kill_deadline = time.monotonic() + 2.0
        while _process_running(child_pid) and time.monotonic() < kill_deadline:
            time.sleep(0.05)
        assert _process_running(child_pid) is False

        restart_timeout = 30.0 if active_test_backend() == "postgres" else 8.0
        second_spawn = wait_for_log_event(
            manager,
            log_queue,
            lambda event: (
                event.get("event") == "task_spawned"
                and event.get("autostart_source") == source
            ),
            timeout=restart_timeout,
        )
        spawn_events.append(second_spawn)
        assert len(spawn_events) >= 2
    finally:
        manager.cleanup()


def _host_runtime_handle_with_create_time(
    pid: int, create_time: float
) -> dict[str, object]:
    """Host runtime handle carrying both bare PIDs and create-time identities."""
    return {
        "runner": "host",
        "kind": "process",
        "id": str(pid),
        "control": {"authority": "host-pid"},
        "observations": {
            "host_pids": [pid],
            "host_processes": [{"pid": pid, "create_time": create_time}],
        },
        "metadata": {},
    }


def test_managed_pids_for_child_excludes_create_time_mismatch(
    tmp_path: Path,
    broker_env: BrokerEnv,
    unique_tid: str,
) -> None:
    """Shutdown reap must not target a recycled PID (create-time mismatch).

    A stale ``weft.state.tasks.<tid>`` row may hold a PID the OS has recycled to
    an unrelated process. ``_managed_pids_for_child`` feeds the forced-shutdown
    ``terminate_process_tree`` loop, so it must return only PIDs whose recorded
    creation time still matches the live process. The bare-PID path would return
    the recycled PID and kill an unrelated process tree.

    Spec: [MA-1] item 4 (create-time validation), item 7 (force-reap authority).
    """
    db_path, make_queue = broker_env
    spec = make_manager_spec(unique_tid, weft_context=str(tmp_path / "project"))
    manager = Manager(db_path, spec, config=load_config())
    try:
        live_pid = os.getpid()
        actual_create_time = process_create_time(live_pid)
        assert actual_create_time is not None

        # Recycled PID: live, but the recorded create_time no longer matches.
        stale_tid = "1000000000000000001"
        make_queue(task_state_queue_name(stale_tid)).write(
            json.dumps(
                {
                    "full": stale_tid,
                    "short": stale_tid[-8:],
                    "runtime_handle": _host_runtime_handle_with_create_time(
                        live_pid, actual_create_time - 100.0
                    ),
                }
            )
        )
        assert manager._managed_pids_for_child(stale_tid) == set()

        # Genuine match: same PID with its actual create_time stays targetable.
        match_tid = "1000000000000000002"
        make_queue(task_state_queue_name(match_tid)).write(
            json.dumps(
                {
                    "full": match_tid,
                    "short": match_tid[-8:],
                    "runtime_handle": _host_runtime_handle_with_create_time(
                        live_pid, actual_create_time
                    ),
                }
            )
        )
        assert manager._managed_pids_for_child(match_tid) == {live_pid}
    finally:
        manager.stop(join=False)
        manager.cleanup()


def test_failed_launch_clear_policy_preserves_failed_delete_residue(
    broker_env: BrokerEnv,
    unique_tid: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Failed Manager CLEAR applies once and retains the request for recovery."""
    db_path, make_queue = broker_env
    manager = Manager(
        db_path,
        make_manager_spec(
            unique_tid, idle_timeout=0.0, reserved_policy_on_error=ReservedPolicy.CLEAR
        ),
        config=load_config(
            {"WEFT_TASK_MONITOR_ENABLED": "0", "WEFT_LIVENESS_MONITOR_ENABLED": "0"}
        ),
    )
    public = make_queue(WEFT_SPAWN_REQUESTS_QUEUE)
    reserved_name = manager._queue_names["reserved"]
    reserved = make_queue(reserved_name)
    drain(make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE))
    request = json.dumps(make_child_spec())
    public.write(request)
    manager._mark_pending_messages_prechecked()
    real_queue = manager._queue
    calls = []

    class FailedDeleteQueue:
        def __getattr__(self, name: str) -> Any:
            return getattr(reserved, name)

        def delete(self, **kwargs: Any) -> bool:
            calls.append(kwargs)
            raise RuntimeError("injected Manager CLEAR failure")

    monkeypatch.setattr(
        manager,
        "_queue",
        lambda name: FailedDeleteQueue() if name == reserved_name else real_queue(name),
    )
    monkeypatch.setattr(
        manager,
        "_start_service_worker",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("launch unavailable")
        ),
    )
    try:
        manager.process_once()
        assert len(calls) == 1
        assert reserved.peek_one() == request
        assert public.peek_one() is None
        warnings = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "Reserved spawn disposition failed" in record.getMessage()
        ]
        assert len(warnings) == 1
        assert str(calls[0]["message_id"]) in warnings[0].getMessage()
        assert reserved_name in warnings[0].getMessage()
    finally:
        manager.stop(join=False)
        manager.cleanup()


@pytest.mark.parametrize("age_seconds", [30, 120])
def test_manager_leadership_unknown_expiry_controls_ping_without_changing_evidence(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    age_seconds: int,
) -> None:
    manager, make_queue = manager_setup
    tid = str(int(manager.tid) - 1)
    now_ns = time.time_ns()
    monkeypatch.setattr(
        manager_mod, "MANAGER_EXTERNAL_SUPERVISOR_STALE_AFTER_SECONDS", 60.0
    )
    monkeypatch.setattr(
        manager_runtime_mod,
        "runtime_liveness_from_registered_probe",
        lambda handle: "unknown",
    )
    record = _manager_service_record(
        manager,
        tid=tid,
        runtime_handle=_external_supervisor_runtime_handle(),
        ctrl_in=f"T{tid}.ctrl_in",
        ctrl_out=f"T{tid}.ctrl_out",
    )
    record["_timestamp"] = now_ns - age_seconds * 1_000_000_000
    assert manager._manager_record_liveness(record) == "unknown"
    proof = manager._manager_leadership_proof(record, now_ns=now_ns, allow_ping=True)
    pings = [json.loads(message) for message in drain(make_queue(f"T{tid}.ctrl_in"))]
    if age_seconds > 60:
        assert proof.liveness == "stale"
        assert proof.reason == "expired"
        assert pings == []
        assert tid not in manager._leader_probe_pending
    else:
        assert proof.liveness == "unknown"
        assert proof.reason == "ping_pending"
        assert pings == [
            {
                "command": CONTROL_PING,
                "request_id": manager._leader_probe_pending[tid].request_id,
                "reply_to": manager._queue_names["ctrl_in"],
            }
        ]


def test_cleanup_children_wrapper_lost_write_failure_schedules_reactor_retry_without_sleeping(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reactor-turn _cleanup_children(deadline=None) must attempt wrapper_lost once without sleeping and arm terminal_retry_after_ns [MA-1], [MA-1.6a], [WT-4.1]."""
    manager, _make_queue = manager_setup
    child_tid = "1779000000000000901"
    child = ManagedChild(
        process=cast(BaseProcess, FakeLaunchProcess(pid=9901, alive=False)),
        ctrl_queue=f"T{child_tid}.ctrl_in",
        ctrl_out_queue=f"T{child_tid}.ctrl_out",
        sentinel_observed_ns=time.time_ns(),
    )
    monkeypatch.setattr(
        manager, "_child_terminal_proof_still_within_grace", lambda *_args: False
    )
    manager._child_processes[child_tid] = child

    monkeypatch.setattr(
        manager,
        "_terminal_envelope_visible",
        lambda *_args, **_kwargs: False,
    )
    write_attempts: list[tuple[str, str]] = []

    class FailingBroker:
        def write(self, queue_name: str, body: str) -> int:
            write_attempts.append((queue_name, body))
            raise RuntimeError("injected wrapper_lost broker write failure")

    class FailingConnectionContext:
        def __enter__(self) -> FailingBroker:
            return FailingBroker()

        def __exit__(self, *_args: object) -> None:
            return None

    class FailingConnectedQueue:
        def get_connection(self) -> FailingConnectionContext:
            return FailingConnectionContext()

    monkeypatch.setattr(
        manager,
        "_get_connected_queue",
        lambda: FailingConnectedQueue(),
    )

    sleeps: list[float] = []

    def fail_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        raise AssertionError(f"Reactor turn must not sleep ({seconds}s)")

    monkeypatch.setattr(
        manager_mod,
        "time",
        SimpleNamespace(
            monotonic=time.monotonic,
            time_ns=time.time_ns,
            time=time.time,
            sleep=fail_sleep,
        ),
    )

    assert manager._cleanup_children() is False
    assert sleeps == []
    assert len(write_attempts) == 1
    assert child.terminal_retry_after_ns > 0
    child_timeouts = manager._manager_child_timeouts(now_ns=time.time_ns())
    assert len(child_timeouts) == 1 and child_timeouts[0] > 0.0
    assert manager.next_wait_timeout() is not None

    # Shutdown drain (deadline is not None) retains bounded retries.
    write_attempts.clear()
    child.terminal_retry_after_ns = 0
    monkeypatch.setattr(
        manager_mod,
        "time",
        SimpleNamespace(
            monotonic=time.monotonic,
            time_ns=time.time_ns,
            time=time.time,
            sleep=lambda seconds: sleeps.append(seconds),
        ),
    )
    assert manager._cleanup_children(deadline=time.monotonic() + 2.0) is False
    assert len(write_attempts) == manager_mod.TERMINAL_EVENT_WRITE_RETRIES
    assert len(sleeps) == manager_mod.TERMINAL_EVENT_WRITE_RETRIES - 1


def test_tracked_service_terminal_proof_visible_uses_task_state_snapshot_before_global_log(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_tracked_service_terminal_proof_visible must check weft.state.tasks.<tid> before scanning weft.log.tasks [MA-1.6a], [WT-2]."""
    manager, make_queue = manager_setup
    child_tid = "1779000000000000902"
    child = ManagedChild(
        process=cast(BaseProcess, FakeLaunchProcess(pid=9902, alive=False)),
        ctrl_queue=f"T{child_tid}.ctrl_in",
        ctrl_out_queue=f"T{child_tid}.ctrl_out",
        service_key=INTERNAL_SERVICE_KEY_HEARTBEAT,
    )
    state_queue = make_queue(task_state_queue_name(child_tid))
    state_queue.write(
        json.dumps(
            {
                "full": child_tid,
                "short": encode_tid(child_tid),
                "terminal": True,
                "runtime_handle": None,
                "projection": {"status": "completed"},
            }
        )
    )

    def fail_global_log_scan(queue: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(queue, "name", None) == WEFT_GLOBAL_LOG_QUEUE:
            raise AssertionError(
                "WEFT_GLOBAL_LOG_QUEUE must not be scanned when task-state snapshot is terminal"
            )
        return manager_mod.iter_queue_json_entries(queue, *args, **kwargs)

    monkeypatch.setattr(manager_mod, "iter_queue_json_entries", fail_global_log_scan)
    assert manager._tracked_service_terminal_proof_visible(child_tid, child) is True


def test_clear_admission_retry_marks_evicted_spawn_lane_for_immediate_reprobe(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
) -> None:
    """When admission blocks and evicts a spawn lane, _clear_admission_retry must arm an immediate re-probe [MA-1.8], [WT-4.1]."""
    manager, make_queue = manager_setup
    inbox_name = manager._queue_names["inbox"]
    inbox = make_queue(inbox_name)
    inbox.write(json.dumps(make_child_spec()))

    manager._admission_bootstrapped = True
    manager._classify_family_requests()
    manager._mark_pending_messages_prechecked()
    manager._update_active_queues()
    assert inbox_name in manager._active_queues

    # Block public admission while family-index retry is in backoff so the wait-activity predicate turns False.
    manager._record_admission_blocked_lanes(("public",))
    manager._family_index_retry_after = time.monotonic() + 60.0
    manager._next_inactive_probe_at = time.monotonic() + 60.0
    manager._update_active_queues()
    assert inbox_name not in manager._active_queues

    # Reopen admission without advancing the periodic inactive-probe clock.
    manager._family_index_retry_after = 0.0
    manager._clear_admission_retry()
    manager._update_active_queues()
    assert inbox_name in manager._active_queues


def test_manager_apply_reserved_policy_with_exact_timestamp_covers_internal_spawn_lane(
    broker_env: tuple[Any, Callable[[str], Queue]],
    unique_tid: str,
) -> None:
    """Manager._apply_reserved_policy with an exact message_timestamp must cover weft.spawn.internal / T{manager}.internal_reserved [MANAGER.11]."""
    db_path, make_queue = broker_env
    spec = make_manager_spec(unique_tid, role="manager")
    manager = Manager(db_path, spec)
    try:
        internal_reserved_name = manager._queue_names["internal_reserved"]
        internal_inbox = make_queue(WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE)
        internal_reserved = make_queue(internal_reserved_name)

        drain(internal_inbox)
        drain(internal_reserved)

        payload = json.dumps({"taskspec": make_child_spec(1)})
        internal_inbox.write(payload)
        moved = internal_inbox.move_one(
            internal_reserved_name,
            with_timestamps=True,
        )
        assert moved is not None
        _reserved_body, exact_ts = moved
        assert internal_inbox.peek_one() is None
        assert internal_reserved.peek_one() == payload

        manager._apply_reserved_policy(
            ReservedPolicy.REQUEUE,
            message_timestamp=int(exact_ts),
        )
        assert internal_reserved.peek_one() is None
        assert internal_inbox.read_one() == payload

        payload_clear = json.dumps({"taskspec": make_child_spec(2)})
        internal_inbox.write(payload_clear)
        moved_clear = internal_inbox.move_one(
            internal_reserved_name,
            with_timestamps=True,
        )
        assert moved_clear is not None
        _clear_body, clear_ts = moved_clear

        manager._apply_reserved_policy(
            ReservedPolicy.CLEAR,
            message_timestamp=int(clear_ts),
        )
        assert internal_reserved.peek_one() is None
        assert internal_inbox.peek_one() is None
    finally:
        manager.cleanup()


@pytest.mark.parametrize("commit_on_call", [2, 3])
def test_draining_manager_wakes_immediately_when_last_launch_commits_after_drain_step(
    manager_setup: tuple[Manager, Callable[[str], Queue]],
    monkeypatch: pytest.MonkeyPatch,
    commit_on_call: int,
) -> None:
    """Mid-turn or trailing launch completion must settle drain immediately instead of parking with [] timeouts."""
    manager, _make_queue = manager_setup
    manager._begin_shutdown_drain(
        message_id=time.time_ns(),
        reason="STOP command received",
        event="control_stop",
        completion_event="manager_stop_drained",
    )
    manager._active_child_launches["internal-heartbeat-launch"] = (
        manager_mod._ManagerChildLaunchRequest(
            child_spec=manager.taskspec,
            task_cls=Consumer,
            internal_role="heartbeat",
            service_key="_weft.service.heartbeat",
            autostart_source=None,
            detach_stdio=True,
        )
    )
    calls = 0

    def _commit_on_nth_drain() -> None:
        nonlocal calls
        calls += 1
        if (
            calls >= commit_on_call
            and "internal-heartbeat-launch" in manager._active_child_launches
        ):
            manager._clear_active_child_launch("internal-heartbeat-launch")

    monkeypatch.setattr(manager, "_drain_worker_results", _commit_on_nth_drain)

    manager._process_reactor_turn()

    assert manager._active_child_launches == {}
    if commit_on_call == 2:
        assert manager.should_stop is True
        assert manager._manager_drain_timeouts(now_ns=time.time_ns()) == []
    else:
        assert manager.should_stop is False
        assert manager._manager_drain_timeouts(now_ns=time.time_ns()) == [0.0]
        manager._process_reactor_turn()
        assert manager.should_stop is True
