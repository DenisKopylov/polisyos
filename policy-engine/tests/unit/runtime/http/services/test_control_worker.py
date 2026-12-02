from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from polisyos.common.job_execution_interrupt import require_current_job_execution_owner
from polisyos.runtime.http.resilience import guard_runtime_control_store
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobRecord,
    ControlPlaneStore,
)
from polisyos.runtime.http.services.control_worker import ControlWorker


def _queue_stop_test_job(store: ControlPlaneStore) -> str:
    job_id = "job-pending-at-stop"
    store.create_job(
        job_id=job_id,
        kind="workflow_run",
        run_id="run-pending-at-stop",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="fixture",
    )
    return job_id


@pytest.mark.parametrize(
    ("boundary", "committed_attempt"),
    [
        ("before_lease", 0),
        ("before_lease_commit", 0),
        ("after_lease", 1),
        ("before_handler", 1),
    ],
)
def test_worker_stop_preserves_the_exact_unstarted_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    committed_attempt: int,
) -> None:
    """Stop a real guarded worker while it owns no admitted handler."""
    monkeypatch.delenv("POLISYOS_CONTROL_SQLITE_LEASE_RENEWAL_MAX_SECONDS", raising=False)
    database = tmp_path / "control.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    guarded_store = guard_runtime_control_store(store)
    observer = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    job_id = _queue_stop_test_job(store)
    original_job = observer.get_job(job_id)
    original_outbox = observer.list_outbox_events(state=None, limit=100)
    reached, resume = Event(), Event()
    dispatched: list[tuple[str | None, int]] = []

    def pause() -> None:
        reached.set()
        assert resume.wait(5), "test did not release the dispatch boundary"

    actual_heartbeat = store.heartbeat_worker
    actual_lease = store.lease_next_job
    actual_append = store.append_event
    actual_fence = store.job_execution_fence

    def heartbeat(**kwargs: Any) -> None:
        actual_heartbeat(**kwargs)
        if kwargs["worker_id"] == "stopped-worker" and kwargs["state"] == "idle":
            pause()

    def append_event(**kwargs: Any) -> None:
        actual_append(**kwargs)
        if kwargs["event_type"] == "job_running":
            pause()

    def lease(**kwargs: Any) -> ControlJobRecord | None:
        job = actual_lease(**kwargs)
        if kwargs["worker_id"] == "stopped-worker":
            assert job is not None and job.attempt == 1
            pause()
        return job

    def fence(**kwargs: Any) -> AbstractContextManager[None]:
        identity = actual_fence(**kwargs)
        if kwargs["worker_id"] == "stopped-worker":
            pause()
        return identity

    method, wrapper = {
        "before_lease": ("heartbeat_worker", heartbeat),
        "before_lease_commit": ("append_event", append_event),
        "after_lease": ("lease_next_job", lease),
        "before_handler": ("job_execution_fence", fence),
    }[boundary]
    original_method = getattr(store, method)
    monkeypatch.setattr(store, method, wrapper)

    def handle(job: ControlJobRecord) -> None:
        dispatched.append((job.lease_owner, job.attempt))
        require_current_job_execution_owner(job.job_id)
        if job.lease_owner == "successor" and committed_attempt:
            owned = observer.get_job(job_id)
            assert owned is not None and owned.attempt == committed_attempt + 1
            assert not observer.withdraw_unstarted_job_lease(
                job_id=job_id, worker_id="stopped-worker", attempt=owned.attempt
            )
            assert not observer.withdraw_unstarted_job_lease(
                job_id=job_id, worker_id="successor", attempt=committed_attempt
            )
            assert observer.get_job(job_id) == owned
        guarded_store.complete_job(job_id=job.job_id)

    worker = ControlWorker(store=guarded_store, handler=handle, worker_id="stopped-worker")
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            work = executor.submit(worker.dispatch_once)
            try:
                assert reached.wait(5)
                assert worker.stop(timeout=0) is False
            finally:
                resume.set()
            did_dispatch = work.result(timeout=10)
        assert dispatched == []
        assert did_dispatch is False
        assert worker.stop(timeout=0) is True
        assert worker.dispatch_once() is False

        held = observer.get_job(job_id)
        assert held is not None
        assert held.attempt == committed_attempt
        withdrawals = [
            event
            for event in observer.list_outbox_events(state=None, limit=100)
            if event.topic == "control.job.dispatch_withdrawn"
        ]
        if committed_attempt:
            assert held.state == "running"
            assert held.lease_owner == "stopped-worker"
            assert held.lease_expires_at is not None
            assert held.lease_expires_at <= datetime.now(UTC)
            [withdrawal] = withdrawals
            assert withdrawal.payload["lease_owner"] == held.lease_owner
            assert withdrawal.payload["attempt"] == held.attempt
            assert withdrawal.payload["reason_code"] == "worker_stopped_before_handler"
            assert withdrawal.payload["lease_expires_at"] == held.lease_expires_at.isoformat()
        else:
            assert held == original_job
            assert observer.list_outbox_events(state=None, limit=100) == original_outbox
            assert withdrawals == []

        monkeypatch.setattr(store, method, original_method)
        successor = ControlWorker(store=guarded_store, handler=handle, worker_id="successor")
        try:
            assert successor.dispatch_once() is True
        finally:
            successor.stop()
        assert dispatched == [("successor", committed_attempt + 1)]
        final = observer.get_job(job_id)
        assert final is not None and final.state == "completed"
        assert final.attempt == committed_attempt + 1
    finally:
        worker.stop(timeout=0)
        guarded_store.close()
        observer.close()


