"""Isolated runtime ownership and pre-teardown failure evidence.

Spec: docs/specifications/08-Testing_Strategy.md [TS-0].
"""

from __future__ import annotations

import errno
import gc
import json
import logging
import multiprocessing
import os
import sys
import tempfile
import threading
import time
import traceback
import warnings
from collections.abc import Mapping
from pathlib import Path
from types import TracebackType
from typing import Final, Self
from unittest import mock
from weakref import WeakValueDictionary

import psutil

from simplebroker import Queue
from simplebroker.ext import BrokerError
from tests.helpers.test_backend import (
    cleanup_postgres_schema_for_root,
    cleanup_prepared_roots,
    prepare_project_root,
)
from weft._constants import (
    CONTROL_STOP,
    INTERNAL_SERVICE_KEYS,
    INTERNAL_SERVICE_ROLES,
    LIVE_SERVICE_STATUSES,
    MANAGER_STARTUP_LOG_DIRNAME,
    QUEUE_INTERNAL_RESERVED_SUFFIX,
    QUEUE_OUTBOX_SUFFIX,
    QUEUE_RESERVED_SUFFIX,
    SERVICE_TYPE_MANAGED,
    WEFT_GLOBAL_LOG_QUEUE,
    WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE,
    WEFT_SERVICES_REGISTRY_QUEUE,
    WEFT_SPAWN_REQUESTS_QUEUE,
)
from weft._exceptions import CommandExecutionError, WeftError
from weft.commands import system as system_cmd
from weft.commands import tasks as task_cmd
from weft.context import WeftContext, build_context
from weft.core import manager_runtime
from weft.core.control_messages import encode_control_message
from weft.core.manager import Manager
from weft.core.manager_runtime import build_manager_spec, generate_tid
from weft.core.service_convergence import (
    collect_service_owner_records,
    manager_service_key,
    project_manager_service_record,
    reduce_latest_by_service_owner,
)
from weft.core.task_evidence import terminal_record_status
from weft.core.task_state import iter_task_state_rows, list_task_state_tids
from weft.ext import RunnerHandle
from weft.helpers import (
    is_canonical_manager_record,
    iter_queue_json_entries,
    pid_is_live,
    pid_matches_create_time,
    process_create_time,
    terminate_process_tree,
)
from weft.liveness.models import RuntimeLiveness
from weft.liveness.registry import register_runtime_liveness_probe

logger = logging.getLogger(__name__)

DEFAULT_TASK_COMPLETION_TIMEOUT = 60.0
COMPLETION_WAIT_REORDER_WINDOW_NS: Final[int] = 10_000_000_000
"""Timestamp overlap for PG commit-order skew while polling task logs."""
TERMINAL_TASK_EVENTS = {
    "work_completed",
    "work_failed",
    "work_timeout",
    "work_limit_violation",
    "task_signal_stop",
    "task_signal_kill",
}
TEMP_DIR_CLEANUP_RETRY_SLEEP_SECONDS: Final[float] = 0.05
TEMP_DIR_CLEANUP_MAX_ATTEMPTS: Final[int] = 5
WINDOWS_TEMP_DIR_CLEANUP_TIMEOUT_SECONDS: Final[float] = 30.0
INLINE_MANAGER_DRIVER_STOP_TIMEOUT_SECONDS: Final[float] = 2.0
CONTEXT_SETUP_RETRY_MAX_ATTEMPTS: Final[int] = 3
CONTEXT_SETUP_RETRY_SLEEP_SECONDS: Final[float] = 1.0
SQLITE_SETUP_DEADLINE_MARKERS: Final[tuple[str, ...]] = (
    "setup deadline expired",
    "could not make progress within 10.0s",
)
TEST_HARNESS_LIVENESS_PROVIDER: Final[str] = "weft-test-harness"
_inline_manager_threads: WeakValueDictionary[str, threading.Thread] = (
    WeakValueDictionary()
)
"""Observe retained drivers by full TID without owning threads or harnesses."""


def _test_harness_runtime_liveness(
    handle: RunnerHandle, _timeout_seconds: float
) -> RuntimeLiveness:
    """Report owned driver lifetime, not responsiveness (Spec: [TS-0])."""

    tid = handle.metadata.get("manager_tid")
    if not isinstance(tid, str):
        return "unknown"
    thread = _inline_manager_threads.get(tid)
    if thread is None or thread.ident is None:
        return "unknown"
    return "live" if thread.is_alive() else "stale"


def _is_windows() -> bool:
    return os.name == "nt"


