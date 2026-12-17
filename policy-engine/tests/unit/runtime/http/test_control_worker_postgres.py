"""Opt-in PostgreSQL process-level evidence for profile-scoped control workers."""

from __future__ import annotations

import hashlib
import json
import multiprocessing as mp
import os
import queue
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.http.services.control_worker import ControlWorker

_DSN = os.getenv("POLISYOS_TEST_C57_DISPOSABLE_PG_DSN")


class _CountingCursor:
    """Count SQL statements issued through a worker's real PostgreSQL cursor."""

    def __init__(self, cursor: Any, counters: dict[str, Any], lock: threading.Lock) -> None:
        self._cursor = cursor
        self._counters = counters
        self._lock = lock

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            self._counters["sql_calls"] += 1
        return self._cursor.execute(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


def _run_postgres_control_worker(
    dsn: str,
    sqlite_path: str,
    worker_id: str,
    execution_profile: str,
    command_queue: Any,
    reply_queue: Any,
    witness_queue: Any,
    handler_release: Any,
    pre_read_reached: Any,
    pre_read_release: Any,
) -> None:
    """Run a real polling worker in one spawned process, with read-only counters."""
    store: ControlPlaneStore | None = None
    worker: ControlWorker | None = None
    pause_next_lease = threading.Event()
    state_lock = threading.Lock()
    counters: dict[str, Any] = {
        "sql_calls": 0,
        "lease_calls": 0,
        "empty_claims": 0,
        "wake_signals": 0,
        "leased_jobs": [],
    }
    try:
        store = ControlPlaneStore(
            backend="postgres",
            sqlite_path=Path(sqlite_path),
            postgres_dsn=dsn,
        )

        actual_cursor = store._postgres_cursor

        @contextmanager
        def counted_cursor():
            with actual_cursor() as cursor:
                yield _CountingCursor(cursor, counters, state_lock)

        store._postgres_cursor = counted_cursor  # type: ignore[method-assign]
        actual_lease = store.lease_next_job

        def lease_next_job(**kwargs: Any) -> Any:
            if pause_next_lease.is_set():
                pause_next_lease.clear()
                pre_read_reached.set()
                if not pre_read_release.wait(8):
                    raise RuntimeError("postgres_worker_pre_read_pause_not_released")
            job = actual_lease(**kwargs)
            with state_lock:
                counters["lease_calls"] += 1
                if job is None:
                    counters["empty_claims"] += 1
                else:
                    counters["leased_jobs"].append(
                        {
                            "job_id": job.job_id,
                            "attempt": job.attempt,
                            "worker_id": job.lease_owner,
                            "execution_profile": job.effective_execution_profile,
                            "payload_ref": job.payload_ref,
                        }
                    )
            return job

        store.lease_next_job = lease_next_job  # type: ignore[method-assign]

        def handle(job: Any) -> None:
            witness_queue.put(
                {
                    "kind": "handler_started",
                    "worker_id": worker_id,
                    "worker_pid": os.getpid(),
                    "worker_profile": execution_profile,
                    "job_id": job.job_id,
                    "job_profile": job.effective_execution_profile,
                    "payload_ref": job.payload_ref,
                    "attempt": job.attempt,
                    "lease_owner": job.lease_owner,
                }
            )
            if not handler_release.wait(10):
                witness_queue.put(
                    {
                        "kind": "worker_failure",
                        "worker_id": worker_id,
                        "job_id": job.job_id,
                        "error": "handler_release_timeout",
                    }
                )
                raise RuntimeError("postgres_worker_handler_release_timeout")
            store.complete_job(job_id=job.job_id)
            witness_queue.put(
                {
                    "kind": "handler_completed",
                    "worker_id": worker_id,
                    "job_id": job.job_id,
                    "outcome": "completed",
                }
            )

        worker = ControlWorker(
            store=store,
            handler=handle,
            worker_id=worker_id,
            poll_interval_s=0.1,
            lease_seconds=30,
            execution_profile=execution_profile,
        )
        worker.start()
        reply_queue.put({"kind": "ready", "worker_id": worker_id})
        while True:
            command = command_queue.get()
            operation = command["operation"]
            request_id = command["request_id"]
            if operation == "arm_pre_read":
                pre_read_reached.clear()
                pre_read_release.clear()
                pause_next_lease.set()
                response: dict[str, Any] = {"armed": True}
            elif operation == "release_pre_read":
                pre_read_release.set()
                response = {"released": True}
            elif operation == "wake":
                worker.wake()
                with state_lock:
                    counters["wake_signals"] += 1
                    wake_signals = counters["wake_signals"]
                response = {"wake_signals": wake_signals}
            elif operation == "snapshot":
                with state_lock:
                    response = {
                        "counters": {
                            key: list(value) if isinstance(value, list) else value
                            for key, value in counters.items()
                        }
                    }
            elif operation == "stop":
                stopped = worker.stop(timeout=5)
                response = {"stopped": stopped}
                reply_queue.put({"kind": "reply", "request_id": request_id, **response})
                if not stopped:
                    raise RuntimeError("postgres_control_worker_did_not_stop")
                return
            else:
                raise ValueError(f"unknown worker command: {operation}")
            reply_queue.put({"kind": "reply", "request_id": request_id, **response})
    except BaseException as exc:
        reply_queue.put(
            {
                "kind": "fatal",
                "worker_id": worker_id,
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
    finally:
        pre_read_release.set()
        if worker is not None:
            worker.stop(timeout=2)
        if store is not None:
            store.close()


def _spawn_worker(
    context: Any,
    *,
    dsn: str,
    sqlite_path: Path,
    worker_id: str,
    execution_profile: str,
    witness_queue: Any,
    handler_release: Any,
) -> dict[str, Any]:
    command_queue = context.Queue()
    reply_queue = context.Queue()
    pre_read_reached = context.Event()
    pre_read_release = context.Event()
    process = context.Process(
        target=_run_postgres_control_worker,
        args=(
            dsn,
            str(sqlite_path),
            worker_id,
            execution_profile,
            command_queue,
            reply_queue,
            witness_queue,
            handler_release,
            pre_read_reached,
            pre_read_release,
        ),
        name=worker_id,
    )
    process.start()
    response = reply_queue.get(timeout=10)
    assert response.get("kind") == "ready", response
    assert response["worker_id"] == worker_id
    return {
        "process": process,
        "commands": command_queue,
        "replies": reply_queue,
        "pre_read_reached": pre_read_reached,
        "pre_read_release": pre_read_release,
        "worker_id": worker_id,
        "profile": execution_profile,
    }


def _command(handle: dict[str, Any], operation: str, timeout: float = 5) -> dict[str, Any]:
    request_id = uuid.uuid4().hex
    handle["commands"].put({"operation": operation, "request_id": request_id})
    response = handle["replies"].get(timeout=timeout)
    assert response.get("kind") != "fatal", response
    assert response.get("request_id") == request_id, response
    return response


def _snapshots(handles: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        profile: _command(handle, "snapshot")["counters"] for profile, handle in handles.items()
    }


def _wait_for_snapshots(
    handles: dict[str, dict[str, Any]],
    condition: Any,
    *,
    timeout: float = 4,
) -> dict[str, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    latest = _snapshots(handles)
    while time.monotonic() < deadline:
        if condition(latest):
            return latest
        time.sleep(0.025)
        latest = _snapshots(handles)
    assert condition(latest), f"worker snapshot condition timed out: {latest}"
    return latest


def _next_witness(
    witness_queue: Any,
    observed: list[dict[str, Any]],
    condition: Any,
    *,
    timeout: float = 6,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            event = witness_queue.get(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
        except queue.Empty:
            continue
        observed.append(event)
        assert event.get("kind") != "worker_failure", event
        if condition(event):
            return event
    raise AssertionError(f"worker witness timed out; observed={observed}")


def _create_job(
    store: ControlPlaneStore,
    *,
    stage: str,
    ordinal: int,
    execution_profile: str,
) -> Any:
    identity = uuid.uuid4().hex
    payload_ref = "sha256:" + hashlib.sha256(f"{stage}:{ordinal}:{identity}".encode()).hexdigest()
    return store.create_job(
        job_id=f"job-c57-{identity}",
        kind="workflow_run",
        run_id=f"run-c57-{identity}",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile=execution_profile,
        policy_flags={"fixture_stage": stage, "fixture_ordinal": ordinal},
        capability_manifest_ref=None,
        payload_ref=payload_ref,
        submitted_by="c57-control-worker-process-test",
    )


def _persisted_witness(
    store: ControlPlaneStore,
    job_id: str,
    *,
    stage: str,
    expected_profile: str,
    expected_worker_id: str,
    worker_pid: int,
    wake_signals: dict[str, int],
    restart_recovery: bool,
) -> dict[str, Any]:
    job = store.get_job(job_id)
    assert job is not None
    assert job.state == "completed"
    assert job.effective_execution_profile == expected_profile
    assert job.payload_ref is not None
    assert job.attempt == 1
    assert job.lease_owner is None and job.lease_expires_at is None
    events = store._fetchall(
        """
        SELECT event_id, event_type, payload_json, created_at
        FROM control_job_events
        WHERE job_id = ?
        ORDER BY event_id ASC
        """,
        (job_id,),
    )
    event_types = [str(row["event_type"]) for row in events]
    assert store.list_job_state_transitions(job_id) == ["pending", "running", "completed"]
    assert [
        kind
        for kind in event_types
        if kind in {"job_created", "job_running", "job_completed", "job_cancelled", "job_failed"}
    ] == ["job_created", "job_running", "job_completed"]
    running_rows = [row for row in events if row["event_type"] == "job_running"]
    [running] = running_rows
    running_payload = json.loads(str(running["payload_json"]))
    assert running_payload["lease_owner"] == expected_worker_id
    assert running_payload["attempt"] == 1
    running_at = datetime.fromisoformat(str(running["created_at"]))
    delay_ms = max(0, int((running_at - job.created_at).total_seconds() * 1000))

    created_outbox = store.get_job_created_outbox_event(job_id)
    running_outbox = store._get_outbox_event_by_key(
        topic="control.job.running",
        event_key=f"{job_id}:job_running",
    )
    completed_outbox = store.get_job_completed_outbox_event(job_id)
    assert created_outbox is not None
    assert running_outbox is not None
    assert completed_outbox is not None
    assert [created_outbox.topic, running_outbox.topic, completed_outbox.topic] == [
        "control.job.created",
        "control.job.running",
        "control.job.completed",
    ]
    assert all(item.job_id == job_id for item in (created_outbox, running_outbox, completed_outbox))
    assert created_outbox.payload["effective_execution_profile"] == expected_profile
    assert running_outbox.payload["effective_execution_profile"] == expected_profile
    assert completed_outbox.payload["effective_execution_profile"] == expected_profile
    assert (
        completed_outbox.payload["attempt"] == 1
        and completed_outbox.payload["lease_owner"] == expected_worker_id
    )
    assert running_outbox.payload["lease_owner"] == expected_worker_id
    assert running_outbox.payload["attempt"] == 1

    return {
        "stage": stage,
        "job_id": job_id,
        "profile": job.effective_execution_profile,
        "payload_ref": job.payload_ref,
        "worker_id": expected_worker_id,
        "worker_pid": worker_pid,
        "wake_signals": dict(wake_signals),
        "lease_attempt": job.attempt,
        "lease_count": event_types.count("job_running"),
        "lease_owner": running_payload["lease_owner"],
        "result_count": event_types.count("job_completed"),
        "outcome": job.state,
        "running_delay_ms": delay_ms,
        "restart_recovery": restart_recovery,
        "event_rows": event_types,
        "outbox_readback": [
            created_outbox.topic,
            running_outbox.topic,
            completed_outbox.topic,
        ],
    }


def _stop_workers(
    handles: dict[str, dict[str, Any]],
    handler_release: Any,
) -> None:
    handler_release.set()
    for handle in handles.values():
        handle["pre_read_release"].set()
    for handle in handles.values():
        process = handle["process"]
        if process.is_alive():
            _command(handle, "stop", timeout=8)
    for handle in handles.values():
        process = handle["process"]
        process.join(timeout=5)
        if process.is_alive():
            process.terminate()
            process.join(timeout=2)
        assert not process.is_alive(), handle["worker_id"]


@pytest.mark.skipif(not _DSN, reason="disposable PostgreSQL DSN not supplied")
def test_postgres_profile_workers_recover_sparse_and_batch_jobs_across_wakes_and_restart(
    tmp_path: Path,
) -> None:
    """Exercise profile routing, pre-read duplicate wakes and polling after restart."""
    assert _DSN
    context = mp.get_context("spawn")
    store = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / "unused",
        postgres_dsn=_DSN,
    )
    witness_queue = context.Queue()
    handler_release = context.Event()
    observed: list[dict[str, Any]] = []
    worker_ids = {"dev": "c57-profile-dev", "research": "c57-profile-research"}
    handles: dict[str, dict[str, Any]] = {}
    witness_rows: list[dict[str, Any]] = []
    try:
        handles = {
            profile: _spawn_worker(
                context,
                dsn=_DSN,
                sqlite_path=tmp_path / "unused",
                worker_id=worker_ids[profile],
                execution_profile=profile,
                witness_queue=witness_queue,
                handler_release=handler_release,
            )
            for profile in ("dev", "research")
        }
        assert handles["dev"]["process"].pid != handles["research"]["process"].pid
        first_process_ids = {profile: handle["process"].pid for profile, handle in handles.items()}

        _wait_for_snapshots(
            handles,
            lambda snapshot: all(
                snapshot[profile]["lease_calls"] >= 2 and snapshot[profile]["empty_claims"] >= 2
                for profile in handles
            ),
        )
        idle_start = _snapshots(handles)
        idle_started = time.monotonic()
        idle_deadline = idle_started + 3
        while time.monotonic() < idle_deadline:
            idle_end = _snapshots(handles)
            if all(
                idle_end[profile]["lease_calls"] >= idle_start[profile]["lease_calls"] + 2
                for profile in handles
            ):
                break
            time.sleep(0.025)
        idle_window_ms = int((time.monotonic() - idle_started) * 1000)
        assert all(
            idle_end[profile]["empty_claims"] >= idle_start[profile]["empty_claims"] + 2
            for profile in handles
        ), idle_end
        for profile in handles:
            witness_rows.append(
                {
                    "kind": "idle_sql",
                    "profile": profile,
                    "worker_id": worker_ids[profile],
                    "window_ms": idle_window_ms,
                    "sql_calls": idle_end[profile]["sql_calls"] - idle_start[profile]["sql_calls"],
                    "empty_claims": idle_end[profile]["empty_claims"]
                    - idle_start[profile]["empty_claims"],
                    "lease_reads": idle_end[profile]["lease_calls"]
                    - idle_start[profile]["lease_calls"],
                }
            )

        for handle in handles.values():
            _command(handle, "arm_pre_read")
        assert all(handle["pre_read_reached"].wait(5) for handle in handles.values()), (
            "both workers must be paused immediately before the PostgreSQL read"
        )
        sparse = _create_job(store, stage="sparse", ordinal=1, execution_profile="dev")
        sparse_start = _snapshots(handles)
        wake_signals: dict[str, int] = {}
        for profile, handle in handles.items():
            _command(handle, "wake")
            response = _command(handle, "wake")
            wake_signals[profile] = response["wake_signals"]
        for handle in handles.values():
            _command(handle, "release_pre_read")

        sparse_started = _next_witness(
            witness_queue,
            observed,
            lambda event: event.get("kind") == "handler_started"
            and event.get("job_id") == sparse.job_id,
        )
        assert sparse_started["worker_id"] == worker_ids["dev"]
        assert sparse_started["worker_pid"] == handles["dev"]["process"].pid
        assert sparse_started["worker_pid"] != handles["research"]["process"].pid
        assert sparse_started["worker_profile"] == "dev"
        assert sparse_started["job_profile"] == "dev"
        assert sparse_started["payload_ref"] == sparse.payload_ref
        research_after_sparse = _wait_for_snapshots(
            handles,
            lambda snapshot: snapshot["research"]["lease_calls"]
            >= sparse_start["research"]["lease_calls"] + 1
            and snapshot["research"]["empty_claims"]
            >= sparse_start["research"]["empty_claims"] + 1,
        )
        held_sparse = store.get_job(sparse.job_id)
        assert held_sparse is not None
        assert (held_sparse.state, held_sparse.attempt, held_sparse.lease_owner) == (
            "running",
            1,
            worker_ids["dev"],
        )
        leases = {lease.worker_id: lease for lease in store.list_worker_leases(active_only=False)}
        assert leases[worker_ids["dev"]].active_job_id == sparse.job_id
        assert leases[worker_ids["research"]].active_job_id is None
        assert research_after_sparse["research"]["empty_claims"] >= 1

        handler_release.set()
        _next_witness(
            witness_queue,
            observed,
            lambda event: event.get("kind") == "handler_completed"
            and event.get("job_id") == sparse.job_id,
        )
        witness_rows.append(
            _persisted_witness(
                store,
                sparse.job_id,
                stage="sparse_duplicate_preread_wakes",
                expected_profile="dev",
                expected_worker_id=worker_ids["dev"],
                worker_pid=sparse_started["worker_pid"],
                wake_signals=wake_signals,
                restart_recovery=False,
            )
        )

        _stop_workers(handles, handler_release)
        handles = {}
        batch_jobs = [
            _create_job(
                store,
                stage="committed_during_restart",
                ordinal=ordinal,
                execution_profile=profile,
            )
            for ordinal, profile in enumerate(("dev", "research", "dev", "research"), start=1)
        ]
        handler_release.clear()
        handles = {
            profile: _spawn_worker(
                context,
                dsn=_DSN,
                sqlite_path=tmp_path / "unused",
                worker_id=worker_ids[profile],
                execution_profile=profile,
                witness_queue=witness_queue,
                handler_release=handler_release,
            )
            for profile in ("dev", "research")
        }
        assert all(
            handles[profile]["process"].pid != first_process_ids[profile] for profile in handles
        )
        assert handles["dev"]["process"].pid != handles["research"]["process"].pid
        expected = {job.job_id: job for job in batch_jobs}
        started_by_profile: dict[str, dict[str, Any]] = {}
        deadline = time.monotonic() + 8
        while len(started_by_profile) < 2 and time.monotonic() < deadline:
            event = _next_witness(
                witness_queue,
                observed,
                lambda item: item.get("kind") == "handler_started"
                and item.get("job_id") in expected,
                timeout=max(0.2, deadline - time.monotonic()),
            )
            assert event["worker_id"] == worker_ids[event["worker_profile"]]
            assert event["worker_profile"] == event["job_profile"]
            assert event["payload_ref"] == expected[event["job_id"]].payload_ref
            started_by_profile[event["worker_profile"]] = event
        assert set(started_by_profile) == {"dev", "research"}, started_by_profile
        for profile, event in started_by_profile.items():
            active = store.get_job(event["job_id"])
            assert active is not None
            assert (active.state, active.attempt, active.lease_owner) == (
                "running",
                1,
                worker_ids[profile],
            )
        leases = {lease.worker_id: lease for lease in store.list_worker_leases(active_only=False)}
        for profile, event in started_by_profile.items():
            assert leases[worker_ids[profile]].active_job_id == event["job_id"]

        handler_release.set()
        completed: set[str] = set()
        while completed != set(expected) and time.monotonic() < deadline + 8:
            event = _next_witness(
                witness_queue,
                observed,
                lambda item: item.get("kind") == "handler_completed"
                and item.get("job_id") in expected,
                timeout=max(0.2, deadline + 8 - time.monotonic()),
            )
            completed.add(event["job_id"])
        assert completed == set(expected), completed
        batch_dispatches = [
            event
            for event in observed
            if event.get("kind") == "handler_started" and event.get("job_id") in expected
        ]
        assert sorted(event["job_id"] for event in batch_dispatches) == sorted(expected)
        for event in batch_dispatches:
            job = expected[event["job_id"]]
            profile = job.effective_execution_profile
            assert event["worker_id"] == worker_ids[profile]
            assert event["worker_profile"] == event["job_profile"] == profile
            assert event["payload_ref"] == job.payload_ref
            assert event["attempt"] == 1
        for job in batch_jobs:
            profile = job.effective_execution_profile
            witness_rows.append(
                _persisted_witness(
                    store,
                    job.job_id,
                    stage="committed_queue_after_worker_restart",
                    expected_profile=profile,
                    expected_worker_id=worker_ids[profile],
                    worker_pid=started_by_profile[profile]["worker_pid"],
                    wake_signals={"dev": 0, "research": 0},
                    restart_recovery=True,
                )
            )
        delays = sorted(
            int(row["running_delay_ms"]) for row in witness_rows if "running_delay_ms" in row
        )
        witness_rows.append(
            {
                "kind": "running_delay_summary",
                "job_count": len(delays),
                "p95_ms": delays[min(len(delays) - 1, int(len(delays) * 0.95))],
            }
        )
    finally:
        if handles:
            _stop_workers(handles, handler_release)
        for row in witness_rows:
            print(
                "C57_CONTROL_WORKER_PG_WITNESS "
                + json.dumps(row, sort_keys=True, separators=(",", ":"))
            )
        store.close()
        witness_queue.close()
        witness_queue.join_thread()


def test_runtime_job_checkpoint_survives_store_and_worker_restart(
    postgres_control_runtime_api_env: dict[str, Any],
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reopen one HTTP-accepted result and resume a second accepted job locally."""
    from polisyos.core.artifacts import (
        ArtifactRef,
        FileSystemCAS,
        artifact_manifest_profile_sha256,
    )
    from polisyos.runtime.http.services import control_plane_store as control_plane_store_module
    from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
    from polisyos.runtime.http.services.control import ControlPlaneService
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobLeaseLostError,
    )
    from polisyos.scientist import BudgetState
    from polisyos.scientist.orchestration.engine import BudgetMiddleware, FileBudgetLedger
    from tests._helpers.runtime_http import (
        _build_registry_providers,
        _NoOpRetrievalService,
        _runtime_api_tenant_scope,
        close_runtime_api_env,
        submit_ordinary_nl_post,
    )

    env = postgres_control_runtime_api_env
    app = env["app"]
    original_service = app.state._control_service
    original_store = original_service._control_store
    assert original_store.backend == "postgres"
    resolver = original_service.execution_policy_resolver
    cas_root = Path(env["cas_root"])
    cas = FileSystemCAS(cas_root)

    produced = submit_ordinary_nl_post(env)
    completed_job_id = str(produced["job_id"])
    completed_job = original_store.get_job(completed_job_id)
    assert completed_job is not None and completed_job.state == "completed"
    assert completed_job.attempt == 1
    core_run_id = str(completed_job.progress["core_run_id"])
    checkpoint_ref = ArtifactRef.model_validate(
        completed_job.progress["core_manifest_artifact_ref"], strict=True
    )
    assert checkpoint_ref.manifest_profile_sha256 is not None
    checkpoint_bytes_before = cas.get_bytes(checkpoint_ref)
    checkpoint_manifest_before = cas.get_manifest(checkpoint_ref)
    assert checkpoint_bytes_before
    assert checkpoint_manifest_before.artifact_id == checkpoint_ref.artifact_id
    assert artifact_manifest_profile_sha256(checkpoint_manifest_before) == (
        checkpoint_ref.manifest_profile_sha256
    )
    assert str(checkpoint_ref.artifact_id) == (
        "sha256:" + hashlib.sha256(checkpoint_bytes_before).hexdigest()
    )
    core_runs_root = produced["run"].run_dir.parent
    core_terminal_before = load_terminal_core_run_source(
        store=cas,
        core_runs_root=core_runs_root,
        run_id=core_run_id,
    )
    assert core_terminal_before.manifest_ref == checkpoint_ref
    assert core_terminal_before.manifest.control_job_id == completed_job_id

    terminal_before = original_store.get_job_terminal_source_event_record(completed_job_id)
    outbox_before = original_store.get_job_completed_outbox_event(completed_job_id)
    assert terminal_before.event_type == "job_completed"
    assert terminal_before.payload["attempt"] == completed_job.attempt
    assert terminal_before.payload["state"] == "completed"
    assert outbox_before is not None
    assert outbox_before.event_id is not None
    assert outbox_before.payload["progress"]["core_manifest_artifact_ref"] == (
        checkpoint_ref.model_dump(mode="json")
    )
    with _runtime_api_tenant_scope(env):
        consumed_before = original_service.get_job_status(completed_job_id)
    assert consumed_before.state == "completed"
    assert consumed_before.progress["core_run_id"] == core_run_id
    assert consumed_before.progress["core_manifest_artifact_ref"] == (
        checkpoint_ref.model_dump(mode="json")
    )

    client = env["client"]
    idempotency_key = f"restart-pending-{uuid.uuid4().hex}"
    accepted_pending = client.post(
        "/api/v1/control/runs/nl",
        json={
            "request": "Analyze the synthetic case and retain a resumable candidate result.",
            "llm_model": "simulated-qwen",
            "max_iterations": 1,
        },
        headers={"Idempotency-Key": idempotency_key},
    )
    assert accepted_pending.status_code == 200, accepted_pending.text
    pending_job_id = str(accepted_pending.json()["job_id"])
    pending_before = original_store.get_job(pending_job_id)
    assert pending_before is not None and pending_before.state == "pending"
    assert pending_before.attempt == 0
    pending_created_before = original_store.get_job_created_event_payload(pending_job_id)
    pending_created_outbox_before = original_store.get_job_created_outbox_event(pending_job_id)
    assert pending_created_outbox_before is not None
    assert pending_created_outbox_before.payload == pending_created_before

    # Close the app/worker as an ordinary restart. The local DB/CAS remain in place.
    close_runtime_api_env(env)
    ledger_path = cas_root / "runs" / ".runtime" / "llm-cost-ledger.json"
    assert ledger_path.is_file()
    fresh_service = ControlPlaneService(
        llm_producer_settlement_store=BudgetMiddleware(
            BudgetState(), ledger=FileBudgetLedger(ledger_path)
        ),
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
        artifact_store=FileSystemCAS(cas_root),
        repo_root=Path(pytestconfig.rootpath).resolve(strict=True),
        policy_resolver=resolver,
        retrieval_service=_NoOpRetrievalService(),
        registry_providers=_build_registry_providers(),
    )
    reopened_store = fresh_service._control_store
    assert reopened_store is not original_store and reopened_store.backend == "postgres"
    try:
        reopened_job = reopened_store.get_job(completed_job_id)
        assert reopened_job == completed_job
        terminal_after = reopened_store.get_job_terminal_source_event_record(completed_job_id)
        outbox_after = reopened_store.get_job_completed_outbox_event(completed_job_id)
        assert terminal_after.event_id == terminal_before.event_id
        assert terminal_after.payload_sha256 == terminal_before.payload_sha256
        assert terminal_after.payload == terminal_before.payload
        assert outbox_after == outbox_before
        assert [
            row["event_type"]
            for row in reopened_store._fetchall(
                "SELECT event_type FROM control_job_events WHERE job_id = ? ORDER BY event_id",
                (completed_job_id,),
            )
            if row["event_type"] == "job_completed"
        ] == ["job_completed"]

        with _runtime_api_tenant_scope(env):
            consumed_after = fresh_service.get_job_status(completed_job_id)
            consumed_again = fresh_service.get_job_status(completed_job_id)
        assert consumed_after.state == consumed_again.state == "completed"
        assert consumed_after.progress == consumed_before.progress
        assert consumed_again.progress == consumed_before.progress
        reopened_ref = ArtifactRef.model_validate(
            consumed_after.progress["core_manifest_artifact_ref"], strict=True
        )
        checkpoint_bytes_after = fresh_service._artifact_store.get_bytes(reopened_ref)
        checkpoint_manifest_after = fresh_service._artifact_store.get_manifest(reopened_ref)
        assert reopened_ref == checkpoint_ref
        assert checkpoint_bytes_after == checkpoint_bytes_before
        assert checkpoint_manifest_after == checkpoint_manifest_before
        core_terminal_after = load_terminal_core_run_source(
            store=fresh_service._artifact_store,
            core_runs_root=core_runs_root,
            run_id=core_run_id,
        )
        assert core_terminal_after.manifest_ref == core_terminal_before.manifest_ref
        assert core_terminal_after.manifest == core_terminal_before.manifest

        pending_after = reopened_store.get_job(pending_job_id)
        assert pending_after is not None and pending_after.state == "pending"
        assert pending_after.attempt == 0
        assert reopened_store.get_job_created_event_payload(pending_job_id) == (
            pending_created_before
        )
        assert reopened_store.get_job_created_outbox_event(pending_job_id) == (
            pending_created_outbox_before
        )
        stale_owner = "restart-worker-attempt-1"
        first_lease = reopened_store.lease_next_job(worker_id=stale_owner, lease_seconds=1)
        assert first_lease is not None and first_lease.job_id == pending_job_id
        assert first_lease.attempt == 1
        assert first_lease.lease_expires_at is not None

        successor_now = first_lease.lease_expires_at + timedelta(microseconds=1)
        real_utc_now = control_plane_store_module._utc_now
        monkeypatch.setattr(
            control_plane_store_module,
            "_utc_now",
            lambda: successor_now,
        )
        successor_owner = "restart-worker-attempt-2"
        successor_lease = reopened_store.lease_next_job(worker_id=successor_owner, lease_seconds=30)
        assert successor_lease is not None and successor_lease.job_id == pending_job_id
        assert successor_lease.attempt == 2
        assert successor_lease.lease_owner == successor_owner
        monkeypatch.setattr(control_plane_store_module, "_utc_now", real_utc_now)

        unfinished_events_before_stale = reopened_store._fetchall(
            "SELECT event_id, event_type, payload_json FROM control_job_events "
            "WHERE job_id = ? ORDER BY event_id",
            (pending_job_id,),
        )
        unfinished_outbox_before_stale = reopened_store._fetchall(
            "SELECT event_id, topic, event_key, payload_json FROM control_outbox_events "
            "WHERE job_id = ? ORDER BY event_id",
            (pending_job_id,),
        )
        with pytest.raises(ControlJobLeaseLostError):
            reopened_store.complete_job(
                job_id=pending_job_id,
                run_id=successor_lease.run_id,
                progress={"stale_attempt": first_lease.attempt},
                expected_lease_owner=stale_owner,
                expected_attempt=first_lease.attempt,
            )
        assert reopened_store.get_job(pending_job_id) == successor_lease
        assert (
            reopened_store._fetchall(
                "SELECT event_id, event_type, payload_json FROM control_job_events "
                "WHERE job_id = ? ORDER BY event_id",
                (pending_job_id,),
            )
            == unfinished_events_before_stale
        )
        assert (
            reopened_store._fetchall(
                "SELECT event_id, topic, event_key, payload_json FROM control_outbox_events "
                "WHERE job_id = ? ORDER BY event_id",
                (pending_job_id,),
            )
            == unfinished_outbox_before_stale
        )

        # The successor holds the only available claim. The neighbor remains unfinished.
        assert reopened_store.get_job(pending_job_id) == successor_lease
        with pytest.raises(RuntimeError, match="control_job_completed_outbox_count_not_one"):
            reopened_store.get_job_completed_outbox_event(pending_job_id)
        assert reopened_store.get_job(completed_job_id) == reopened_job
        assert (
            reopened_store.get_job_terminal_source_event_record(completed_job_id).event_id
            == terminal_before.event_id
        )
        assert reopened_store.get_job_completed_outbox_event(completed_job_id) == outbox_before
        assert fresh_service._artifact_store.get_bytes(reopened_ref) == checkpoint_bytes_before
        assert (
            fresh_service._artifact_store.get_manifest(reopened_ref) == checkpoint_manifest_before
        )
    finally:
        fresh_service.close()
