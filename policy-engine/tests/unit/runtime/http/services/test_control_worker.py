from __future__ import annotations

import hashlib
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
from polisyos.scientist.orchestration.llm.fallback_router import (
    FallbackDispatchOutcomeUnknown,
    FallbackDispatchUnrun,
)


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


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_post", "expected_retry_after_s"),
    [
        (
            FallbackDispatchUnrun("recipient_queue_full", retry_after_s=4.5),
            "refused",
            "not_started",
            4.5,
        ),
        (
            FallbackDispatchOutcomeUnknown("response_lost_after_post"),
            "outcome_unknown",
            "outcome_unknown",
            None,
        ),
    ],
)
def test_llm_dispatch_settlement_is_durable_and_blocks_replay_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_status: str,
    expected_post: str,
    expected_retry_after_s: float | None,
) -> None:
    """Persist the exact dispatch boundary and prevent a restarted worker replay."""
    monkeypatch.delenv("POLISYOS_CONTROL_SQLITE_LEASE_RENEWAL_MAX_SECONDS", raising=False)
    database = tmp_path / "control.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    job_id = _queue_stop_test_job(store)
    provider_posts: list[str] = []

    def handle(job: ControlJobRecord) -> None:
        current = store.get_job(job.job_id)
        assert current is not None
        progress = dict(current.progress)
        details = dict(progress.get("details", {}))
        details["partial_effect"] = {"artifact_ref": "artifact://already-written"}
        progress["details"] = details
        store.upsert_progress(job_id=job.job_id, progress=progress)
        if isinstance(error, FallbackDispatchOutcomeUnknown):
            provider_posts.append("POST started; response outcome unknown")
        raise error

    worker = ControlWorker(store=store, handler=handle, worker_id="settlement-worker")
    try:
        assert worker.dispatch_once() is True
    finally:
        worker.stop(timeout=0)
    failed = store.get_job(job_id)
    assert failed is not None and failed.state == "failed"
    assert failed.error_message == f"llm_dispatch_{expected_status}:{error.reason}"
    details = failed.progress["details"]
    assert details["partial_effect"] == {"artifact_ref": "artifact://already-written"}
    receipt = details["llm_dispatch_settlement"]
    assert receipt["schema_version"] == "polisyos.runtime.llm_dispatch_settlement.v1"
    assert receipt["status"] == expected_status
    assert receipt["provider_post"] == expected_post
    assert receipt["automatic_replay"] == "prohibited"
    assert receipt["retry_after_s"] == expected_retry_after_s
    assert receipt["job_attempt"] == 1

    store.close()
    reopened = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    successor_calls: list[str] = []
    successor = ControlWorker(
        store=reopened,
        handler=lambda job: successor_calls.append(job.job_id),
        worker_id="settlement-successor",
    )
    try:
        assert successor.dispatch_once() is False
    finally:
        successor.stop(timeout=0)
        reopened.close()
    assert successor_calls == []
    assert len(provider_posts) == (1 if expected_status == "outcome_unknown" else 0)


