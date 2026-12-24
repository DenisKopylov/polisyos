from __future__ import annotations

import hashlib
import json
import multiprocessing
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest

import polisyos.runtime.http.services.control_plane_store as control_plane_store_module
import polisyos.runtime.http.services.control_worker as control_worker_module
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.contracts.control import NaturalLanguageRunRequest, RunLaunchResponse
from polisyos.core.contracts.runtime import ApiMeta
from polisyos.runtime.http.authorization import (
    _BOUND_ACTION_PERMISSION_SEAL,
    ActionPermissionVerification,
    BoundActionPermissionVerification,
    ResourceBindingSource,
    ResourceBindingSpec,
    RouteAuthorizationRequirement,
)
from polisyos.runtime.http.errors import RuntimeDependencyUnavailableError
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resilience import guard_runtime_control_store
from polisyos.runtime.http.resource_binding import (
    BindingAuthority,
    BoundAuthorizationResource,
    _binding_resource_urn,
    _canonical_json,
    _digest_payload,
)
from polisyos.runtime.http.services.control.job_attempt_publication import (
    _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
    _nl_request_body_bytes,
    _nl_request_snapshot_content_hash,
    _nl_request_snapshot_schema,
)
from polisyos.runtime.http.services.control.run_lifecycle import HumanDecisionAuthoritySink
from polisyos.runtime.http.services.control_plane_store import (
    _WORKFLOW_LAUNCH_BINDING,
    _WORKFLOW_LAUNCH_PURPOSE,
    _WORKFLOW_LAUNCH_SCOPE,
    ControlJobExecutionAdmission,
    ControlJobExecutionAdmissionError,
    ControlJobLeaseLostError,
    ControlJobRecord,
    ControlPlaneStore,
    ControlPreAdmissionIdempotencyConflictError,
    _PreparedAcquisitionActionHeadPublication,
    _PreparedWorkflowLaunchPublication,
)
from polisyos.runtime.http.services.control_worker import ControlWorker
from polisyos.runtime.http.services.run_operation_idempotency import (
    RuntimeOperationIntentKey,
)
from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog
from polisyos.scientist.orchestration.engine.budget_ledger import BudgetLedgerProducerRunBinding
from tests._helpers.policy_design_case_projection import policy_design_case, sha

if TYPE_CHECKING:
    from pathlib import Path


def _make_store(tmp_path) -> ControlPlaneStore:
    return ControlPlaneStore(
        backend="sqlite",
        sqlite_path=tmp_path / "control-plane.sqlite3",
    )


def test_decision_monitoring_job_requires_prepared_lifecycle_admission(tmp_path) -> None:
    """Generic ControlPlaneStore callers cannot enqueue a monitoring subscription."""
    store = _make_store(tmp_path)

    with pytest.raises(ValueError, match="decision_monitoring_job_admission_not_established"):
        store.create_job(
            job_id="decision_monitor_0123456789abcdef01234567",
            kind="decision_monitoring",
            run_id="run-monitoring",
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref="sha256:" + "1" * 64,
            payload_ref="sha256:" + "2" * 64,
            submitted_by="anonymous",
        )


def _operation_intent_key(
    *,
    purpose: str = "run.predictive_calibration.v1",
    tenant_id: str = "tenant-a",
    cell_id: str = "cell-a",
    actor: str = "analyst-a",
    run_id: str = "run-a",
    intent_id: str = "intent-a",
    body: str = "body-a",
) -> RuntimeOperationIntentKey:
    """Build an exact scoped intent key from independent test axes."""

    return RuntimeOperationIntentKey(
        purpose=purpose,
        tenant_id=tenant_id,
        cell_id=cell_id,
        actor_subject_sha256=hashlib.sha256(actor.encode("utf-8")).hexdigest(),
        run_id=run_id,
        intent_id=intent_id,
        body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
    )


def _claim_runtime_operation_intent_in_process(
    sqlite_path: str,
    barrier: Any,
    results: Any,
    body_sha256: str,
) -> None:
    """Race an independent process against the same SQLite operation owner."""

    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.http.services.run_operation_idempotency import (
        RuntimeOperationIntentKey,
    )

    key = RuntimeOperationIntentKey(
        purpose="run.predictive_calibration.v1",
        tenant_id="tenant-a",
        cell_id="cell-a",
        actor_subject_sha256=hashlib.sha256(b"analyst-a").hexdigest(),
        run_id="run-process",
        intent_id="same-process-intent",
        body_sha256=body_sha256,
    )
    store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    barrier.wait(timeout=20)
    claim = store.begin_runtime_operation_intent(key)
    results.put(claim.disposition)


def _job_execution_scope() -> dict[str, object]:
    return {
        "schema_version": "polisyos.runtime.control_execution_scope.v1",
        "status": "established",
        "tenant_id": "tenant-b",
        "cell_id": "cell-b",
        "actor_subject": "denis",
        "actor_authenticated": True,
        "actor_roles": ["analyst", "operator"],
    }


def _job_creation_event(*, execution_scope: dict[str, object] | None) -> dict[str, object]:
    payload: dict[str, object] = {
        "job_id": "job_execution_admission",
        "run_id": "run_execution_admission",
        "job_kind": "workflow_run",
        "pipeline_id": None,
        "payload_ref": "sha256:payload-b",
        "submitted_by": "denis",
        "requested_execution_profile": None,
        "effective_execution_profile": "dev",
        "policy_flags": {"candidate": True},
        "capability_manifest_ref": "sha256:manifest-admission",
    }
    if execution_scope is not None:
        payload["execution_scope"] = execution_scope
    return payload


def _human_decision_sink(
    tmp_path,
    store: ControlPlaneStore,
) -> HumanDecisionAuthoritySink:
    artifact_store = FileSystemCAS(tmp_path / "human-decision-cas")
    return HumanDecisionAuthoritySink(
        artifact_store=artifact_store,
        event_log=RuntimeDiagnosticEventLog(
            store=store,
            artifact_store=artifact_store,
        ),
        reservation_store=store,
    )


def test_runtime_operation_intent_scopes_body_and_profile_bound_result(tmp_path) -> None:
    """One exact intent owns work; actor, purpose, run and body remain distinct."""

    store = _make_store(tmp_path)
    key = _operation_intent_key()
    assert store.get_runtime_operation_intent(key).status == "unknown"

    owner = store.begin_runtime_operation_intent(key)
    assert owner.disposition == "owner"
    assert owner.owner_token is not None
    assert owner.record.status == "pending"
    follower = store.begin_runtime_operation_intent(key)
    assert follower.disposition == "pending"
    assert follower.owner_token is None

    changed_body = _operation_intent_key(body="same intent, different selected profile")
    conflict = store.begin_runtime_operation_intent(changed_body)
    assert conflict.disposition == "body_conflict"
    assert conflict.record.status == "pending"

    for distinct in (
        _operation_intent_key(actor="analyst-b"),
        _operation_intent_key(tenant_id="tenant-b"),
        _operation_intent_key(cell_id="cell-b"),
        _operation_intent_key(run_id="run-b"),
        _operation_intent_key(intent_id="intent-b"),
        _operation_intent_key(purpose="run.other_candidate.v1"),
    ):
        assert store.begin_runtime_operation_intent(distinct).disposition == "owner"

    assert store.get_runtime_operation_intent(key).status == "pending"


def test_runtime_operation_intent_completion_reopens_exact_profile_ref(tmp_path) -> None:
    """Completion stores the selected ref profile and is idempotent after reopen."""

    sqlite_path = tmp_path / "runtime-operation-intents.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    key = _operation_intent_key()
    claim = store.begin_runtime_operation_intent(key)
    assert claim.owner_token is not None
    profile = "sha256:" + "a" * 64
    association_ref = {
        "artifact_id": "sha256:" + "b" * 64,
        "kind": "runtime.predictive_calibration_association",
        "media_type": "application/json",
        "manifest_profile_sha256": profile,
    }
    result_ref_json = json.dumps(association_ref, sort_keys=True, separators=(",", ":"))
    event_id = "evt_predictive_calibration_fixture"
    published: list[str] = []

    def publish():
        published.append(event_id)
        return type("Published", (), {"event": type("Event", (), {"event_id": event_id})()})()

    completed = store.complete_runtime_operation_intent(
        key=key,
        owner_token=claim.owner_token,
        result_ref_json=result_ref_json,
        event_id=event_id,
        publish=publish,
    )
    assert completed.status == "completed"
    assert completed.result_ref_json == result_ref_json
    assert completed.event_id == event_id

    reopened_store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    reopened = reopened_store.get_runtime_operation_intent(key)
    assert reopened.status == "completed"
    assert reopened.record is not None
    assert json.loads(reopened.record.result_ref_json or "{}") == association_ref
    assert reopened.record.event_id == event_id

    replayed = reopened_store.complete_runtime_operation_intent(
        key=key,
        owner_token=claim.owner_token,
        result_ref_json=result_ref_json,
        event_id=event_id,
        publish=publish,
    )
    assert replayed == completed
    assert published == [event_id]


def test_runtime_operation_intent_rolls_back_event_and_row_together(tmp_path) -> None:
    """An event publication failure leaves no visible event or false completion."""

    from polisyos.runtime.quality.diagnostic_events import (
        DIAGNOSTIC_EVENT_SCHEMA_NAME,
        DIAGNOSTIC_EVENT_SCHEMA_VERSION,
        DiagnosticEvent,
    )

    store = _make_store(tmp_path)
    key = _operation_intent_key(run_id="atomic-publication-run")
    owner = store.begin_runtime_operation_intent(key)
    assert owner.owner_token is not None
    event_id = "evt_runtime_operation_atomic_failure"
    event = DiagnosticEvent(
        event_id=event_id,
        event_source="polisyos.runtime",
        event_type="polisyos.runtime.diagnostic.ref_publication.v1",
        event_time=datetime.now(UTC).replace(microsecond=0),
        event_subject="run/atomic-publication-run/job/job-fixture/phase/test",
        schema_name=DIAGNOSTIC_EVENT_SCHEMA_NAME,
        schema_version=DIAGNOSTIC_EVENT_SCHEMA_VERSION,
        trace_id=event_id,
        span_id="span_runtime_operation_atomic_failure",
        parent_span_id=None,
        run_id="atomic-publication-run",
        job_id="job-fixture",
        tenant_id="tenant-a",
        cell_id="cell-a",
        producer_component="polisyos.runtime.test",
        producer_version="test",
        execution_profile="candidate",
        phase="test_publication",
        state_before=None,
        state_after="candidate_diagnostic_persisted",
        payload_ref=None,
        artifact_refs=("sha256:" + "a" * 64,),
        input_refs=(),
        blocking_status=None,
        redaction_policy_ref="redaction-policy/runtime-diagnostics-v1",
        duplicate_of=None,
        dedupe_key="runtime-operation-atomic-failure",
        sampling_decision="always_record",
        sampling_rate=1.0,
    )

    def publish_then_fail():
        store.append_diagnostic_event(event=event)
        raise RuntimeError("simulated failure after event insert")

    with pytest.raises(RuntimeError, match="simulated failure"):
        store.complete_runtime_operation_intent(
            key=key,
            owner_token=owner.owner_token,
            result_ref_json=json.dumps(
                {
                    "artifact_id": "sha256:" + "b" * 64,
                    "kind": "runtime.predictive_calibration_association",
                    "media_type": "application/json",
                    "manifest_profile_sha256": "sha256:" + "c" * 64,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            event_id=event_id,
            publish=publish_then_fail,
        )

    assert store.get_runtime_operation_intent(key).status == "pending"
    assert store.list_diagnostic_events(event_id=event_id, limit=10) == []


@pytest.mark.parametrize("fail_before_commit", [False, True])
def test_workflow_launch_receipt_shares_the_job_creation_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_before_commit: bool
) -> None:
    store = _make_store(tmp_path)
    key = replace(
        _operation_intent_key(
            purpose=_WORKFLOW_LAUNCH_PURPOSE,
            run_id="run_execution_admission",
            tenant_id="tenant-b",
            cell_id="cell-b",
            actor="denis",
        ),
        scope_kind="route",
        scope_id=_WORKFLOW_LAUNCH_SCOPE,
    )
    claim = store.begin_runtime_operation_intent(key)
    assert claim.owner_token is not None
    result = RunLaunchResponse(
        meta=ApiMeta(request_id="selected-original-request"),
        status="accepted",
        run_id=key.run_id,
        job_id="job_execution_admission",
        effective_execution_profile="dev",
        message="Selected workflow launch.",
    )
    original = result.model_copy(deep=True)
    publication = _PreparedWorkflowLaunchPublication(
        key, claim.owner_token, result.model_dump_json(round_trip=True)
    )
    result.message = "Edited after preparing the original response."
    event = {
        **_job_creation_event(execution_scope=_job_execution_scope()),
        _WORKFLOW_LAUNCH_BINDING: publication.creation_binding(),
    }
    basis = store.prepare_job_creation(
        job_id=result.job_id, initial_state="pending", creation_event_payload=event
    )

    def create() -> ControlJobRecord:
        return store.create_job(
            job_id=result.job_id,
            kind="workflow_run",
            run_id=result.run_id,
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile="dev",
            policy_flags={"candidate": True},
            capability_manifest_ref="sha256:manifest-admission",
            payload_ref="sha256:payload-b",
            submitted_by="denis",
            creation_event_payload=event,
            creation_basis=basis,
            prepared_workflow_launch=publication,
        )

    fresh = _make_store(tmp_path)
    if fail_before_commit:
        complete = store.complete_runtime_operation_intent_with_observation

        def complete_then_fail(**kwargs: Any) -> None:
            complete(**kwargs)
            raise RuntimeError("interrupt before workflow admission commit")

        monkeypatch.setattr(
            store, "complete_runtime_operation_intent_with_observation", complete_then_fail
        )
        with pytest.raises(RuntimeError, match="interrupt before workflow admission commit"):
            create()
        assert fresh.get_job(result.job_id) is None
        with pytest.raises(RuntimeError, match="control_job_created_outbox_count_not_one"):
            fresh.get_job_created_outbox_event(result.job_id)
        assert fresh.get_runtime_operation_intent(key).status == "pending"
        return

    assert create().job_id == result.job_id
    assert fresh.get_runtime_operation_intent(key).status == "completed"
    assert fresh.resolve_completed_workflow_launch(key) == original
    fresh._execute("DELETE FROM control_outbox_events WHERE job_id = ?", (result.job_id,))
    with pytest.raises(
        ControlJobExecutionAdmissionError, match="control_job_created_outbox_unavailable"
    ):
        fresh.resolve_completed_workflow_launch(key)


def test_runtime_operation_intent_abandoned_pending_owner_does_not_take_over(tmp_path) -> None:
    """A reopened store cannot infer that an abandoned pending owner did no work."""

    sqlite_path = tmp_path / "abandoned-runtime-operation.sqlite3"
    key = _operation_intent_key(run_id="abandoned-run")
    owner_store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    owner = owner_store.begin_runtime_operation_intent(key)
    assert owner.disposition == "owner"

    reopened = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    snapshot = reopened.get_runtime_operation_intent(key)
    assert snapshot.status == "pending"
    assert reopened.begin_runtime_operation_intent(key).disposition == "pending"


def test_runtime_operation_intent_refusal_and_recovery_are_terminal(tmp_path) -> None:
    """Known refusal and ambiguous side effects cannot be silently replayed."""

    refused_key = _operation_intent_key(intent_id="refused")
    refused_owner = _make_store(tmp_path).begin_runtime_operation_intent(refused_key)
    assert refused_owner.owner_token is not None
    refused_store = _make_store(tmp_path)
    refused = refused_store.refuse_runtime_operation_intent(
        key=refused_key,
        owner_token=refused_owner.owner_token,
        reason_code="predictive_calibration_preflight_refused",
    )
    assert refused.status == "refused"
    assert refused_store.begin_runtime_operation_intent(refused_key).disposition == "refused"

    recovery_key = _operation_intent_key(intent_id="recovery")
    recovery_owner = _make_store(tmp_path).begin_runtime_operation_intent(recovery_key)
    assert recovery_owner.owner_token is not None
    recovery_store = _make_store(tmp_path)
    recovery = recovery_store.require_runtime_operation_recovery(
        key=recovery_key,
        owner_token=recovery_owner.owner_token,
        reason_code="predictive_calibration_owner_failed",
    )
    assert recovery.status == "recovery_required"
    retry = recovery_store.begin_runtime_operation_intent(recovery_key)
    assert retry.disposition == "recovery_required"
    assert retry.owner_token is None


def test_runtime_operation_intent_has_one_owner_across_two_processes(tmp_path) -> None:
    """Two processes sharing SQLite cannot both become the predictive producer."""

    sqlite_path = tmp_path / "cross-process-operation-intents.sqlite3"
    _ = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    results = context.Queue()
    body_sha256 = hashlib.sha256(b"same selected refs and request").hexdigest()
    processes = [
        context.Process(
            target=_claim_runtime_operation_intent_in_process,
            args=(str(sqlite_path), barrier, results, body_sha256),
        )
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    dispositions = [results.get(timeout=30), results.get(timeout=30)]
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0
    assert sorted(dispositions) == ["owner", "pending"]


def test_human_decision_concurrent_reservation_has_one_sqlite_winner(tmp_path) -> None:
    """Two independent stores cannot reserve one live governed action twice."""

    sqlite_path = tmp_path / "human-decision-reservations.sqlite3"
    stores = (
        ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path),
        ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path),
    )
    barrier = threading.Barrier(2)
    now = datetime(2026, 8, 24, 12, tzinfo=UTC)

    def _reserve(index: int):
        barrier.wait(timeout=10)
        return stores[index].reserve_human_decision_action(
            tenant_id="tenant-a",
            governed_action_key="sha256:" + "a" * 64,
            reservation_id=f"reservation-{index}",
            binding_sha256="sha256:" + "b" * 64,
            now=now,
            lease_seconds=30,
            record_valid_until=now + timedelta(hours=1),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(_reserve, range(2)))

    assert sorted(result.acquired for result in results) == [False, True]
    losing = next(result for result in results if not result.acquired)
    assert losing.issue_code == "DS9-OVERLAPPING-REISSUE"
    assert losing.reservation.state == "reserved"
    winner = next(result for result in results if result.acquired)
    stored = stores[0].get_human_decision_reservation(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "a" * 64,
    )
    assert stored == winner.reservation


def test_human_decision_crash_reservation_requires_reconciliation_before_reuse(
    tmp_path,
) -> None:
    """An expired partial write becomes recovery-required, never a new winner."""

    store = _make_store(tmp_path)
    started_at = datetime(2026, 8, 24, 12, tzinfo=UTC)
    first = store.reserve_human_decision_action(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "c" * 64,
        reservation_id="reservation-crashed",
        binding_sha256="sha256:" + "d" * 64,
        now=started_at,
        lease_seconds=5,
        record_valid_until=started_at + timedelta(hours=1),
    )
    assert first.acquired is True

    retry = store.reserve_human_decision_action(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "c" * 64,
        reservation_id="reservation-too-early",
        binding_sha256="sha256:" + "d" * 64,
        now=started_at + timedelta(seconds=6),
        lease_seconds=5,
        record_valid_until=started_at + timedelta(hours=1),
    )

    assert retry.acquired is False
    assert retry.issue_code == "DS9-RESERVATION-RECOVERY-REQUIRED"
    assert retry.reservation.state == "recovery_required"
    reconciled = _human_decision_sink(tmp_path, store).reconcile_empty_reservation(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "c" * 64,
        reservation_id="reservation-crashed",
        reservation_version=first.reservation.reservation_version,
        reconciled_at=started_at + timedelta(seconds=7),
    )
    assert reconciled.state == "reconciled_empty"

    replacement = store.reserve_human_decision_action(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "c" * 64,
        reservation_id="reservation-replacement",
        binding_sha256="sha256:" + "d" * 64,
        now=started_at + timedelta(seconds=8),
        lease_seconds=5,
        record_valid_until=started_at + timedelta(hours=1),
    )
    assert replacement.acquired is True
    assert replacement.reservation.reservation_version == 2
    historical = store.get_human_decision_reservation_generation(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "c" * 64,
        reservation_version=1,
    )
    assert historical is not None
    assert historical.reservation_id == "reservation-crashed"
    assert historical.state == "reconciled_empty"


def test_human_decision_empty_reconciliation_scans_record_artifacts(tmp_path) -> None:
    """A present record defeats an empty claim even before reservation commit."""

    store = _make_store(tmp_path)
    artifact_store = FileSystemCAS(tmp_path / "human-decision-reconciliation-cas")
    sink = HumanDecisionAuthoritySink(
        artifact_store=artifact_store,
        event_log=RuntimeDiagnosticEventLog(
            store=store,
            artifact_store=artifact_store,
        ),
        reservation_store=store,
    )
    started_at = datetime(2026, 8, 24, 12, tzinfo=UTC)
    first = sink.reserve_action(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "e" * 64,
        reservation_id="reservation-with-record",
        binding_sha256="sha256:" + "f" * 64,
        now=started_at,
        lease_seconds=1,
        record_valid_until=started_at + timedelta(hours=1),
    )
    retry = sink.reserve_action(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "e" * 64,
        reservation_id="reservation-retry",
        binding_sha256="sha256:" + "f" * 64,
        now=started_at + timedelta(seconds=2),
        lease_seconds=1,
        record_valid_until=started_at + timedelta(hours=1),
    )
    assert retry.reservation.state == "recovery_required"
    artifact_store.put_json(
        {
            "reservation_id": first.reservation.reservation_id,
            "reservation_version": first.reservation.reservation_version,
        },
        ArtifactWriteOptions(
            kind="runtime_quality.agent_action_human_decision",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.runtime.HumanDecisionRecord",
                version="2.0",
            ),
        ),
    )

    with pytest.raises(ValueError, match="DS9-RESERVATION-RECOVERY-REQUIRED"):
        sink.reconcile_empty_reservation(
            tenant_id="tenant-a",
            governed_action_key="sha256:" + "e" * 64,
            reservation_id="reservation-with-record",
            reservation_version=first.reservation.reservation_version,
            reconciled_at=started_at + timedelta(seconds=3),
        )


@pytest.mark.parametrize(
    ("lease_seconds", "valid_seconds", "commit_seconds"),
    [(1, 60, 2), (60, 1, 2)],
)
def test_human_decision_commit_rejects_expired_lease_or_record_validity(
    tmp_path,
    lease_seconds: int,
    valid_seconds: int,
    commit_seconds: int,
) -> None:
    store = _make_store(tmp_path)
    started_at = datetime(2026, 8, 24, 12, tzinfo=UTC)
    reserved = store.reserve_human_decision_action(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "1" * 64,
        reservation_id="reservation-expiry",
        binding_sha256="sha256:" + "2" * 64,
        now=started_at,
        lease_seconds=lease_seconds,
        record_valid_until=started_at + timedelta(seconds=valid_seconds),
    )
    assert reserved.acquired is True
    commit_at = started_at + timedelta(seconds=commit_seconds)

    with (
        pytest.raises(ValueError, match="DS9-RESERVATION-RECOVERY-REQUIRED"),
        store.hold_human_decision_write_fence(
            tenant_id="tenant-a",
            governed_action_key="sha256:" + "1" * 64,
            reservation_id="reservation-expiry",
            reservation_version=reserved.reservation.reservation_version,
            binding_sha256="sha256:" + "2" * 64,
            acquired_at=commit_at,
            expected_record_valid_until=reserved.reservation.record_valid_until,
        ) as fence,
    ):
        fence.commit(
            record_ref="sha256:" + "3" * 64,
            record_sha256="sha256:" + "3" * 64,
            durable_event_id="event-expired-commit",
            committed_at=commit_at,
        )

    historical = store.get_human_decision_reservation_generation(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "1" * 64,
        reservation_version=reserved.reservation.reservation_version,
    )
    assert historical is not None
    assert historical.state == "reserved"
    assert historical.record_ref is None


