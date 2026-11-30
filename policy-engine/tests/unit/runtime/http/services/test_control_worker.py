from __future__ import annotations

from threading import Event

from polisyos.common.job_execution_interrupt import require_current_job_execution_owner
from polisyos.runtime.http.resilience import guard_runtime_control_store
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobRecord,
    ControlPlaneStore,
)
from polisyos.runtime.http.services.control_worker import ControlWorker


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