class WeftTestHarness:
    """Isolated Weft test environment with automatic cleanup."""

    DEFAULT_DB_NAME = "weft-tests.db"

    def __init__(self, *, manager_timeout: float = 30.0) -> None:
        self._tempdir = tempfile.TemporaryDirectory(prefix="weft-harness-")
        self.root = Path(self._tempdir.name)
        self._manager_timeout = manager_timeout
        self._original_env: dict[str, str | None] = {}
        self._orig_cwd: Path | None = None
        self._context: WeftContext | None = None
        self._registered_pids: set[int] = set()
        self._registered_owner_pids: set[int] = set()
        self._registered_managed_pids: set[int] = set()
        self._registered_pid_create_times: dict[int, float | None] = {}
        self._registered_tids: set[str] = set()
        self._registered_manager_tids: set[str] = set()
        self._registered_context_roots: dict[
            tuple[Path, frozenset[tuple[str, str]]], dict[str, str]
        ] = {}
        self._inline_managers: list[
            tuple[Manager, threading.Thread, threading.Event]
        ] = []
        self._closed = False
        self._self_pid = os.getpid()
        self._safe_pids = self._compute_safe_pid_set()
        self._completion_wait_stats: list[dict[str, float]] = []
        self._cleanup_diagnostics: list[str] = []

    # ------------------------------------------------------------------
    # Context management
    # ------------------------------------------------------------------
    def __enter__(self) -> Self:
        self._orig_cwd = Path.cwd()
        try:
            self._patch_environment()
            prepare_project_root(self.root)
            os.chdir(self.root)
            # Ensure context and database are initialized early.
            self._initialize_context_with_retry()
        except BaseException as exc:
            self._rollback_failed_enter(exc)
            raise
        return self

    def _rollback_failed_enter(self, primary: BaseException) -> None:
        failed_steps: list[str] = []
        rollback_steps = (
            ("restore cwd", self._restore_cwd),
            ("clean prepared project root", lambda: cleanup_prepared_roots(self.root)),
            ("restore environment", self._restore_environment),
            ("clean temporary directory", self._tempdir.cleanup),
        )
        for name, rollback in rollback_steps:
            try:
                rollback()
            except Exception:  # noqa: BLE001 approved [TS-3.1] [RUFF-SUP-286] exception
                failed_steps.append(name)
        self._closed = True
        if failed_steps:
            primary.add_note(
                "Harness setup rollback also failed for: " + ", ".join(failed_steps)
            )

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc is not None:
            self._attach_failure_diagnostics(exc)
        try:
            self.cleanup()
        except RuntimeError as cleanup_error:
            if exc is None:
                raise
            exc.add_note(f"Harness cleanup also failed: {cleanup_error}")

    def _attach_failure_diagnostics(self, primary: BaseException) -> None:
        """Save pre-teardown evidence without replacing the original failure."""
        try:
            sections = [self.dump_debug_state()]
            for tid in sorted(self._registered_tids - self._registered_manager_tids):
                sections.append(self.dump_completion_timeout_state(tid))
            directory = os.environ.get("WEFT_TEST_DIAGNOSTICS_DIR")
            root = (
                Path(directory).expanduser().resolve()
                if directory
                else Path(tempfile.mkdtemp(prefix="weft-test-failure-"))
            )
            root.mkdir(parents=True, exist_ok=True)
            path = root / f"harness-{self.root.name}-{time.time_ns()}.txt"
            path.write_text("\n\n".join(sections), encoding="utf-8")
            primary.add_note(f"Pre-cleanup harness diagnostics: {path}")
        except Exception as diagnostic_error:  # noqa: BLE001 approved [TS-3.1] [RUFF-SUP-373] exception
            primary.add_note(
                "Harness diagnostic collection failed: "
                f"{type(diagnostic_error).__name__}: {diagnostic_error}"
            )

    @property
    def context(self) -> WeftContext:
        if self._context is None:
            self._context = build_context(spec_context=self.root)
        return self._context

    # ------------------------------------------------------------------
    # Resource tracking
    # ------------------------------------------------------------------
    def register_pid(
        self,
        pid: int,
        tid: str | None = None,
        *,
        kind: str = "owner",
        create_time: float | None = None,
    ) -> None:
        if pid > 0 and not self._should_skip_pid(pid):
            self._registered_pids.add(pid)
            self._registered_pid_create_times[pid] = (
                process_create_time(pid) if create_time is None else create_time
            )
            if kind == "managed":
                self._registered_managed_pids.add(pid)
            else:
                self._registered_owner_pids.add(pid)
        if tid:
            self._registered_tids.add(tid)

    def register_tid(self, tid: str) -> None:
        if tid:
            self._registered_tids.add(tid)

    def register_manager_tid(self, tid: str) -> None:
        if tid:
            self._registered_manager_tids.add(tid)

    def register_context_root(
        self, root: Path, *, env: Mapping[str, str] | None = None
    ) -> None:
        """Record a context root a CLI call provisioned, for teardown to stop.

        A CLI call can start a Manager, and so the context's internal
        services, in a context other than the harness's own: a run from a
        foreign working directory, or a TaskSpec bound to another
        ``weft_context``. Services outlive their Manager ([MA-1] item 7), so
        teardown stops each recorded context as ``weft system stop`` would.
        ``env`` is the environment the CLI ran with; teardown resolves the
        root through it, so it reads the broker target, and on PostgreSQL the
        schema, that the CLI used. One root is recorded once per distinct set
        of ``WEFT_*`` and ``BROKER_*`` settings, since those select its broker
        target. The harness's own root is not recorded.

        Spec: docs/specifications/08-Testing_Strategy.md [TS-0];
        docs/specifications/03-Manager_Architecture.md [MA-1] item 7, [MA-3].
        """

        resolved = root.expanduser().resolve()
        if resolved == Path(self.root).resolve():
            return
        environment = dict(os.environ if env is None else env)
        settings = frozenset(
            (name, value)
            for name, value in environment.items()
            if name.startswith(("WEFT_", "BROKER_"))
        )
        self._registered_context_roots.setdefault((resolved, settings), environment)

    def registered_tids(self) -> set[str]:
        return set(self._registered_tids)

    def registered_manager_tids(self) -> set[str]:
        return set(self._registered_manager_tids)

    def ensure_foreground_manager(self, *, timeout: float = 10.0) -> dict[str, object]:
        """Start an in-process manager for tests that are not about bootstrap."""

        records = self._list_active_manager_records()
        if records:
            record = records[0]
            tid = record.get("tid")
            if isinstance(tid, str):
                self.register_manager_tid(tid)
            return record

        context = self.context
        manager_tid = generate_tid(context)
        spec = build_manager_spec(
            context,
            manager_tid,
            idle_timeout_override=0.0,
        )
        spec_payload = spec.model_dump(mode="python")
        spec_payload["spec"]["enable_process_title"] = False
        spec = type(spec).model_validate(
            spec_payload,
            context={"auto_expand": False},
        )
        manager_runtime_handle = RunnerHandle(
            runner="host",
            kind="supervised-process",
            id=str(os.getpid()),
            control={"authority": "external-supervisor"},
            observations={
                "host_pids": [os.getpid()],
                "liveness_provider": TEST_HARNESS_LIVENESS_PROVIDER,
            },
            metadata={
                "supervisor": "weft-test-harness",
                "manager_tid": manager_tid,
            },
        )
        register_runtime_liveness_probe(
            TEST_HARNESS_LIVENESS_PROVIDER,
            _test_harness_runtime_liveness,
        )
        manager_config = dict(context.config)
        manager_config["MANAGER_RUNTIME_HANDLE_JSON"] = json.dumps(
            manager_runtime_handle.to_dict()
        )
        manager = Manager(context.broker_target, spec, config=manager_config)
        stop_event = threading.Event()

        def _serve_inline_manager() -> None:
            with manager.drive_scope():
                while not stop_event.is_set() and not manager.should_stop:
                    manager.process_once()
                    # Retain the embedding driver's existing 10 ms stop bound,
                    # while exercising the real reactor notification path.
                    manager.wait_for_activity(timeout=0.01)

        thread = threading.Thread(
            target=_serve_inline_manager,
            name=f"weft-test-manager-{manager_tid}",
            daemon=True,
        )
        thread.start()
        self._inline_managers.append((manager, thread, stop_event))
        # Publish only after start() returns: pre-start evidence stays unknown.
        _inline_manager_threads[manager_tid] = thread
        self.register_manager_tid(manager_tid)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            records = self._list_active_manager_records()
            if records:
                record = records[0]
                tid = record.get("tid")
                if isinstance(tid, str):
                    self.register_manager_tid(tid)
                return record
            if not thread.is_alive():
                raise AssertionError(
                    "Inline manager exited before becoming active: "
                    f"status={manager.taskspec.state.status!r}"
                )
            time.sleep(0.05)

        raise AssertionError("Timed out waiting for inline manager readiness")

    @staticmethod
    def _format_debug_payload(payload: object) -> str:
        try:
            decoded = json.loads(payload) if isinstance(payload, str) else payload
            return json.dumps(decoded, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(payload)

    def _peek_queue_lines(
        self,
        name: str,
        *,
        persistent: bool,
        limit: int = 20,
    ) -> list[str]:
        queue = Queue(
            name,
            db_path=self.context.broker_target,
            persistent=persistent,
            config=self.context.broker_config,
        )
        try:
            entries = queue.peek_many(limit=limit, with_timestamps=True) or []
        except Exception:  # noqa: BLE001 approved [TS-3.1] [RUFF-SUP-315] exception
            # Timeout diagnostics must not replace the primary failure or expose
            # queue names, payloads, or backend exception text.
            return ["<queue read unavailable>"]
        finally:
            queue.close()

        formatted: list[str] = []
        for entry in entries[-limit:]:
            if isinstance(entry, tuple) and len(entry) == 2:
                payload, ts = entry
            else:
                payload, ts = entry, None
            formatted.append(f"    ts={ts}: {self._format_debug_payload(payload)}")
        return formatted

    def _task_log_tail_lines(self, tid: str, *, limit: int = 10) -> list[str]:
        queue = Queue(
            WEFT_GLOBAL_LOG_QUEUE,
            db_path=self.context.broker_target,
            persistent=False,
            config=self.context.broker_config,
        )
        try:
            matching: list[str] = []
            for data, ts in iter_queue_json_entries(queue):
                if data.get("tid") != tid and data.get("child_tid") != tid:
                    continue
                matching.append(f"    ts={ts}: {self._format_debug_payload(data)}")
        finally:
            queue.close()
        return matching[-limit:]

    def dump_completion_timeout_state(self, tid: str) -> str:
        lines = [
            "Task completion timeout snapshot:",
            f"  tid={tid}",
        ]

        latest_task_payload = self._latest_task_payloads().get(tid)
        latest_event = (
            latest_task_payload.get("event")
            if latest_task_payload is not None
            else None
        )
        lines.append(f"  latest_task_event={latest_event or '<missing>'}")
        task_state_pid = self._task_state_pid(latest_task_payload)
        if task_state_pid is not None:
            lines.append(f"  latest_task_state_pid={task_state_pid}")

        latest_mapping = self._latest_tid_state_payloads().get(tid)
        if latest_mapping is None:
            lines.append("  latest_tid_state=<missing>")
            candidate_pids: list[int] = []
        else:
            lines.append(
                f"  latest_tid_state={self._format_debug_payload(latest_mapping)}"
            )
            candidate_pids = self._mapping_host_pids(latest_mapping)

        deduped_candidate_pids = sorted(set(candidate_pids))
        lines.append(f"  candidate_pids={deduped_candidate_pids}")
        live_candidate_pids = [
            pid
            for pid in deduped_candidate_pids
            if not self._should_skip_pid(pid) and self._pid_alive(pid)
        ]
        lines.append(f"  live_candidate_pids={live_candidate_pids}")
        lines.append(f"  registered_live_pids={self._live_registered_pids()}")

        outbox_name = f"T{tid}.{QUEUE_OUTBOX_SUFFIX}"
        outbox_queue = Queue(
            outbox_name,
            db_path=self.context.broker_target,
            persistent=True,
            config=self.context.broker_config,
        )
        try:
            outbox_message = outbox_queue.peek_one()
        finally:
            outbox_queue.close()

        lines.append(f"  outbox_present={outbox_message is not None}")
        if outbox_message is not None:
            lines.append(f"  outbox_head={self._format_debug_payload(outbox_message)}")

        lines.append("  spawn_queue_tail:")
        lines.extend(
            self._peek_queue_lines(
                WEFT_SPAWN_REQUESTS_QUEUE, persistent=False, limit=10
            )
            or ["    <empty>"]
        )
        lines.append("  internal_spawn_queue_tail:")
        lines.extend(
            self._peek_queue_lines(
                WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE,
                persistent=False,
                limit=10,
            )
            or ["    <empty>"]
        )

        for manager_tid in sorted(self._registered_manager_tids):
            for suffix in (QUEUE_RESERVED_SUFFIX, QUEUE_INTERNAL_RESERVED_SUFFIX):
                queue_name = f"T{manager_tid}.{suffix}"
                lines.append(f"  {queue_name}_tail:")
                lines.extend(
                    self._peek_queue_lines(queue_name, persistent=False, limit=10)
                    or ["    <empty>"]
                )

        lines.append("  task_log_tail:")
        lines.extend(self._task_log_tail_lines(tid, limit=10) or ["    <empty>"])

        lines.append(self.dump_debug_state())
        return "\n".join(lines)

    def dump_debug_state(self) -> str:
        """Return a human-readable snapshot of harness state for debugging."""

        lines: list[str] = [
            "WeftTestHarness snapshot:",
            f"  root={self.root}",
            f"  registered_tids={sorted(self._registered_tids)}",
            f"  registered_manager_tids={sorted(self._registered_manager_tids)}",
            f"  registered_pids={sorted(self._registered_pids)}",
            f"  cleanup_diagnostics={self._cleanup_diagnostics}",
        ]

        frames = sys._current_frames()
        for thread in threading.enumerate():
            lines.append(f"  thread={thread.name!r} ident={thread.ident}")
            frame = frames.get(thread.ident) if thread.ident is not None else None
            if frame is not None:
                lines.extend(traceback.format_stack(frame))
        for manager, thread, _stop in self._inline_managers:
            lines.append(
                f"  inline_manager={manager.tid} driver_alive={thread.is_alive()} "
                f"lifecycle={manager._task_lifecycle.value}"
            )
            for tid, child in manager._child_processes.copy().items():
                lines.append(
                    f"  child={tid} pid={child.process.pid} "
                    f"exitcode={child.process.exitcode} alive={child.process.is_alive()}"
                )

        context = self._context
        if context is None:
            lines.append("  context=uninitialized")
            return "\n".join(lines)

        lines.append(f"  database_path={context.database_path}")

        registry_dump = self._peek_queue_lines(
            WEFT_SERVICES_REGISTRY_QUEUE,
            persistent=False,
            limit=10,
        )
        lines.append("  registry_tail:")
        lines.extend(registry_dump or ["    <empty>"])

        log_dump = self._peek_queue_lines(
            WEFT_GLOBAL_LOG_QUEUE,
            persistent=False,
            limit=10,
        )
        lines.append("  log_tail:")
        lines.extend(log_dump or ["    <empty>"])

        return "\n".join(lines)

    def dump_broker_queue_state(self, *, limit: int = 10) -> str:
        """Return queue tails even when a timed-out CLI never printed a TID."""

        context = self._context
        if context is None:
            return "Broker queue snapshot:\n  context=uninitialized"

        queue_names: list[str] = []
        try:
            with context.broker() as broker:
                queue_names = sorted(broker.list_queues())
        except Exception:  # noqa: BLE001 approved [TS-3.1] [RUFF-SUP-315] exception
            queue_names = []

        interesting = [
            WEFT_SERVICES_REGISTRY_QUEUE,
            WEFT_SPAWN_REQUESTS_QUEUE,
            WEFT_INTERNAL_SPAWN_REQUESTS_QUEUE,
            WEFT_GLOBAL_LOG_QUEUE,
        ]
        interesting.extend(
            name
            for name in queue_names
            if name.startswith(("T", "once_override.", "continuous_override."))
        )

        lines = [
            "Broker queue snapshot:",
            f"  queue_count={len(queue_names) if queue_names else '<unavailable>'}",
        ]
        for name in dict.fromkeys(interesting):
            lines.append(f"  {name}_tail:")
            lines.extend(
                self._peek_queue_lines(name, persistent=False, limit=limit)
                or ["    <empty>"]
            )
        return "\n".join(lines)

    def wait_for_completion(  # noqa: C901 approved [TS-3.1] [RUFF-SUP-217] exception
        self,
        tid: str,
        timeout: float = DEFAULT_TASK_COMPLETION_TIMEOUT,
    ) -> None:
        iterations = 0
        started_at = time.monotonic()
        try:
            log_queue = Queue(
                WEFT_GLOBAL_LOG_QUEUE,
                db_path=self.context.broker_target,
                persistent=True,
                config=self.context.broker_config,
            )
            deadline = time.time() + timeout
            cursor_floor: int | None = int(tid) - 1 if tid.isdigit() else None
            high_watermark: int | None = cursor_floor
            try:
                while time.time() < deadline:
                    iterations += 1
                    scan_since = high_watermark
                    if high_watermark is not None:
                        scan_since = high_watermark - COMPLETION_WAIT_REORDER_WINDOW_NS
                        if cursor_floor is not None:
                            scan_since = max(cursor_floor, scan_since)
                    for data, ts in iter_queue_json_entries(
                        log_queue,
                        since_timestamp=scan_since,
                    ):
                        if scan_since is not None and ts <= scan_since:
                            continue
                        if high_watermark is None or ts > high_watermark:
                            high_watermark = ts
                        if data.get("tid") != tid:
                            continue
                        event = data.get("event")
                        if event == "work_completed":
                            return
                        if event in {
                            "work_failed",
                            "work_timeout",
                            "work_limit_violation",
                            "control_stop",
                            "control_kill",
                            "task_signal_stop",
                            "task_signal_kill",
                        }:
                            raise RuntimeError(
                                f"Task {tid} reported {event}\n"
                                f"Terminal event: {json.dumps(data, sort_keys=True)}"
                            )
                    # SimpleBroker has no blocking read-with-timeout API.
                    # Polling iter_queue_json_entries is the only mechanism
                    # short of a QueueWatcher (which polls internally). 50 ms
                    # is the standard interval across test wait helpers.
                    time.sleep(0.05)
            finally:
                log_queue.close()

            # Fallback: inspect task outbox directly in case log events were missed.
            outbox_name = f"T{tid}.{QUEUE_OUTBOX_SUFFIX}"
            outbox_queue = Queue(
                outbox_name,
                db_path=self.context.broker_target,
                persistent=True,
                config=self.context.broker_config,
            )
            try:
                message = outbox_queue.peek_one()
                if message is not None:
                    return
            finally:
                outbox_queue.close()

            raise TimeoutError(
                f"Timed out waiting for task {tid}\n"
                f"{self.dump_completion_timeout_state(tid)}"
            )
        except RuntimeError as failure:
            # The queue/iterator has unwound before collecting more broker data.
            # Yield-fixture teardown receives no test exception, so save here.
            self.register_tid(tid)
            self._attach_failure_diagnostics(failure)
            raise
        finally:
            self._completion_wait_stats.append(
                {
                    "iterations": float(iterations),
                    "duration": time.monotonic() - started_at,
                }
            )

    def wait_for_terminal_state(
        self,
        tid: str,
        timeout: float = DEFAULT_TASK_COMPLETION_TIMEOUT,
        *,
        expected_status: str = "completed",
    ) -> None:
        """Wait until task-log evidence proves *tid* reached a terminal status."""

        iterations = 0
        started_at = time.monotonic()
        try:
            log_queue = Queue(
                WEFT_GLOBAL_LOG_QUEUE,
                db_path=self.context.broker_target,
                persistent=True,
                config=self.context.broker_config,
            )
            deadline = time.time() + timeout
            cursor_floor: int | None = int(tid) - 1 if tid.isdigit() else None
            high_watermark: int | None = cursor_floor
            try:
                while time.time() < deadline:
                    iterations += 1
                    scan_since = high_watermark
                    if high_watermark is not None:
                        scan_since = high_watermark - COMPLETION_WAIT_REORDER_WINDOW_NS
                        if cursor_floor is not None:
                            scan_since = max(cursor_floor, scan_since)
                    for data, ts in iter_queue_json_entries(
                        log_queue,
                        since_timestamp=scan_since,
                    ):
                        if scan_since is not None and ts <= scan_since:
                            continue
                        if high_watermark is None or ts > high_watermark:
                            high_watermark = ts
                        if data.get("tid") != tid:
                            continue
                        status = self._terminal_status_from_task_log(data)
                        if status is None:
                            continue
                        if status == expected_status:
                            return
                        raise RuntimeError(
                            f"Task {tid} reached terminal status {status!r}; "
                            f"expected {expected_status!r}"
                        )
                    time.sleep(0.05)
            finally:
                log_queue.close()

            raise TimeoutError(
                f"Timed out waiting for task {tid} terminal state "
                f"{expected_status!r}\n{self.dump_completion_timeout_state(tid)}"
            )
        finally:
            self._completion_wait_stats.append(
                {
                    "iterations": float(iterations),
                    "duration": time.monotonic() - started_at,
                }
            )

    @staticmethod
    def _terminal_status_from_task_log(data: dict[str, object]) -> str | None:
        return terminal_record_status(data)

    def report_completion_wait_stats(self) -> list[dict[str, float]]:
        """Return polling statistics from prior wait_for_completion calls.

        Each entry has ``iterations`` (loop passes executed in the poll
        loop) and ``duration`` (wall-clock seconds from call entry to
        return or raise). Used to measure the polling cost of
        SimpleBroker's no-blocking-read constraint. See docs/lessons.md
        "2026-04-27 Test Sleep Hygiene".
        """
        return list(self._completion_wait_stats)

    def cleanup_diagnostics(self) -> list[str]:
        """Return what cleanup had to escalate or terminate, so a leak is visible.

        Spec: docs/specifications/08-Testing_Strategy.md [TS-0];
        docs/specifications/03-Manager_Architecture.md [MA-3] (system stop).
        """
        return list(self._cleanup_diagnostics)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------
    def cleanup(self, *, preserve_database: bool = False) -> None:
        if self._closed:
            return

        try:
            # Driver closure must precede any registry or database disposal.
            # BaseTask.cleanup() may return while an active turn still owns it.
            self._stop_inline_managers()
            self._stop_registered_contexts()
            if preserve_database:
                self._cleanup_preserving_database()
                self._detach_tempdir_finalizer()
                return

            self._stop_active_managers(
                force=True,
                drain_registry=True,
                stop_tasks=True,
            )
            self._collect_pid_mappings()
            self._wait_for_registered_pids_to_exit()
            if not preserve_database:
                self._terminate_registered_pids()
                self._close_live_database_queues()
                self._wait_for_database_files_releasable()
                self._remove_database_files()
                cleanup_prepared_roots(self.root)
                cleaned_roots: set[Path] = set()
                for (root, _settings), env in self._registered_context_roots.items():
                    if root not in cleaned_roots:
                        cleanup_postgres_schema_for_root(root, env=env)
                        cleaned_roots.add(root)
                self._registered_context_roots.clear()
        finally:
            self._restore_cwd()
            self._restore_environment()
            if self._inline_managers:
                # A failed stop retains ownership and storage for retry. Even
                # TemporaryDirectory's GC finalizer must not remove live data.
                self._detach_tempdir_finalizer()
            else:
                try:
                    if not preserve_database:
                        self._cleanup_tempdir()
                finally:
                    self._closed = True

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _stop_inline_managers(self) -> None:
        cleanup_join_timeout = max(6.0, min(self._manager_timeout, 10.0))
        for manager, _thread, stop_event in self._inline_managers:
            stop_event.set()
            manager.stop(join=False)
        for manager, thread, _stop_event in self._inline_managers:
            thread.join(timeout=INLINE_MANAGER_DRIVER_STOP_TIMEOUT_SECONDS)
            if thread.is_alive():
                manager.cleanup()
                thread.join(timeout=cleanup_join_timeout)
        self._inline_managers[:] = [
            entry for entry in self._inline_managers if entry[1].is_alive()
        ]
        if self._inline_managers:
            tids = [manager.tid for manager, _thread, _stop in self._inline_managers]
            raise RuntimeError(
                f"Failed to stop inline manager drivers {tids}; "
                f"retaining harness storage at {self.root} for cleanup retry"
            )

    def _patch_environment(self) -> None:
        overrides = {
            "WEFT_MANAGER_REUSE_ENABLED": "0",
            "WEFT_MANAGER_LIFETIME_TIMEOUT": str(self._manager_timeout),
            "WEFT_TASK_MONITOR_ENABLED": "0",
            "WEFT_LIVENESS_MONITOR_ENABLED": "0",
        }
        if os.environ.get("BROKER_TEST_BACKEND", "sqlite") == "sqlite":
            overrides.update(
                {
                    "WEFT_DEFAULT_DB_LOCATION": str(self.root),
                    "WEFT_DEFAULT_DB_NAME": self.DEFAULT_DB_NAME,
                    "BROKER_DEFAULT_DB_LOCATION": str(self.root),
                    "BROKER_DEFAULT_DB_NAME": self.DEFAULT_DB_NAME,
                }
            )
        for key, value in overrides.items():
            if key not in self._original_env:
                self._original_env[key] = os.environ.get(key)
            os.environ[key] = value

    def _initialize_context_with_retry(self) -> None:
        """Initialize the harness context, retrying transient SQLite setup stalls."""

        for attempt in range(CONTEXT_SETUP_RETRY_MAX_ATTEMPTS):
            try:
                _ = self.context
                return
            except RuntimeError as exc:
                if (
                    attempt >= CONTEXT_SETUP_RETRY_MAX_ATTEMPTS - 1
                    or not self._is_transient_sqlite_setup_error(exc)
                ):
                    raise
                self._context = None
                gc.collect()
                time.sleep(CONTEXT_SETUP_RETRY_SLEEP_SECONDS * (attempt + 1))

    @staticmethod
    def _is_transient_sqlite_setup_error(exc: RuntimeError) -> bool:
        if os.environ.get("BROKER_TEST_BACKEND", "sqlite") != "sqlite":
            return False
        message = str(exc).lower()
        return any(marker in message for marker in SQLITE_SETUP_DEADLINE_MARKERS)

    def _restore_environment(self) -> None:
        for key, original in self._original_env.items():
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original
        self._original_env.clear()

    def _restore_cwd(self) -> None:
        if self._orig_cwd is not None:
            try:
                os.chdir(self._orig_cwd)
            except FileNotFoundError:
                pass
            self._orig_cwd = None

    def _load_tid_state_entries(self) -> list[tuple[dict[str, object], int]]:
        """Read every mapping row with its broker message id, best effort.

        The full lazy generator replaces the old fixed 2,048-row prefix so
        discovery cannot miss the current owner once the queue outgrows any
        fixed window. Broker failures stay a defensive harness boundary and
        yield whatever was read; the queue handle closes on every path.
        """

        entries: list[tuple[dict[str, object], int]] = []
        try:
            with self.context.broker() as broker:
                for tid in list_task_state_tids(self.context, broker=broker):
                    for row in iter_task_state_rows(self.context, tid, broker=broker):
                        if row.malformed_reason is None and row.payload is not None:
                            entries.append((row.payload, row.raw.message_id))
        except (BrokerError, OSError, RuntimeError):  # pragma: no cover - defensive
            return entries
        return entries

    def _load_tid_state_payloads(self) -> list[dict[str, object]]:
        return [payload for payload, _message_id in self._load_tid_state_entries()]

    def _latest_tid_state_payloads(self) -> dict[str, dict[str, object]]:
        latest: dict[str, tuple[int, dict[str, object]]] = {}
        for data, message_id in self._load_tid_state_entries():
            full_tid = data.get("full")
            if isinstance(full_tid, str) and full_tid:
                previous = latest.get(full_tid)
                if previous is None or previous[0] <= message_id:
                    latest[full_tid] = (message_id, data)
        return {full: data for full, (_message_id, data) in latest.items()}

    @staticmethod
    def _mapping_role(data: dict[str, object]) -> str | None:
        role = data.get("role")
        if isinstance(role, str) and role:
            return role
        return None

    def _mapping_owner_pid(self, data: dict[str, object]) -> int | None:
        host_pids = self._mapping_host_pids(data)
        return host_pids[0] if host_pids else None

    @staticmethod
    def _mapping_runtime_handle(
        data: dict[str, object],
    ) -> RunnerHandle | None:
        runtime_handle = data.get("runtime_handle")
        if not isinstance(runtime_handle, dict):
            return None
        try:
            return RunnerHandle.from_dict(runtime_handle)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _mapping_host_processes(
        cls, data: dict[str, object]
    ) -> list[tuple[int, float | None]]:
        handle = cls._mapping_runtime_handle(data)
        return list(handle.scoped_host_processes()) if handle is not None else []

    @classmethod
    def _mapping_host_pids(cls, data: dict[str, object]) -> list[int]:
        return [pid for pid, _create_time in cls._mapping_host_processes(data)]

    def _mapping_has_safe_owner(self, data: dict[str, object]) -> bool:
        owner_pid = self._mapping_owner_pid(data)
        return isinstance(owner_pid, int) and self._should_skip_pid(owner_pid)

    def _pid_matches_mapping_identity(
        self,
        pid: int,
        create_time: float | None,
    ) -> bool:
        if create_time is None:
            return self._pid_alive(pid)
        return pid_matches_create_time(pid, create_time)

    def _latest_task_events(self) -> dict[str, str]:
        return {
            tid: event
            for tid, payload in self._latest_task_payloads().items()
            if isinstance(event := payload.get("event"), str)
        }

    def _latest_task_payloads(self) -> dict[str, dict[str, object]]:
        queue = Queue(
            WEFT_GLOBAL_LOG_QUEUE,
            db_path=self.context.broker_target,
            persistent=False,
            config=self.context.broker_config,
        )
        latest: dict[str, dict[str, object]] = {}
        try:
            for data, _timestamp in iter_queue_json_entries(queue):
                tid = data.get("tid")
                if isinstance(tid, str):
                    latest[tid] = dict(data)
        finally:
            queue.close()
        return latest

    @staticmethod
    def _task_state_pid(data: dict[str, object] | None) -> int | None:
        if data is None:
            return None
        state = data.get("state")
        if not isinstance(state, dict):
            return None
        pid = state.get("pid")
        if isinstance(pid, int):
            return pid
        return None

    def _live_task_tids_from_mappings(self) -> list[str]:
        live_tids: list[str] = []
        terminal_events = self._latest_task_events()
        for full_tid, data in self._latest_tid_state_payloads().items():
            if (
                full_tid in self._registered_manager_tids
                or self._mapping_role(data) == "manager"
                or self._mapping_has_safe_owner(data)
                or terminal_events.get(full_tid) in TERMINAL_TASK_EVENTS
            ):
                continue

            candidate_processes = self._mapping_host_processes(data)

            if any(
                pid > 0
                and not self._should_skip_pid(pid)
                and self._pid_matches_mapping_identity(pid, create_time)
                for pid, create_time in candidate_processes
            ):
                live_tids.append(full_tid)

        return sorted(set(live_tids))

    def _cleanup_candidate_task_tids(self) -> list[str]:
        """Return non-terminal task tids that still merit cleanup fan-out.

        ``_registered_tids`` is historical. Teardown should not send STOP/KILL
        to every task the test ever observed, only to tasks whose latest
        mapping still looks active and whose latest task-log event is not
        terminal.
        """

        candidate_tids: list[str] = []
        terminal_events = self._latest_task_events()
        for full_tid, data in self._latest_tid_state_payloads().items():
            role = self._mapping_role(data)
            if (
                full_tid in self._registered_manager_tids
                or role == "manager"
                # Internal services are stopped by registry record through
                # `_stop_context_services`, with their identity captured
                # while their snapshot still exists; a generic STOP or KILL
                # here would retire the snapshot first and leave an active
                # registry row that `stop_system` can only wait out.
                or role in INTERNAL_SERVICE_ROLES
                or self._mapping_has_safe_owner(data)
                or terminal_events.get(full_tid) in TERMINAL_TASK_EVENTS
            ):
                continue
            candidate_tids.append(full_tid)

        return sorted(set(candidate_tids))

    def _list_active_manager_records(
        self, context: WeftContext | None = None
    ) -> list[dict[str, object]]:
        context = self.context if context is None else context
        queue = Queue(
            WEFT_SERVICES_REGISTRY_QUEUE,
            db_path=context.broker_target,
            persistent=False,
            config=context.broker_config,
        )
        latest: dict[str, tuple[dict[str, object], int]] = {}
        try:
            for payload, timestamp in iter_queue_json_entries(queue):
                projected = project_manager_service_record(
                    payload,
                    timestamp=timestamp,
                    service_key=manager_service_key(context),
                )
                if projected is None:
                    continue
                tid = projected["tid"]
                record = dict(projected)
                previous = latest.get(tid)
                if previous is None or previous[1] < timestamp:
                    latest[tid] = (record, timestamp)
        finally:
            queue.close()

        active_records: list[dict[str, object]] = []
        for record, _timestamp in latest.values():
            if not is_canonical_manager_record(record):
                continue
            if record.get("status") != "active":
                continue
            handle = self._mapping_runtime_handle(record)
            if (
                handle is not None
                and handle.observations.get("liveness_provider")
                == TEST_HARNESS_LIVENESS_PROVIDER
            ):
                if (
                    handle.metadata.get("manager_tid") != record.get("tid")
                    or _test_harness_runtime_liveness(handle, 0.0) != "live"
                ):
                    continue
            elif not any(
                self._pid_matches_mapping_identity(pid, create_time)
                for pid, create_time in self._mapping_host_processes(record)
            ):
                continue
            active_records.append(record)
        active_records.sort(key=lambda item: int(str(item.get("tid", "0"))))
        return active_records

    def _record_names_this_process(self, record: dict[str, object]) -> bool:
        """Return whether a Manager record's host PIDs are all this process's own.

        Inline Managers run in the test process; fabricated records in the
        harness tests name it too. Such a record cannot be settled by a
        process exit, so the forced Manager stop must not wait on it.
        """

        pids = [pid for pid in self._mapping_host_pids(record) if pid > 0]
        return bool(pids) and all(self._should_skip_pid(pid) for pid in pids)

    def _cleanup_manager_records(self) -> dict[str, dict[str, object]]:
        manager_records: dict[str, dict[str, object]] = {}
        for record in self._list_active_manager_records():
            tid = record.get("tid")
            if isinstance(tid, str):
                self.register_manager_tid(tid)
                manager_records[tid] = record
        for tid in self._manager_tids_from_startup_logs():
            self.register_manager_tid(tid)
        for tid in self._registered_manager_tids:
            manager_records.setdefault(tid, {"tid": tid})
        return manager_records

    def _manager_tids_from_startup_logs(self) -> set[str]:
        if self._context is None:
            return set()

        startup_dir = self.context.logs_dir / MANAGER_STARTUP_LOG_DIRNAME
        try:
            paths = list(startup_dir.glob("manager-*.stderr.log"))
        except OSError:
            return set()

        tids: set[str] = set()
        for path in paths:
            name = path.name
            prefix = "manager-"
            suffix = ".stderr.log"
            if not name.startswith(prefix) or not name.endswith(suffix):
                continue
            tid = name[len(prefix) : -len(suffix)]
            if tid.isdigit():
                tids.add(tid)
        return tids

    def _send_manager_stop(self, tid: str, *, record: dict[str, object]) -> None:
        ctrl_in = record.get("ctrl_in")
        queue_name = (
            ctrl_in if isinstance(ctrl_in, str) and ctrl_in else f"T{tid}.ctrl_in"
        )
        for pid, create_time in self._mapping_host_processes(record):
            self.register_pid(pid, kind="owner", create_time=create_time)
        queue = Queue(
            queue_name,
            db_path=self.context.broker_target,
            persistent=False,
            config=self.context.broker_config,
        )
        try:
            queue.write(encode_control_message(CONTROL_STOP))
        finally:
            queue.close()

    def _send_task_stop(self, tid: str) -> bool:
        try:
            task_cmd._send_control(self.context, tid, CONTROL_STOP)
        except CommandExecutionError as exc:
            if str(exc) != f"observation metadata unavailable for task {tid}":
                raise
            # Legacy/expired test observations have no authorized route. Scoped
            # registered PID cleanup below remains responsible for their processes.
            return False
        return True

    def _stop_active_managers(  # noqa: C901 approved [TS-3.1] [RUFF-SUP-233] exception
        self,
        *,
        force: bool = True,
        drain_registry: bool = True,
        stop_tasks: bool = True,
    ) -> None:
        context_path = self.context.root
        issued_task_stops: set[str] = set()
        manager_records = self._cleanup_manager_records()
        stop_timeout = max(6.0, min(self._manager_timeout, 10.0))

        for tid, record in sorted(manager_records.items()):
            self._send_manager_stop(tid, record=record)

        # Services outlive a Manager stop ([MA-1] item 7) and their mapped
        # PIDs would otherwise hold every pass of the wait loop below for its
        # full second; stop them by registry record first, so the loop waits
        # only for the Manager and user tasks.
        self._stop_context_services(timeout=stop_timeout, force=force)
        for _ in range(3):
            self._collect_pid_mappings()
            if stop_tasks:
                task_tids = [
                    tid
                    for tid in self._cleanup_candidate_task_tids()
                    if tid not in issued_task_stops
                ]
                if task_tids:
                    for tid in task_tids:
                        if self._send_task_stop(tid) is not False:
                            issued_task_stops.add(tid)
            live_pids = self._wait_for_registered_pids_to_exit(timeout=1.0)
            if not live_pids:
                break

        if force and issued_task_stops:
            # KILL waits for terminal evidence; a fabricated task row with no
            # live process can never supply it and would wait out the whole
            # confirmation window. Escalate only where a process still runs.
            still_live = set(self._live_task_tids_from_mappings())
            for tid in sorted(issued_task_stops & still_live):
                try:
                    task_cmd.kill_tasks([tid], context_path=context_path)
                except CommandExecutionError as exc:
                    if str(exc) != f"observation metadata unavailable for task {tid}":
                        raise
                    # STOP may have retired its route before force escalation.
                    # The registered PID path still checks process identity.

        if force:
            for tid in sorted(manager_records):
                record = manager_records[tid]
                if self._record_names_this_process(record):
                    # An inline Manager (or a fabricated record) names this
                    # very process: no process exit can ever settle it, and
                    # the forced stop would wait out its whole timeout. The
                    # Manager object is already stopped or never existed, so
                    # publish the stopped row the registry needs and move on.
                    manager_runtime._mark_manager_stopped(
                        self.context, tid, record=record
                    )
                    continue
                # A placeholder from `_registered_manager_tids` carries no
                # registry row; passing it as the record would stand in for
                # one and wait out the confirmation timeout. With no record,
                # `stop_manager` resolves the registry itself and returns at
                # once when nothing is there to stop.
                registry_record = record if record.get("status") is not None else None
                manager_runtime.stop_manager(
                    self.context,
                    registry_record,
                    tid=tid,
                    force=True,
                    timeout=stop_timeout,
                    stop_if_absent=True,
                )

        if issued_task_stops or manager_records:
            self._collect_pid_mappings()
            self._wait_for_registered_pids_to_exit()
            # Settlement window for Windows SQLite WAL/SHM handle release
            # after the last live PID exits. Added in f10d9d6 ("Fix Windows
            # preserve-database cleanup race"). Do not remove without
            # reproducing under tests/test_harness_registration.py on Windows.
            time.sleep(0.1)
        if drain_registry:
            self._drain_registry_queue()

    def _cleanup_preserving_database(self) -> None:  # noqa: C901 approved [TS-3.1] [RUFF-SUP-234] exception
        wait_budget = max(6.0, min(self._manager_timeout, 10.0))
        if _is_windows():
            # Windows can keep SQLite WAL/SHM handles around after the last
            # live PID exits, especially under CI load.
            wait_budget = max(wait_budget, 30.0)
        deadline = time.time() + wait_budget
        issued_worker_stops: set[str] = set()
        issued_task_stops: set[str] = set()
        quiescent_since: float | None = None
        lingering_task_deadline: float | None = None
        last_live_task_tids: list[str] = []
        last_live_pids: list[int] = []
        services_stopped = False

        while time.time() < deadline:
            self._collect_pid_mappings()

            manager_records = self._cleanup_manager_records()
            for tid, record in sorted(manager_records.items()):
                if tid in issued_worker_stops:
                    continue
                self._send_manager_stop(tid, record=record)
                issued_worker_stops.add(tid)
            if not services_stopped:
                # Services outlive their Manager [MA-1] item 7: stop them
                # by registry record once, not through the lingering window.
                self._stop_context_services(
                    timeout=max(0.0, deadline - time.time()), force=False
                )
                services_stopped = True
                continue

            last_live_task_tids = self._live_task_tids_from_mappings()
            last_live_pids = self._live_registered_pids()
            if last_live_task_tids:
                if lingering_task_deadline is None:
                    lingering_task_deadline = time.time() + 2.0
                elif time.time() >= lingering_task_deadline:
                    for tid in sorted(last_live_task_tids):
                        if tid in issued_task_stops:
                            continue
                        self._send_task_stop(tid)
                        issued_task_stops.add(tid)
            else:
                lingering_task_deadline = None
            if not last_live_task_tids and not last_live_pids:
                if quiescent_since is None:
                    quiescent_since = time.time()
                elif time.time() - quiescent_since >= 0.1:  # noqa: SIM102 approved [TS-3.1] [RUFF-SUP-240] exception
                    if self._database_files_releasable():
                        return
            else:
                quiescent_since = None

            # SimpleBroker provides no blocking primitive for "all PIDs
            # exited and DB files releasable"; psutil + filesystem checks
            # must be polled. Same family as wait_for_completion.
            time.sleep(0.05)

        # The blocking service stop can spend the whole budget before the loop
        # samples anything; the raise paths judge what survives now.
        self._collect_pid_mappings()
        last_live_task_tids = self._live_task_tids_from_mappings()
        last_live_pids = self._live_registered_pids()
        if last_live_task_tids:
            raise RuntimeError(
                "Cleanup left live task processes while preserve_database=True: "
                f"{last_live_task_tids}"
            )
        if last_live_pids:
            raise RuntimeError(
                f"Cleanup left live processes while preserve_database=True: {last_live_pids}"
            )
        if not self._database_files_releasable():
            locked_paths = [str(path) for path in self._database_candidate_paths()]
            raise RuntimeError(
                "Cleanup left database files in use while preserve_database=True: "
                f"{locked_paths}"
            )

    def _stop_context_services(self, *, timeout: float, force: bool) -> None:
        """Stop the context's services after the Manager, then reap survivors.

        `stop_internal_services` stops every live internal
        service by registry record. A service whose latest live registry row
        still names a live scoped host process afterwards is terminated
        through the registered-PID path, and every escalation, unreachable
        record, failure and termination is recorded in the cleanup
        diagnostics. Services already gone make this a no-op.

        Spec: docs/specifications/08-Testing_Strategy.md [TS-0];
        docs/specifications/03-Manager_Architecture.md [MA-1] item 7, [MA-3].
        """

        del force  # the harness has already stopped or reaped the Manager
        live_before = self._live_internal_service_processes()
        if not live_before:
            # Only a live service process can settle a registry STOP. Fabricated
            # service rows (duplicate candidates, dead registered PIDs, replayed
            # service families) have no process behind them and would make the
            # registry stop wait out its whole window for nothing.
            return
        # Register the service processes first: a service settles its registry
        # row and terminal snapshot before its process has fully exited, and on
        # Windows the root cannot be removed while the exiting process still
        # holds its SQLite handles; the registered-PID wait below covers that.
        for processes in live_before.values():
            for pid, create_time in processes:
                self.register_pid(pid, kind="managed", create_time=create_time)
        try:
            result = system_cmd.stop_internal_services(self.context, timeout=timeout)
        except WeftError as exc:
            self._record_cleanup_diagnostic(f"system stop failed: {exc}")
        else:
            if result.escalated:
                self._record_cleanup_diagnostic(
                    f"system stop escalated services {list(result.escalated)}"
                )
            if result.unreachable:
                self._record_cleanup_diagnostic(
                    f"system stop found unreachable services {list(result.unreachable)}"
                )
        self._wait_for_registered_pids_to_exit(timeout=timeout)
        for tid, processes in sorted(self._live_internal_service_processes().items()):
            for pid, create_time in processes:
                self.register_pid(pid, kind="managed", create_time=create_time)
                self._record_cleanup_diagnostic(
                    f"terminated service {tid} pid {pid} after system stop"
                )
                self._terminate_pid(pid)
        self._wait_for_registered_pids_to_exit(timeout=timeout)

    def _stop_registered_contexts(self) -> None:
        """Stop each recorded second context as ``weft system stop`` stops it.

        The harness's own context is stopped by its Manager and service paths;
        a second context a CLI call provisioned has no other owner. Each root
        is resolved under every configuration it was recorded with. A context
        with no live Manager or internal-service process is skipped. Otherwise
        its processes are named first, ``stop_system`` stops the Manager and
        then the services by registry record, and a process that outlives the
        stop window is terminated; every escalation, unreachable record,
        failure and termination is recorded in the cleanup diagnostics.

        Spec: docs/specifications/08-Testing_Strategy.md [TS-0];
        docs/specifications/03-Manager_Architecture.md [MA-1] item 7, [MA-3].
        """

        stop_timeout = max(6.0, min(self._manager_timeout, 10.0))
        for (root, _settings), env in self._registered_context_roots.items():
            try:
                context = self._registered_context(root, env)
                live = [] if context is None else self._live_context_processes(context)
            except (BrokerError, OSError, WeftError) as exc:
                self._record_cleanup_diagnostic(f"context {root} unreadable: {exc}")
                continue
            if context is None or not live:
                continue
            try:
                result = system_cmd.stop_system(
                    context, timeout=stop_timeout, force=True
                )
            except WeftError as exc:
                self._record_cleanup_diagnostic(
                    f"system stop of context {root} failed: {exc}"
                )
            else:
                if result.escalated:
                    self._record_cleanup_diagnostic(
                        f"system stop of context {root} escalated "
                        f"{list(result.escalated)}"
                    )
                if result.unreachable:
                    self._record_cleanup_diagnostic(
                        f"system stop of context {root} found unreachable "
                        f"services {list(result.unreachable)}"
                    )
            deadline = time.monotonic() + stop_timeout
            survivors = live
            while survivors and time.monotonic() < deadline:
                # psutil has no event-based exit API for processes that are not
                # this process's children; polling is required, as in
                # `_wait_for_registered_pids_to_exit`.
                time.sleep(0.05)
                survivors = [
                    (pid, create_time)
                    for pid, create_time in survivors
                    if self._pid_matches_mapping_identity(pid, create_time)
                ]
            for pid, create_time in survivors:
                self.register_pid(pid, kind="managed", create_time=create_time)
                self._record_cleanup_diagnostic(
                    f"terminated pid {pid} of context {root} after system stop"
                )
                self._terminate_pid(pid)

    @staticmethod
    def _registered_context(root: Path, env: Mapping[str, str]) -> WeftContext | None:
        """Resolve a recorded root as its CLI call did, or ``None`` if unused.

        Resolution runs under the recorded environment, so directory-name and
        backend settings select the project config and PostgreSQL schema the
        CLI used. A root that is gone, or a file-backed root whose database
        was never created, holds no runtime; resolving or reading it would
        create one. An invalid setting in that environment was already
        reported by the CLI call that applied it; re-resolving here ignores it
        the same way without repeating the configuration warning in the test
        process.
        """

        if not root.is_dir():
            return None
        with mock.patch.dict(os.environ, env, clear=True), warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", message=r"ignoring invalid ", category=UserWarning
            )
            context = build_context(
                spec_context=root, create_dirs=False, create_database=False
            )
        if context.database_path is not None and not context.database_path.exists():
            return None
        return context

    def _live_context_processes(
        self, context: WeftContext
    ) -> list[tuple[int, float | None]]:
        """Name the live Manager and internal-service host processes of a context."""

        processes = [
            (pid, create_time)
            for record in self._list_active_manager_records(context)
            for pid, create_time in self._mapping_host_processes(record)
            if not self._should_skip_pid(pid)
            and self._pid_matches_mapping_identity(pid, create_time)
        ]
        for service_processes in self._live_internal_service_processes(
            context
        ).values():
            processes.extend(service_processes)
        return processes

    def _live_internal_service_processes(
        self, context: WeftContext | None = None
    ) -> dict[str, list[tuple[int, float | None]]]:
        """Name live scoped host processes of each live internal service row."""

        context = self.context if context is None else context
        queue = Queue(
            WEFT_SERVICES_REGISTRY_QUEUE,
            db_path=context.broker_target,
            persistent=False,
            config=context.broker_config,
        )
        try:
            read = collect_service_owner_records(
                iter_queue_json_entries(queue), service_type=SERVICE_TYPE_MANAGED
            )
        finally:
            queue.close()
        live: dict[str, list[tuple[int, float | None]]] = {}
        for record in reduce_latest_by_service_owner(read.records):
            if (
                record.service_key not in INTERNAL_SERVICE_KEYS
                or record.status not in LIVE_SERVICE_STATUSES
            ):
                continue
            processes = [
                (pid, create_time)
                for pid, create_time in self._mapping_host_processes(
                    dict(record.payload)
                )
                if not self._should_skip_pid(pid)
                and self._pid_matches_mapping_identity(pid, create_time)
            ]
            if processes:
                live[record.owner_tid] = processes
        return live

    def _record_cleanup_diagnostic(self, entry: str) -> None:
        self._cleanup_diagnostics.append(entry)
        logger.warning("Harness cleanup at %s: %s", self.root, entry)

    def _drain_registry_queue(self) -> None:
        queue = Queue(
            WEFT_SERVICES_REGISTRY_QUEUE,
            db_path=self.context.broker_target,
            persistent=True,
            config=self.context.broker_config,
        )
        try:
            while queue.read_one() is not None:
                continue
        finally:
            queue.close()

    def _collect_pid_mappings(self) -> None:
        processes: dict[int, float | None] = {}
        for data in self._load_tid_state_payloads():
            full_tid = data.get("full")
            if isinstance(full_tid, str) and full_tid:
                if self._mapping_role(data) == "manager":
                    self.register_manager_tid(full_tid)
                elif (
                    full_tid not in self._registered_manager_tids
                    and full_tid not in self._registered_tids
                    and not self._mapping_has_safe_owner(data)
                ):
                    self.register_tid(full_tid)

            processes.update(self._mapping_host_processes(data))

        # Keep historical descendants and the last observed identity for each PID.
        for pid, create_time in processes.items():
            self.register_pid(pid, kind="managed", create_time=create_time)

    def _terminate_registered_pids(self) -> None:
        for pid in list(self._registered_managed_pids):
            if self._should_skip_pid(pid):
                continue
            self._terminate_pid(pid)
        self._registered_owner_pids.clear()
        self._registered_managed_pids.clear()
        self._registered_pids.clear()
        self._registered_pid_create_times.clear()

    def _live_registered_pids(self) -> list[int]:
        # Reap this process's exited multiprocessing children first: a detached
        # service of an inline Manager is one, and until reaped it is a zombie
        # that still answers to its PID.
        multiprocessing.active_children()
        return [
            pid
            for pid in self._registered_pids
            if not self._should_skip_pid(pid)
            and self._pid_matches_mapping_identity(
                pid,
                self._registered_pid_create_times.get(pid),
            )
        ]

    def _wait_for_registered_pids_to_exit(
        self, *, timeout: float | None = None
    ) -> list[int]:
        deadline = time.time() + (
            min(self._manager_timeout, 5.0) if timeout is None else timeout
        )
        while time.time() < deadline:
            live_pids = self._live_registered_pids()
            if not live_pids:
                return []
            # psutil has no event-based process-exit API. POSIX os.waitpid()
            # only handles direct children, but the harness waits for
            # arbitrary descendant PIDs registered by spawned managers.
            # Polling is required.
            time.sleep(0.05)
        return self._live_registered_pids()

    def _terminate_pid(self, pid: int) -> None:
        if pid <= 0:
            return
        if not self._pid_alive(pid):
            return
        if not self._pid_matches_mapping_identity(
            pid,
            self._registered_pid_create_times.get(pid),
        ):
            return
        try:
            terminated = terminate_process_tree(pid, timeout=self._manager_timeout)
        except Exception:  # noqa: BLE001 approved [TS-3.1] [RUFF-SUP-316] exception
            logger.warning("Failed to terminate registered harness process tree")
            return
        if pid in terminated or not self._pid_alive(pid):
            return

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        return pid_is_live(pid)

    def _mark_safe_pid(self, pid: int) -> None:
        if pid > 0:
            self._safe_pids.add(pid)

    def _compute_safe_pid_set(self) -> set[int]:
        safe_pids: set[int] = {self._self_pid}

        override = os.environ.get("WEFT_TEST_SAFE_PIDS")
        if override:
            for token in override.split(","):
                token = token.strip()
                if not token:
                    continue
                try:
                    safe_pids.add(int(token))
                except ValueError:
                    continue

        try:
            process = psutil.Process(self._self_pid)
        except psutil.Error:  # pragma: no cover - defensive
            return safe_pids

        for ancestor in process.parents():
            safe_pids.add(ancestor.pid)

        parent_pid = process.ppid()
        if parent_pid and parent_pid > 0:
            safe_pids.add(parent_pid)

        return safe_pids

    def _should_skip_pid(self, pid: int) -> bool:
        if pid <= 0:
            return True
        if pid in self._safe_pids:
            return True
        if self._is_ancestor_pid(pid):
            self._safe_pids.add(pid)
            return True
        return False

    def _is_ancestor_pid(self, pid: int) -> bool:
        if pid in {self._self_pid, 0}:
            return True
        try:
            process = psutil.Process(self._self_pid)
        except psutil.Error:  # pragma: no cover - defensive
            return False

        for ancestor in process.parents():
            if ancestor.pid == pid:
                return True
        return False

    def _remove_database_files(self) -> None:
        if self._context is None:
            return

        gc.collect()
        for path in self._database_candidate_paths():
            try:
                path.unlink(missing_ok=True)
            except PermissionError:
                # One-shot retry for Windows file-handle release. Same race
                # family as f10d9d6 / b23f8c5. Bounded retry, not a poll.
                time.sleep(0.05)
                try:
                    path.unlink(missing_ok=True)
                except PermissionError:
                    pass

    def _close_live_database_queues(self) -> None:
        """Close in-process SimpleBroker queues bound to this harness DB."""

        if self._context is None or self.context.database_path is None:
            return

        gc.collect()
        target_path = self._normalized_database_path(self.context.database_path)
        for obj in gc.get_objects():
            # isinstance can evaluate a lazy proxy's __class__ and initialize
            # unrelated application state. Only concrete Queue allocations own
            # handles here; their subclasses must still be closed.
            if not issubclass(type(obj), Queue):
                continue
            if not self._queue_targets_database(obj, target_path):
                continue
            try:
                obj.close()
            except Exception:  # pragma: no cover - cleanup best effort  # noqa: BLE001 approved [TS-3.1] [RUFF-SUP-287] exception
                logger.warning("Failed to close live harness database queue")
        gc.collect()

    @staticmethod
    def _normalized_database_path(path: Path | str) -> str:
        return os.path.normcase(os.path.realpath(os.fspath(path)))

    def _queue_targets_database(self, queue: Queue, database_path: str) -> bool:
        try:
            target = queue.db_target
        except AttributeError:
            # Another thread (for example a second harness's in-process
            # Manager) can still be inside Queue.__init__ when the heap scan
            # lists the object. Its target is not bound yet and it has opened
            # no connection, so this harness has nothing of it to close.
            return False
        target_path = getattr(target, "target_path", None)
        if target_path is None:
            target_path = getattr(target, "target", target)
        if not isinstance(target_path, (str, Path)):
            return False
        return self._normalized_database_path(target_path) == database_path

    def _wait_for_database_files_releasable(
        self, *, timeout: float | None = None
    ) -> bool:
        """Wait briefly for broker files to become releasable before deletion."""

        if self._context is None:
            return True

        wait_budget = min(self._manager_timeout, 5.0) if timeout is None else timeout
        if _is_windows():
            # The same Windows handle-release lag applies to ordinary harness
            # teardown. Without this probe, tempdir cleanup can race recently
            # exited broker users and surface as WinError 32.
            wait_budget = max(wait_budget, 30.0)

        deadline = time.time() + wait_budget
        while True:
            if self._database_files_releasable():
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.05)

    def _database_candidate_paths(self) -> list[Path]:
        return [path for path in self._database_artifact_paths() if path.exists()]

    def _database_artifact_paths(self) -> list[Path]:
        if self._context is None:
            return []

        base = self.context.database_path
        if base is None:
            return []

        return [base, Path(f"{base}-wal"), Path(f"{base}-shm")]

    def _database_files_releasable(self) -> bool:  # noqa: C901 approved [TS-3.1] [RUFF-SUP-235] exception
        candidates = self._database_candidate_paths()
        if not candidates:
            return True

        gc.collect()
        if os.name != "nt":
            return True

        renamed: list[tuple[Path, Path]] = []
        token = f".weft-release-probe-{os.getpid()}-{time.time_ns()}"
        try:
            for path in candidates:
                probe = path.with_name(f"{path.name}{token}")
                try:
                    path.replace(probe)
                except FileNotFoundError:
                    continue
                except PermissionError:
                    return False
                renamed.append((path, probe))
            return True
        finally:
            restore_errors: list[str] = []
            for original, probe in reversed(renamed):
                try:
                    if probe.exists():
                        probe.replace(original)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    restore_errors.append(f"{probe} -> {original}: {exc}")
            if restore_errors:
                raise RuntimeError(
                    "Failed to restore database files after release probe: "
                    + "; ".join(restore_errors)
                )

    def _cleanup_tempdir(self) -> None:
        last_error: OSError | None = None
        attempts = 0
        deadline = time.time() + (
            WINDOWS_TEMP_DIR_CLEANUP_TIMEOUT_SECONDS
            if _is_windows()
            else TEMP_DIR_CLEANUP_RETRY_SLEEP_SECONDS * TEMP_DIR_CLEANUP_MAX_ATTEMPTS
        )
        while True:
            attempts += 1
            gc.collect()
            try:
                self._tempdir.cleanup()
                return
            except FileNotFoundError:
                return
            except OSError as exc:
                if exc.errno not in {
                    errno.EACCES,
                    errno.ENOTEMPTY,
                    errno.EBUSY,
                    errno.EPERM,
                }:
                    raise
                last_error = exc
                if (
                    not _is_windows() and attempts >= TEMP_DIR_CLEANUP_MAX_ATTEMPTS
                ) or (_is_windows() and time.time() >= deadline):
                    break
                # Bounded retry for Windows ENOTEMPTY/EBUSY/EPERM during
                # tempdir cleanup. Same race family as f10d9d6, broadened
                # after CI saw WinError 32 on a recently exited manager's
                # startup stderr log.
                time.sleep(TEMP_DIR_CLEANUP_RETRY_SLEEP_SECONDS)
        if last_error is not None:
            if self._is_locked_harness_artifact_cleanup_error(last_error):
                self._detach_tempdir_finalizer()
                return
            last_error.add_note(
                "Processes holding the harness root at cleanup: "
                + "; ".join(self._root_holders() or ["none found"])
            )
            raise last_error

    def _root_holders(self) -> list[str]:
        """Describe every process whose cwd or open files lie under the root.

        Windows refuses to remove a directory that is any process's cwd or
        holds any open file, so a cleanup failure names the holders, with
        their command lines, instead of only the path.
        """

        root = os.path.realpath(str(self.root))
        holders: list[str] = []
        for proc in psutil.process_iter(["pid", "ppid"]):
            try:
                cwd = proc.cwd() or ""
                under_root = bool(cwd) and os.path.realpath(cwd).startswith(root)
                files = [
                    os.path.basename(item.path)
                    for item in proc.open_files()
                    if os.path.realpath(item.path).startswith(root)
                ]
                if not under_root and not files:
                    continue
                command = " ".join(proc.cmdline())[:120]
                holders.append(
                    f"pid={proc.pid} ppid={proc.info['ppid']} cwd_under_root={under_root} "
                    f"files={files[:6]} cmd={command!r}"
                )
            except psutil.Error:
                continue
        return holders

    def _is_locked_harness_artifact_cleanup_error(self, exc: OSError) -> bool:
        return self._is_locked_database_cleanup_error(
            exc
        ) or self._is_locked_startup_log_cleanup_error(exc)

    def _is_locked_database_cleanup_error(self, exc: OSError) -> bool:
        if not _is_windows() or self._context is None:
            return False

        filename = getattr(exc, "filename", None)
        if filename is None:
            return False

        locked_path = self._normalized_database_path(filename)
        database_paths = {
            self._normalized_database_path(path)
            for path in self._database_artifact_paths()
        }
        return locked_path in database_paths

    def _is_locked_startup_log_cleanup_error(self, exc: OSError) -> bool:
        if not _is_windows() or self._context is None:
            return False

        filename = getattr(exc, "filename", None)
        if filename is None:
            return False

        locked_path = self._normalized_database_path(filename)
        startup_dir = self._normalized_database_path(
            self.context.logs_dir / MANAGER_STARTUP_LOG_DIRNAME
        )
        return locked_path.startswith(startup_dir) and locked_path.endswith(
            ".stderr.log"
        )

    def _detach_tempdir_finalizer(self) -> None:
        finalizer = getattr(self._tempdir, "_finalizer", None)
        if finalizer is not None:
            finalizer.detach()


__all__ = ["WeftTestHarness"]