def test_human_decision_reservation_preserves_microsecond_lease_boundary(tmp_path) -> None:
    store = _make_store(tmp_path)
    started_at = datetime(2026, 8, 24, 12, 0, 0, 500_000, tzinfo=UTC)
    reserved = store.reserve_human_decision_action(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "4" * 64,
        reservation_id="reservation-microsecond-boundary",
        binding_sha256="sha256:" + "5" * 64,
        now=started_at,
        lease_seconds=1,
        record_valid_until=started_at + timedelta(minutes=1),
    )

    commit_at = started_at + timedelta(microseconds=750_000)
    with store.hold_human_decision_write_fence(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "4" * 64,
        reservation_id=reserved.reservation.reservation_id,
        reservation_version=reserved.reservation.reservation_version,
        binding_sha256="sha256:" + "5" * 64,
        acquired_at=commit_at,
        expected_record_valid_until=reserved.reservation.record_valid_until,
    ) as fence:
        committed = fence.commit(
            record_ref="sha256:" + "6" * 64,
            record_sha256="sha256:" + "6" * 64,
            durable_event_id="event-before-exact-microsecond-expiry",
            committed_at=commit_at,
        )

    assert committed.state == "committed"
    assert committed.lease_expires_at == started_at + timedelta(seconds=1)


def test_human_decision_empty_reconciliation_cas_rejects_attached_refs(tmp_path) -> None:
    store = _make_store(tmp_path)
    started_at = datetime(2026, 8, 24, 12, tzinfo=UTC)
    reserved = store.reserve_human_decision_action(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "7" * 64,
        reservation_id="reservation-attached-orphan",
        binding_sha256="sha256:" + "8" * 64,
        now=started_at,
        lease_seconds=10,
        record_valid_until=started_at + timedelta(hours=1),
    )
    store.mark_human_decision_recovery_required(
        tenant_id="tenant-a",
        governed_action_key="sha256:" + "7" * 64,
        reservation_id=reserved.reservation.reservation_id,
        reservation_version=reserved.reservation.reservation_version,
        record_ref="sha256:" + "9" * 64,
        record_sha256="sha256:" + "9" * 64,
        durable_event_id="event-attached-orphan",
    )

    with pytest.raises(ValueError, match="DS9-RESERVATION-RECOVERY-REQUIRED"):
        store._reconcile_empty_human_decision_reservation(
            tenant_id="tenant-a",
            governed_action_key="sha256:" + "7" * 64,
            reservation_id=reserved.reservation.reservation_id,
            reservation_version=reserved.reservation.reservation_version,
            reconciled_at=started_at + timedelta(seconds=1),
        )


def test_human_decision_write_fence_prevents_recovery_overtaking_paused_signer(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sqlite_path = tmp_path / "human-decision-write-fence.sqlite3"
    writer_store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    contender_store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    started_at = datetime(2026, 8, 24, 12, tzinfo=UTC)
    valid_until = started_at + timedelta(hours=1)
    governed_action_key = "sha256:" + "a" * 64
    binding_sha256 = "sha256:" + "b" * 64
    reserved = writer_store.reserve_human_decision_action(
        tenant_id="tenant-a",
        governed_action_key=governed_action_key,
        reservation_id="reservation-paused-writer",
        binding_sha256=binding_sha256,
        now=started_at,
        lease_seconds=1,
        record_valid_until=valid_until,
    )
    hold_fence = getattr(writer_store, "hold_human_decision_write_fence", None)
    assert callable(hold_fence), "durable human-decision write fence is absent"
    writer_entered = threading.Event()
    contender_sql_entered = threading.Event()
    release_writer = threading.Event()
    original_sqlite_connection = contender_store._sqlite_connection

    @contextmanager
    def _witnessed_sqlite_connection():
        contender_sql_entered.set()
        with original_sqlite_connection() as connection:
            yield connection

    monkeypatch.setattr(
        contender_store,
        "_sqlite_connection",
        _witnessed_sqlite_connection,
    )

    def _writer():
        with hold_fence(
            tenant_id="tenant-a",
            governed_action_key=governed_action_key,
            reservation_id=reserved.reservation.reservation_id,
            reservation_version=reserved.reservation.reservation_version,
            binding_sha256=binding_sha256,
            acquired_at=started_at + timedelta(microseconds=500_000),
            expected_record_valid_until=valid_until,
        ) as fence:
            writer_entered.set()
            assert release_writer.wait(timeout=10)
            return fence.commit(
                record_ref="sha256:" + "c" * 64,
                record_sha256="sha256:" + "c" * 64,
                durable_event_id="event-paused-writer",
                committed_at=started_at + timedelta(microseconds=750_000),
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        writer_future = executor.submit(_writer)
        assert writer_entered.wait(timeout=10)
        contender_future = executor.submit(
            contender_store.reserve_human_decision_action,
            tenant_id="tenant-a",
            governed_action_key=governed_action_key,
            reservation_id="reservation-contender",
            binding_sha256=binding_sha256,
            now=started_at + timedelta(seconds=2),
            lease_seconds=1,
            record_valid_until=valid_until,
        )
        assert contender_sql_entered.wait(timeout=10)
        assert not contender_future.done()
        release_writer.set()
        committed = writer_future.result(timeout=10)
        contender = contender_future.result(timeout=10)

    assert committed.state == "committed"
    assert contender.acquired is False
    assert contender.issue_code == "DS9-OVERLAPPING-REISSUE"
    assert contender.reservation.record_ref == "sha256:" + "c" * 64


def test_human_decision_fence_reuses_store_transaction_for_durable_event(
    tmp_path,
) -> None:
    """The existing diagnostic log and reservation finalize in one SQLite lane."""

    from polisyos.runtime.quality.diagnostic_events import (
        DIAGNOSTIC_EVENT_SCHEMA_NAME,
        DIAGNOSTIC_EVENT_SCHEMA_VERSION,
        DiagnosticEvent,
    )

    store = _make_store(tmp_path)
    artifact_store = FileSystemCAS(tmp_path / "human-decision-event-lane-cas")
    event_log = RuntimeDiagnosticEventLog(store=store, artifact_store=artifact_store)
    sink = HumanDecisionAuthoritySink(
        artifact_store=artifact_store,
        event_log=event_log,
        reservation_store=store,
    )
    started_at = datetime.now(UTC).replace(microsecond=0)
    valid_until = started_at + timedelta(hours=1)
    governed_action_key = "sha256:" + "d" * 64
    binding_sha256 = "sha256:" + "e" * 64
    reserved = sink.reserve_action(
        tenant_id="tenant-a",
        governed_action_key=governed_action_key,
        reservation_id="reservation-shared-event-lane",
        binding_sha256=binding_sha256,
        now=started_at,
        lease_seconds=30,
        record_valid_until=valid_until,
    )
    event = DiagnosticEvent(
        event_id="evt_ds9_shared_transaction_lane",
        event_source="polisyos.runtime.control",
        event_type="polisyos.runtime.diagnostic.cas_write.v1",
        event_time=started_at,
        event_subject="run/run-ds9/job/job-ds9/phase/human_decision",
        schema_name=DIAGNOSTIC_EVENT_SCHEMA_NAME,
        schema_version=DIAGNOSTIC_EVENT_SCHEMA_VERSION,
        trace_id="trace-ds9-shared-lane",
        span_id="span-ds9-shared-lane",
        parent_span_id=None,
        run_id="run-ds9",
        job_id="job-ds9",
        tenant_id="tenant-a",
        cell_id="cell-a",
        producer_component="polisyos.runtime.human_decisions",
        producer_version="2026.08.24+ds9-c01",
        execution_profile="governed",
        phase="human_decision_record",
        state_before="reserved",
        state_after="committed",
        payload_ref=None,
        artifact_refs=("sha256:" + "f" * 64,),
        input_refs=(governed_action_key,),
        blocking_status="non_blocking",
        redaction_policy_ref="redaction-policy/runtime-diagnostics-v1",
        duplicate_of=None,
        dedupe_key="ds9-shared-transaction-lane",
        sampling_decision="always_record",
        sampling_rate=1.0,
    )

    with sink.hold_write_fence(
        tenant_id="tenant-a",
        governed_action_key=governed_action_key,
        reservation_id=reserved.reservation.reservation_id,
        reservation_version=reserved.reservation.reservation_version,
        binding_sha256=binding_sha256,
        acquired_at=started_at + timedelta(seconds=1),
        expected_record_valid_until=valid_until,
    ) as fence:
        event_log.append(
            event,
            payload={
                "binding_sha256": binding_sha256,
                "governed_action_key": governed_action_key,
                "reservation_id": reserved.reservation.reservation_id,
            },
        )
        persisted_events = event_log.list_events(event_id=event.event_id)
        assert len(persisted_events) == 1
        persisted_event = persisted_events[0]
        assert persisted_event.payload_ref is not None
        assert persisted_event.event.payload_ref == persisted_event.payload_ref
        payload_bytes = artifact_store.get_bytes(persisted_event.payload_ref)
        assert "sha256:" + hashlib.sha256(payload_bytes).hexdigest() == (
            persisted_event.payload_ref
        )
        committed = fence.commit(
            record_ref="sha256:" + "f" * 64,
            record_sha256="sha256:" + "f" * 64,
            durable_event_id=event.event_id,
            committed_at=started_at + timedelta(seconds=1),
        )

    assert committed.state == "committed"
    assert len(event_log.list_events(event_id=event.event_id)) == 1


def test_latest_job_by_run_breaks_terminal_timestamp_ties_by_matching_event_id(
    tmp_path,
) -> None:
    store = _make_store(tmp_path)
    run_id = "run-latest-job-tie"
    common = {
        "kind": "workflow_run",
        "run_id": run_id,
        "pipeline_id": None,
        "requested_execution_profile": "governed",
        "effective_execution_profile": "governed",
        "policy_flags": {},
        "capability_manifest_ref": None,
        "payload_ref": None,
        "submitted_by": "tester",
    }

    store.create_job(job_id="job_z_older", **common)
    store.complete_job(job_id="job_z_older", run_id=run_id)
    store.create_job(job_id="job_a_newer", **common)
    store.fail_job(job_id="job_a_newer", error_message="expected terminal failure")

    tie_timestamp = datetime(2026, 12, 16, tzinfo=UTC).isoformat(timespec="microseconds")
    for job_id in ("job_z_older", "job_a_newer"):
        assert (
            store._execute(
                "UPDATE control_jobs SET created_at = ?, finished_at = ? WHERE job_id = ?",
                (tie_timestamp, tie_timestamp, job_id),
            )
            == 1
        )

    store.append_event(
        job_id="job_z_older",
        event_type="job_progress",
        payload={"phase": "late unrelated progress"},
    )
    older_terminal = store._fetchone(
        "SELECT event_id FROM control_job_events "
        "WHERE job_id = ? AND event_type = ? ORDER BY event_id DESC LIMIT 1",
        ("job_z_older", "job_completed"),
    )
    newer_terminal = store._fetchone(
        "SELECT event_id FROM control_job_events "
        "WHERE job_id = ? AND event_type = ? ORDER BY event_id DESC LIMIT 1",
        ("job_a_newer", "job_failed"),
    )
    later_unrelated = store._fetchone(
        "SELECT event_id FROM control_job_events "
        "WHERE job_id = ? AND event_type = ? ORDER BY event_id DESC LIMIT 1",
        ("job_z_older", "job_progress"),
    )

    assert older_terminal is not None
    assert newer_terminal is not None
    assert later_unrelated is not None
    assert older_terminal[0] < newer_terminal[0] < later_unrelated[0]
    assert "job_z_older" > "job_a_newer"

    latest = store.get_latest_job_by_run(run_id)

    assert latest is not None
    assert latest.job_id == "job_a_newer"


def test_completed_natural_language_lookup_ignores_newer_acquisition_and_rejects_ambiguity(
    tmp_path,
) -> None:
    store = _make_store(tmp_path)
    common = {
        "run_id": "run-acquisition-closure",
        "pipeline_id": None,
        "requested_execution_profile": "governed",
        "effective_execution_profile": "governed",
        "policy_flags": {},
        "capability_manifest_ref": None,
        "payload_ref": None,
        "submitted_by": "tester",
    }
    store.create_job(job_id="job-nl", kind="natural_language_run", **common)
    store.complete_job(job_id="job-nl", run_id=common["run_id"])
    store.create_job(job_id="job-acquisition", kind="acquisition", **common)
    store.complete_job(job_id="job-acquisition", run_id=common["run_id"])

    resolved = store.get_unique_completed_job_by_run_and_kind(
        run_id=common["run_id"],
        kind="natural_language_run",
    )

    assert resolved is not None
    assert resolved.job_id == "job-nl"
    store.create_job(job_id="job-nl-duplicate", kind="natural_language_run", **common)
    store.complete_job(job_id="job-nl-duplicate", run_id=common["run_id"])
    with pytest.raises(ValueError, match="control_job_completion_ambiguous"):
        store.get_unique_completed_job_by_run_and_kind(
            run_id=common["run_id"],
            kind="natural_language_run",
        )


def test_acquisition_action_head_requires_exact_predecessor(tmp_path) -> None:
    store = _make_store(tmp_path)
    identity = {
        "tenant_id": "tenant-a",
        "cell_id": "cell-a",
        "run_id": "run-a",
        "source_job_id": "job-source",
        "route_id": "sha256:" + "a" * 64,
        "action_generation": 1,
    }
    first_ref = "sha256:" + "b" * 64
    first = store.advance_acquisition_action_head(
        **identity,
        expected_head_generation=0,
        receipt_ref=first_ref,
        receipt_sha256=first_ref,
        durable_event_id="evt-requested",
        coarse_phase="requested",
        receipt_phase="requested",
        recovery_state="none",
        job_id="job-acquisition",
        predecessor_receipt_ref=None,
    )
    assert first.head_generation == 1
    with pytest.raises(ValueError, match="acquisition_action_predecessor_conflict"):
        store.advance_acquisition_action_head(
            **identity,
            expected_head_generation=1,
            receipt_ref="sha256:" + "c" * 64,
            receipt_sha256="sha256:" + "c" * 64,
            durable_event_id="evt-fork",
            coarse_phase="executing",
            receipt_phase="executing",
            recovery_state="none",
            job_id="job-acquisition",
            predecessor_receipt_ref="sha256:" + "d" * 64,
        )


def _prepared_candidate_action_head(
    *, job_id: str = "candidate-action-job", receipt_digit: str = "b"
) -> _PreparedAcquisitionActionHeadPublication:
    return _PreparedAcquisitionActionHeadPublication(
        tenant_id="tenant-a",
        cell_id="cell-a",
        run_id="run-a",
        source_job_id="source-job",
        route_id="sha256:" + "a" * 64,
        action_generation=1,
        job_id=job_id,
        action_kind="runtime.evidence.acquisition.candidate_experiment.execute",
        request_json='{"idempotency_key":"candidate-1"}',
        decision_ref="sha256:" + "c" * 64,
        payload_ref="sha256:" + "d" * 64,
        receipt_ref="sha256:" + receipt_digit * 64,
        receipt_sha256="sha256:" + receipt_digit * 64,
        receipt_manifest_profile_sha256="sha256:" + "e" * 64,
        durable_event_id="evt-candidate-requested",
        coarse_phase="requested",
        receipt_phase="requested",
        recovery_state="none",
        predecessor_receipt_ref=None,
    )


def _create_candidate_action_job(
    store: ControlPlaneStore,
    publication: _PreparedAcquisitionActionHeadPublication,
) -> ControlJobRecord:
    return store.create_job(
        job_id=publication.job_id,
        kind="acquisition",
        run_id=publication.run_id,
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=publication.payload_ref,
        submitted_by="test-mechanics-only",
        prepared_acquisition_action_head=publication,
    )


def test_candidate_action_job_and_requested_head_commit_before_worker_can_claim(
    tmp_path, monkeypatch
) -> None:
    """Exercise SQL visibility only; the prepared record is not source/PA2 authority."""
    store = _make_store(tmp_path)
    observer = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control-plane.sqlite3")
    publication = _prepared_candidate_action_head()
    inserted = threading.Event()
    allow_head = threading.Event()
    original_advance = store.advance_acquisition_action_head

    def pause_before_head(**kwargs):
        inserted.set()
        assert allow_head.wait(timeout=5)
        return original_advance(**kwargs)

    monkeypatch.setattr(store, "advance_acquisition_action_head", pause_before_head)
    with ThreadPoolExecutor(max_workers=2) as executor:
        creation = executor.submit(_create_candidate_action_job, store, publication)
        assert inserted.wait(timeout=5)
        assert observer.get_job(publication.job_id) is None
        assert (
            observer.get_acquisition_action_head(
                tenant_id=publication.tenant_id,
                cell_id=publication.cell_id,
                run_id=publication.run_id,
                source_job_id=publication.source_job_id,
                route_id=publication.route_id,
                action_generation=publication.action_generation,
            )
            is None
        )
        lease = executor.submit(observer.lease_next_job, worker_id="worker-a", lease_seconds=30)
        assert not lease.done()
        allow_head.set()
        created = creation.result(timeout=5)
        leased = lease.result(timeout=5)

    head = observer.get_acquisition_action_head(
        tenant_id=publication.tenant_id,
        cell_id=publication.cell_id,
        run_id=publication.run_id,
        source_job_id=publication.source_job_id,
        route_id=publication.route_id,
        action_generation=publication.action_generation,
    )
    assert created.state == "pending"
    assert leased is not None and leased.job_id == publication.job_id
    assert head is not None
    assert head.receipt_ref == publication.receipt_ref
    assert head.receipt_manifest_profile_sha256 == publication.receipt_manifest_profile_sha256
    assert head.head_generation == 1
    assert head.receipt_phase == "requested"
    lifecycle_events = store._fetchall(
        "SELECT event_type FROM control_job_events WHERE job_id = ? ORDER BY event_id",
        (publication.job_id,),
    )
    assert [row["event_type"] for row in lifecycle_events] == ["job_created", "job_running"]
    observer.close()


def test_candidate_action_publication_failure_rolls_back_job_head_and_outbox(
    tmp_path, monkeypatch
) -> None:
    """A SQL publication failure leaves no worker-visible partial job state."""
    store = _make_store(tmp_path)
    publication = _prepared_candidate_action_head()

    def fail_head(**_kwargs):
        raise ValueError("controlled head conflict")

    monkeypatch.setattr(store, "advance_acquisition_action_head", fail_head)
    with pytest.raises(ValueError, match="controlled head conflict"):
        _create_candidate_action_job(store, publication)

    assert store.get_job(publication.job_id) is None
    assert (
        store.get_acquisition_action_head(
            tenant_id=publication.tenant_id,
            cell_id=publication.cell_id,
            run_id=publication.run_id,
            source_job_id=publication.source_job_id,
            route_id=publication.route_id,
            action_generation=publication.action_generation,
        )
        is None
    )
    assert store.list_outbox_events(state=None, limit=500) == []
    assert store.lease_next_job(worker_id="worker-after-failure", lease_seconds=30) is None


def test_candidate_action_step_up_expiring_under_sql_lock_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check freshness after the locked source read, before any job admission SQL."""
    store = _make_store(tmp_path)
    now = 2_000_000_000
    deadline = now + 1
    publication = replace(_prepared_candidate_action_head(), step_up_expires_at=deadline)
    scope = {
        name: getattr(publication, name)
        for name in (
            "tenant_id",
            "cell_id",
            "run_id",
            "source_job_id",
            "route_id",
            "action_generation",
        )
    }
    monkeypatch.setattr(control_plane_store_module.time, "time", lambda: now)
    read_heads = store.list_acquisition_action_heads_for_source

    def expire_after_locked_source_read(**kwargs):
        nonlocal now
        result = read_heads(**kwargs)
        now = deadline
        return result

    with sqlite3.connect(tmp_path / "control-plane.sqlite3") as connection:
        connection.execute(
            "CREATE TRIGGER reject_unchecked_step_up_job BEFORE INSERT ON control_jobs "
            "BEGIN SELECT RAISE(ABORT, 'unchecked_step_up_job_write'); END"
        )
    with monkeypatch.context() as admission:
        admission.setattr(
            store, "list_acquisition_action_heads_for_source", expire_after_locked_source_read
        )
        with pytest.raises(
            ValueError, match=r"^candidate_experiment_step_up_expired_before_admission$"
        ):
            _create_candidate_action_job(store, publication)
    assert now == deadline
    assert store.get_job(publication.job_id) is None
    assert store.get_acquisition_action_head(**scope) is None
    assert store.list_outbox_events(state=None, limit=500) == []
    assert store.lease_next_job(worker_id="worker-after-expiry", lease_seconds=30) is None

    with sqlite3.connect(tmp_path / "control-plane.sqlite3") as connection:
        connection.execute("DROP TRIGGER reject_unchecked_step_up_job")
    created = _create_candidate_action_job(store, replace(publication, step_up_expires_at=now + 1))
    assert created.job_id == publication.job_id and created.state == "pending"
    head = store.get_acquisition_action_head(**scope)
    assert head is not None and head.receipt_ref == publication.receipt_ref
    assert head.head_generation == 1 and head.receipt_phase == "requested"


@pytest.mark.parametrize("deadline", [True, 0, -1, 2_000_000_001.0, "2000000001"])
def test_candidate_action_step_up_deadline_requires_an_exact_positive_int(
    tmp_path: Path, deadline: Any
) -> None:
    """Malformed carrier deadlines cannot publish even a pending job or outbox."""
    store = _make_store(tmp_path)
    publication = replace(_prepared_candidate_action_head(), step_up_expires_at=deadline)
    with pytest.raises(ValueError, match=r"^candidate_experiment_step_up_expiry_invalid$"):
        _create_candidate_action_job(store, publication)
    assert store.get_job(publication.job_id) is None
    assert store.list_outbox_events(state=None, limit=500) == []
    assert (
        store.list_acquisition_action_heads_for_source(
            tenant_id=publication.tenant_id,
            cell_id=publication.cell_id,
            run_id=publication.run_id,
            source_job_id=publication.source_job_id,
        )
        == ()
    )


def test_profile_lease_filters_new_and_expired_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different profile cannot take the head job or a later expired attempt."""
    store = _make_store(tmp_path)
    now = datetime.now(UTC)
    monkeypatch.setattr(control_plane_store_module, "_utc_now", lambda: now)
    job = store.create_job(
        job_id="profile-dispatch",
        kind="workflow_run",
        run_id="R_profile_dispatch",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )
    pending = store.list_outbox_events(state=None)
    assert store.lease_next_job(worker_id="other", execution_profile="research") is None
    assert store.get_job(job.job_id) == job
    assert store.list_outbox_events(state=None) == pending
    lease = store.lease_next_job(worker_id="first", execution_profile="dev", lease_seconds=2)
    assert lease is not None and lease.attempt == 1 and lease.lease_owner == "first"
    now += timedelta(seconds=3)
    expired = store.list_outbox_events(state=None)
    assert store.lease_next_job(worker_id="other", execution_profile="research") is None
    assert store.get_job(job.job_id) == lease
    assert store.list_outbox_events(state=None) == expired
    reclaimed = store.lease_next_job(worker_id="successor", execution_profile="dev")
    assert reclaimed is not None and reclaimed.job_id == lease.job_id
    assert reclaimed.lease_owner == "successor" and reclaimed.attempt == 2


def test_control_plane_store_tracks_worker_leases_and_outbox(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.heartbeat_worker(
        worker_id="worker-a",
        state="idle",
        lease_seconds=30,
        backend="external",
        metadata={"zone": "lab"},
    )

    workers = store.list_worker_leases()
    assert len(workers) == 1
    assert workers[0].worker_id == "worker-a"
    assert workers[0].state == "idle"
    assert workers[0].metadata["zone"] == "lab"

    record = store.create_job(
        job_id="job_fixture_001",
        kind="workflow_run",
        run_id="R_fixture_001",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )
    leased = store.lease_next_job(worker_id="worker-a", lease_seconds=30)
    assert leased is not None
    assert leased.job_id == record.job_id

    store.heartbeat_worker(
        worker_id="worker-a",
        state="running",
        lease_seconds=30,
        backend="external",
        active_job_id=record.job_id,
        metadata={"job_kind": record.kind},
    )
    store.update_progress_state(
        job_id=record.job_id,
        state="running",
        progress={"phase": "dispatch"},
    )
    store.complete_job(
        job_id=record.job_id,
        progress={"phase": "completed"},
    )

    first = store.enqueue_outbox_event(
        topic="control.decision_validity.event_published",
        event_key="decision_evt_fixture",
        payload={"trigger_type": "law_change"},
    )
    second = store.enqueue_outbox_event(
        topic="control.decision_validity.event_published",
        event_key="decision_evt_fixture",
        payload={"trigger_type": "law_change"},
    )
    assert first.event_id == second.event_id

    topics = {item.topic for item in store.list_outbox_events(state=None, limit=16)}
    assert "control.job.created" in topics
    assert "control.job.running" in topics
    assert "control.job.progress" in topics
    assert "control.job.completed" in topics
    assert "control.decision_validity.event_published" in topics

    store.mark_outbox_published(event_id=first.event_id)
    published = store.get_outbox_event(first.event_id)
    assert published is not None
    assert published.state == "published"

    store.release_worker(worker_id="worker-a")
    all_workers = store.list_worker_leases(active_only=False)
    assert all_workers[0].state == "stopped"


@pytest.mark.parametrize("advance_seconds", [1, 3])
def test_renew_job_lease_uses_the_time_after_sqlite_writer_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advance_seconds: int
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(control_plane_store_module, "_utc_now", lambda: now)
    leased = store.lease_next_job(worker_id="writer-wait-owner", lease_seconds=2)
    assert leased is not None and leased.job_id == job.job_id
    assert leased.lease_expires_at == now + timedelta(seconds=2)

    entered_writer = threading.Event()
    connect = store._sqlite_connection

    @contextmanager
    def traced_connection():
        with connect() as conn:
            conn.set_trace_callback(
                lambda sql: entered_writer.set() if sql == "BEGIN IMMEDIATE" else None
            )
            yield conn

    monkeypatch.setattr(store, "_sqlite_connection", traced_connection)
    with sqlite3.connect(tmp_path / "control-plane.sqlite3") as blocking_writer:
        blocking_writer.execute("BEGIN IMMEDIATE")
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                store.renew_job_lease,
                job_id=job.job_id,
                worker_id="writer-wait-owner",
                expected_attempt=leased.attempt,
                lease_seconds=10,
            )
            try:
                assert entered_writer.wait(timeout=3)
                assert not future.done()
                now += timedelta(seconds=advance_seconds)
            finally:
                blocking_writer.rollback()
            assert future.result(timeout=5) is (advance_seconds == 1)

    current = store.get_job(job.job_id)
    assert current is not None
    assert current.lease_expires_at == (
        now + timedelta(seconds=10) if advance_seconds == 1 else leased.lease_expires_at
    )


def test_existing_sqlite_lease_renewer_preserves_deadline_and_rolls_back_after_owner_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(control_plane_store_module, "_utc_now", lambda: now)
    leased = store.lease_next_job(worker_id="lease-renewal-owner", lease_seconds=20)
    assert leased is not None and leased.job_id == job.job_id
    path = store.sqlite_lease_renewal_path()
    assert path == tmp_path / "control-plane.sqlite3"
    identity = {"job_id": job.job_id, "worker_id": "lease-renewal-owner", "expected_attempt": 1}

    def unexpected_schema_setup(self: ControlPlaneStore) -> None:
        pytest.fail("existing-file lease renewal must not initialize SQLite schema")

    monkeypatch.setattr(ControlPlaneStore, "_ensure_sqlite_schema", unexpected_schema_setup)
    renewer = ControlPlaneStore.open_existing_sqlite_for_lease_renewal(path)
    signals = iter([True, False])
    assert not renewer.renew_job_lease(**identity, still_active=lambda: next(signals))
    assert store.get_job(job.job_id) == leased

    deadline = now + timedelta(seconds=30)
    execute = renewer._execute

    def advance_after_update(sql: str, params: tuple[object, ...]) -> int:
        nonlocal now
        affected = execute(sql, params)
        assert affected == 1
        now = deadline
        return affected

    with monkeypatch.context() as isolated:
        isolated.setattr(renewer, "_execute", advance_after_update)
        assert not renewer.renew_job_lease(**identity, renewal_deadline=deadline)
    assert store.get_job(job.job_id) == leased
    now = deadline - timedelta(seconds=30)
    assert renewer.renew_job_lease(**identity, still_active=lambda: True, renewal_deadline=deadline)
    saved = store.get_job(job.job_id)
    assert saved is not None and saved.lease_expires_at == deadline
    now = deadline
    assert not renewer.renew_job_lease(
        **identity, still_active=lambda: True, renewal_deadline=deadline
    )
    assert store.get_job(job.job_id) == saved

    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        ControlPlaneStore.open_existing_sqlite_for_lease_renewal(missing)
    assert not missing.exists()
    parked = tmp_path / "parked.sqlite3"
    path.rename(parked)
    try:
        with pytest.raises(sqlite3.OperationalError):
            renewer.renew_job_lease(**identity)
        assert not path.exists()
    finally:
        parked.rename(path)


def test_live_sql_lease_cannot_publish_after_its_independent_renewer_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    owner = "independently-renewed-worker"
    leased = store.lease_next_job(worker_id=owner)
    assert leased is not None and leased.job_id == job.job_id
    active = True
    pending_commit = False
    read = store.get_job

    def lose_owner_during_commit_read(job_id: str) -> ControlJobRecord | None:
        nonlocal active
        record = read(job_id)
        if pending_commit:
            active = False
        return record

    def publish_then_lose_owner() -> None:
        nonlocal pending_commit
        with store._job_transaction():
            store.upsert_progress(job_id=job.job_id, progress={"phase": "uncommitted"})
            pending_commit = True

    monkeypatch.setattr(store, "get_job", lose_owner_during_commit_read)
    with store.job_execution_fence(
        job_id=job.job_id, worker_id=owner, attempt=leased.attempt, still_active=lambda: active
    ):
        assert store.current_execution_job_record().job_id == job.job_id
        with pytest.raises(ControlJobLeaseLostError, match="no longer active"):
            publish_then_lose_owner()
        with pytest.raises(ControlJobLeaseLostError, match="no longer active"):
            store.current_execution_job_record()
        with pytest.raises(ControlJobLeaseLostError, match="no longer active"):
            store.complete_job(job_id=job.job_id)
    assert store.get_job(job.job_id) == leased


def test_control_worker_renews_job_lease_while_handler_runs(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_renewal",
        kind="workflow_run",
        run_id="R_fixture_renewal",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )

    observed: dict[str, object] = {}

    def _handler(job) -> None:
        initial = store.get_job(job.job_id)
        assert initial is not None
        observed["initial_expiry"] = initial.lease_expires_at
        deadline = time.time() + 4.0
        renewed = None
        while time.time() < deadline:
            current = store.get_job(job.job_id)
            assert current is not None
            if (
                current.lease_expires_at is not None
                and initial.lease_expires_at is not None
                and current.lease_expires_at > initial.lease_expires_at
            ):
                renewed = current.lease_expires_at
                break
            time.sleep(0.1)
        observed["renewed_expiry"] = renewed
        store.complete_job(job_id=job.job_id)

    worker = ControlWorker(
        store=store,
        handler=_handler,
        lease_seconds=2,
        poll_interval_s=0.05,
        worker_id="ctrl-worker-test",
    )

    assert worker.dispatch_once() is True
    assert observed["renewed_expiry"] is not None
    assert observed["renewed_expiry"] > observed["initial_expiry"]

    workers = store.list_worker_leases(active_only=False)
    assert len(workers) == 1
    assert workers[0].worker_id == "ctrl-worker-test"
    assert workers[0].state == "idle"
    assert workers[0].metadata["last_job_id"] == "job_fixture_renewal"


def test_control_plane_store_dead_letters_terminal_failures(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_failed",
        kind="workflow_run",
        run_id="R_fixture_failed",
        pipeline_id="pipeline_fixture",
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )

    store.fail_job(job_id="job_fixture_failed", error_message="permanent failure")

    failed = store.get_job("job_fixture_failed")
    assert failed is not None
    assert failed.state == "failed"
    assert store.lease_next_job(worker_id="worker-recovery") is None

    dead_letters = store.list_dead_letter_jobs()
    assert len(dead_letters) == 1
    assert dead_letters[0].job_id == "job_fixture_failed"
    assert dead_letters[0].run_id == "R_fixture_failed"
    assert dead_letters[0].pipeline_id == "pipeline_fixture"
    assert dead_letters[0].error_message == "permanent failure"
    assert dead_letters[0].acknowledged_at is None

    store.acknowledge_dead_letter_job(
        job_id="job_fixture_failed",
        acknowledged_by="operator@example.test",
    )
    assert store.list_dead_letter_jobs() == []
    acknowledged = store.list_dead_letter_jobs(acknowledged=True)
    assert acknowledged[0].acknowledged_by == "operator@example.test"


def test_control_job_response_promotes_progress_failure_to_stable_envelope(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_preflight_failed",
        kind="natural_language_run",
        run_id="R_fixture_preflight_failed",
        pipeline_id=None,
        requested_execution_profile="research",
        effective_execution_profile="research",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )

    store.fail_job(
        job_id="job_fixture_preflight_failed",
        error_message="llm provider preflight failed",
        progress={
            "phase": "provider_preflight",
            "failure": {
                "code": "llm_provider_preflight_failed",
                "layer": "llm_gateway",
                "phase": "provider_preflight",
                "message": "Model is missing from /v1/models",
                "retryable": False,
                "model": "missing-model",
                "provider": "gonka_proxy",
                "next_action": "Check provider credentials and model configuration.",
                "owner": "team-runtime-ops",
                "upstream_missing_input": "llm_provider_model_catalog",
                "downstream_impact": "No serious decision packet can be materialized.",
                "authority_refs": {
                    "provider_preflight_ref": "sha256:" + "a" * 64,
                    "runtime_event_log": "sha256:" + "b" * 64,
                },
                "next_diagnostic_command": (
                    "uv run pytest "
                    "tests/unit/scientist/orchestration/llm/test_provider_verification.py -q"
                ),
            },
        },
    )

    record = store.get_job("job_fixture_preflight_failed")
    assert record is not None
    response = record.to_response(request_id="req-preflight")

    assert response.failure is not None
    assert response.failure.code == "llm_provider_preflight_failed"
    assert response.failure.layer == "llm_gateway"
    assert response.failure.phase == "provider_preflight"
    assert response.failure.model == "missing-model"
    assert response.failure.provider == "gonka_proxy"
    assert response.failure.next_action == "Check provider credentials and model configuration."
    body = response.model_dump(mode="json")
    diagnostic = body["failure"]["operator_diagnostic"]
    assert body["failure"]["retryable"] is False
    assert diagnostic["authoritative_runtime_state"] == "failed"
    assert diagnostic["projection_source"] == "runtime_control_job_failure"
    assert diagnostic["owner"] == "team-runtime-ops"
    assert diagnostic["phase"] == "provider_preflight"
    assert diagnostic["first_blocking_cause"] == "llm_provider_preflight_failed"
    assert diagnostic["upstream_missing_input"] == "llm_provider_model_catalog"
    assert diagnostic["downstream_impact"] == "No serious decision packet can be materialized."
    assert diagnostic["authority_refs"]["runtime_event_log"].startswith("sha256:")
    assert diagnostic["blocker_overridable"] is False
    assert diagnostic["next_diagnostic_command"].startswith("uv run pytest ")


def test_control_job_response_marks_completed_without_quality_evidence_as_failed(
    tmp_path,
) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_quality_missing",
        kind="natural_language_run",
        run_id="R_fixture_quality_missing",
        pipeline_id=None,
        requested_execution_profile="production",
        effective_execution_profile="production",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )
    store.complete_job(
        job_id="job_fixture_quality_missing",
        progress={"phase": "completed"},
    )

    record = store.get_job("job_fixture_quality_missing")
    assert record is not None
    response = record.to_response(request_id="req-quality-missing")
    body = response.model_dump(mode="json")

    assert body["execution_status"] == "completed"
    assert body["quality_status"] == "fail"
    assert body["quality_gates"][0]["name"] == "quality_evidence_present"
    assert body["quality_gates"][0]["status"] == "fail"
    assert body["blocking_quality_failures"][0]["gate"] == "quality_evidence_present"


def test_control_plane_store_rejects_clean_completion_for_failed_workflow_progress(
    tmp_path,
) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_failed_progress",
        kind="workflow_run",
        run_id="R_fixture_failed_progress",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )

    store.complete_job(
        job_id="job_fixture_failed_progress",
        progress={
            "state": "failed",
            "runtime_state": "blocked",
            "authority_path": "workflow_failure",
            "authority_result": "repair_required",
            "legacy_path_disposition": "blocked_workflow_failure_ring2_withheld",
            "failure": {
                "code": "workflow_failed_non_authority",
                "message": "workflow returned fail",
            },
        },
    )

    record = store.get_job("job_fixture_failed_progress")
    assert record is not None
    assert record.state == "failed"
    assert record.error_message == "workflow returned fail"
    assert store.list_dead_letter_jobs()[0].job_id == "job_fixture_failed_progress"