def test_stop_during_maintenance_with_closed_store_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The normal closed dependency guard cannot admit a late lease."""
    monkeypatch.delenv("POLISYOS_CONTROL_SQLITE_LEASE_RENEWAL_MAX_SECONDS", raising=False)
    database = tmp_path / "control.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    guarded_store = guard_runtime_control_store(store)
    observer = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    job_id = _queue_stop_test_job(store)
    original_job = observer.get_job(job_id)
    original_outbox = observer.list_outbox_events(state=None, limit=100)
    reached, resume = Event(), Event()
    dispatched: list[str] = []

    def maintain() -> None:
        reached.set()
        assert resume.wait(5), "test did not release maintenance"

    worker = ControlWorker(
        store=guarded_store,
        handler=lambda job: dispatched.append(job.job_id),
        maintenance_callback=maintain,
        worker_id="closed-store-worker",
    )
    try:
        worker.start()
        assert reached.wait(5)
        assert worker.stop(timeout=0) is False
        guarded_store.close()
        resume.set()
        assert worker.stop(timeout=5) is True
        assert worker.dispatch_once() is False
        assert dispatched == []
        assert observer.get_job(job_id) == original_job
        assert observer.list_outbox_events(state=None, limit=100) == original_outbox
        assert observer.list_diagnostic_events(job_id=job_id) == []
    finally:
        resume.set()
        worker.stop(timeout=5)
        guarded_store.close()
        observer.close()


def test_stop_during_maintenance_cannot_dispatch_a_pending_job(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("POLISYOS_CONTROL_SQLITE_LEASE_RENEWAL_MAX_SECONDS", raising=False)
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    guarded_store = guard_runtime_control_store(store)
    job_id = "job-pending-at-stop"
    guarded_store.create_job(
        job_id=job_id,
        kind="workflow_run",
        run_id="run-pending-at-stop",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="fixture",
    )
    queued = store.get_job(job_id)
    assert queued is not None and queued.state == "pending" and queued.attempt == 0
    queued_events = store.list_outbox_events(state=None, limit=100)
    maintenance_entered = Event()
    release_maintenance = Event()
    dispatched_jobs: list[ControlJobRecord] = []

    def run_maintenance() -> None:
        maintenance_entered.set()
        if not release_maintenance.wait(10):
            raise AssertionError("maintenance was not released by the test")

    def handle(job: ControlJobRecord) -> None:
        dispatched_jobs.append(job)
        require_current_job_execution_owner(job.job_id)
        guarded_store.complete_job(job_id=job.job_id)

    worker = ControlWorker(
        store=guarded_store,
        handler=handle,
        maintenance_callback=run_maintenance,
        worker_id="stopped-worker",
    )
    try:
        worker.start()
        assert maintenance_entered.wait(5)
        assert worker.stop(timeout=0) is False
        thread = worker._thread
        assert thread is not None and thread.is_alive()
        [draining] = store.list_worker_leases(active_only=False)
        assert (draining.state, draining.active_job_id) == ("idle", None)
        worker.start()
        assert worker._thread is thread

        release_maintenance.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert worker.stop(timeout=0) is True
        assert dispatched_jobs == []
        assert worker.dispatch_once() is False
        assert dispatched_jobs == []
        assert store.get_job(job_id) == queued
        assert store.list_outbox_events(state=None, limit=100) == queued_events
        assert store.list_diagnostic_events(job_id=job_id) == []
        [lease] = store.list_worker_leases(active_only=False)
        assert (lease.worker_id, lease.state, lease.active_job_id) == (
            "stopped-worker",
            "stopped",
            None,
        )

        fresh_worker = ControlWorker(
            store=guarded_store,
            handler=handle,
            worker_id="fresh-worker",
        )
        try:
            assert fresh_worker.dispatch_once() is True
        finally:
            fresh_worker.stop()
        [dispatch] = dispatched_jobs
        assert (dispatch.job_id, dispatch.lease_owner, dispatch.attempt) == (
            job_id,
            "fresh-worker",
            1,
        )
        completed = store.get_job(job_id)
        assert completed is not None and completed.state == "completed" and completed.attempt == 1
        assert [
            record.event.state_after for record in store.list_diagnostic_events(job_id=job_id)
        ] == ["leased", "released"]
    finally:
        release_maintenance.set()
        worker.stop(timeout=5)
        guarded_store.close()
        store.close()


def test_dispatch_persists_deduplicated_handoff_refs_on_worker_events(tmp_path) -> None:
    store = ControlPlaneStore(
        backend="sqlite",
        sqlite_path=tmp_path / "control.sqlite3",
    )
    job_id = "job-worker-handoff-provenance"
    store.create_job(
        job_id=job_id,
        kind="workflow_run",
        run_id="run-worker-handoff-provenance",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="fixture",
        initial_progress={
            "evidence_spine_handoffs": [
                {
                    "input_refs": [
                        "artifact://fixture-input",
                        "artifact://fixture-input",
                        "",
                    ],
                    "output_refs": ["artifact://fixture-output"],
                    "carrier_ref": "artifact://fixture-carrier",
                }
            ]
        },
    )

    worker = ControlWorker(
        store=store,
        handler=lambda job: store.complete_job(job_id=job.job_id),
        worker_id="worker-handoff-provenance",
    )

    assert worker.dispatch_once() is True
    completed = store.get_job(job_id)
    assert completed is not None
    assert completed.state == "completed"

    events = store.list_diagnostic_events(job_id=job_id)
    assert [record.event.state_after for record in events] == ["leased", "released"]
    for record in events:
        assert record.event.input_refs.count("artifact://fixture-input") == 1
        assert "artifact://fixture-output" in record.event.input_refs
        assert "artifact://fixture-carrier" in record.event.input_refs
        assert record.event.tenant_id == "tenant-unknown"
        assert record.event.cell_id == "cell-unknown"