def test_normal_attempt_failure_publisher_persists_unknown_llm_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The normal failed-attempt publisher keeps an unknown POST terminal after restart."""
    import logging

    from polisyos.runtime.http.services.control.job_attempt_publication import (
        ControlJobAttemptPublicationMixin,
    )
    from polisyos.runtime.http.services.control_plane_store import ControlJobExecutionScope

    monkeypatch.delenv("POLISYOS_CONTROL_SQLITE_LEASE_RENEWAL_MAX_SECONDS", raising=False)
    database = tmp_path / "control.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    job_id = _queue_stop_test_job(store)
    posts: list[str] = []
    diagnostic_events: list[dict[str, Any]] = []
    scope = ControlJobExecutionScope(
        status="established",
        tenant_id="tenant-a",
        cell_id="cell-a",
        actor_subject="fixture",
        actor_authenticated=True,
        actor_roles=("analyst",),
    )

    class FailurePublisher(ControlJobAttemptPublicationMixin):
        def __init__(self) -> None:
            self._control_store = store

        def _is_observational_method_job(self, payload: Any) -> bool:
            del payload
            return False

        def _emit_runtime_diagnostic_event(self, **kwargs: Any) -> None:
            diagnostic_events.append(kwargs)

    publisher = FailurePublisher()
    error = FallbackDispatchOutcomeUnknown("response_lost_after_post")

    def handle(job: ControlJobRecord) -> None:
        current = store.get_job(job.job_id)
        assert current is not None
        progress = dict(current.progress)
        progress["completed_step"] = {"artifact_ref": "artifact://partial-output"}
        store.upsert_progress(job_id=job.job_id, progress=progress)
        posts.append("POST started; response outcome unknown")
        publisher._fail_control_job_attempt(
            job=job,
            execution_scope=scope,
            payload={},
            capability_manifest_ref=None,
            core_run_id=None,
            core_run_context=None,
            exc=error,
            logger=logging.getLogger("test_control_worker"),
        )

    worker = ControlWorker(store=store, handler=handle, worker_id="failure-publisher")
    try:
        assert worker.dispatch_once() is True
    finally:
        worker.stop(timeout=0)
    failed = store.get_job(job_id)
    assert failed is not None and failed.state == "failed"
    assert failed.progress["completed_step"] == {"artifact_ref": "artifact://partial-output"}
    receipt = failed.progress["details"]["llm_dispatch_settlement"]
    assert receipt["status"] == "outcome_unknown"
    assert receipt["provider_post"] == "outcome_unknown"
    assert receipt["automatic_replay"] == "prohibited"
    assert receipt["job_attempt"] == 1
    assert diagnostic_events[0]["event_payload"]["llm_dispatch_settlement"] == receipt

    store.close()
    reopened = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    successor_calls: list[str] = []
    successor = ControlWorker(
        store=reopened,
        handler=lambda job: successor_calls.append(job.job_id),
        worker_id="failure-publisher-successor",
    )
    try:
        assert successor.dispatch_once() is False
    finally:
        successor.stop(timeout=0)
        reopened.close()
    assert successor_calls == []
    assert posts == ["POST started; response outcome unknown"]


def test_cancelled_control_job_wins_over_llm_dispatch_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider refusal cannot replace a durable user cancellation."""
    from types import SimpleNamespace

    from polisyos.core import canon
    from polisyos.runtime.http.authorization import (
        _BOUND_ACTION_PERMISSION_SEAL,
        ActionPermissionVerification,
        BoundActionPermissionVerification,
        ResourceBindingSource,
        ResourceBindingSpec,
        RouteAuthorizationRequirement,
    )
    from polisyos.runtime.http.cancellation_admission import cancellation_request_scope
    from polisyos.runtime.http.permissions import RuntimePermission
    from polisyos.runtime.http.resource_binding import (
        BindingAuthority,
        BoundAuthorizationResource,
        _binding_resource_urn,
        _canonical_json,
    )

    monkeypatch.delenv("POLISYOS_CONTROL_SQLITE_LEASE_RENEWAL_MAX_SECONDS", raising=False)
    database = tmp_path / "control.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    cancellation_store = ControlPlaneStore(backend="sqlite", sqlite_path=database)
    job_id = "job-cancelled-during-llm-admission"
    execution_scope = {
        "schema_version": "polisyos.runtime.control_execution_scope.v1",
        "status": "established",
        "tenant_id": "tenant-b",
        "cell_id": "cell-b",
        "actor_subject": "reviewer-a",
        "actor_authenticated": True,
        "actor_roles": ["analyst"],
    }
    creation_event = {
        "job_id": job_id,
        "run_id": "run-cancelled-during-llm-admission",
        "job_kind": "workflow_run",
        "pipeline_id": None,
        "payload_ref": "sha256:payload",
        "submitted_by": "reviewer-a",
        "requested_execution_profile": None,
        "effective_execution_profile": "dev",
        "policy_flags": {},
        "capability_manifest_ref": "sha256:manifest",
        "execution_scope": execution_scope,
    }
    store.create_job(
        job_id=job_id,
        kind="workflow_run",
        run_id="run-cancelled-during-llm-admission",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref="sha256:manifest",
        payload_ref="sha256:payload",
        submitted_by="reviewer-a",
        creation_event_payload=creation_event,
    )

    def cancel_current_attempt(job: ControlJobRecord) -> None:
        current = cancellation_store.get_job(job_id)
        assert current is not None
        progress = dict(current.progress)
        progress["completed_step"] = {"artifact_ref": "artifact://before-cancel"}
        cancellation_store.upsert_progress(job_id=job_id, progress=progress)
        operation_id = "cancel-before-dispatch-settlement"
        context = canon.to_canonical_bytes(
            {
                "operation_id": operation_id,
                "expected_lease_owner": job.lease_owner,
                "expected_attempt": job.attempt,
            },
            canon.CanonSpec(forbid_floats=False),
        )
        requirement = RouteAuthorizationRequirement(
            permission=RuntimePermission.JOBS_CANCEL,
            resource_binding=ResourceBindingSpec(
                source=ResourceBindingSource.OWNED_EXISTING_PATH,
                resource_kind="runtime.control_job.cancel",
                path_parameter="job_id",
            ),
        )
        selectors = (("cell_id", _canonical_json("cell-b")), ("job_id", _canonical_json(job_id)))
        digest = "sha256:" + hashlib.sha256(repr(selectors).encode()).hexdigest()
        resource = BoundAuthorizationResource(
            requirement=requirement,
            tenant_id="tenant-b",
            resource_kind="runtime.control_job.cancel.ownership_verified",
            resource_id=_binding_resource_urn(digest),
            resource_digest=digest,
            authority=BindingAuthority.OWNERSHIP_VERIFIED,
            body_sha256="sha256:" + hashlib.sha256(context).hexdigest(),
            query_sha256="sha256:" + hashlib.sha256(b"").hexdigest(),
            canonical_selectors=selectors,
            resolved_context_kind="runtime.control_job.cancellation.v1",
            resolved_context=context,
        )
        verification = ActionPermissionVerification(
            requirement=requirement,
            subject="reviewer-a",
            tenant_id="tenant-b",
            jwt_id="current-jwt",
            roles=frozenset(),
            authorization_source="configured_test_policy",
            granted_permissions=(RuntimePermission.JOBS_CANCEL,),
        )
        proof = BoundActionPermissionVerification(
            verification=verification,
            bound_resource=resource,
            _seal=_BOUND_ACTION_PERMISSION_SEAL,
        )
        request_state = SimpleNamespace(
            action_permission_verification=proof,
            authz_bound_resource=resource,
            authz_action_bound_resource=resource,
            authz_resource_frozen=True,
        )
        with cancellation_request_scope(SimpleNamespace(state=request_state), proof):
            cancelled = cancellation_store.cancel_job(
                job_id=job_id,
                authorization_proof=proof,
                operation_id=operation_id,
                expected_lease_owner=job.lease_owner,
                expected_attempt=job.attempt,
            )
        assert cancelled.state == "cancelled"
        raise FallbackDispatchUnrun("recipient_queue_full", retry_after_s=2.0)

    worker = ControlWorker(store=store, handler=cancel_current_attempt, worker_id="cancel-worker")
    try:
        assert worker.dispatch_once() is True
    finally:
        worker.stop(timeout=0)
    cancelled = store.get_job(job_id)
    assert cancelled is not None and cancelled.state == "cancelled"
    assert "cancellation" in cancelled.progress
    assert cancelled.progress["completed_step"] == {"artifact_ref": "artifact://before-cancel"}
    assert "llm_dispatch_settlement" not in cancelled.progress.get("details", {})
    assert cancelled.error_message is None
    cancellation_store.close()
    store.close()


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