def test_control_job_response_projects_operator_diagnostic_for_serious_quality_failure(
    tmp_path,
) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_operator_quality_failure",
        kind="natural_language_run",
        run_id="R_fixture_operator_quality_failure",
        pipeline_id=None,
        requested_execution_profile="production",
        effective_execution_profile="production",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )
    store.complete_job(
        job_id="job_fixture_operator_quality_failure",
        progress={
            "phase": "quality_evidence",
            "quality_scorecard": {
                "execution_status": "completed",
                "quality_status": "fail",
                "approval_state": "quality_failed",
                "quality_scorecard_ref": "quality_evidence/quality_scorecard.json",
                "quality_evidence_bundle_path": ".polisyos/canary_evidence/run-operator",
                "evidence_refs": {
                    "quality_scorecard": "quality_evidence/quality_scorecard.json",
                    "policy_grounding_matrix": ("quality_evidence/policy_grounding_matrix.json"),
                },
                "quality_gates": [
                    {
                        "name": "policy_grounding_matrix_present",
                        "code": "policy_grounding_matrix_ref_missing",
                        "status": "fail",
                        "layer": "scientist_policy_artifacts",
                        "phase": "policy_grounding",
                        "message": "Policy grounding matrix ref is missing.",
                        "evidence_ref": "quality_evidence/policy_grounding_matrix.json",
                        "next_action": "Re-run final claim grounding before approval.",
                        "blocking": True,
                        "owner": "team-policy-semantics",
                        "upstream_missing_input": "policy_grounding_matrix_ref",
                        "downstream_impact": ("Readiness and approval projections remain closed."),
                        "authority_refs": {
                            "quality_scorecard": "quality_evidence/quality_scorecard.json",
                            "runtime_event_log": "sha256:" + "c" * 64,
                        },
                        "next_diagnostic_command": (
                            "uv run pytest tests/unit/runtime/quality/test_scorecard.py -q"
                        ),
                    }
                ],
                "blocking_quality_failures": [],
            },
        },
    )

    record = store.get_job("job_fixture_operator_quality_failure")
    assert record is not None
    body = record.to_response(request_id="req-operator-quality").model_dump(mode="json")

    diagnostic = body["operator_diagnostic"]
    first_failure = body["blocking_quality_failures"][0]
    assert diagnostic["authoritative_runtime_state"] == "completed"
    assert diagnostic["projection_source"] == "runtime_quality_scorecard"
    assert diagnostic["owner"] == "team-policy-semantics"
    assert diagnostic["first_blocking_cause"] == "policy_grounding_matrix_ref_missing"
    assert diagnostic["upstream_missing_input"] == "policy_grounding_matrix_ref"
    assert diagnostic["downstream_impact"] == "Readiness and approval projections remain closed."
    assert diagnostic["authority_refs"]["quality_scorecard"] == (
        "quality_evidence/quality_scorecard.json"
    )
    assert diagnostic["next_diagnostic_command"].endswith(
        "tests/unit/runtime/quality/test_scorecard.py -q"
    )
    assert first_failure["operator_diagnostic"] == diagnostic


def test_control_job_response_fails_completed_scorecard_missing_runtime_quality_refs(
    tmp_path,
) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_missing_runtime_quality_refs",
        kind="natural_language_run",
        run_id="R_fixture_missing_runtime_quality_refs",
        pipeline_id=None,
        requested_execution_profile="production",
        effective_execution_profile="production",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )
    store.complete_job(
        job_id="job_fixture_missing_runtime_quality_refs",
        progress={
            "phase": "completed",
            "details": {
                "data_snapshot_ref": "sha256:" + "1" * 64,
                "input_bindings_ref": "sha256:" + "2" * 64,
                "registry_bundle_ref": "sha256:" + "3" * 64,
                "quality_report_ref": "sha256:" + "4" * 64,
            },
            "quality_scorecard": {
                "execution_status": "completed",
                "quality_status": "pass",
                "quality_scorecard_ref": "quality_evidence/quality_scorecard.json",
                "quality_evidence_bundle_path": ".polisyos/canary_evidence/run-missing-refs",
                "evidence_refs": {
                    "quality_scorecard": "quality_evidence/quality_scorecard.json",
                    "normative_evidence": "quality_evidence/normative_evidence.json",
                    "fabric_retrieval_trace": "quality_evidence/fabric_retrieval_trace.json",
                    "foundry_method_report": "quality_evidence/foundry_method_report.json",
                    "policy_grounding_matrix": ("quality_evidence/policy_grounding_matrix.json"),
                    "conflict_check": "quality_evidence/conflict_check.json",
                },
                "quality_gates": [
                    {
                        "name": "normative_evidence_present",
                        "code": "normative_evidence_present",
                        "status": "pass",
                        "layer": "lex",
                        "phase": "quality_evidence",
                        "message": "Normative applicability evidence is present.",
                        "blocking": True,
                    },
                    {
                        "name": "fabric_retrieval_trace_present",
                        "code": "fabric_retrieval_trace_present",
                        "status": "pass",
                        "layer": "fabric_retrieval",
                        "phase": "quality_evidence",
                        "message": "Fabric source-selection evidence is present.",
                        "blocking": True,
                    },
                    {
                        "name": "foundry_method_evidence_present",
                        "code": "foundry_method_evidence_present",
                        "status": "pass",
                        "layer": "foundry_methods",
                        "phase": "quality_evidence",
                        "message": "Foundry method validity evidence is present.",
                        "blocking": True,
                    },
                    {
                        "name": "policy_grounding_matrix_present",
                        "code": "policy_grounding_matrix_present",
                        "status": "pass",
                        "layer": "scientist_policy_artifacts",
                        "phase": "quality_evidence",
                        "message": "Policy grounding matrix is present.",
                        "blocking": True,
                    },
                    {
                        "name": "conflict_check_present",
                        "code": "conflict_check_present",
                        "status": "pass",
                        "layer": "normative_conflict",
                        "phase": "quality_evidence",
                        "message": "Policy conflict check is present.",
                        "blocking": True,
                    },
                ],
                "blocking_quality_failures": [],
            },
        },
    )

    record = store.get_job("job_fixture_missing_runtime_quality_refs")
    assert record is not None
    response = record.to_response(request_id="req-runtime-quality-refs")
    body = response.model_dump(mode="json")
    gates = {gate["name"]: gate for gate in body["quality_gates"]}
    failures = {failure["gate"]: failure for failure in body["blocking_quality_failures"]}
    expected = {
        "normative_evidence_present": "normative_applicability_report_ref_missing",
        "fabric_retrieval_trace_present": "fabric_retrieval_trace_ref_missing",
        "foundry_method_evidence_present": "foundry_method_report_ref_missing",
        "policy_grounding_matrix_present": "policy_grounding_matrix_ref_missing",
        "conflict_check_present": "conflict_check_ref_missing",
        "causal_statistical_validity_present": ("causal_statistical_validity_report_ref_missing"),
        "replay_manifest_present": "replay_manifest_ref_missing",
        "drift_explanation_present": "drift_explanation_ref_missing",
        "resilience_matrix_present": "resilience_report_ref_missing",
        "human_review_calibration_present": "human_review_calibration_report_ref_missing",
        "privacy_compliance_report_present": "privacy_compliance_report_ref_missing",
        "decision_artifact_quality_present": "decision_artifact_quality_report_ref_missing",
    }

    assert body["execution_status"] == "completed"
    assert body["quality_status"] == "fail"
    for gate_name, expected_code in expected.items():
        assert gates[gate_name]["status"] == "fail"
        assert gates[gate_name]["code"] == expected_code
        assert gates[gate_name]["next_action"]
        assert failures[gate_name]["code"] == expected_code
        assert failures[gate_name]["next_action"] == gates[gate_name]["next_action"]


