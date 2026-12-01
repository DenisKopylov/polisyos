"""Deterministic scheduling and durable isolation for control maintenance."""

from __future__ import annotations

from threading import Event
from typing import TYPE_CHECKING, cast

from polisyos.runtime.http.errors import RuntimeDependencyUnavailableError
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.http.services.control_worker import ControlWorker

if TYPE_CHECKING:
    from pathlib import Path


def test_control_worker_runs_maintenance_without_a_request_at_a_bounded_interval() -> None:
    """The autonomous worker runs maintenance immediately, then no more than once per interval."""

    invocations: list[float] = []
    now = [0.0]
    worker = ControlWorker(
        store=cast("ControlPlaneStore", object()),
        handler=lambda _job: None,
        maintenance_callback=lambda: invocations.append(now[0]),
        maintenance_interval_s=10.0,
        monotonic_clock=lambda: now[0],
    )

    assert worker.run_maintenance_once() is True
    now[0] = 9.99
    assert worker.run_maintenance_once() is False
    now[0] = 10.0
    assert worker.run_maintenance_once() is True
    assert invocations == [0.0, 10.0]


def test_maintenance_only_worker_retries_and_drains_without_leasing_jobs(tmp_path: Path) -> None:
    """Run the scheduler against a real queue that still belongs to an external worker."""
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    job_id = "job-awaiting-external-worker"
    store.create_job(
        job_id=job_id,
        kind="workflow_run",
        run_id="run-awaiting-external-worker",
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
    outbox = store.list_outbox_events(state=None, limit=10)

    first_attempt = Event()
    retry_started = Event()
    release_retry = Event()
    now = [0.0]

    def maintenance() -> None:
        if not first_attempt.is_set():
            first_attempt.set()
            raise RuntimeDependencyUnavailableError("maintenance_store")
        retry_started.set()
        assert release_retry.wait(timeout=5), "test did not release in-flight maintenance"

    worker = ControlWorker(
        store=store,
        handler=None,
        maintenance_callback=maintenance,
        maintenance_interval_s=10.0,
        monotonic_clock=lambda: now[0],
        worker_id="outbox-maintenance",
    )
    try:
        worker.start()
        assert first_attempt.wait(timeout=5)
        assert store.list_worker_leases(active_only=False) == []
        assert worker.dispatch_once() is False
        now[0] = 10.0
        worker.wake()
        assert retry_started.wait(timeout=5)
        assert worker.stop(timeout=0) is False
        release_retry.set()
        assert worker.stop(timeout=5) is True
        assert store.list_worker_leases(active_only=False) == []
        assert store.get_job(job_id) == queued
        assert store.list_outbox_events(state=None, limit=10) == outbox
        assert store.list_diagnostic_events(job_id=job_id) == []
    finally:
        release_retry.set()
        worker.stop(timeout=5)
        store.close()