def test_control_job_response_promotes_quality_scorecard_to_top_level(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_quality_scorecard",
        kind="natural_language_run",
        run_id="R_fixture_quality_scorecard",
        pipeline_id=None,
        requested_execution_profile="production",
        effective_execution_profile="production",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )
    store.complete_job(
        job_id="job_fixture_quality_scorecard",
        progress={
            "phase": "completed",
            "details": {
                "normative_applicability_report_ref": "sha256:" + "1" * 64,
                "fabric_retrieval_trace_ref": "sha256:" + "2" * 64,
                "foundry_method_report_ref": "sha256:" + "3" * 64,
                "policy_grounding_matrix_ref": "sha256:" + "4" * 64,
                "conflict_check_ref": "sha256:" + "5" * 64,
                "causal_statistical_validity_report_ref": "sha256:" + "6" * 64,
                "replay_manifest_ref": "sha256:" + "7" * 64,
                "drift_explanation_ref": "sha256:" + "8" * 64,
                "resilience_report_ref": "sha256:" + "9" * 64,
                "human_review_calibration_report_ref": "sha256:" + "a" * 64,
                "privacy_compliance_report_ref": "sha256:" + "b" * 64,
                "decision_artifact_quality_report_ref": "sha256:" + "c" * 64,
            },
            "quality_scorecard": {
                "execution_status": "completed",
                "quality_status": "warn",
                "quality_scorecard_ref": "quality_evidence/quality_scorecard.json",
                "quality_evidence_bundle_path": ".polisyos/canary_evidence/run-1",
                "quality_gates": [
                    {
                        "name": "conflict_check_present",
                        "code": "indirect_policy_conflict",
                        "status": "warn",
                        "layer": "normative_conflict",
                        "phase": "corpus_compatibility",
                        "message": "Indirect conflict needs review.",
                        "evidence_ref": "quality_evidence/conflict_check.json",
                        "next_action": "Review medium severity compatibility conflict.",
                        "blocking": False,
                    }
                ],
                "blocking_quality_failures": [],
            },
        },
    )

    record = store.get_job("job_fixture_quality_scorecard")
    assert record is not None
    response = record.to_response(request_id="req-quality-scorecard")
    body = response.model_dump(mode="json")

    assert body["execution_status"] == "completed"
    assert body["quality_status"] == "warn"
    assert body["quality_gates"][0]["name"] == "conflict_check_present"
    assert body["quality_gates"][0]["code"] == "indirect_policy_conflict"
    assert body["quality_gates"][0]["layer"] == "normative_conflict"
    assert body["quality_gates"][0]["phase"] == "corpus_compatibility"
    assert body["quality_gates"][0]["evidence_ref"] == "quality_evidence/conflict_check.json"
    assert body["quality_scorecard_ref"] == "quality_evidence/quality_scorecard.json"
    assert body["quality_evidence_bundle_path"] == ".polisyos/canary_evidence/run-1"
    assert body["blocking_quality_failures"] == []


def test_control_plane_store_persists_scorecard_refs_in_progress(tmp_path) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_scorecard_refs",
        kind="natural_language_run",
        run_id="R_fixture_scorecard_refs",
        pipeline_id=None,
        requested_execution_profile="production",
        effective_execution_profile="production",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )

    store.complete_job(
        job_id="job_fixture_scorecard_refs",
        progress={
            "phase": "completed",
            "quality_status": "fail",
            "quality_scorecard_ref": "quality_evidence/quality_scorecard.json",
            "quality_evidence_bundle_path": ".polisyos/canary_evidence/run-scorecard",
            "evidence_refs": {
                "quality_scorecard": "quality_evidence/quality_scorecard.json",
                "fabric_retrieval_trace_ref": "sha256:" + "6" * 64,
            },
            "quality_gates": [
                {
                    "name": "fabric_retrieval_trace_present",
                    "code": "fabric_retrieval_trace_failed",
                    "status": "fail",
                    "layer": "fabric_retrieval",
                    "phase": "quality_evidence",
                    "message": "Fabric source-selection evidence failed.",
                    "evidence_ref": "quality_evidence/fabric_retrieval_trace.json",
                    "next_action": "Inspect source-selection diagnostics.",
                    "blocking": True,
                }
            ],
            "blocking_quality_failures": [
                {
                    "gate": "fabric_retrieval_trace_present",
                    "code": "fabric_retrieval_trace_failed",
                    "layer": "fabric_retrieval",
                    "phase": "quality_evidence",
                    "message": "Fabric source-selection evidence failed.",
                    "evidence_ref": "quality_evidence/fabric_retrieval_trace.json",
                    "next_action": "Inspect source-selection diagnostics.",
                }
            ],
        },
    )

    record = store.get_job("job_fixture_scorecard_refs")
    assert record is not None
    progress_scorecard = record.progress["quality_scorecard"]
    response = record.to_response(request_id="req-scorecard-refs")
    body = response.model_dump(mode="json")

    assert progress_scorecard["quality_scorecard_ref"] == (
        "quality_evidence/quality_scorecard.json"
    )
    assert progress_scorecard["quality_evidence_bundle_path"] == (
        ".polisyos/canary_evidence/run-scorecard"
    )
    assert progress_scorecard["evidence_refs"]["fabric_retrieval_trace_ref"].startswith("sha256:")
    assert body["execution_status"] == "completed"
    assert body["quality_status"] == "fail"
    assert body["quality_scorecard_ref"] == "quality_evidence/quality_scorecard.json"
    assert body["quality_evidence_bundle_path"] == ".polisyos/canary_evidence/run-scorecard"


def test_control_job_response_projects_policy_design_case_semantics_without_authority(
    tmp_path,
) -> None:
    store = _make_store(tmp_path)
    store.create_job(
        job_id="job_fixture_policy_design_projection",
        kind="natural_language_run",
        run_id="run-24",
        pipeline_id=None,
        requested_execution_profile="production",
        effective_execution_profile="production",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
    )
    store.complete_job(
        job_id="job_fixture_policy_design_projection",
        progress={
            "policy_design_case": policy_design_case(),
            "final_decision_artifact": {
                "artifact_kind": "publishable_decision_artifact",
                "publishability": "publishable",
                "decision_context": {"public_export_status": "publishable"},
                "authority_role": "final_decision_artifact",
            },
            "final_decision_artifact_ref": sha("9"),
        },
    )

    record = store.get_job("job_fixture_policy_design_projection")
    assert record is not None
    body = record.to_response(request_id="req-policy-design-projection").model_dump(mode="json")

    projection = body["policy_design_case_projection"]
    assert projection["primary_state"] == "publishable"
    assert projection["authority_role"] == "projection_only"
    assert projection["projection_policy"] == "reads_policy_design_case_only"
    assert "publishable" in projection["states"]
    assert body["approval_projection"]["authority_level"] == "projection_only"


def test_control_plane_sqlite_uses_wal_journaling(tmp_path) -> None:
    db_path = tmp_path / "control-plane.sqlite3"
    _ = ControlPlaneStore(backend="sqlite", sqlite_path=db_path)

    with sqlite3.connect(db_path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]

    assert journal_mode.lower() == "wal"
    assert synchronous in {1, 2}


def test_scenario_head_create_cas_has_one_winner_across_store_instances(tmp_path) -> None:
    db_path = tmp_path / "control-plane.sqlite3"
    first_store = ControlPlaneStore(backend="sqlite", sqlite_path=db_path)
    second_store = ControlPlaneStore(backend="sqlite", sqlite_path=db_path)
    barrier = threading.Barrier(2)

    def _claim(store: ControlPlaneStore, artifact_ref: str, manifest_hash: str) -> bool:
        barrier.wait()
        return store.compare_and_set_scenario_head(
            scenario_id="scenario-shared",
            baseline_run_id="run-authorized",
            expected_revision=0,
            new_revision=1,
            artifact_ref=artifact_ref,
            manifest_hash=manifest_hash,
        )

    contenders = (
        (first_store, "sha256:first", "sha256:manifest-first"),
        (second_store, "sha256:second", "sha256:manifest-second"),
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(_claim, *contender) for contender in contenders]
        outcomes = [future.result() for future in futures]

    assert sorted(outcomes) == [False, True]
    winner = contenders[outcomes.index(True)]
    assert first_store.get_scenario_head("scenario-shared") == second_store.get_scenario_head(
        "scenario-shared"
    )
    head = first_store.get_scenario_head("scenario-shared")
    assert head is not None
    assert head.baseline_run_id == "run-authorized"
    assert head.revision == 1
    assert head.artifact_ref == winner[1]
    assert head.manifest_hash == winner[2]


def test_scenario_head_update_cas_denies_baseline_run_rebinding(tmp_path) -> None:
    store = _make_store(tmp_path)
    assert store.compare_and_set_scenario_head(
        scenario_id="scenario-bound",
        baseline_run_id="run-original",
        expected_revision=0,
        new_revision=1,
        artifact_ref="sha256:revision-one",
        manifest_hash="sha256:manifest-one",
    )

    assert not store.compare_and_set_scenario_head(
        scenario_id="scenario-bound",
        baseline_run_id="run-other",
        expected_revision=1,
        new_revision=2,
        artifact_ref="sha256:revision-two",
        manifest_hash="sha256:manifest-two",
    )

    head = store.get_scenario_head("scenario-bound")
    assert head is not None
    assert head.baseline_run_id == "run-original"
    assert head.revision == 1
    assert head.artifact_ref == "sha256:revision-one"
    assert head.manifest_hash == "sha256:manifest-one"
    assert store.list_scenario_heads(baseline_run_id="run-original") == [head]
    assert store.list_scenario_heads(baseline_run_id="run-other") == []


class _FlakyHeartbeatStore:
    def __init__(self) -> None:
        self.fail = threading.Event()

    def heartbeat_worker(self, **_kwargs) -> None:
        if self.fail.is_set():
            raise RuntimeDependencyUnavailableError(
                "control_plane_store",
                detail="control_plane_store executor is unavailable",
            )

    def renew_job_lease(self, **_kwargs) -> None:
        if self.fail.is_set():
            raise RuntimeDependencyUnavailableError(
                "control_plane_store",
                detail="control_plane_store executor is unavailable",
            )


class _FlakyReleaseStore:
    def release_worker(self, **_kwargs) -> None:
        raise RuntimeDependencyUnavailableError(
            "control_plane_store",
            detail="control_plane_store circuit breaker is open",
        )


def test_control_worker_stop_suppresses_store_unavailable_release() -> None:
    worker = ControlWorker(
        store=cast("ControlPlaneStore", _FlakyReleaseStore()),
        handler=lambda _job: None,
        lease_seconds=1,
        worker_id="ctrl-worker-release-unavailable",
    )

    worker.stop()


def test_control_worker_shutdown_suppresses_heartbeat_store_unavailable_logs(
    monkeypatch,
) -> None:
    store = _FlakyHeartbeatStore()
    warnings: list[tuple[object, ...]] = []
    exceptions: list[tuple[object, ...]] = []
    worker = ControlWorker(
        store=cast("ControlPlaneStore", store),
        handler=lambda _job: None,
        lease_seconds=1,
        worker_id="ctrl-worker-shutdown",
    )
    job = ControlJobRecord(
        job_id="job_shutdown",
        kind="workflow_run",
        state="running",
        run_id="R_shutdown",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="tester",
        created_at=datetime.now(UTC),
        started_at=datetime.now(UTC),
        finished_at=None,
        lease_owner=worker.worker_id,
        lease_expires_at=None,
        attempt=1,
        error_message=None,
        progress={},
    )

    def _handler(_job: ControlJobRecord) -> None:
        store.fail.set()
        worker._stop.set()
        time.sleep(worker._heartbeat_interval_s + 0.05)

    monkeypatch.setattr(worker, "_handler", _handler)
    monkeypatch.setattr(
        control_worker_module.logger,
        "warning",
        lambda *args, **kwargs: warnings.append(args),
    )
    monkeypatch.setattr(
        control_worker_module.logger,
        "exception",
        lambda *args, **kwargs: exceptions.append(args),
    )

    worker._run_with_lease_heartbeat(job)

    assert warnings == []
    assert exceptions == []


def test_normative_head_compare_and_append_has_one_sqlite_winner(tmp_path) -> None:
    """The event owner serializes two independent connections on the actual predecessor."""
    path = tmp_path / "normative.sqlite3"
    stores = tuple(ControlPlaneStore(backend="sqlite", sqlite_path=path) for _ in range(2))
    source = "sha256:" + "a" * 64
    stores[0].create_job(
        job_id="job",
        kind="natural_language_run",
        run_id="run",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by=None,
    )
    stores[0].complete_job(
        job_id="job",
        run_id="run",
        capability_manifest_ref=None,
        progress={"compiled_recursive_generation_cycle_ref": source},
    )
    barrier = threading.Barrier(2)

    def append(index):
        barrier.wait(timeout=10)
        return stores[index].append_normative_evidence_head(
            job_id="job",
            run_id="run",
            compiled_run_ref=source,
            expected_prior_head_ref=None,
            head_ref="sha256:" + str(index + 1) * 64,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(append, range(2)))
    assert sorted(results) == [False, True]
    winner = "sha256:" + str(results.index(True) + 1) * 64
    assert stores[0].get_normative_evidence_head("job")["head_ref"] == winner
    assert stores[1].append_normative_evidence_head(
        job_id="job",
        run_id="run",
        compiled_run_ref=source,
        expected_prior_head_ref=winner,
        head_ref="sha256:" + "3" * 64,
    )
    assert stores[0].get_normative_evidence_head("job")["previous_head_ref"] == winner
    for invalid in ({"run_id": "foreign"}, {"compiled_run_ref": "sha256:" + "f" * 64}):
        with pytest.raises(ValueError, match="normative_evidence_job"):
            stores[0].append_normative_evidence_head(
                **{
                    "job_id": "job",
                    "run_id": "run",
                    "compiled_run_ref": source,
                    "expected_prior_head_ref": "sha256:" + "3" * 64,
                    "head_ref": "sha256:" + "4" * 64,
                    **invalid,
                }
            )
    assert stores[0].get_job("job").progress["compiled_recursive_generation_cycle_ref"] == source


def test_acquisition_action_heads_enumerate_latest_per_generation_in_exact_scope(tmp_path):
    store = _make_store(tmp_path)
    identity = {
        "tenant_id": "tenant-a",
        "cell_id": "cell-a",
        "run_id": "run-a",
        "source_job_id": "source-job",
        "route_id": "sha256:" + "a" * 64,
    }

    def append(scope, generation, expected=0, predecessor=None):
        ref = "sha256:" + str(generation + expected) * 64
        return store.advance_acquisition_action_head(
            **scope,
            action_generation=generation,
            expected_head_generation=expected,
            receipt_ref=ref,
            receipt_sha256=ref,
            durable_event_id=f"event-{expected}",
            coarse_phase="executing" if expected else "requested",
            receipt_phase="executing" if expected else "requested",
            recovery_state="none",
            job_id=f"job-{generation}",
            predecessor_receipt_ref=predecessor,
        )

    assert store.list_acquisition_action_heads(**identity) == ()
    first = append(identity, 1)
    latest = append(identity, 1, expected=1, predecessor=first.receipt_ref)
    second = append(identity, 2)
    for field in identity:
        append({**identity, field: "other-" + identity[field]}, 1)
    assert store.list_acquisition_action_heads(**identity) == (latest, second)


def _create_execution_admission_job(
    store: ControlPlaneStore,
    *,
    execution_scope: dict[str, object] | None,
    capability_manifest_ref: str | None = "sha256:manifest-admission",
) -> ControlJobRecord:
    return store.create_job(
        job_id="job_execution_admission",
        kind="workflow_run",
        run_id="run_execution_admission",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={"candidate": True},
        capability_manifest_ref=capability_manifest_ref,
        payload_ref="sha256:payload-b",
        submitted_by="denis",
        creation_event_payload=_job_creation_event(execution_scope=execution_scope),
    )


def _read_execution_admission_fixture(
    sqlite_root: Path,
    *,
    job_id: str = "job-execution-identity",
    run_id: str = "run-execution-identity",
    execution_scope: dict[str, object] | None = None,
    pipeline_id: str | None = None,
    requested_profile: str | None = None,
    effective_profile: str = "dev",
    policy_flags: dict[str, Any] | None = None,
    capability_manifest_ref: str | None = "sha256:manifest-admission",
    payload_ref: str | None = "sha256:payload-b",
    submitted_by: str | None = "denis",
) -> ControlJobExecutionAdmission:
    """Read one real SQLite-backed execution admission for identity tests."""
    store = _make_store(sqlite_root)
    selected_policy_flags = {"candidate": True} if policy_flags is None else policy_flags
    creation_event = {
        **_job_creation_event(execution_scope=execution_scope),
        "job_id": job_id,
        "run_id": run_id,
        "pipeline_id": pipeline_id,
        "requested_execution_profile": requested_profile,
        "effective_execution_profile": effective_profile,
        "policy_flags": selected_policy_flags,
        "capability_manifest_ref": capability_manifest_ref,
        "payload_ref": payload_ref,
        "submitted_by": submitted_by,
    }
    job = store.create_job(
        job_id=job_id,
        kind="workflow_run",
        run_id=run_id,
        pipeline_id=pipeline_id,
        requested_execution_profile=requested_profile,
        effective_execution_profile=effective_profile,
        policy_flags=selected_policy_flags,
        capability_manifest_ref=capability_manifest_ref,
        payload_ref=payload_ref,
        submitted_by=submitted_by,
        creation_event_payload=creation_event,
    )
    worker_id = f"worker-{job_id}"
    leased = store.lease_next_job(worker_id=worker_id, lease_seconds=30)
    if leased is None:
        raise AssertionError("execution admission fixture could not lease its job")
    try:
        with store.job_execution_fence(
            job_id=job_id,
            worker_id=worker_id,
            attempt=leased.attempt,
        ):
            return store.current_execution_job_admission()
    finally:
        store.close()


def _fence_leased_execution(
    store: ControlPlaneStore,
    *,
    job: ControlJobRecord,
    worker_id: str = "worker-execution-admission",
) -> AbstractContextManager[None]:
    leased = store.lease_next_job(worker_id=worker_id, lease_seconds=30)
    assert leased is not None
    return store.job_execution_fence(
        job_id=job.job_id,
        worker_id=worker_id,
        attempt=leased.attempt,
    )


def _cancellation_proof(
    job_id: str,
    *,
    operation_id: str,
    expected_lease_owner: str | None = None,
    expected_attempt: int | None = None,
) -> BoundActionPermissionVerification:
    """SQL-isolation fixture only; this is not an HTTP authorization witness."""
    from polisyos.core import canon

    context = canon.to_canonical_bytes(
        {
            "operation_id": operation_id,
            "expected_lease_owner": expected_lease_owner,
            "expected_attempt": expected_attempt,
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
    return BoundActionPermissionVerification(
        verification=verification,
        bound_resource=resource,
        _seal=_BOUND_ACTION_PERMISSION_SEAL,
    )


def _sql_cancel(store: ControlPlaneStore, **kwargs: Any) -> ControlJobRecord:
    """Exercise SQL in a synthetic scope; this is not an authorization witness."""
    from types import SimpleNamespace

    from polisyos.runtime.http.cancellation_admission import cancellation_request_scope

    proof = kwargs["authorization_proof"]
    state = SimpleNamespace(
        action_permission_verification=proof,
        authz_bound_resource=proof.bound_resource,
        authz_action_bound_resource=proof.bound_resource,
        authz_resource_frozen=True,
    )
    with cancellation_request_scope(SimpleNamespace(state=state), proof):
        return store.cancel_job(**kwargs)


def test_pending_cancellation_is_durable_idempotent_and_prevents_lease(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())

    cancelled = _sql_cancel(
        store,
        job_id=job.job_id,
        authorization_proof=_cancellation_proof(job.job_id, operation_id="cancel-pending"),
        operation_id="cancel-pending",
    )
    repeated = _sql_cancel(
        store,
        job_id=job.job_id,
        authorization_proof=_cancellation_proof(job.job_id, operation_id="cancel-pending"),
        operation_id="cancel-pending",
    )

    assert cancelled.state == repeated.state == "cancelled"
    assert cancelled.progress["cancellation"]["physical_stop_status"] == "not_established"
    assert store.lease_next_job(worker_id="late-worker") is None
    event_count = store._fetchone(  # noqa: SLF001
        "SELECT COUNT(*) FROM control_job_events WHERE job_id = ? AND event_type = ?",
        (job.job_id, "job_cancelled"),
    )
    assert event_count is not None and event_count[0] == 1
    assert (
        len(
            [
                event
                for event in store.list_outbox_events(state=None)
                if event.topic == "control.job.cancelled"
            ]
        )
        == 1
    )
    with pytest.raises(ControlJobLeaseLostError):
        store.complete_job(job_id=job.job_id)
    with pytest.raises(ControlJobLeaseLostError):
        store.mark_running(job_id=job.job_id, worker_id="resurrector")


def test_running_cancellation_revokes_attempt_publication_authority(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    leased = store.lease_next_job(worker_id="worker-a", lease_seconds=30)
    assert leased is not None

    cancelled = _sql_cancel(
        store,
        job_id=job.job_id,
        authorization_proof=_cancellation_proof(
            job.job_id,
            operation_id="cancel-running",
            expected_lease_owner="worker-a",
            expected_attempt=leased.attempt,
        ),
        operation_id="cancel-running",
        expected_lease_owner="worker-a",
        expected_attempt=leased.attempt,
    )
    assert cancelled.progress["cancellation"]["physical_stop_status"] == "not_established"
    with pytest.raises(ControlJobLeaseLostError):
        store.complete_job(
            job_id=job.job_id,
            expected_lease_owner="worker-a",
            expected_attempt=leased.attempt,
        )


def test_cancelled_job_rejects_unbound_progress_and_preserves_disposition(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    cancelled = _sql_cancel(
        store,
        job_id=job.job_id,
        authorization_proof=_cancellation_proof(job.job_id, operation_id="cancel-progress-fence"),
        operation_id="cancel-progress-fence",
    )

    with pytest.raises(ControlJobLeaseLostError, match="rejects progress"):
        store.upsert_progress(job_id=job.job_id, progress={"state": "running"})

    persisted = store.get_job(job.job_id)
    assert persisted is not None
    assert persisted.progress == cancelled.progress
    repeated = _sql_cancel(
        store,
        job_id=job.job_id,
        authorization_proof=_cancellation_proof(job.job_id, operation_id="cancel-progress-fence"),
        operation_id="cancel-progress-fence",
    )
    assert repeated.progress == cancelled.progress


def test_cancellation_refuses_unknown_scope_and_stale_attempt(tmp_path: Path) -> None:
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobCancellationConflictError,
    )

    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    leased = store.lease_next_job(worker_id="worker-a", lease_seconds=30)
    assert leased is not None

    with pytest.raises(ControlJobExecutionAdmissionError):
        _sql_cancel(
            store,
            job_id="substituted-job",
            authorization_proof=_cancellation_proof(
                job.job_id,
                operation_id="forged",
                expected_lease_owner="worker-a",
                expected_attempt=leased.attempt,
            ),
            operation_id="forged",
            expected_lease_owner="worker-a",
            expected_attempt=leased.attempt,
        )
    with pytest.raises(ControlJobCancellationConflictError, match="cancellation attempt is stale"):
        _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=_cancellation_proof(
                job.job_id,
                operation_id="stale",
                expected_lease_owner="worker-a",
                expected_attempt=leased.attempt + 1,
            ),
            operation_id="stale",
            expected_lease_owner="worker-a",
            expected_attempt=leased.attempt + 1,
        )
    assert store.get_job(job.job_id).state == "running"


def test_cancellation_scope_expires_in_a_copied_guard_context() -> None:
    """A copied context must not keep request authority after scope exit."""
    from contextvars import copy_context
    from types import SimpleNamespace

    from polisyos.runtime.http.cancellation_admission import (
        cancellation_request_scope,
        is_current_cancellation_authority,
    )

    proof = _cancellation_proof("job", operation_id="operation")
    state = SimpleNamespace(
        action_permission_verification=proof,
        authz_bound_resource=proof.bound_resource,
        authz_action_bound_resource=proof.bound_resource,
        authz_resource_frozen=True,
    )
    with cancellation_request_scope(SimpleNamespace(state=state), proof):
        copied = copy_context()
        assert copied.run(is_current_cancellation_authority, proof)
    assert not copied.run(is_current_cancellation_authority, proof)


@pytest.mark.parametrize("mixed_failure", [False, True])
def test_worker_handles_real_taskgroup_interrupt_and_preserves_sibling_failure(
    tmp_path: Path, mixed_failure: bool
) -> None:
    """A real lease loss reaches two async tasks without killing the worker loop."""
    import asyncio

    from polisyos.common.job_execution_interrupt import (
        JobExecutionInterrupted,
        raise_if_job_execution_interrupted,
    )

    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    leased = store.lease_next_job(worker_id="async-group-worker", lease_seconds=5)
    assert leased is not None
    entered = threading.Event()
    abort = threading.Event()
    errors: list[BaseException] = []

    def handler(_job: ControlJobRecord) -> None:
        async def run_group() -> None:
            all_arrived = asyncio.Event()
            started = 0
            arrived = 0

            async def child(index: int) -> None:
                nonlocal started, arrived
                started += 1
                if started == 2:
                    entered.set()
                captured = None
                while captured is None:
                    if abort.is_set():
                        raise RuntimeError("async interruption witness aborted")
                    try:
                        raise_if_job_execution_interrupted()
                    except JobExecutionInterrupted as exc:
                        captured = exc
                    else:
                        await asyncio.sleep(0.01)
                arrived += 1
                if arrived == 2:
                    all_arrived.set()
                await all_arrived.wait()
                if mixed_failure and index == 1:
                    raise RuntimeError("unrelated sibling failure")
                raise captured

            async with asyncio.TaskGroup() as group:
                group.create_task(child(0))
                group.create_task(child(1))

        asyncio.run(run_group())

    worker = ControlWorker(
        store=store, handler=handler, worker_id="async-group-worker", lease_seconds=5
    )
    worker._heartbeat_interval_s = 0.05

    def run_worker() -> None:
        try:
            worker._run_with_lease_heartbeat(leased)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run_worker, daemon=True)
    thread.start()
    try:
        assert entered.wait(10)
        _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=_cancellation_proof(
                job.job_id,
                operation_id="taskgroup-cancel",
                expected_lease_owner="async-group-worker",
                expected_attempt=leased.attempt,
            ),
            operation_id="taskgroup-cancel",
            expected_lease_owner="async-group-worker",
            expected_attempt=leased.attempt,
        )
        thread.join(timeout=10)
        assert not thread.is_alive()
        if mixed_failure:
            assert len(errors) == 1
            assert isinstance(errors[0], ExceptionGroup)
            assert errors[0].subgroup(RuntimeError) is not None
            assert errors[0].subgroup(JobExecutionInterrupted) is None
        else:
            assert errors == []
        assert store.get_cancelled_job_verified_record(job.job_id).state == "cancelled"
    finally:
        abort.set()
        thread.join(timeout=5)


def test_worker_loop_processes_next_job_after_taskgroup_cancellation(tmp_path: Path) -> None:
    """The actual embedded loop continues after a grouped lease-loss signal."""
    import asyncio

    from polisyos.common.job_execution_interrupt import raise_if_job_execution_interrupted

    store = _make_store(tmp_path)
    first = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    entered = threading.Event()
    first_exited = threading.Event()
    second_finished = threading.Event()
    abort = threading.Event()

    def handler(job: ControlJobRecord) -> None:
        if job.job_id != first.job_id:
            store.complete_job(job_id=job.job_id, progress={"state": "second-completed"})
            second_finished.set()
            return

        async def group_work() -> None:
            async def child() -> None:
                entered.set()
                while not abort.is_set():
                    raise_if_job_execution_interrupted()
                    await asyncio.sleep(0.01)
                raise RuntimeError("worker survival witness aborted")

            async with asyncio.TaskGroup() as group:
                group.create_task(child())
                group.create_task(child())

        try:
            asyncio.run(group_work())
        finally:
            first_exited.set()

    worker = ControlWorker(
        store=store, handler=handler, worker_id="group-survival-worker", lease_seconds=5
    )
    worker._heartbeat_interval_s = 0.05
    worker.start()
    try:
        assert entered.wait(10)
        leased = store.get_job(first.job_id)
        assert leased is not None and leased.state == "running"
        _sql_cancel(
            store,
            job_id=first.job_id,
            authorization_proof=_cancellation_proof(
                first.job_id,
                operation_id="group-survival",
                expected_lease_owner=worker.worker_id,
                expected_attempt=leased.attempt,
            ),
            operation_id="group-survival",
            expected_lease_owner=worker.worker_id,
            expected_attempt=leased.attempt,
        )
        assert first_exited.wait(10)
        scope = _job_execution_scope()
        creation = _job_creation_event(execution_scope=scope)
        creation["job_id"] = "job-after-cancellation"
        creation["run_id"] = "run-after-cancellation"
        store.create_job(
            job_id="job-after-cancellation",
            kind="workflow_run",
            run_id="run-after-cancellation",
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile="dev",
            policy_flags={"candidate": True},
            capability_manifest_ref="sha256:manifest-admission",
            payload_ref="sha256:payload-b",
            submitted_by="denis",
            creation_event_payload=creation,
        )
        worker.wake()
        assert second_finished.wait(10)
        second = store.get_job("job-after-cancellation")
        assert second is not None and second.state == "completed"
        assert store.get_cancelled_job_verified_record(first.job_id).state == "cancelled"
    finally:
        abort.set()
        worker.stop(timeout=5)


def test_worker_does_not_swallow_interrupt_without_observed_lease_loss(tmp_path: Path) -> None:
    from polisyos.common.job_execution_interrupt import JobExecutionInterrupted

    store = _make_store(tmp_path)
    _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    leased = store.lease_next_job(worker_id="still-current-worker", lease_seconds=5)
    assert leased is not None

    def handler(_job: ControlJobRecord) -> None:
        raise JobExecutionInterrupted("unbound interruption")

    worker = ControlWorker(
        store=store, handler=handler, worker_id="still-current-worker", lease_seconds=5
    )
    with pytest.raises(JobExecutionInterrupted):
        worker._run_with_lease_heartbeat(leased)


def test_cancellation_low_level_body_substitution_is_refused(tmp_path: Path) -> None:
    """The store rejects a changed body even when the other proof fields match."""
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    proof = _cancellation_proof(job.job_id, operation_id="original")
    with pytest.raises(ControlJobExecutionAdmissionError, match="body_mismatch"):
        _sql_cancel(store, job_id=job.job_id, authorization_proof=proof, operation_id="substituted")
    assert store.get_job(job.job_id).state == "pending"


def test_cancellation_rolls_back_row_progress_and_event_when_outbox_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    before = store.get_job(job.job_id)

    def unavailable(**_kwargs: object) -> None:
        raise RuntimeError("controlled outbox failure")

    monkeypatch.setattr(store, "_emit_job_outbox_event", unavailable)
    with pytest.raises(RuntimeError, match="controlled outbox failure"):
        _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=_cancellation_proof(job.job_id, operation_id="rollback"),
            operation_id="rollback",
        )
    after = store.get_job(job.job_id)
    assert after is not None and before is not None
    assert after.state == before.state == "pending"
    assert after.progress == before.progress
    rows = store._fetchall(  # noqa: SLF001
        "SELECT event_type FROM control_job_events WHERE job_id = ? AND event_type = ?",
        (job.job_id, "job_cancelled"),
    )
    assert rows == []


def test_conflicting_cancel_outbox_rolls_back_the_proposed_transition(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    original = store.get_job(job.job_id)
    store.enqueue_outbox_event(
        topic="control.job.cancelled",
        event_key=f"{job.job_id}:job_cancelled",
        job_id=job.job_id,
        run_id=job.run_id,
        payload={"conflicting": True},
    )
    with pytest.raises(ControlJobLeaseLostError, match="outbox_already_exists"):
        _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=_cancellation_proof(job.job_id, operation_id="conflict"),
            operation_id="conflict",
        )
    after = store.get_job(job.job_id)
    assert original is not None and after is not None
    assert after.state == original.state == "pending" and after.progress == original.progress
    assert (
        store._fetchall(  # noqa: SLF001
            "SELECT event_type FROM control_job_events WHERE job_id = ? AND event_type = ?",
            (job.job_id, "job_cancelled"),
        )
        == []
    )


@pytest.mark.parametrize("published", [False, True])
def test_matching_preexisting_cancel_outbox_is_not_adopted(tmp_path: Path, published: bool) -> None:
    """Equal bytes cannot make a prior event atomic with a new transition."""
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    proof = _cancellation_proof(job.job_id, operation_id="matching-prepublished")
    payload = {
        "job_id": job.job_id,
        "job_kind": job.kind,
        "run_id": job.run_id,
        "pipeline_id": job.pipeline_id,
        "effective_execution_profile": job.effective_execution_profile,
        "state": "cancelled",
        "authorized_actor": "reviewer-a",
        "tenant_id": "tenant-b",
        "cell_id": "cell-b",
        "operation_id": "matching-prepublished",
        "body_sha256": cast("BoundAuthorizationResource", proof.bound_resource).body_sha256,
        "expected_attempt": None,
        "expected_lease_owner": None,
        "disposition": "publication_fenced",
        "physical_stop_status": "not_established",
        "cancelled_attempt": job.attempt,
        "cancelled_lease_owner": None,
    }
    prior = store.enqueue_outbox_event(
        topic="control.job.cancelled",
        event_key=f"{job.job_id}:job_cancelled",
        job_id=job.job_id,
        run_id=job.run_id,
        payload=payload,
    )
    if published:
        store.mark_outbox_published(event_id=prior.event_id)
    with pytest.raises(ControlJobLeaseLostError, match="outbox_already_exists"):
        _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=proof,
            operation_id="matching-prepublished",
        )
    after = store.get_job(job.job_id)
    assert after is not None and after.state == "pending"
    retained = store.get_outbox_event(prior.event_id)
    assert retained is not None
    assert retained.state == ("published" if published else "pending")
    assert (
        store._fetchall(  # noqa: SLF001
            "SELECT event_type FROM control_job_events WHERE job_id = ? AND event_type = ?",
            (job.job_id, "job_cancelled"),
        )
        == []
    )


def test_cancel_commit_admission_refuses_expired_request_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close the copied request after writes, before the real commit admission."""
    from contextvars import copy_context
    from types import SimpleNamespace

    from polisyos.runtime.http.cancellation_admission import cancellation_request_scope

    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    proof = _cancellation_proof(job.job_id, operation_id="expired-commit")
    state = SimpleNamespace(
        action_permission_verification=proof,
        authz_bound_resource=proof.bound_resource,
        authz_action_bound_resource=proof.bound_resource,
        authz_resource_frozen=True,
    )
    entered = threading.Event()
    release = threading.Event()
    original_transaction = store._job_transaction

    @contextmanager
    def observed_transaction(*, purpose="execution", commit_admission=None):
        underlying_admission = commit_admission

        def before_commit() -> None:
            entered.set()
            assert release.wait(10)
            assert underlying_admission is not None
            underlying_admission()

        with original_transaction(
            purpose=purpose,
            commit_admission=before_commit if underlying_admission is not None else None,
        ):
            yield

    monkeypatch.setattr(store, "_job_transaction", observed_transaction)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with cancellation_request_scope(SimpleNamespace(state=state), proof):
                context = copy_context()
                future = pool.submit(
                    context.run,
                    store.cancel_job,
                    job_id=job.job_id,
                    authorization_proof=proof,
                    operation_id="expired-commit",
                )
                assert entered.wait(10)
            release.set()
            with pytest.raises(ControlJobExecutionAdmissionError, match="scope_expired"):
                future.result(timeout=10)
        finally:
            release.set()

    after = store.get_job(job.job_id)
    assert after is not None and after.state == "pending"
    assert (
        store._fetchall(  # noqa: SLF001
            "SELECT event_type FROM control_job_events WHERE job_id = ? AND event_type = ?",
            (job.job_id, "job_cancelled"),
        )
        == []
    )
    assert not [
        event
        for event in store.list_outbox_events(state=None)
        if event.job_id == job.job_id and event.topic == "control.job.cancelled"
    ]


def test_cancel_refuses_caller_owned_transaction(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    with (
        store._job_transaction(),  # noqa: SLF001
        pytest.raises(ControlJobExecutionAdmissionError, match="nested_transaction"),
    ):
        _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=_cancellation_proof(job.job_id, operation_id="nested"),
            operation_id="nested",
        )
    assert store.get_job(job.job_id).state == "pending"


@pytest.mark.parametrize("takeover", [False, True])
def test_cancel_expired_attempt_before_and_after_reassignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, takeover: bool
) -> None:
    """Cancellation may win before reassignment; an old attempt cannot win after."""
    from polisyos.runtime.http.services import control_plane_store as store_module

    clock = [datetime(2026, 10, 28, tzinfo=UTC)]
    monkeypatch.setattr(store_module, "_utc_now", lambda: clock[0])
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    first = store.lease_next_job(worker_id="expiry-owner", lease_seconds=2)
    assert first is not None and first.lease_expires_at is not None
    clock[0] = first.lease_expires_at + timedelta(seconds=1)
    if takeover:
        replacement = store.lease_next_job(worker_id="replacement", lease_seconds=5)
        assert replacement is not None and replacement.attempt == first.attempt + 1

    def cancel_expired():
        return _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=_cancellation_proof(
                job.job_id,
                operation_id="expiry-cancel",
                expected_lease_owner="expiry-owner",
                expected_attempt=first.attempt,
            ),
            operation_id="expiry-cancel",
            expected_lease_owner="expiry-owner",
            expected_attempt=first.attempt,
        )

    if takeover:
        with pytest.raises(ControlJobLeaseLostError):
            cancel_expired()
        current = store.get_job(job.job_id)
        assert current is not None
        assert current.state == "running" and current.lease_owner == "replacement"
        assert current.attempt == first.attempt + 1
    else:
        assert cancel_expired().state == "cancelled"
        assert store.get_cancelled_job_verified_record(job.job_id).attempt == first.attempt


def test_cancel_refuses_unknown_original_creation_scope(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=None)
    with pytest.raises(ControlJobExecutionAdmissionError):
        _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=_cancellation_proof(job.job_id, operation_id="unknown-scope"),
            operation_id="unknown-scope",
        )
    assert store.get_job(job.job_id).state == "pending"


@pytest.mark.parametrize("corrupt", ["event", "outbox", "progress"])
def test_cancelled_reader_refuses_inconsistent_persisted_source(
    tmp_path: Path, corrupt: str
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(store, execution_scope=_job_execution_scope())
    _sql_cancel(
        store,
        job_id=job.job_id,
        authorization_proof=_cancellation_proof(job.job_id, operation_id="persisted"),
        operation_id="persisted",
    )
    assert store.get_cancelled_job_verified_record(job.job_id).state == "cancelled"
    # Corrupt one independent persisted owner while leaving the status row.
    if corrupt == "event":
        store._execute(  # noqa: SLF001
            "UPDATE control_job_events SET payload_json = ? WHERE job_id = ? AND event_type = ?",
            ("{}", job.job_id, "job_cancelled"),
        )
    elif corrupt == "outbox":
        store._execute(  # noqa: SLF001
            "UPDATE control_outbox_events SET payload_json = ? WHERE job_id = ? AND topic = ?",
            ("{}", job.job_id, "control.job.cancelled"),
        )
    else:
        store._execute(  # noqa: SLF001
            "UPDATE control_job_progress SET progress_json = ? WHERE job_id = ?",
            ("{}", job.job_id),
        )
    assert store.get_job(job.job_id).state == "cancelled"
    with pytest.raises(ControlJobLeaseLostError):
        store.get_cancelled_job_verified_record(job.job_id)


@pytest.mark.parametrize("guarded", [False, True])
def test_failed_terminal_record_resolves_exact_worker_attempt(
    tmp_path: Path,
    guarded: bool,
) -> None:
    raw = _make_store(tmp_path)
    store = guard_runtime_control_store(raw) if guarded else raw
    job = _create_execution_admission_job(raw, execution_scope=_job_execution_scope())
    with _fence_leased_execution(store, job=job):
        store.fail_job(
            job_id=job.job_id,
            error_message="controlled worker failure",
            progress={"phase": "failed"},
        )
        failed = store.current_execution_failed_job_record()
        assert failed.job_id == job.job_id
        assert failed.state == "failed"
        assert failed.attempt == 1
    with pytest.raises(ControlJobLeaseLostError, match="identity is not bound"):
        store.current_execution_failed_job_record()


@pytest.mark.parametrize("guarded", [False, True])
def test_running_lifecycle_proof_resolves_exact_source_event(
    tmp_path: Path,
    guarded: bool,
) -> None:
    raw = _make_store(tmp_path)
    store = guard_runtime_control_store(raw) if guarded else raw
    job = _create_execution_admission_job(raw, execution_scope=_job_execution_scope())
    with _fence_leased_execution(store, job=job):
        proof = store._current_execution_running_job_proof()  # noqa: SLF001
        assert proof.proof_phase == "running"
        assert proof.record.job_id == job.job_id
        assert proof.worker_id == "worker-execution-admission"
        assert proof.attempt == 1
        assert proof.source_event.event_type == "job_running"
        assert proof.source_event.payload["state"] == "running"
        assert proof.source_event.payload["lease_owner"] == proof.worker_id
        assert proof.source_event.payload["attempt"] == proof.attempt
        row = raw._fetchone(
            "SELECT event_id, created_at, payload_json FROM control_job_events "
            "WHERE job_id = ? AND event_type = ? ORDER BY event_id DESC LIMIT 1",
            (job.job_id, "job_running"),
        )
        assert row is not None
        raw_payload = row[2]
        raw_created_at = row[1]
        assert proof.source_event.event_id == row[0]
        assert proof.source_event.payload_sha256 == (
            "sha256:" + hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        )
        assert proof.source_event.created_at == datetime.fromisoformat(raw_created_at)
    raw.close()


@pytest.mark.parametrize(
    "mutation",
    ["missing_attempt", "wrong_attempt", "wrong_owner", "malformed_payload", "missing_event"],
)
def test_running_lifecycle_proof_refuses_missing_or_foreign_source_event(
    tmp_path: Path,
    mutation: str,
) -> None:
    raw = _make_store(tmp_path)
    admin = _make_store(tmp_path)
    job = _create_execution_admission_job(raw, execution_scope=_job_execution_scope())
    leased = raw.lease_next_job(worker_id="worker-execution-admission", lease_seconds=30)
    assert leased is not None and leased.job_id == job.job_id
    payload = {
        "state": "running",
        "lease_owner": "worker-execution-admission",
        "attempt": leased.attempt,
    }
    if mutation == "missing_attempt":
        payload.pop("attempt")
        admin.append_event(job_id=job.job_id, event_type="job_running", payload=payload)
    elif mutation == "wrong_attempt":
        payload["attempt"] = leased.attempt + 1
        admin.append_event(job_id=job.job_id, event_type="job_running", payload=payload)
    elif mutation == "wrong_owner":
        payload["lease_owner"] = "foreign-worker"
        admin.append_event(job_id=job.job_id, event_type="job_running", payload=payload)
    elif mutation == "malformed_payload":
        admin._execute(
            "UPDATE control_job_events SET payload_json = ? WHERE job_id = ? AND event_type = ?",
            ("{", job.job_id, "job_running"),
        )
    else:
        admin._execute(
            "DELETE FROM control_job_events WHERE job_id = ? AND event_type = ?",
            (job.job_id, "job_running"),
        )

    with (
        raw.job_execution_fence(
            job_id=job.job_id,
            worker_id="worker-execution-admission",
            attempt=leased.attempt,
        ),
        pytest.raises(ControlJobLeaseLostError),
    ):
        raw._current_execution_running_job_proof()  # noqa: SLF001
    admin.close()
    raw.close()


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize(
    "mutation",
    ["foreign_owner", "wrong_event_attempt", "row_attempt", "restarted", "missing_event"],
)
def test_failed_terminal_record_refuses_foreign_or_replaced_attempt(
    tmp_path: Path,
    guarded: bool,
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services import control_plane_store as store_module

    clock = [datetime.now(UTC).replace(microsecond=0)]
    monkeypatch.setattr(store_module, "_utc_now", lambda: clock[0])
    raw = _make_store(tmp_path)
    admin = _make_store(tmp_path)
    store = guard_runtime_control_store(raw) if guarded else raw
    job = _create_execution_admission_job(raw, execution_scope=_job_execution_scope())
    with _fence_leased_execution(store, job=job):
        if mutation == "restarted":
            first = admin.get_job(job.job_id)
            assert first is not None
            assert first.state == "running"
            assert first.lease_owner == "worker-execution-admission"
            assert first.lease_expires_at is not None
            clock[0] = first.lease_expires_at + timedelta(seconds=1)
            replacement = admin.lease_next_job(worker_id="replacement-worker", lease_seconds=30)
            assert replacement is not None
            assert replacement.attempt == first.attempt + 1
            assert replacement.lease_owner == "replacement-worker"

            with pytest.raises(ControlJobLeaseLostError):
                store.fail_job(
                    job_id=job.job_id,
                    error_message="controlled stale worker failure",
                    progress={"phase": "failed"},
                )
        else:
            store.fail_job(
                job_id=job.job_id,
                error_message="controlled worker failure",
                progress={"phase": "failed"},
            )
        if mutation == "foreign_owner":
            admin.append_event(
                job_id=job.job_id,
                event_type="job_failed",
                payload={
                    "state": "failed",
                    "lease_owner": "foreign-worker",
                    "attempt": 1,
                },
            )
        elif mutation == "wrong_event_attempt":
            admin.append_event(
                job_id=job.job_id,
                event_type="job_failed",
                payload={
                    "state": "failed",
                    "lease_owner": "worker-execution-admission",
                    "attempt": 2,
                },
            )
        elif mutation == "row_attempt":
            admin._execute(
                "UPDATE control_jobs SET attempt = attempt + 1 WHERE job_id = ?",
                (job.job_id,),
            )
        elif mutation == "missing_event":
            admin._execute(
                "DELETE FROM control_job_events WHERE job_id = ? AND event_type = ?",
                (job.job_id, "job_failed"),
            )

        with pytest.raises(ControlJobLeaseLostError):
            store.current_execution_failed_job_record()
        if mutation == "restarted":
            current = raw.get_job(job.job_id)
            assert current is not None
            assert current.state == "running"
            assert current.lease_owner == replacement.lease_owner
            assert current.attempt == replacement.attempt
    admin.close()
    raw.close()


@pytest.mark.parametrize("guarded", [False, True])
def test_completed_proof_publication_preserves_progress_and_journals_exact_attempt(
    tmp_path: Path,
    guarded: bool,
) -> None:
    raw = _make_store(tmp_path)
    admin = _make_store(tmp_path)  # Independent unbound sibling/admin writer on the same DB.
    store = guard_runtime_control_store(raw) if guarded else raw
    job = _create_execution_admission_job(raw, execution_scope=_job_execution_scope())
    with _fence_leased_execution(store, job=job):
        store.complete_job(
            job_id=job.job_id,
            progress={
                "phase": "completed",
                "unrelated": {"retained": True},
                "artifacts_index": {"search_exit_contract_ref": "search-ref"},
                "quality_scorecard": {"evidence_refs": {"search_exit_contract_ref": "search-ref"}},
            },
        )
        completed = store.current_execution_completed_job_record()
        proof_ref = "sha256:" + "7" * 64
        proof = {
            "job_id": job.job_id,
            "run_id": job.run_id,
            "worker_id": "worker-execution-admission",
            "observed_job_state": "completed",
            "control_store_state_transitions": store.list_job_state_transitions(job.job_id),
        }
        with pytest.raises(ControlJobLeaseLostError):
            raw.upsert_progress(job_id=job.job_id, progress={"forbidden_bound_write": True})
        assert raw.get_job(job.job_id) == completed
        admin.upsert_progress(
            job_id=job.job_id,
            progress={**completed.progress, "sibling_update": {"retained": True}},
        )
        store.publish_completed_job_proof(
            job_id=job.job_id,
            expected_progress=completed.progress,
            proof_payload=proof,
            proof_ref=proof_ref,
        )
        updated = store.get_job(job.job_id)
        assert updated is not None
        assert updated.progress["unrelated"] == {"retained": True}
        assert updated.progress["sibling_update"] == {"retained": True}
        assert updated.progress["artifacts_index"]["search_exit_contract_ref"] == "search-ref"
        assert updated.progress["production_loop_run_proof"] == proof
        assert updated.progress["production_loop_run_proof_ref"] == proof_ref
        assert store.list_job_state_transitions(job.job_id) == ["pending", "running", "completed"]
        events = [
            e
            for e in store.list_outbox_events(state=None, limit=100)
            if e.topic == "control.job.proof_finalized"
        ]
        assert len(events) == 1
        assert events[0].payload["proof_ref"] == proof_ref
        assert events[0].payload["attempt"] == completed.attempt
        with pytest.raises(ControlJobLeaseLostError, match="progress changed"):
            store.publish_completed_job_proof(
                job_id=job.job_id,
                expected_progress=completed.progress,
                proof_payload=proof,
                proof_ref=proof_ref,
            )
    with pytest.raises(ControlJobLeaseLostError, match="identity is not bound"):
        store.publish_completed_job_proof(
            job_id=job.job_id,
            expected_progress=updated.progress,
            proof_payload=proof,
            proof_ref=proof_ref,
        )


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize(
    "mutation",
    [
        "completion_owner",
        "attempt",
        "restarted",
        "lease_owner",
        "lease_expiry",
        "proof_basis",
        "proof_basis_primitive_type",
        "proof_basis_key_presence",
        "history",
    ],
)
def test_completed_proof_publication_refuses_foreign_or_replaced_attempt(
    tmp_path: Path,
    guarded: bool,
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services import control_plane_store as store_module

    clock = [datetime.now(UTC).replace(microsecond=0)]
    monkeypatch.setattr(store_module, "_utc_now", lambda: clock[0])
    raw = _make_store(tmp_path)
    admin = _make_store(tmp_path)  # Independent unbound sibling/admin writer on the same DB.
    store = guard_runtime_control_store(raw) if guarded else raw
    job = _create_execution_admission_job(raw, execution_scope=_job_execution_scope())
    with _fence_leased_execution(store, job=job):
        replacement = None
        if mutation == "restarted":
            first = admin.get_job(job.job_id)
            assert first is not None
            assert first.state == "running"
            assert first.lease_owner == "worker-execution-admission"
            assert first.lease_expires_at is not None
            clock[0] = first.lease_expires_at + timedelta(seconds=1)
            replacement = admin.lease_next_job(worker_id="replacement-worker", lease_seconds=30)
            assert replacement is not None
            assert replacement.attempt == first.attempt + 1
            assert replacement.lease_owner == "replacement-worker"
            before = raw.get_job(job.job_id)
            assert before is not None
            before_outbox = raw.list_outbox_events(state=None, limit=100)

            with pytest.raises(ControlJobLeaseLostError):
                store.complete_job(
                    job_id=job.job_id,
                    progress={"phase": "completed", "search_exit_contract": {"verified": True}},
                )
            after_stale_completion = raw.get_job(job.job_id)
            assert after_stale_completion == before
            assert raw.list_outbox_events(state=None, limit=100) == before_outbox
            expected_progress = before.progress
        else:
            store.complete_job(
                job_id=job.job_id,
                progress={"phase": "completed", "search_exit_contract": {"verified": True}},
            )
            completed = store.current_execution_completed_job_record()
            if mutation == "completion_owner":
                admin.append_event(
                    job_id=job.job_id,
                    event_type="job_completed",
                    payload={
                        "state": "completed",
                        "lease_owner": "foreign-worker",
                        "attempt": completed.attempt,
                    },
                )
            elif mutation == "attempt":
                admin._execute(
                    "UPDATE control_jobs SET attempt = attempt + 1 WHERE job_id = ?",
                    (job.job_id,),
                )
            elif mutation == "lease_owner":
                admin._execute(
                    "UPDATE control_jobs SET lease_owner = ? WHERE job_id = ?",
                    ("foreign-worker", job.job_id),
                )
            elif mutation == "lease_expiry":
                admin._execute(
                    "UPDATE control_jobs SET lease_expires_at = ? WHERE job_id = ?",
                    ((datetime.now(UTC) + timedelta(minutes=1)).isoformat(), job.job_id),
                )
            elif mutation == "proof_basis":
                admin.upsert_progress(
                    job_id=job.job_id,
                    progress={**completed.progress, "search_exit_contract_ref": "replaced-source"},
                )
            elif mutation == "proof_basis_primitive_type":
                admin.upsert_progress(
                    job_id=job.job_id,
                    progress={**completed.progress, "search_exit_contract": {"verified": 1}},
                )
            elif mutation == "proof_basis_key_presence":
                admin.upsert_progress(
                    job_id=job.job_id,
                    progress={**completed.progress, "authority_path": None},
                )
            else:
                admin.append_event(
                    job_id=job.job_id, event_type="job_progress", payload={"state": "pending"}
                )
            before = raw.get_job(job.job_id)
            assert before is not None
            before_outbox = raw.list_outbox_events(state=None, limit=100)
            expected_progress = completed.progress

        with pytest.raises(ControlJobLeaseLostError):
            store.publish_completed_job_proof(
                job_id=job.job_id,
                expected_progress=expected_progress,
                proof_payload={
                    "job_id": job.job_id,
                    "run_id": job.run_id,
                    "worker_id": "worker-execution-admission",
                    "control_store_state_transitions": ["pending", "running", "completed"],
                },
                proof_ref="sha256:" + "7" * 64,
            )
        after = raw.get_job(job.job_id)
        assert after is not None and after.progress == before.progress
        assert raw.list_outbox_events(state=None, limit=100) == before_outbox
        if mutation == "restarted":
            assert after.state == "running"
            assert replacement is not None
            assert after.lease_owner == replacement.lease_owner
            assert after.attempt == replacement.attempt


def test_append_event_preserves_utc_microseconds_without_rewriting_legacy_rows(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    legacy_row = store._fetchone(
        "SELECT created_at FROM control_job_events WHERE job_id = ? AND event_type = ?",
        (job.job_id, "job_created"),
    )
    assert legacy_row is not None
    legacy_created_at = (
        datetime.fromisoformat(str(legacy_row[0])).replace(microsecond=0).isoformat()
    )
    store._execute(
        "UPDATE control_job_events SET created_at = ? WHERE job_id = ? AND event_type = ?",
        (legacy_created_at, job.job_id, "job_created"),
    )
    assert datetime.fromisoformat(legacy_created_at).microsecond == 0

    before = datetime.now(UTC)
    store.append_event(job_id=job.job_id, event_type="job_progress", payload={"phase": "observed"})
    after = datetime.now(UTC)

    emitted_row = store._fetchone(
        "SELECT created_at FROM control_job_events WHERE job_id = ? AND event_type = ?",
        (job.job_id, "job_progress"),
    )
    assert emitted_row is not None
    emitted_text = str(emitted_row[0])
    emitted_at = datetime.fromisoformat(emitted_text)
    assert emitted_at.tzinfo is not None and emitted_at.utcoffset() == timedelta(0)
    assert before <= emitted_at <= after
    assert emitted_text == emitted_at.isoformat(timespec="microseconds")

    legacy_after = store._fetchone(
        "SELECT created_at FROM control_job_events WHERE job_id = ? AND event_type = ?",
        (job.job_id, "job_created"),
    )
    assert legacy_after is not None
    assert str(legacy_after[0]) == legacy_created_at


def _complete_execution_admission_job(
    store: ControlPlaneStore,
    *,
    execution_scope: dict[str, object] | None,
) -> ControlJobRecord:
    job = _create_execution_admission_job(store, execution_scope=execution_scope)
    with _fence_leased_execution(store, job=job):
        store.complete_job(job_id=job.job_id, progress={"phase": "completed"})
    return job


@pytest.mark.parametrize("guarded", [False, True])
def test_historical_completed_job_execution_scope_reuses_creation_envelope_without_live_lease(
    tmp_path: Path,
    guarded: bool,
) -> None:
    raw = _make_store(tmp_path)
    store = guard_runtime_control_store(raw) if guarded else raw
    job = _complete_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )

    with pytest.raises(ControlJobLeaseLostError, match="identity is not bound"):
        store.current_execution_job_record()

    scope = store.historical_completed_job_execution_scope(
        job_id=job.job_id,
        expected_run_id=job.run_id,
    )

    assert scope.status == "established"
    assert scope.tenant_id == "tenant-b"
    assert scope.cell_id == "cell-b"
    assert scope.actor_subject == "denis"
    assert scope.actor_authenticated is True
    assert scope.actor_roles == ("analyst", "operator")


@pytest.mark.parametrize(
    ("tamper", "expected_error"),
    [
        ("event_scope", "control_job_created_event_outbox_mismatch"),
        ("outbox_scope", "control_job_created_event_outbox_mismatch"),
        ("stable_run", "control_job_created_stable_field_mismatch"),
        ("missing_creation_event", "control_job_created_event_unavailable"),
        ("duplicate_creation_event", "control_job_created_event_unavailable"),
        ("missing_creation_outbox", "control_job_created_outbox_unavailable"),
    ],
)
def test_historical_completed_job_execution_scope_rejects_creation_envelope_drift(
    tmp_path: Path,
    tamper: str,
    expected_error: str,
) -> None:
    store = _make_store(tmp_path)
    job = _complete_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )

    if tamper == "event_scope":
        payload = store.get_job_created_event_payload(job.job_id)
        payload["execution_scope"]["tenant_id"] = "tenant-forged"
        store._execute(
            "UPDATE control_job_events SET payload_json = ? WHERE job_id = ? AND event_type = ?",
            (json.dumps(payload, sort_keys=True), job.job_id, "job_created"),
        )
    elif tamper == "outbox_scope":
        outbox = store.get_job_created_outbox_event(job.job_id)
        assert outbox is not None
        payload = outbox.payload
        payload["execution_scope"]["tenant_id"] = "tenant-forged"
        store._execute(
            "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(payload, sort_keys=True), outbox.event_id),
        )
    elif tamper == "stable_run":
        payload = store.get_job_created_event_payload(job.job_id)
        payload["run_id"] = "run-forged"
        serialized = json.dumps(payload, sort_keys=True)
        store._execute(
            "UPDATE control_job_events SET payload_json = ? WHERE job_id = ? AND event_type = ?",
            (serialized, job.job_id, "job_created"),
        )
        outbox = store.get_job_created_outbox_event(job.job_id)
        assert outbox is not None
        store._execute(
            "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
            (serialized, outbox.event_id),
        )
    elif tamper == "missing_creation_event":
        store._execute(
            "DELETE FROM control_job_events WHERE job_id = ? AND event_type = ?",
            (job.job_id, "job_created"),
        )
    elif tamper == "missing_creation_outbox":
        outbox = store.get_job_created_outbox_event(job.job_id)
        assert outbox is not None
        store._execute(
            "DELETE FROM control_outbox_events WHERE event_id = ?",
            (outbox.event_id,),
        )
    else:
        store.append_event(
            job_id=job.job_id,
            event_type="job_created",
            payload=_job_creation_event(execution_scope=_job_execution_scope()),
        )

    with pytest.raises(ControlJobExecutionAdmissionError, match=expected_error):
        store.historical_completed_job_execution_scope(
            job_id=job.job_id,
            expected_run_id=job.run_id,
        )


@pytest.mark.parametrize(
    ("execution_scope", "expected_error"),
    [
        (None, "control_job_execution_scope_not_established"),
        (
            {
                **_job_execution_scope(),
                "actor_authenticated": False,
            },
            "control_job_execution_scope_incomplete",
        ),
        (
            {
                "schema_version": "polisyos.runtime.control_execution_scope.v1",
                "status": "not_established",
                "tenant_id": None,
                "cell_id": None,
                "actor_subject": None,
                "actor_authenticated": False,
                "actor_roles": [],
            },
            "control_job_execution_scope_not_established",
        ),
    ],
)
def test_historical_completed_job_execution_scope_refuses_unknown_or_malformed_owner(
    tmp_path: Path,
    execution_scope: dict[str, object] | None,
    expected_error: str,
) -> None:
    store = _make_store(tmp_path)
    job = _complete_execution_admission_job(store, execution_scope=execution_scope)

    with pytest.raises(ControlJobExecutionAdmissionError, match=expected_error):
        store.historical_completed_job_execution_scope(
            job_id=job.job_id,
            expected_run_id=job.run_id,
        )


def test_historical_completed_job_execution_scope_requires_completed_exact_run(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )

    with pytest.raises(
        ControlJobExecutionAdmissionError,
        match="control_job_historical_execution_job_not_completed",
    ):
        store.historical_completed_job_execution_scope(
            job_id=job.job_id,
            expected_run_id=job.run_id,
        )

    with _fence_leased_execution(store, job=job):
        store.complete_job(job_id=job.job_id, progress={"phase": "completed"})

    with pytest.raises(
        ControlJobExecutionAdmissionError,
        match="control_job_historical_execution_run_mismatch",
    ):
        store.historical_completed_job_execution_scope(
            job_id=job.job_id,
            expected_run_id="different-run",
        )


def test_control_job_execution_admission_uses_event_and_allows_fenced_pointer_refresh(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    with pytest.raises(ControlJobLeaseLostError, match="execution fence"):
        store.update_manifest_ref(
            job_id=job.job_id,
            capability_manifest_ref="sha256:manifest-refreshed",
        )

    with _fence_leased_execution(store, job=job):
        admission = store.current_execution_job_admission()
        assert admission.job.job_id == job.job_id
        assert admission.scope.status == "established"
        assert admission.scope.tenant_id == "tenant-b"
        assert admission.scope.cell_id == "cell-b"
        assert admission.scope.actor_subject == "denis"
        assert admission.scope.actor_authenticated is True
        assert admission.scope.actor_roles == ("analyst", "operator")
        assert admission.admission_capability_manifest_ref == "sha256:manifest-admission"
        assert admission.manifest_pointer_state == "admission_current"

        store.update_manifest_ref(
            job_id=job.job_id,
            capability_manifest_ref="sha256:manifest-refreshed",
        )
        refreshed = store.current_execution_job_admission()
        assert refreshed.scope == admission.scope
        assert refreshed.admission_capability_manifest_ref == "sha256:manifest-admission"
        assert refreshed.manifest_pointer_state == "refreshed_current"

    event = store.get_job_created_event_payload(job.job_id)
    assert event["capability_manifest_ref"] == "sha256:manifest-admission"


def test_control_job_execution_admission_identity_survives_real_heartbeat_and_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live heartbeat and pointer refresh preserve the admitted execution identity."""
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    leased = store.lease_next_job(worker_id="worker-execution-admission", lease_seconds=30)
    assert leased is not None

    with store.job_execution_fence(
        job_id=job.job_id,
        worker_id="worker-execution-admission",
        attempt=leased.attempt,
    ):
        before = store.current_execution_job_admission()
        heartbeat_time = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1)
        monkeypatch.setattr(
            control_plane_store_module,
            "_utc_now",
            lambda: heartbeat_time,
        )
        assert store.renew_job_lease(
            job_id=job.job_id,
            worker_id="worker-execution-admission",
            lease_seconds=180,
            expected_attempt=leased.attempt,
        )
        store.heartbeat_worker(
            worker_id="worker-execution-admission",
            state="running",
            lease_seconds=180,
            active_job_id=job.job_id,
        )
        store.upsert_progress(job_id=job.job_id, progress={"phase": "heartbeat_probe"})
        renewed = store.current_execution_job_admission()

        assert before.job.lease_expires_at != renewed.job.lease_expires_at
        assert before.job.progress != renewed.job.progress
        assert before != renewed
        assert before.same_execution_identity(renewed)
        assert renewed.matches_job_record(leased)

        store.update_manifest_ref(
            job_id=job.job_id,
            capability_manifest_ref="sha256:manifest-refreshed",
        )
        refreshed = store.current_execution_job_admission()

        assert refreshed.manifest_pointer_state == "refreshed_current"
        assert (
            refreshed.admission_capability_manifest_ref == before.admission_capability_manifest_ref
        )
        assert refreshed.same_execution_identity(before)
        assert refreshed.matches_job_record(leased)


def test_control_job_execution_admission_identity_rejects_changed_scope_and_inputs(
    tmp_path: Path,
) -> None:
    """Live identity keeps full actor scope, run, manifest, profile, and job inputs bound."""
    base_scope = _job_execution_scope()
    baseline = _read_execution_admission_fixture(
        tmp_path / "baseline",
        execution_scope=base_scope,
    )
    changed_admissions = (
        _read_execution_admission_fixture(
            tmp_path / "run",
            execution_scope=base_scope,
            run_id="run-other",
        ),
        _read_execution_admission_fixture(
            tmp_path / "profile",
            execution_scope=base_scope,
            effective_profile="production",
        ),
        _read_execution_admission_fixture(
            tmp_path / "requested-profile",
            execution_scope=base_scope,
            requested_profile="research",
        ),
        _read_execution_admission_fixture(
            tmp_path / "pipeline",
            execution_scope=base_scope,
            pipeline_id="pipeline-other",
        ),
        _read_execution_admission_fixture(
            tmp_path / "policy",
            execution_scope=base_scope,
            policy_flags={"candidate": 1},
        ),
        _read_execution_admission_fixture(
            tmp_path / "payload",
            execution_scope=base_scope,
            payload_ref="sha256:payload-other",
        ),
        _read_execution_admission_fixture(
            tmp_path / "creation-manifest",
            execution_scope=base_scope,
            capability_manifest_ref="sha256:manifest-other",
        ),
        _read_execution_admission_fixture(
            tmp_path / "tenant",
            execution_scope={**base_scope, "tenant_id": "tenant-other"},
        ),
        _read_execution_admission_fixture(
            tmp_path / "cell",
            execution_scope={**base_scope, "cell_id": "cell-other"},
        ),
        _read_execution_admission_fixture(
            tmp_path / "actor",
            execution_scope={**base_scope, "actor_subject": "other-actor"},
            submitted_by="other-actor",
        ),
        _read_execution_admission_fixture(
            tmp_path / "roles",
            execution_scope={**base_scope, "actor_roles": ["analyst"]},
        ),
        _read_execution_admission_fixture(
            tmp_path / "unknown-scope",
            execution_scope=None,
        ),
    )
    assert all(not baseline.same_execution_identity(value) for value in changed_admissions)

    changed_attempt = replace(
        baseline,
        job=replace(baseline.job, attempt=baseline.attempt + 1),
        attempt=baseline.attempt + 1,
    )
    changed_owner = replace(
        baseline,
        job=replace(baseline.job, lease_owner="worker-other"),
    )
    changed_authenticated_scope = replace(
        baseline.scope,
        actor_authenticated=False,
    )
    changed_unknown_scope = replace(
        baseline.scope,
        status="not_established",
        tenant_id=None,
        cell_id=None,
        actor_subject=None,
        actor_authenticated=False,
        actor_roles=(),
    )
    changed_diagnostic_record = replace(
        baseline.job,
        error_message="diagnostic-only",
        progress={"phase": "telemetry-only"},
    )
    assert not baseline.same_execution_identity(changed_attempt)
    assert not baseline.same_execution_identity(changed_owner)
    assert not baseline.same_execution_identity(
        replace(baseline, scope=changed_authenticated_scope)
    )
    assert not baseline.same_execution_identity(replace(baseline, scope=changed_unknown_scope))
    assert baseline.job.same_execution_inputs(changed_diagnostic_record)
    assert baseline.matches_job_record(changed_diagnostic_record)
    assert not baseline.matches_job_record(replace(baseline.job, payload_ref="sha256:foreign"))
    assert not baseline.matches_job_record(replace(baseline.job, submitted_by="foreign-actor"))


def test_control_job_execution_admission_refuses_expired_and_reassigned_fences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Semantic identity comparison never substitutes for a fresh persisted lease check."""
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    store.mark_running(
        job_id=job.job_id,
        worker_id="worker-first",
        lease_seconds=10,
    )
    first = store.get_job(job.job_id)
    assert first is not None
    assert first.attempt == 1 and first.lease_expires_at is not None
    with store.job_execution_fence(
        job_id=job.job_id,
        worker_id="worker-first",
        attempt=first.attempt,
    ):
        original_admission = store.current_execution_job_admission()
        expired_at = first.lease_expires_at + timedelta(seconds=1)
        monkeypatch.setattr(control_plane_store_module, "_utc_now", lambda: expired_at)
        with pytest.raises(ControlJobLeaseLostError, match="lease is not current"):
            store.current_execution_job_admission()

    store.mark_running(
        job_id=job.job_id,
        worker_id="worker-reassigned",
        lease_seconds=60,
    )
    reassigned = store.get_job(job.job_id)
    assert reassigned is not None
    assert reassigned.attempt == first.attempt + 1
    with store.job_execution_fence(
        job_id=job.job_id,
        worker_id="worker-reassigned",
        attempt=reassigned.attempt,
    ):
        current_admission = store.current_execution_job_admission()

    assert not original_admission.same_execution_identity(current_admission)
    with (
        pytest.raises(ControlJobLeaseLostError, match="lease is not current"),
        store.job_execution_fence(
            job_id=job.job_id,
            worker_id="worker-first",
            attempt=first.attempt,
        ),
    ):
        store.current_execution_job_admission()


def test_control_job_execution_admission_keeps_scope_less_legacy_unknown(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = store.create_job(
        job_id="job_execution_admission",
        kind="workflow_run",
        run_id="run_execution_admission",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={"candidate": True},
        capability_manifest_ref=None,
        payload_ref="sha256:payload-b",
        submitted_by="denis",
    )

    with _fence_leased_execution(store, job=job):
        admission = store.current_execution_job_admission()

    assert admission.scope.status == "not_established"
    assert admission.scope.tenant_id is None
    assert admission.scope.cell_id is None
    assert admission.scope.actor_subject is None
    assert admission.scope.actor_authenticated is False
    assert admission.scope.actor_roles == ()
    assert admission.manifest_pointer_state == "missing_current"


def test_control_job_execution_admission_accepts_typed_unknown_scope(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    unknown_scope: dict[str, object] = {
        "schema_version": "polisyos.runtime.control_execution_scope.v1",
        "status": "not_established",
        "tenant_id": None,
        "cell_id": None,
        "actor_subject": None,
        "actor_authenticated": False,
        "actor_roles": [],
    }
    job = _create_execution_admission_job(
        store,
        execution_scope=unknown_scope,
        capability_manifest_ref=None,
    )

    with _fence_leased_execution(store, job=job):
        admission = store.current_execution_job_admission()

    assert admission.scope.status == "not_established"
    assert admission.scope.tenant_id is None
    assert admission.scope.actor_authenticated is False


def test_control_job_execution_admission_rejects_malformed_scope_and_row_mismatch(
    tmp_path: Path,
) -> None:
    malformed_store = _make_store(tmp_path / "malformed")
    malformed_scope = _job_execution_scope()
    malformed_scope["actor_authenticated"] = False
    malformed_job = _create_execution_admission_job(
        malformed_store,
        execution_scope=malformed_scope,
    )
    with (
        _fence_leased_execution(malformed_store, job=malformed_job),
        pytest.raises(
            ControlJobExecutionAdmissionError,
            match="control_job_execution_scope_incomplete",
        ),
    ):
        malformed_store.current_execution_job_admission()

    mismatch_store = _make_store(tmp_path / "mismatch")
    mismatched_event = _job_creation_event(execution_scope=_job_execution_scope())
    mismatched_event["job_id"] = "another-job"
    mismatch_job = mismatch_store.create_job(
        job_id="job_execution_admission",
        kind="workflow_run",
        run_id="run_execution_admission",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={"candidate": True},
        capability_manifest_ref="sha256:manifest-admission",
        payload_ref="sha256:payload-b",
        submitted_by="denis",
        creation_event_payload=mismatched_event,
    )
    with (
        _fence_leased_execution(mismatch_store, job=mismatch_job),
        pytest.raises(
            ControlJobExecutionAdmissionError,
            match="control_job_created_stable_field_mismatch",
        ),
    ):
        mismatch_store.current_execution_job_admission()


def test_control_job_execution_admission_requires_exactly_one_creation_event(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    store.append_event(
        job_id=job.job_id,
        event_type="job_created",
        payload=_job_creation_event(execution_scope=_job_execution_scope()),
    )
    with (
        _fence_leased_execution(store, job=job),
        pytest.raises(
            ControlJobExecutionAdmissionError,
            match="control_job_created_event_unavailable",
        ),
    ):
        store.current_execution_job_admission()


def test_control_job_execution_admission_rejects_bool_int_outbox_scope_drift(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    outbox = store.get_job_created_outbox_event(job.job_id)
    assert outbox is not None
    outbox_payload = outbox.payload
    execution_scope = outbox_payload["execution_scope"]
    assert isinstance(execution_scope, dict)
    execution_scope["actor_authenticated"] = 1
    store._execute(
        "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
        (json.dumps(outbox_payload, sort_keys=True), outbox.event_id),
    )

    with (
        _fence_leased_execution(store, job=job),
        pytest.raises(
            ControlJobExecutionAdmissionError,
            match="control_job_created_event_outbox_mismatch",
        ),
    ):
        store.current_execution_job_admission()


def test_control_job_execution_admission_rejects_nested_bool_int_outbox_drift(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    outbox = store.get_job_created_outbox_event(job.job_id)
    assert outbox is not None
    outbox_payload = outbox.payload
    policy_flags = outbox_payload["policy_flags"]
    assert isinstance(policy_flags, dict)
    policy_flags["candidate"] = 1
    store._execute(
        "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
        (json.dumps(outbox_payload, sort_keys=True), outbox.event_id),
    )

    with (
        _fence_leased_execution(store, job=job),
        pytest.raises(
            ControlJobExecutionAdmissionError,
            match="control_job_created_event_outbox_mismatch",
        ),
    ):
        store.current_execution_job_admission()


def test_control_job_execution_admission_rejects_nested_bool_int_row_drift(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    event_payload = store.get_job_created_event_payload(job.job_id)
    policy_flags = event_payload["policy_flags"]
    assert isinstance(policy_flags, dict)
    policy_flags["candidate"] = 1
    serialized_event = json.dumps(event_payload, sort_keys=True)
    store._execute(
        "UPDATE control_job_events SET payload_json = ? WHERE job_id = ? AND event_type = ?",
        (serialized_event, job.job_id, "job_created"),
    )
    outbox = store.get_job_created_outbox_event(job.job_id)
    assert outbox is not None
    outbox_payload = outbox.payload
    outbox_policy_flags = outbox_payload["policy_flags"]
    assert isinstance(outbox_policy_flags, dict)
    outbox_policy_flags["candidate"] = 1
    store._execute(
        "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
        (json.dumps(outbox_payload, sort_keys=True), outbox.event_id),
    )

    with (
        _fence_leased_execution(store, job=job),
        pytest.raises(
            ControlJobExecutionAdmissionError,
            match="control_job_created_stable_field_mismatch",
        ),
    ):
        store.current_execution_job_admission()


def test_control_job_execution_admission_binds_actor_subject_to_submitter(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    scope = _job_execution_scope()
    scope["actor_subject"] = "different-actor"
    job = _create_execution_admission_job(store, execution_scope=scope)

    with (
        _fence_leased_execution(store, job=job),
        pytest.raises(
            ControlJobExecutionAdmissionError,
            match="control_job_execution_actor_subject_mismatch",
        ),
    ):
        store.current_execution_job_admission()


def test_control_job_execution_admission_ignores_json_object_key_order(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path)
    job = _create_execution_admission_job(
        store,
        execution_scope=_job_execution_scope(),
    )
    outbox = store.get_job_created_outbox_event(job.job_id)
    assert outbox is not None

    def reverse_object_key_order(value: object) -> object:
        if isinstance(value, dict):
            return {
                key: reverse_object_key_order(child)
                for key, child in reversed(tuple(value.items()))
            }
        if isinstance(value, list):
            return [reverse_object_key_order(child) for child in value]
        return value

    reordered = reverse_object_key_order(outbox.payload)
    assert isinstance(reordered, dict)
    store._execute(
        "UPDATE control_outbox_events SET payload_json = ? WHERE event_id = ?",
        (json.dumps(reordered), outbox.event_id),
    )

    with _fence_leased_execution(store, job=job):
        admission = store.current_execution_job_admission()

    assert admission.scope.status == "established"


def test_runtime_operation_intent_route_scope_is_stable_across_candidate_run_ids(tmp_path) -> None:
    """Route-scoped identity reuses one intent without fabricating a run binding."""
    store = _make_store(tmp_path)
    first_key = _operation_intent_key(
        run_id="candidate-run-one",
        intent_id="route-attempt",
    )
    first_key = RuntimeOperationIntentKey(
        purpose=first_key.purpose,
        tenant_id=first_key.tenant_id,
        cell_id=first_key.cell_id,
        actor_subject_sha256=first_key.actor_subject_sha256,
        run_id=first_key.run_id,
        intent_id=first_key.intent_id,
        body_sha256=first_key.body_sha256,
        scope_kind="route",
        scope_id="control.runs.nl",
    )
    owner = store.begin_runtime_operation_intent(first_key)
    assert owner.disposition == "owner"
    assert owner.record.run_id == "candidate-run-one"
    assert owner.record.scope_kind == "route"
    assert owner.record.scope_id == "control.runs.nl"

    retry_key = RuntimeOperationIntentKey(
        purpose=first_key.purpose,
        tenant_id=first_key.tenant_id,
        cell_id=first_key.cell_id,
        actor_subject_sha256=first_key.actor_subject_sha256,
        run_id="candidate-run-two",
        intent_id=first_key.intent_id,
        body_sha256=first_key.body_sha256,
        scope_kind="route",
        scope_id="control.runs.nl",
    )
    retry = store.begin_runtime_operation_intent(retry_key)
    assert retry.disposition == "pending"
    assert retry.record.run_id == "candidate-run-one"

    independent_route = RuntimeOperationIntentKey(
        purpose=first_key.purpose,
        tenant_id=first_key.tenant_id,
        cell_id=first_key.cell_id,
        actor_subject_sha256=first_key.actor_subject_sha256,
        run_id=first_key.run_id,
        intent_id=first_key.intent_id,
        body_sha256=first_key.body_sha256,
        scope_kind="route",
        scope_id="control.other-route",
    )
    assert store.begin_runtime_operation_intent(independent_route).disposition == "owner"


def _create_legacy_runtime_operation_table(
    path,
    *,
    include_unclassified: bool = False,
    include_nl_route: bool = False,
    duplicate_nl_route: bool = False,
) -> str:
    actor = hashlib.sha256(b"legacy-analyst").hexdigest()
    body = hashlib.sha256(b"legacy-body").hexdigest()
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE runtime_operation_intents (
                purpose TEXT NOT NULL, tenant_id TEXT NOT NULL, cell_id TEXT NOT NULL,
                actor_subject_sha256 TEXT NOT NULL, run_id TEXT NOT NULL, intent_id TEXT NOT NULL,
                body_sha256 TEXT NOT NULL, state TEXT NOT NULL, owner_token TEXT,
                result_ref_json TEXT, event_id TEXT UNIQUE, reason_code TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (purpose, tenant_id, cell_id, actor_subject_sha256, run_id, intent_id)
            )
            """
        )
        connection.execute(
            """INSERT INTO runtime_operation_intents VALUES
               ('run.predictive_calibration.v1','tenant-a','cell-a',?, 'legacy-run',
                'legacy-intent', ?, 'pending', 'legacy-owner', NULL, NULL, NULL,
                '2026-10-12T00:00:00+00:00','2026-10-12T00:00:00+00:00')""",
            (actor, body),
        )
        if include_unclassified:
            connection.execute(
                """INSERT INTO runtime_operation_intents VALUES
                   ('future.purpose.v1','tenant-a','cell-a',?, 'future-run',
                    'future-intent', ?, 'pending', 'future-owner', NULL, NULL, NULL,
                    '2026-10-12T00:00:00+00:00','2026-10-12T00:00:00+00:00')""",
                (actor, body),
            )
        if include_nl_route or duplicate_nl_route:
            connection.execute(
                """INSERT INTO runtime_operation_intents VALUES
                   ('control.nl_pre_admission.v1','tenant-a','cell-a',?, 'candidate-one',
                    'legacy-route-intent', ?, 'pending', 'legacy-route-owner', NULL, NULL, NULL,
                    '2026-10-12T00:00:00+00:00','2026-10-12T00:00:00+00:00')""",
                (actor, body),
            )
        if duplicate_nl_route:
            connection.execute(
                """INSERT INTO runtime_operation_intents VALUES
                   ('control.nl_pre_admission.v1','tenant-a','cell-a',?, 'candidate-two',
                    'legacy-route-intent', ?, 'pending', 'duplicate-route-owner', NULL, NULL, NULL,
                    '2026-10-12T00:00:01+00:00','2026-10-12T00:00:01+00:00')""",
                (actor, body),
            )
    return actor


def test_runtime_operation_intent_migration_backfills_only_legacy_forecast_rows_and_reopens(
    tmp_path,
) -> None:
    sqlite_path = tmp_path / "legacy-forecast-intents.sqlite3"
    actor = _create_legacy_runtime_operation_table(sqlite_path)
    migrated = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    key = RuntimeOperationIntentKey(
        purpose="run.predictive_calibration.v1",
        tenant_id="tenant-a",
        cell_id="cell-a",
        actor_subject_sha256=actor,
        run_id="legacy-run",
        intent_id="legacy-intent",
        body_sha256=hashlib.sha256(b"legacy-body").hexdigest(),
    )
    snapshot = migrated.get_runtime_operation_intent(key)
    assert snapshot.status == "pending"
    assert snapshot.record is not None
    assert snapshot.record.scope_kind == "run"
    assert snapshot.record.scope_id == "legacy-run"

    reopened = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    assert reopened.get_runtime_operation_intent(key) == snapshot
    with sqlite3.connect(sqlite_path) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(runtime_operation_intents)")
        }
        assert {"scope_kind", "scope_id"}.issubset(columns)
        primary_key = tuple(
            str(row[1])
            for row in sorted(
                (
                    row
                    for row in connection.execute("PRAGMA table_info(runtime_operation_intents)")
                    if int(row[5])
                ),
                key=lambda row: int(row[5]),
            )
        )
        assert primary_key == (
            "purpose",
            "tenant_id",
            "cell_id",
            "actor_subject_sha256",
            "scope_kind",
            "scope_id",
            "intent_id",
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_runtime_operation_intents_scope_identity'"
            ).fetchone()[0]
            == 0
        )


def test_runtime_operation_intent_migration_rekeys_known_route_and_preserves_run_provenance(
    tmp_path,
) -> None:
    sqlite_path = tmp_path / "legacy-mixed-operation-intents.sqlite3"
    actor = _create_legacy_runtime_operation_table(sqlite_path, include_nl_route=True)
    store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    route_key = RuntimeOperationIntentKey(
        purpose="control.nl_pre_admission.v1",
        tenant_id="tenant-a",
        cell_id="cell-a",
        actor_subject_sha256=actor,
        run_id="candidate-one",
        intent_id="legacy-route-intent",
        body_sha256=hashlib.sha256(b"legacy-body").hexdigest(),
        scope_kind="route",
        scope_id="control.runs.nl",
    )
    snapshot = store.get_runtime_operation_intent(route_key)
    assert snapshot.status == "pending"
    assert snapshot.record is not None
    assert snapshot.record.run_id == "candidate-one"
    assert snapshot.record.scope_kind == "route"
    assert snapshot.record.scope_id == "control.runs.nl"
    reopened = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    assert reopened.get_runtime_operation_intent(route_key) == snapshot
    with sqlite3.connect(sqlite_path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM runtime_operation_intents").fetchone()[0] == 2
        )
        primary_key = tuple(
            str(row[1])
            for row in sorted(
                (
                    row
                    for row in connection.execute("PRAGMA table_info(runtime_operation_intents)")
                    if int(row[5])
                ),
                key=lambda row: int(row[5]),
            )
        )
        assert primary_key[-3:] == ("scope_kind", "scope_id", "intent_id")


def test_runtime_operation_intent_route_rekey_fails_closed_and_rolls_back_duplicates(
    tmp_path,
) -> None:
    sqlite_path = tmp_path / "duplicate-route-operation-intents.sqlite3"
    _create_legacy_runtime_operation_table(sqlite_path, duplicate_nl_route=True)
    with pytest.raises(sqlite3.IntegrityError):
        ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    with sqlite3.connect(sqlite_path) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(runtime_operation_intents)")
        }
        assert "scope_kind" not in columns
        assert "scope_id" not in columns
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM runtime_operation_intents "
                "WHERE purpose = 'control.nl_pre_admission.v1'"
            ).fetchone()[0]
            == 2
        )


def test_runtime_operation_intent_scope_migration_rolls_back_unclassified_rows(tmp_path) -> None:
    sqlite_path = tmp_path / "unclassified-operation-scope.sqlite3"
    _create_legacy_runtime_operation_table(sqlite_path, include_unclassified=True)
    with pytest.raises(RuntimeError, match="unclassified_rows"):
        ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)

    with sqlite3.connect(sqlite_path) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(runtime_operation_intents)")
        }
        assert "scope_kind" not in columns
        assert "scope_id" not in columns
        rows = connection.execute(
            "SELECT purpose, run_id FROM runtime_operation_intents ORDER BY purpose"
        ).fetchall()
        assert rows == [
            ("future.purpose.v1", "future-run"),
            ("run.predictive_calibration.v1", "legacy-run"),
        ]


def test_pre_admission_profile_transitions_require_the_declared_producer_basis(tmp_path) -> None:
    """Default dev can admit without a fabricated event; serious profiles need settled refs."""
    store = ControlPlaneStore(
        backend="sqlite", sqlite_path=tmp_path / "pre-admission-states.sqlite3"
    )

    def start(profile: str, key: str) -> str:
        tenant_id, cell_id, actor_subject = "tenant-state", "cell-state", "actor-state"
        key_digest = hashlib.sha256(key.encode()).hexdigest()
        attempt_id = hashlib.sha256(
            f"control.nl_pre_admission.v1\0control.runs.nl\0{tenant_id}\0{cell_id}\0{actor_subject}\0{key_digest}".encode()
        ).hexdigest()[:32]
        intent = {
            "schema_version": "polisyos.runtime.control_pre_admission_intent.v1",
            "request_content_sha256": "sha256:" + "a" * 64,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "actor_subject": actor_subject,
            "effective_execution_profile": profile,
            "authorization_permission": "runs.launch",
            "authorization_resource_sha256": "sha256:" + "e" * 64,
        }
        store.start_pre_admission_attempt(
            attempt_id=attempt_id,
            request_id=f"request-{key}",
            run_id=f"run-{key}",
            candidate_job_id=f"job-{key}",
            effective_execution_profile=profile,
            intent_binding=intent,
            producer_run_binding=None,
            idempotency_key_sha256=key_digest,
        )
        return attempt_id

    dev_attempt = start("dev", "dev-key")
    dev = store.observe_pre_admission_attempt(
        attempt_id=dev_attempt,
        event_type="admitted",
        job_id="job-dev-key",
    )
    assert [event.event_type for event in dev.history] == ["started", "admitted"]
    assert dev.producer_event_observation == "not_applicable"
    assert dev.shared_owner.status == "completed"

    direct_dev_attempt = start("dev", "dev-fabricated-events")
    with pytest.raises(ValueError, match="control_pre_admission_direct_admission_unproven"):
        store.observe_pre_admission_attempt(
            attempt_id=direct_dev_attempt,
            event_type="admitted",
            job_id="job-dev-fabricated-events",
            producer_event_ids=("invented-event",),
            producer_event_observation="not_applicable",
        )
    assert store.get_pre_admission_attempt(direct_dev_attempt).status == "started"

    no_call_attempt = start("research", "research-no-call-key")
    no_call_refusal = store.observe_pre_admission_attempt(
        attempt_id=no_call_attempt,
        event_type="refused",
        producer_event_observation="no_call",
        producer_no_call_reason="provider_preflight_not_started",
        failure_code="provider_preflight_not_started",
    )
    assert no_call_refusal.status == "refused"
    assert no_call_refusal.producer_event_observation == "no_call"
    assert no_call_refusal.producer_no_call_reason == "provider_preflight_not_started"
    assert (
        store.get_pre_admission_attempt(no_call_attempt).producer_no_call_reason
        == "provider_preflight_not_started"
    )
    assert (
        store.get_pre_admission_attempt(no_call_attempt).history[-1].producer_no_call_reason
        == "provider_preflight_not_started"
    )
    assert no_call_refusal.shared_owner.status == "refused"
    assert no_call_refusal.shared_owner.reason_code == "provider_preflight_not_started"

    missing_reason_attempt = start("research", "research-missing-no-call-reason-key")
    with pytest.raises(ValueError, match="no_call_reason_invalid"):
        store.observe_pre_admission_attempt(
            attempt_id=missing_reason_attempt,
            event_type="refused",
            producer_event_observation="no_call",
            failure_code="provider_preflight_not_started",
        )
    assert store.get_pre_admission_attempt(missing_reason_attempt).status == "started"

    mismatched_reason_attempt = start("research", "research-mismatch-no-call-reason-key")
    with pytest.raises(ValueError, match="no_call_reason_failure_code_mismatch"):
        store.observe_pre_admission_attempt(
            attempt_id=mismatched_reason_attempt,
            event_type="refused",
            producer_event_observation="no_call",
            producer_no_call_reason="producer_run_binding_not_established",
            failure_code="provider_preflight_not_started",
        )
    assert store.get_pre_admission_attempt(mismatched_reason_attempt).status == "started"

    binding_refusal_attempt = start("research", "research-binding-refusal-key")
    binding_refusal = store.observe_pre_admission_attempt(
        attempt_id=binding_refusal_attempt,
        event_type="refused",
        producer_event_observation="no_call",
        producer_no_call_reason="producer_run_binding_not_established",
        failure_code="producer_run_binding_not_established",
    )
    assert binding_refusal.shared_owner.reason_code == "producer_run_binding_not_established"

    untrusted_no_call_attempt = start("research", "research-untrusted-no-call-key")
    with pytest.raises(ValueError, match="no_call_reason_invalid"):
        store.observe_pre_admission_attempt(
            attempt_id=untrusted_no_call_attempt,
            event_type="refused",
            producer_event_observation="no_call",
            producer_no_call_reason="preflight_failed",
            failure_code="preflight_failed",
        )
    assert store.get_pre_admission_attempt(untrusted_no_call_attempt).status == "started"

    unresolved_attempt = start("research", "research-unknown-ledger-key")
    unresolved = store.observe_pre_admission_attempt(
        attempt_id=unresolved_attempt,
        event_type="failed",
        producer_event_observation="unavailable",
        failure_code="provider_preflight_settlement_unavailable",
    )
    assert unresolved.status == "failed"
    assert unresolved.shared_owner.status == "recovery_required"
    assert unresolved.producer_event_observation == "unavailable"

    started_again = start("research", "research-false-no-call-key")
    with pytest.raises(ValueError, match="no_call_basis_invalid"):
        store.observe_pre_admission_attempt(
            attempt_id=started_again,
            event_type="failed",
            producer_event_observation="no_call",
            producer_no_call_reason="provider_preflight_not_started",
            failure_code="provider_preflight_not_started",
        )

    research_attempt = start("research", "research-key")
    with pytest.raises(ValueError, match="transition_invalid"):
        store.observe_pre_admission_attempt(
            attempt_id=research_attempt,
            event_type="admitted",
            job_id="job-research-key",
        )
    with pytest.raises(ValueError, match="terminal_requires_settlement"):
        store.observe_pre_admission_attempt(
            attempt_id=research_attempt,
            event_type="failed",
            producer_event_ids=("producer-event-research",),
            producer_event_observation="complete",
            failure_code="preflight_failed",
        )
    assert store.get_pre_admission_attempt(research_attempt).status == "started"
    with pytest.raises(ValueError, match="settlement_evidence_incomplete"):
        store.observe_pre_admission_attempt(
            attempt_id=research_attempt,
            event_type="settled",
        )
    settled = store.observe_pre_admission_attempt(
        attempt_id=research_attempt,
        event_type="settled",
        producer_event_ids=("producer-event-research",),
        producer_event_observation="complete",
    )
    assert settled.status == "settled"
    admitted = store.observe_pre_admission_attempt(
        attempt_id=research_attempt,
        event_type="admitted",
        job_id="job-research-key",
    )
    assert [event.event_type for event in admitted.history] == ["started", "settled", "admitted"]
    assert admitted.producer_event_ids == ("producer-event-research",)
    assert admitted.shared_owner.status == "completed"
    with pytest.raises(ValueError, match="transition_invalid"):
        store.observe_pre_admission_attempt(
            attempt_id=research_attempt,
            event_type="failed",
            failure_code="late_failure",
        )


@pytest.mark.parametrize(
    ("corruption", "expected_error"),
    [
        ("aggregate_refs_json_null", "aggregate producer refs are malformed"),
        ("aggregate_observation_json_null", "pre-admission aggregate observation is invalid"),
        ("aggregate_observation_unknown", "aggregate observation is invalid"),
        ("intent_binding_json_null", "request binding is malformed"),
        ("producer_binding_empty", "producer binding is malformed"),
        ("owner_token_null", "lost its shared owner token"),
        ("event_payload_empty", "event payload shape is malformed"),
        ("event_payload_attempt_mismatch", "event payload identity diverged"),
        ("event_payload_refs_null", "event payload evidence is malformed"),
        ("event_payload_unexpected_no_call_reason", "event call-state evidence is malformed"),
        ("event_payload_unknown_call_state", "event call-state evidence is malformed"),
    ],
)
def test_pre_admission_recovery_rejects_malformed_persisted_evidence(
    tmp_path, corruption: str, expected_error: str
) -> None:
    """Malformed persisted evidence is rejected by consumer readback, never defaulted."""
    sqlite_path = tmp_path / f"pre-admission-corrupt-{corruption}.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    tenant_id, cell_id, actor_subject = "tenant-corrupt", "cell-corrupt", "actor-corrupt"
    key_digest = hashlib.sha256(corruption.encode()).hexdigest()
    attempt_id = hashlib.sha256(
        f"control.nl_pre_admission.v1\0control.runs.nl\0{tenant_id}\0{cell_id}\0{actor_subject}\0{key_digest}".encode()
    ).hexdigest()[:32]
    intent = {
        "schema_version": "polisyos.runtime.control_pre_admission_intent.v1",
        "request_content_sha256": "sha256:" + "d" * 64,
        "tenant_id": tenant_id,
        "cell_id": cell_id,
        "actor_subject": actor_subject,
        "effective_execution_profile": "dev",
        "authorization_permission": "runs.launch",
        "authorization_resource_sha256": "sha256:" + "e" * 64,
    }
    store.start_pre_admission_attempt(
        attempt_id=attempt_id,
        request_id="request-corrupt",
        run_id="run-corrupt",
        candidate_job_id="job-corrupt",
        effective_execution_profile="dev",
        intent_binding=intent,
        producer_run_binding=None,
        idempotency_key_sha256=key_digest,
    )
    with sqlite3.connect(sqlite_path) as connection:
        if corruption == "aggregate_observation_unknown":
            connection.execute(
                "UPDATE control_pre_admission_attempts SET producer_event_observation = 'future_state' WHERE attempt_id = ?",
                (attempt_id,),
            )
        elif corruption == "aggregate_refs_json_null":
            connection.execute(
                "UPDATE control_pre_admission_attempts SET producer_event_ids_json = 'null' WHERE attempt_id = ?",
                (attempt_id,),
            )
        elif corruption == "aggregate_observation_json_null":
            connection.execute(
                "UPDATE control_pre_admission_attempts SET producer_event_observation = 'null' WHERE attempt_id = ?",
                (attempt_id,),
            )
        elif corruption == "intent_binding_json_null":
            connection.execute(
                "UPDATE control_pre_admission_attempts SET intent_binding_json = 'null' WHERE attempt_id = ?",
                (attempt_id,),
            )
        elif corruption == "producer_binding_empty":
            connection.execute(
                "UPDATE control_pre_admission_attempts SET producer_run_binding_json = '' WHERE attempt_id = ?",
                (attempt_id,),
            )
        elif corruption == "owner_token_null":
            connection.execute(
                "UPDATE control_pre_admission_attempts SET owner_token = NULL WHERE attempt_id = ?",
                (attempt_id,),
            )
        else:
            row = connection.execute(
                "SELECT payload_json FROM control_pre_admission_attempt_events WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            payload = json.loads(row[0])
            if corruption == "event_payload_empty":
                payload = {}
            elif corruption == "event_payload_unexpected_no_call_reason":
                payload["producer_no_call_reason"] = "provider_preflight_not_started"
            elif corruption == "event_payload_unknown_call_state":
                payload["producer_event_observation"] = "future_state"
            elif corruption == "event_payload_attempt_mismatch":
                payload["attempt_id"] = "f" * 32
            else:
                payload["producer_event_ids"] = None
            connection.execute(
                "UPDATE control_pre_admission_attempt_events SET payload_json = ? WHERE attempt_id = ?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), attempt_id),
            )
    if corruption == "aggregate_observation_json_null":
        # JSON null is supplied malformed evidence, distinct from a SQL NULL/absence.
        with sqlite3.connect(sqlite_path) as connection:
            assert connection.execute(
                "SELECT producer_event_observation FROM control_pre_admission_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone() == ("null",)
    with pytest.raises(RuntimeError, match=expected_error) as readback_error:
        ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path).get_pre_admission_attempt(
            attempt_id
        )
    if corruption == "aggregate_observation_json_null":
        assert isinstance(readback_error.value.__cause__, ValueError)
        assert str(readback_error.value.__cause__) == "control_pre_admission_observation_invalid"


@pytest.mark.parametrize(
    ("invalid_field", "invalid_value"),
    [("authorization_permission", "future.permission"), ("authorization_resource_sha256", None)],
)
def test_pre_admission_claim_refuses_malformed_authority_basis_before_owner_creation(
    tmp_path, invalid_field: str, invalid_value: str | None
) -> None:
    """A malformed caller permission basis is not replaced with an absent/default claim."""
    sqlite_path = tmp_path / f"pre-admission-auth-{invalid_field}.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    tenant_id, cell_id, actor_subject = "tenant-auth", "cell-auth", "actor-auth"
    key_digest = hashlib.sha256(invalid_field.encode()).hexdigest()
    attempt_id = hashlib.sha256(
        f"control.nl_pre_admission.v1\0control.runs.nl\0{tenant_id}\0{cell_id}\0{actor_subject}\0{key_digest}".encode()
    ).hexdigest()[:32]
    intent = {
        "schema_version": "polisyos.runtime.control_pre_admission_intent.v1",
        "request_content_sha256": "sha256:" + "b" * 64,
        "tenant_id": tenant_id,
        "cell_id": cell_id,
        "actor_subject": actor_subject,
        "effective_execution_profile": "dev",
        "authorization_permission": "runs.launch",
        "authorization_resource_sha256": "sha256:" + "c" * 64,
    }
    intent[invalid_field] = invalid_value
    with pytest.raises(ValueError, match="authorization_basis_invalid"):
        store.start_pre_admission_attempt(
            attempt_id=attempt_id,
            request_id="request-auth",
            run_id="run-auth",
            candidate_job_id="job-auth",
            effective_execution_profile="dev",
            intent_binding=intent,
            producer_run_binding=None,
            idempotency_key_sha256=key_digest,
        )
    with sqlite3.connect(sqlite_path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM runtime_operation_intents").fetchone()[0] == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM control_pre_admission_attempts").fetchone()[0]
            == 0
        )


def test_pre_admission_recovery_requires_the_shared_owner_result_to_join_its_job(tmp_path) -> None:
    """A completed status marker cannot stand in for its exact durable owner result."""
    sqlite_path = tmp_path / "pre-admission-owner-result.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    tenant_id, cell_id, actor_subject = "tenant-result", "cell-result", "actor-result"
    key_digest = hashlib.sha256(b"owner-result-key").hexdigest()
    attempt_id = hashlib.sha256(
        f"control.nl_pre_admission.v1\0control.runs.nl\0{tenant_id}\0{cell_id}\0{actor_subject}\0{key_digest}".encode()
    ).hexdigest()[:32]
    intent = {
        "schema_version": "polisyos.runtime.control_pre_admission_intent.v1",
        "request_content_sha256": "sha256:" + "f" * 64,
        "tenant_id": tenant_id,
        "cell_id": cell_id,
        "actor_subject": actor_subject,
        "effective_execution_profile": "dev",
        "authorization_permission": "runs.launch",
        "authorization_resource_sha256": "sha256:" + "e" * 64,
    }
    store.start_pre_admission_attempt(
        attempt_id=attempt_id,
        request_id="request-result",
        run_id="run-result",
        candidate_job_id="job-result",
        effective_execution_profile="dev",
        intent_binding=intent,
        producer_run_binding=None,
        idempotency_key_sha256=key_digest,
    )
    store.observe_pre_admission_attempt(
        attempt_id=attempt_id,
        event_type="admitted",
        job_id="job-result",
    )
    with sqlite3.connect(sqlite_path) as connection:
        connection.execute(
            "UPDATE runtime_operation_intents SET result_ref_json = ? WHERE intent_id = ?",
            (
                json.dumps(
                    {"attempt_id": attempt_id, "run_id": "run-result", "job_id": "other-job"},
                    sort_keys=True,
                ),
                attempt_id,
            ),
        )
    with pytest.raises(RuntimeError, match="does not bind the admitted attempt"):
        ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path).get_pre_admission_attempt(
            attempt_id
        )


def test_pre_admission_recovery_rejects_tampered_request_content_basis(tmp_path) -> None:
    """A valid status marker cannot survive divergence from its immutable owner body."""
    sqlite_path = tmp_path / "pre-admission-binding.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    tenant_id, cell_id, actor_subject = "tenant-bind", "cell-bind", "actor-bind"
    key_digest = hashlib.sha256(b"bound-key").hexdigest()
    attempt_id = hashlib.sha256(
        f"control.nl_pre_admission.v1\0control.runs.nl\0{tenant_id}\0{cell_id}\0{actor_subject}\0{key_digest}".encode()
    ).hexdigest()[:32]
    intent = {
        "schema_version": "polisyos.runtime.control_pre_admission_intent.v1",
        "request_content_sha256": "sha256:" + "b" * 64,
        "tenant_id": tenant_id,
        "cell_id": cell_id,
        "actor_subject": actor_subject,
        "effective_execution_profile": "dev",
        "authorization_permission": "runs.launch",
        "authorization_resource_sha256": "sha256:" + "e" * 64,
    }
    store.start_pre_admission_attempt(
        attempt_id=attempt_id,
        request_id="request-bound",
        run_id="run-bound",
        candidate_job_id="job-bound",
        effective_execution_profile="dev",
        intent_binding=intent,
        producer_run_binding=None,
        idempotency_key_sha256=key_digest,
    )
    with sqlite3.connect(sqlite_path) as connection:
        altered = {**intent, "request_content_sha256": "sha256:" + "c" * 64}
        connection.execute(
            "UPDATE control_pre_admission_attempts SET intent_binding_json = ? WHERE attempt_id = ?",
            (json.dumps(altered, sort_keys=True, separators=(",", ":")), attempt_id),
        )
    with pytest.raises(RuntimeError, match="request binding is malformed"):
        ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path).get_pre_admission_attempt(
            attempt_id
        )


def test_pre_admission_occupied_owner_cannot_report_no_attempt_without_projection(
    tmp_path,
) -> None:
    """An isolated orphaned owner row retains the slot even if its projection is absent."""
    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "orphaned-owner.sqlite3")
    scope = {
        "tenant_id": "tenant-scope",
        "cell_id": "cell-scope",
        "actor_subject": "actor-scope",
    }
    key_digest = hashlib.sha256(b"old-occupied-idempotency-key").hexdigest()
    assert store.pre_admission_slot_is_unclaimed(**scope, key_digest=key_digest)
    attempt_id = hashlib.sha256(
        (
            "control.nl_pre_admission.v1\0control.runs.nl\0"
            f"{scope['tenant_id']}\0{scope['cell_id']}\0{scope['actor_subject']}\0{key_digest}"
        ).encode()
    ).hexdigest()[:32]
    owner = store.begin_runtime_operation_intent(
        RuntimeOperationIntentKey(
            purpose="control.nl_pre_admission.v1",
            tenant_id=scope["tenant_id"],
            cell_id=scope["cell_id"],
            actor_subject_sha256=hashlib.sha256(scope["actor_subject"].encode()).hexdigest(),
            run_id="run-orphaned-pre-admission",
            intent_id=attempt_id,
            body_sha256=hashlib.sha256(b"retained owner only").hexdigest(),
            scope_kind="route",
            scope_id="control.runs.nl",
        )
    )
    assert owner.disposition == "owner"
    assert store.get_pre_admission_attempt(attempt_id) is None
    assert not store.pre_admission_slot_is_unclaimed(**scope, key_digest=key_digest)


def test_pre_admission_route_claim_shares_the_generic_owner_across_store_instances(
    tmp_path,
) -> None:
    """The typed R3 projection and shared route claim survive reopen without a second key index."""
    sqlite_path = tmp_path / "pre-admission-shared-owner.sqlite3"
    first_store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    second_store = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    tenant_id = "tenant-b"
    cell_id = "cell-b"
    actor_subject = "denis"

    def producer_binding_for(*, run_id: str, control_job_id: str) -> dict[str, Any]:
        """Build a canonical binding without asserting issuer or billing authority."""
        return BudgetLedgerProducerRunBinding(
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_id="research",
            control_job_id=control_job_id,
        ).model_dump(mode="json")

    binding = producer_binding_for(run_id="route-run-first", control_job_id="route-job-first")

    def intent_for(request_text: str) -> dict[str, str]:
        """Build the route's canonical caller binding without asserting issuer authority."""
        request = NaturalLanguageRunRequest(
            request=request_text,
            llm_models=["unit-test-model"],
        )
        request_body_bytes = _nl_request_body_bytes(request)
        request_snapshot = {
            "schema_version": _nl_request_snapshot_schema(request),
            "digest_profile": _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
            "request": request.model_dump(mode="json"),
            "normalized_llm_models": ["unit-test-model"],
        }
        body_sha256 = "sha256:" + hashlib.sha256(request_body_bytes).hexdigest()
        query_sha256 = "sha256:" + hashlib.sha256(b"").hexdigest()
        resource_sha256 = _digest_payload(
            {
                "binding_version": "runtime.authorization.resource.v1",
                "permission": RuntimePermission.RUNS_LAUNCH.value,
                "resource_kind": "runtime.run_collection.nl",
                "authority": BindingAuthority.TENANT_COLLECTION.value,
                "tenant_id": tenant_id,
                "body_sha256": body_sha256,
                "query_sha256": query_sha256,
                "selectors": (("tenant_id", _canonical_json(tenant_id)),),
                "resolved_context_sha256": None,
            }
        )
        return {
            "schema_version": "polisyos.runtime.control_pre_admission_intent.v1",
            "request_content_sha256": _nl_request_snapshot_content_hash(request_snapshot),
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "actor_subject": actor_subject,
            "effective_execution_profile": "research",
            "authorization_permission": RuntimePermission.RUNS_LAUNCH.value,
            "authorization_resource_sha256": resource_sha256,
        }

    # This is a deterministic store-contract fixture; it is not an external permission receipt.
    intent = intent_for("shared route owner fixture")
    key_digest = hashlib.sha256(b"shared-route-key").hexdigest()
    attempt_id = hashlib.sha256(
        f"control.nl_pre_admission.v1\0control.runs.nl\0{tenant_id}\0{cell_id}\0{actor_subject}\0{key_digest}".encode()
    ).hexdigest()[:32]
    first, created = first_store.start_pre_admission_attempt(
        attempt_id=attempt_id,
        request_id="request-first",
        run_id=binding["run_id"],
        candidate_job_id=binding["control_job_id"],
        effective_execution_profile="research",
        intent_binding=intent,
        producer_run_binding=binding,
        idempotency_key_sha256=key_digest,
    )
    assert created is True
    assert first.status == "started"
    operation_key = RuntimeOperationIntentKey(
        purpose="control.nl_pre_admission.v1",
        tenant_id=tenant_id,
        cell_id=cell_id,
        actor_subject_sha256=hashlib.sha256(actor_subject.encode()).hexdigest(),
        run_id=binding["run_id"],
        intent_id=attempt_id,
        body_sha256=hashlib.sha256(
            json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        scope_kind="route",
        scope_id="control.runs.nl",
    )
    shared = second_store.get_runtime_operation_intent(operation_key)
    assert shared.status == "pending"
    assert shared.record is not None and shared.record.run_id == binding["run_id"]

    retry_binding = producer_binding_for(run_id="route-run-retry", control_job_id="route-job-retry")
    replay, replay_created = second_store.start_pre_admission_attempt(
        attempt_id=attempt_id,
        request_id="request-retry",
        run_id=retry_binding["run_id"],
        candidate_job_id=retry_binding["control_job_id"],
        effective_execution_profile="research",
        intent_binding=intent,
        producer_run_binding=retry_binding,
        idempotency_key_sha256=key_digest,
    )
    assert replay_created is False
    assert replay.attempt_id == first.attempt_id
    assert replay.run_id == "route-run-first"

    with pytest.raises(ControlPreAdmissionIdempotencyConflictError) as conflict:
        first_store.start_pre_admission_attempt(
            attempt_id=attempt_id,
            request_id="request-changed-body",
            run_id="route-run-changed",
            candidate_job_id="route-job-changed",
            effective_execution_profile="research",
            intent_binding=intent_for("changed shared route owner fixture"),
            producer_run_binding=producer_binding_for(
                run_id="route-run-changed", control_job_id="route-job-changed"
            ),
            idempotency_key_sha256=key_digest,
        )
    assert conflict.value.attempt_id == attempt_id
    assert first_store.get_runtime_operation_intent(operation_key).status == "pending"

    with sqlite3.connect(sqlite_path) as connection:
        primary_key = tuple(
            str(row[1])
            for row in sorted(
                (
                    row
                    for row in connection.execute("PRAGMA table_info(runtime_operation_intents)")
                    if int(row[5])
                ),
                key=lambda row: int(row[5]),
            )
        )
        assert primary_key == (
            "purpose",
            "tenant_id",
            "cell_id",
            "actor_subject_sha256",
            "scope_kind",
            "scope_id",
            "intent_id",
        )
        indexes = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert "idx_runtime_operation_intents_run_state" in indexes
        assert "idx_runtime_operation_intents_scope_identity" not in indexes
        assert "idx_control_pre_admission_idempotency_scope" not in indexes

    reopened = ControlPlaneStore(backend="sqlite", sqlite_path=sqlite_path)
    fresh = reopened.get_pre_admission_attempt(attempt_id)
    assert fresh is not None and fresh.status == "started"
    assert reopened.get_runtime_operation_intent(operation_key).status == "pending"


def test_graph_projection_completion_binds_candidate_to_verified_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The atomic completion cannot attach a receipt to a different candidate."""
    import sys
    from types import SimpleNamespace

    from polisyos.core.artifacts.ids import ArtifactID
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.contracts.runtime import (
        GraphMethodExecutionSelection,
        MethodMetricProjectionSelection,
    )

    def selected_ref(kind: str, artifact_char: str, profile_char: str) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=ArtifactID.model_validate("sha256:" + artifact_char * 64),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256="sha256:" + profile_char * 64,
        )

    simulation_ref = selected_ref("foundry.simulation_result", "a", "1")
    bundle_ref = selected_ref("foundry.method_execution_bundle", "b", "2")
    binding_ref = selected_ref("foundry.method_metric_binding_set", "c", "3")
    state_ref = selected_ref("scientist.experiment_state", "d", "4")
    candidate_ref = selected_ref("scientist.policy_design.candidate", "e", "5")
    changed_candidate_ref = selected_ref("scientist.policy_design.candidate", "e", "6")
    vector_ref = selected_ref("scientist.policy_evaluation_vector", "f", "7")
    source_tuple = SimpleNamespace(
        job_id="job_execution_admission",
        run_id="run_execution_admission",
        attempt=1,
        method_result_ref=None,
        simulation_result_ref=simulation_ref,
        method_execution_bundle_ref=bundle_ref,
        method_metric_binding_set_ref=binding_ref,
    )
    admission = SimpleNamespace(
        source_tuple=source_tuple,
        source_candidate_ref=candidate_ref,
        vector_ref=vector_ref,
        verifier_revision="1.0",
        verifier_implementation_sha256="sha256:" + "8" * 64,
    )
    module_name = "polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics"
    monkeypatch.setitem(
        sys.modules,
        module_name,
        SimpleNamespace(
            is_verified_method_metric_projection_admission=lambda value: value is admission
        ),
    )

    def selection(source_candidate_ref: ArtifactRef) -> GraphMethodExecutionSelection:
        return GraphMethodExecutionSelection(
            job_id="job_execution_admission",
            run_id="run_execution_admission",
            attempt=1,
            method_result_ref=None,
            source_experiment_state_ref=state_ref,
            simulation_result_ref=simulation_ref,
            method_execution_bundle_ref=bundle_ref,
            method_metric_binding_set_ref=binding_ref,
            source_candidate_ref=source_candidate_ref,
            metric_verification_status="verified",
            method_metric_projection=MethodMetricProjectionSelection(
                vector_ref=vector_ref,
                verifier_revision="1.0",
                verifier_implementation_sha256="sha256:" + "8" * 64,
            ),
        )

    raw = _make_store(tmp_path)
    store = guard_runtime_control_store(raw)
    job = _create_execution_admission_job(raw, execution_scope=_job_execution_scope())
    with _fence_leased_execution(store, job=job):
        with pytest.raises(ValueError, match="method_metric_projection_source_tuple_mismatch"):
            store.complete_job(
                job_id=job.job_id,
                run_id=job.run_id,
                method_execution_selection=selection(changed_candidate_ref),
                method_metric_projection_admission=admission,
                expected_lease_owner="worker-execution-admission",
                expected_attempt=1,
            )
        still_running = store.get_job(job.job_id)
        assert still_running is not None
        assert still_running.state == "running"
        assert still_running.method_execution_selection is None

        store.complete_job(
            job_id=job.job_id,
            run_id=job.run_id,
            method_execution_selection=selection(candidate_ref),
            method_metric_projection_admission=admission,
            expected_lease_owner="worker-execution-admission",
            expected_attempt=1,
        )
        completed = store.get_job(job.job_id)
        assert completed is not None
        assert completed.state == "completed"
        assert completed.method_execution_selection is not None
        assert completed.method_execution_selection["source_candidate_ref"] == (
            candidate_ref.model_dump(mode="json")
        )
