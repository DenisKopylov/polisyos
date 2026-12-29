from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactOwnershipError
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    CanonInfo,
    InputRef,
    ProducerInfo,
    SchemaInfo,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts.decision_validity import (
    DecisionBasisSection,
    DecisionDependencyEvent,
    DecisionDependencyKind,
    DecisionDependencyRef,
    DecisionTriggerRecord,
    DecisionTriggerSpec,
    DecisionTriggerType,
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
    EpochTransitionVerificationReceipt,
    EpochValidityBatchTarget,
)
from polisyos.core.contracts.feedback import DecisionMonitoringContract
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.quality import semantic_epoch as semantic_epoch_runtime
from polisyos.runtime.quality.epoch_validity_cascade import (
    EpochDependencyDenominatorReceipt,
    EpochDependencyEdge,
    EpochDependencyGraph,
    EpochValidityTransitionArtifact,
    _canonical_bytes,
    _epoch_transition_artifact_write_options,
    _semantic_hash,
    build_epoch_validity_transition,
    resolve_owner_target_dispositions,
)
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalCorrection,
    InstitutionalEventScope,
    InstitutionalEvidenceEvent,
    InstitutionalExecution,
    InstitutionalHarmSignal,
    InstitutionalIntent,
    InstitutionalOutcome,
    InstitutionalWithdrawal,
    persist_institutional_evidence_event,
    read_institutional_event_intake,
)
from polisyos.scientist.validation.decision_validity import (
    DecisionValidityService,
    _CompletedHteValidityApplication,
    _DecisionDependencyIndex,
    _DecisionLineageState,
    _DecisionValidityStateStore,
    _epoch_batch_id,
    _load_baseline,
    _load_envelope,
)
from tests._helpers.institutional_event_intake import (
    EVENT_FIXTURE_START,
    InstitutionalIntakeFixture,
)


class _StoreWithRootProxy:
    def __init__(self, store: FileSystemCAS) -> None:
        self._store = store
        self.root = store.root

    def __getattr__(self, name: str):
        return getattr(self._store, name)


def _put_json(store: FileSystemCAS, payload, *, kind: str):
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )


def test_policy_dependency_requires_exact_profiled_policy_ref(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    options = PutOptions(
        kind="fixture.policy_spec",
        media_type="application/json",
        schema=SchemaInfo(name="fixture.policy_spec", version="1.0"),
    )
    policy_ref = store.put_json({"revision": "one"}, options, return_selected_profile=True)
    different_policy_ref = store.put_json(
        {"revision": "two"}, options, return_selected_profile=True
    )
    dependency = DecisionDependencyRef(
        kind=DecisionDependencyKind.POLICY_SPEC,
        key=f"policy_spec:{policy_ref.artifact_id}",
        artifact_id=str(policy_ref.artifact_id),
    )
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="lineage.policy_ref_fixture",
        policy_fingerprint="policy-fingerprint-fixture",
        policy_ref=policy_ref,
        normative_basis=DecisionBasisSection(dependencies=[dependency]),
    )
    assert envelope.dependency_keys() == [dependency.key]
    assert envelope.policy_ref == policy_ref

    mismatched_dependency = dependency.model_copy(
        update={"artifact_id": str(different_policy_ref.artifact_id)}
    )
    with pytest.raises(ValueError, match="policy_dependency_mismatch"):
        DecisionValidityEnvelope(
            decision_lineage_key="lineage.policy_ref_fixture",
            policy_fingerprint="policy-fingerprint-fixture",
            policy_ref=policy_ref,
            normative_basis=DecisionBasisSection(dependencies=[mismatched_dependency]),
        )


def _register_snapshot_packet(
    store: FileSystemCAS,
    service: DecisionValidityService,
    *,
    run_id: str,
    lineage_key: str,
    snapshot_ref: ArtifactRef,
) -> ArtifactRef:
    dependency_key = f"data_snapshot:{snapshot_ref.artifact_id}"
    dependency = DecisionDependencyRef(
        kind=DecisionDependencyKind.DATA_SNAPSHOT,
        key=dependency_key,
        artifact_id=str(snapshot_ref.artifact_id),
    )
    envelope = DecisionValidityEnvelope(
        decision_lineage_key=lineage_key,
        policy_fingerprint=f"policy:{lineage_key}",
        data_basis=DecisionBasisSection(dependencies=[dependency]),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=[dependency_key],
    )
    packet_ref = store.put_json(
        {
            "schema_version": "3.4",
            "run_id": run_id,
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        PutOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.DecisionPacket",
                version="3.4",
            ),
            inputs=[
                InputRef(
                    artifact_id=snapshot_ref.artifact_id,
                    role="input.data_snapshot_ref",
                    manifest_profile_sha256=snapshot_ref.manifest_profile_sha256,
                )
            ],
        ),
        return_selected_profile=True,
    )
    service.register_decision_packet(
        packet_ref=str(packet_ref.artifact_id),
        envelope=envelope,
        baseline=baseline,
        selected_packet_ref=packet_ref,
    )
    return packet_ref


def test_world_model_correction_invalidates_only_packets_bound_to_previous_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A corrected source reaches every dependent packet and preserves unrelated bases."""

    root = FileSystemCAS(tmp_path)
    tenant_id, cell_id = "tenant-world-correction", "cell-world-correction"
    store = root.for_tenant(tenant_id, cell_id)
    service = DecisionValidityService(store)
    snapshot_options = PutOptions(
        kind="fixture.data_snapshot",
        media_type="application/json",
        schema=SchemaInfo(name="fixture.data_snapshot", version="1.0"),
    )
    previous_snapshot_ref = store.put_json(
        {"revision": "previous"}, snapshot_options, return_selected_profile=True
    )
    alternate_profile_snapshot_ref = store.put_bytes(
        store.get_bytes(previous_snapshot_ref),
        PutOptions(
            kind="fixture.data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.data_snapshot", version="1.0"),
            producer=ProducerInfo(component="tests.correction.alternate_profile", version="1.0"),
        ),
        return_selected_profile=True,
    )
    assert alternate_profile_snapshot_ref.artifact_id == previous_snapshot_ref.artifact_id
    assert (
        alternate_profile_snapshot_ref.manifest_profile_sha256
        != previous_snapshot_ref.manifest_profile_sha256
    )
    corrected_snapshot_ref = store.put_json(
        {"revision": "corrected"}, snapshot_options, return_selected_profile=True
    )
    independent_snapshot_ref = store.put_json(
        {"revision": "independent"}, snapshot_options, return_selected_profile=True
    )

    dependent_packet_refs = (
        _register_snapshot_packet(
            store,
            service,
            run_id="dependent-one",
            lineage_key="lineage.dependent.one",
            snapshot_ref=previous_snapshot_ref,
        ),
        _register_snapshot_packet(
            store,
            service,
            run_id="dependent-two",
            lineage_key="lineage.dependent.two",
            snapshot_ref=previous_snapshot_ref,
        ),
    )
    alternate_profile_packet_ref = _register_snapshot_packet(
        store,
        service,
        run_id="alternate-profile",
        lineage_key="lineage.alternate.profile",
        snapshot_ref=alternate_profile_snapshot_ref,
    )
    independent_packet_ref = _register_snapshot_packet(
        store,
        service,
        run_id="independent",
        lineage_key="lineage.independent",
        snapshot_ref=independent_snapshot_ref,
    )
    historical_evaluation_refs: dict[str, str] = {}
    for ref in (*dependent_packet_refs, alternate_profile_packet_ref, independent_packet_ref):
        state = service._state.load_packet(str(ref.artifact_id))
        assert state is not None and state.evaluation_ref is not None
        historical_evaluation_refs[str(ref.artifact_id)] = state.evaluation_ref
        historical = service._load_evaluation(state.evaluation_ref)
        assert historical is not None
        assert historical.status is DecisionValidityStatus.ACTIVE

    event = DecisionDependencyEvent(
        event_id="world-correction.dependent-consumers",
        dedupe_key="world-correction.dependent-consumers",
        trigger_type=DecisionTriggerType.DATA_INVALIDATION,
        status=DecisionValidityStatus.STALE,
        reason="verified_world_model_correction_requires_revalidation",
        dependency_keys=[f"data_snapshot:{previous_snapshot_ref.artifact_id}"],
        source_ref=str(corrected_snapshot_ref.artifact_id),
        payload={
            "previous_snapshot_ref": previous_snapshot_ref.model_dump(mode="json"),
            "corrected_snapshot_ref": corrected_snapshot_ref.model_dump(mode="json"),
        },
    )

    dependency_key = f"data_snapshot:{previous_snapshot_ref.artifact_id}"
    owner_scope = service._state.artifact_owner_scope()
    dependency_index = service._state.load_dependency_index(
        dependency_key,
        owner_scope=owner_scope,
    )
    assert dependency_index is not None
    stale_packet_ref = "sha256:" + "f" * 64
    service._state.save_dependency(
        dependency_index.model_copy(
            update={"packet_refs": sorted([*dependency_index.packet_refs, stale_packet_ref])}
        ),
        owner_scope=owner_scope,
    )
    with pytest.raises(
        ValueError,
        match="world_model_correction_dependent_consumer_unestablished",
    ):
        service.record_world_model_correction_event(
            event=event,
            predecessor_packet_ref=dependent_packet_refs[0],
            previous_snapshot_ref=previous_snapshot_ref,
        )
    assert all(
        service.read_current_projection(str(ref.artifact_id)).status
        is DecisionValidityStatus.ACTIVE
        for ref in (*dependent_packet_refs, alternate_profile_packet_ref, independent_packet_ref)
    )
    service._state.save_dependency(dependency_index, owner_scope=owner_scope)

    # Stop after persisting the index entry but before updating any subscriber.
    def interrupt(**_kwargs: object) -> None:
        raise InterruptedError("stopped before first subscriber")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_apply_event_to_packet", interrupt)
        with pytest.raises(InterruptedError, match="stopped before first subscriber"):
            service.record_world_model_correction_event(
                event=event,
                predecessor_packet_ref=dependent_packet_refs[0],
                previous_snapshot_ref=previous_snapshot_ref,
            )
    service = DecisionValidityService(root.for_tenant(tenant_id, cell_id))
    for ref in dependent_packet_refs:
        pid = str(ref.artifact_id)
        assert service.read_current_projection(pid).status is DecisionValidityStatus.STALE
        assert service.ensure_evaluation(pid).status is DecisionValidityStatus.STALE
        assert service.ensure_evaluation(pid, force=True).status is DecisionValidityStatus.STALE
        pending = service._state.load_packet(pid)
        assert pending is not None and not pending.lifecycle_events
    assert service.read_current_projection(
        str(alternate_profile_packet_ref.artifact_id)
    ).is_current_for_use()
    assert service.read_current_projection(
        str(independent_packet_ref.artifact_id)
    ).is_current_for_use()

    evaluations = service.record_world_model_correction_event(
        event=event,
        predecessor_packet_ref=dependent_packet_refs[0],
        previous_snapshot_ref=previous_snapshot_ref,
    )
    assert {row.decision_packet_ref for row in evaluations} == {
        str(ref.artifact_id) for ref in dependent_packet_refs
    }
    assert all(row.status is DecisionValidityStatus.STALE for row in evaluations)

    fresh = DecisionValidityService(root.for_tenant(tenant_id, cell_id))
    assert all(
        fresh.read_current_projection(str(ref.artifact_id)).status is DecisionValidityStatus.STALE
        for ref in dependent_packet_refs
    )
    assert (
        fresh.read_current_projection(str(alternate_profile_packet_ref.artifact_id)).status
        is DecisionValidityStatus.ACTIVE
    )
    assert (
        fresh.read_current_projection(str(independent_packet_ref.artifact_id)).status
        is DecisionValidityStatus.ACTIVE
    )
    for ref in (*dependent_packet_refs, alternate_profile_packet_ref, independent_packet_ref):
        packet_ref = str(ref.artifact_id)
        historical = fresh._load_evaluation(historical_evaluation_refs[packet_ref])
        assert historical is not None
        assert historical.decision_packet_ref == packet_ref
        assert historical.status is DecisionValidityStatus.ACTIVE
    for ref in dependent_packet_refs:
        state = fresh._state.load_packet(str(ref.artifact_id))
        assert state is not None
        assert [row for row in state.lifecycle_events if row.event_id == event.event_id] == [event]

    replayed = fresh.record_world_model_correction_event(
        event=event,
        predecessor_packet_ref=dependent_packet_refs[0],
        previous_snapshot_ref=previous_snapshot_ref,
    )
    assert {row.decision_packet_ref for row in replayed} == {
        str(ref.artifact_id) for ref in dependent_packet_refs
    }
    for ref in dependent_packet_refs:
        state = fresh._state.load_packet(str(ref.artifact_id))
        assert state is not None
        assert [row for row in state.lifecycle_events if row.event_id == event.event_id] == [event]

    # Reopen the owner before a delayed worker registers. Its old basis must
    # never become active, even if the lineage already has a corrected head.
    service = DecisionValidityService(root.for_tenant(tenant_id, cell_id))
    current = _register_snapshot_packet(
        store,
        service,
        run_id="corrected",
        lineage_key="lineage.current",
        snapshot_ref=corrected_snapshot_ref,
    )
    late = _register_snapshot_packet(
        store,
        service,
        run_id="late",
        lineage_key="lineage.current",
        snapshot_ref=previous_snapshot_ref,
    )
    assert service.is_current_selected_packet(current)
    assert not service.is_current_selected_packet(late)
    late_id = str(late.artifact_id)
    projected = service.read_current_projection(late_id)
    assert projected.status is DecisionValidityStatus.STALE
    assert not projected.is_current_for_use()
    assert projected.supersedes_decision_ref is None
    assert event.reason in projected.reasons
    assert service.read_current_projection(str(current.artifact_id)).is_current_for_use()
    alternate_late = _register_snapshot_packet(
        store,
        service,
        run_id="alternate-late",
        lineage_key="lineage.other",
        snapshot_ref=alternate_profile_snapshot_ref,
    )
    assert service.read_current_projection(str(alternate_late.artifact_id)).is_current_for_use()
    persisted = json.loads(store.get_bytes(late))
    registered = service.register_decision_packet(
        packet_ref=late_id,
        selected_packet_ref=late,
        envelope=DecisionValidityEnvelope.model_validate(persisted["decision_validity_envelope"]),
        baseline=DecisionValidityEvaluation.model_validate(persisted["decision_validity_baseline"]),
    )
    assert registered.status is DecisionValidityStatus.STALE
    for _ in range(2):
        delivery = service.record_world_model_correction_event(
            event=event,
            predecessor_packet_ref=dependent_packet_refs[0],
            previous_snapshot_ref=previous_snapshot_ref,
        )
        assert {row.decision_packet_ref for row in delivery} == {
            late_id,
            *(str(ref.artifact_id) for ref in dependent_packet_refs),
        }
        assert all(row.status is DecisionValidityStatus.STALE for row in delivery)
    state = service._state.load_packet(late_id)
    assert state is not None
    assert state.lifecycle_events == [event]
    assert [row.triggered_by_event_id for row in state.transition_history] == [event.event_id]
    assert service.ensure_evaluation(late_id, force=True).status is DecisionValidityStatus.STALE
    assert service.is_current_selected_packet(current)


def test_snapshot_invalidation_before_first_consumer_is_owner_scoped(tmp_path: Path) -> None:
    """A late reader must not turn a recorded invalidation back into an active result."""
    root = FileSystemCAS(tmp_path)
    tenant_id, cell_id = "tenant-world-correction", "cell-world-correction"
    store = root.for_tenant(tenant_id, cell_id)
    service = DecisionValidityService(store)
    snapshot_options = PutOptions(
        kind="fixture.data_snapshot",
        media_type="application/json",
        schema=SchemaInfo(name="fixture.data_snapshot", version="1.0"),
    )
    # An immutable dependency may also be retired before its first consumer.
    unseen = store.put_json({"revision": "unseen"}, snapshot_options, return_selected_profile=True)
    notice = DecisionDependencyEvent(
        event_id="unseen.event",
        dedupe_key="unseen.correction",
        trigger_type=DecisionTriggerType.DATA_INVALIDATION,
        status=DecisionValidityStatus.STALE,
        reason="snapshot_retracted",
        dependency_keys=[f"data_snapshot:{unseen.artifact_id}"],
    )
    assert service.record_dependency_event(event=notice) == []
    service = DecisionValidityService(root.for_tenant(tenant_id, cell_id))
    delayed = _register_snapshot_packet(
        store, service, run_id="delayed", lineage_key="lineage.delayed", snapshot_ref=unseen
    )
    delayed_id = str(delayed.artifact_id)
    assert service.read_current_projection(delayed_id).status is DecisionValidityStatus.STALE
    retried = service.record_dependency_event(
        event=notice.model_copy(update={"event_id": "new.delivery"})
    )
    assert len(retried) == 1 and retried[0].status is DecisionValidityStatus.STALE
    with pytest.raises(ValueError, match="decision_validity_dependency_event_conflict"):
        service.record_dependency_event(event=notice.model_copy(update={"reason": "different"}))
    state = service._state.load_packet(delayed_id)
    assert state is not None and state.lifecycle_events == [notice]

    with pytest.raises(ValueError, match="decision_validity_dependency_event_conflict"):
        service.record_dependency_event(
            event=notice.model_copy(
                update={
                    "occurred_at": notice.occurred_at + timedelta(days=1),
                }
            )
        )

    # A conflict in an existing subscriber must not leave a restriction for a new one.
    next_snapshot = store.put_json(
        {"revision": "next"}, snapshot_options, return_selected_profile=True
    )
    next_key = f"data_snapshot:{next_snapshot.artifact_id}"
    with pytest.raises(ValueError, match="decision_validity_dependency_event_conflict"):
        service.record_dependency_event(
            event=notice.model_copy(
                update={
                    "dedupe_key": "collision",
                    "dependency_keys": [next_key, *notice.dependency_keys],
                }
            )
        )
    scope = service._state.artifact_owner_scope()
    assert service._state.load_dependency_index(next_key, owner_scope=scope) is None

    # An old acknowledgement lacks the exact event and cannot establish a new restriction.
    service._state.save_dedupe_event_id("historic.delivery", "old.id")
    with pytest.raises(ValueError, match="decision_validity_snapshot_scope_not_established"):
        service.record_dependency_event(
            event=notice.model_copy(
                update={
                    "dedupe_key": "historic.delivery",
                    "event_id": "old.id",
                    "dependency_keys": [next_key],
                }
            )
        )
    assert service._state.load_dependency_index(next_key, owner_scope=scope) is None

    # Same immutable bytes in a different owner do not inherit the first owner's rule.
    store = root.for_tenant("separate-tenant", "separate-cell")
    service = DecisionValidityService(store)
    other = store.put_json({"revision": "unseen"}, snapshot_options, return_selected_profile=True)
    assert other.artifact_id == unseen.artifact_id
    independent = _register_snapshot_packet(
        store,
        service,
        run_id="independent-owner",
        lineage_key="lineage.delayed",
        snapshot_ref=other,
    )
    assert service.read_current_projection(str(independent.artifact_id)).is_current_for_use()


def test_snapshot_invalidation_covers_unwritten_index_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interruption after one index update must not unfreeze the other snapshot."""
    root = FileSystemCAS(tmp_path)
    store = root.for_tenant("tenant-correction", "cell-correction")
    service = DecisionValidityService(store)
    refs = [
        store.put_json(
            {"revision": i},
            PutOptions(
                kind="fixture.data_snapshot",
                media_type="application/json",
                schema=SchemaInfo(name="fixture.data_snapshot", version="1.0"),
            ),
            return_selected_profile=True,
        )
        for i in range(3)
    ]
    registered = [
        _register_snapshot_packet(
            store, service, run_id=f"job-{i}", lineage_key=f"lineage-{i}", snapshot_ref=ref
        )
        for i, ref in enumerate(refs)
    ]
    event = DecisionDependencyEvent(
        event_id="batch.before.second",
        dedupe_key="correction.batch",
        trigger_type=DecisionTriggerType.DATA_INVALIDATION,
        status=DecisionValidityStatus.STALE,
        reason="retracted_batch",
        dependency_keys=[f"data_snapshot:{ref.artifact_id}" for ref in refs[:2]],
    )
    original = service._state.save_dependency

    def interrupt_after_write(*args, **kwargs):
        original(*args, **kwargs)
        raise InterruptedError("partial index")

    with monkeypatch.context() as patch:
        patch.setattr(service._state, "save_dependency", interrupt_after_write)
        with pytest.raises(InterruptedError, match="partial index"):
            service.record_dependency_event(event=event)
    service = DecisionValidityService(root.for_tenant("tenant-correction", "cell-correction"))
    assert [service.read_current_projection(str(ref.artifact_id)).status for ref in registered] == [
        DecisionValidityStatus.STALE,
        DecisionValidityStatus.STALE,
        DecisionValidityStatus.ACTIVE,
    ]
    assert len(service._state.list_pending_snapshots()) == 1
    with pytest.raises(ValueError, match="decision_validity_dependency_event_conflict"):
        service.record_dependency_event(event=event.model_copy(update={"dependency_keys": []}))
    late = _register_snapshot_packet(
        store, service, run_id="later", lineage_key="late", snapshot_ref=refs[1]
    )
    assert (
        service.read_current_projection(str(late.artifact_id)).status
        is DecisionValidityStatus.STALE
    )
    for _ in range(2):
        result = service.record_dependency_event(event=event)
        assert {row.decision_packet_ref for row in result} == {
            str(ref.artifact_id) for ref in (*registered[:2], late)
        }
        assert all(row.status is DecisionValidityStatus.STALE for row in result)
    assert not service._state.list_pending_snapshots()
    for ref in (*registered[:2], late):
        row = service._state.load_packet(str(ref.artifact_id))
        assert row is not None and row.lifecycle_events == [event]
        assert [step.triggered_by_event_id for step in row.transition_history] == [event.event_id]


def test_verified_institutional_harm_only_affects_exact_owner_scope(tmp_path: Path) -> None:
    """Replay trusted intake and reject a signal scoped to another policy spec."""
    from types import SimpleNamespace

    from starlette.requests import Request

    from polisyos.core.security.access_scope import AccessScope
    from polisyos.runtime.http.errors import RuntimeHTTPError
    from polisyos.runtime.http.routes.decision_validity_institutional_intake import (
        InstitutionalIntakeApplyRequest,
        InstitutionalIntakeSelection,
        apply_institutional_event_intake,
    )

    store = FileSystemCAS(tmp_path / "cas")
    tenant_store = store.for_tenant("tenant-a", "cell-a")
    policy_ref = tenant_store.put_json(
        {"policy_id": "shared-policy-spec"},
        PutOptions(
            kind="ir.policy_spec",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.PolicySpec", version="1.0"),
            tenant_context=ArtifactTenantContextInfo(tenant_id="tenant-a", cell_id="cell-a"),
        ),
        return_selected_profile=True,
    )

    other_policy_ref = tenant_store.put_json(
        {"policy_id": "different-policy-spec"},
        PutOptions(
            kind="ir.policy_spec",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.PolicySpec", version="1.0"),
            tenant_context=ArtifactTenantContextInfo(tenant_id="tenant-a", cell_id="cell-a"),
        ),
        return_selected_profile=True,
    )

    def scope(
        tenant_id: str,
        cell_id: str,
        selected_policy_ref: ArtifactRef = policy_ref,
    ) -> InstitutionalEventScope:
        return InstitutionalEventScope(
            tenant_id=tenant_id,
            cell_id=cell_id,
            case_id="district-access",
            policy_ref=selected_policy_ref,
            action_id="serve-residents",
            jurisdiction="test-jurisdiction",
            territory="north",
            population="residents",
            purpose="institutional-evidence",
            recipient="district-reviewer",
        )

    def publish_outcome(selected_scope: InstitutionalEventScope):
        fixture = InstitutionalIntakeFixture(tenant_store, selected_scope)
        source = fixture.add_source(
            "independent-metric-authority",
            permissions=("act", "execution", "outcome"),
        )
        act_ref = source.record(
            source.act(EVENT_FIXTURE_START + timedelta(hours=1)),
            received_at=EVENT_FIXTURE_START + timedelta(hours=1),
        )
        execution_ref = source.record(
            InstitutionalExecution(
                operation_code="serve-residents",
                units=12,
                act_ref=act_ref,
            ),
            received_at=EVENT_FIXTURE_START + timedelta(hours=2),
        )
        source.record(
            InstitutionalOutcome(
                metric_id="served-residents",
                definition_version="served-residents-v1",
                value=Decimal("9"),
                unit="people",
                denominator=12,
                measured_at=EVENT_FIXTURE_START + timedelta(hours=3),
                execution_ref=execution_ref,
            ),
            received_at=EVENT_FIXTURE_START + timedelta(hours=4),
        )
        known_at = EVENT_FIXTURE_START + timedelta(hours=8)
        source.seal(known_at)
        result_ref, trust = fixture.publish(known_at)
        return result_ref, trust

    def publish_harm(
        selected_scope: InstitutionalEventScope,
        *,
        source_id: str,
        signal_id: str,
    ):
        fixture = InstitutionalIntakeFixture(tenant_store, selected_scope)
        source = fixture.add_source(
            source_id,
            permissions=("harm_signal",),
            harm_review_owner_id="district-safety-reviewer",
        )
        event_ref = source.record(
            InstitutionalHarmSignal(
                signal_id=signal_id,
                severity="serious",
                concern_code="adverse-event-cluster",
                response_owner_id="district-safety-reviewer",
                review_by=EVENT_FIXTURE_START + timedelta(days=1),
            ),
            received_at=EVENT_FIXTURE_START + timedelta(hours=1),
        )
        candidate = fixture.add_source(
            f"{source_id}-reporter",
            permissions=("harm_signal",),
        )
        unverified_received_at = EVENT_FIXTURE_START + timedelta(hours=2)
        unverified_ref = persist_institutional_evidence_event(
            tenant_store,
            InstitutionalEvidenceEvent(
                source_id=candidate.source_id,
                issuer_id=candidate.issuer.identity,
                sequence=1,
                scope=selected_scope,
                appointment_ref=candidate.appointment_ref,
                issued_at=unverified_received_at,
                received_at=unverified_received_at,
                effective_at=unverified_received_at,
                fact=InstitutionalHarmSignal(
                    signal_id=f"{signal_id}-unverified",
                    severity="critical",
                    concern_code="reported-harm-not-admitted",
                    response_owner_id="untrusted-declared-owner",
                    review_by=EVENT_FIXTURE_START + timedelta(hours=6),
                ),
            ),
        )
        candidate.stage(unverified_ref, unverified_received_at)
        known_at = EVENT_FIXTURE_START + timedelta(hours=8)
        source.seal(known_at)
        candidate.seal(known_at)
        result_ref, trust = fixture.publish(known_at)
        return result_ref, trust, event_ref, unverified_ref

    first_scope = scope("tenant-a", "cell-a")
    wrong_scope = scope("tenant-a", "cell-a", other_policy_ref)
    first_ref, first_trust, first_event_ref, first_unverified_ref = publish_harm(
        first_scope, source_id="health-authority-a", signal_id="signal-a"
    )
    wrong_ref, wrong_trust, _wrong_event_ref, _wrong_unverified_ref = publish_harm(
        wrong_scope, source_id="health-authority-b", signal_id="signal-b"
    )
    outcome_ref, outcome_trust = publish_outcome(first_scope)

    trusted_results = {
        str(first_ref.artifact_id): (first_ref, first_trust),
        str(wrong_ref.artifact_id): (wrong_ref, wrong_trust),
        str(outcome_ref.artifact_id): (outcome_ref, outcome_trust),
    }

    class _TrustedReader:
        def read_verified_intake(self, result_ref: ArtifactRef):
            bound = trusted_results.get(str(result_ref.artifact_id))
            if bound is None or bound[0] != result_ref:
                raise ValueError("fixture_intake_trust_not_bound")
            return read_institutional_event_intake(tenant_store, result_ref, trust=bound[1])

    trusted_reader = _TrustedReader()
    service = DecisionValidityService(
        tenant_store,
        institutional_event_intake_reader=trusted_reader,
    )
    dependency_key = f"policy_spec:{policy_ref.artifact_id}"
    envelope = DecisionValidityEnvelope(
        schema_version="1.2",
        decision_lineage_key="lineage_institutional_harm_exact_scope",
        policy_fingerprint="shared-policy-fingerprint",
        policy_ref=policy_ref,
        normative_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.POLICY_SPEC,
                    key=dependency_key,
                    artifact_id=str(policy_ref.artifact_id),
                )
            ]
        ),
    )
    packet_ref = tenant_store.put_json(
        {
            "run_id": "run_institutional_harm_exact_scope",
            "policy_id": "shared-policy-spec",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
        },
        PutOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.DecisionPacket", version="3.4"),
            tenant_context=ArtifactTenantContextInfo(tenant_id="tenant-a", cell_id="cell-a"),
        ),
        return_selected_profile=True,
    )
    service.register_decision_packet(
        packet_ref=str(packet_ref.artifact_id),
        envelope=envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
            dependency_keys=envelope.dependency_keys(),
        ),
        selected_packet_ref=packet_ref,
    )

    unrelated_dependency_key = f"policy_spec:{other_policy_ref.artifact_id}"
    unrelated_envelope = DecisionValidityEnvelope(
        schema_version="1.2",
        decision_lineage_key="lineage_institutional_harm_unrelated_policy",
        policy_fingerprint="different-policy-fingerprint",
        policy_ref=other_policy_ref,
        normative_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.POLICY_SPEC,
                    key=unrelated_dependency_key,
                    artifact_id=str(other_policy_ref.artifact_id),
                )
            ]
        ),
    )
    unrelated_packet_ref = tenant_store.put_json(
        {
            "run_id": "run_institutional_harm_unrelated_policy",
            "policy_id": "different-policy-spec",
            "decision_validity_envelope": unrelated_envelope.model_dump(mode="json"),
        },
        PutOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.DecisionPacket", version="3.4"),
            tenant_context=ArtifactTenantContextInfo(tenant_id="tenant-a", cell_id="cell-a"),
        ),
        return_selected_profile=True,
    )
    service.register_decision_packet(
        packet_ref=str(unrelated_packet_ref.artifact_id),
        envelope=unrelated_envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=unrelated_envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
            dependency_keys=unrelated_envelope.dependency_keys(),
        ),
        selected_packet_ref=unrelated_packet_ref,
    )

    unconfigured_service = DecisionValidityService(tenant_store)
    with pytest.raises(ValueError, match="institutional_intake_reader_not_configured"):
        unconfigured_service.apply_institutional_event_intake(
            str(packet_ref.artifact_id), first_ref
        )
    assert service._state.load_packet(str(packet_ref.artifact_id)).lifecycle_events == []

    with pytest.raises(ValueError, match="institutional_policy_scope_mismatch"):
        service.apply_institutional_event_intake(str(packet_ref.artifact_id), wrong_ref)
    assert service._state.load_packet(str(packet_ref.artifact_id)).lifecycle_events == []

    with pytest.raises(ValueError, match="authenticated_tenant_mismatch"):
        service.apply_institutional_event_intake(
            str(packet_ref.artifact_id),
            first_ref,
            expected_tenant_id="tenant-b",
            expected_cell_id="cell-a",
        )
    with pytest.raises(ValueError, match="authenticated_cell_mismatch"):
        service.apply_institutional_event_intake(
            str(packet_ref.artifact_id),
            first_ref,
            expected_tenant_id="tenant-a",
            expected_cell_id="cell-b",
        )
    assert service._state.load_packet(str(packet_ref.artifact_id)).lifecycle_events == []
    with pytest.raises(ValueError, match="decision_institutional_event_kind_not_supported"):
        service.apply_institutional_event_intake(str(packet_ref.artifact_id), outcome_ref)
    assert service._state.load_packet(str(packet_ref.artifact_id)).lifecycle_events == []

    class _RunIndex:
        def get_artifact_tenants(self, artifact_id: str) -> frozenset[str]:
            assert artifact_id == str(packet_ref.artifact_id)
            return frozenset({"tenant-a"})

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/control/decision-validity/packets/{packet_ref.artifact_id}/institutional-intakes",
            "headers": [],
            "state": {
                "access_scope": AccessScope.for_service(
                    tenant_id="tenant-a",
                    cell_id="cell-a",
                    spiffe_id="spiffe://test/institutional-intake",
                ),
                "cell_id": "cell-a",
            },
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    runtime_container=SimpleNamespace(decision_validity_service=service)
                )
            ),
        }
    )
    route_body = InstitutionalIntakeApplyRequest(
        packet_ref=packet_ref.artifact_id,
        intake_result_ref=InstitutionalIntakeSelection.model_validate(
            first_ref.model_dump(mode="json")
        ),
    )
    route_context = SimpleNamespace(run_index=_RunIndex())
    with pytest.raises(RuntimeHTTPError) as unsupported:
        apply_institutional_event_intake(
            packet_ref=str(packet_ref.artifact_id),
            body=InstitutionalIntakeApplyRequest(
                packet_ref=packet_ref.artifact_id,
                intake_result_ref=InstitutionalIntakeSelection.model_validate(
                    outcome_ref.model_dump(mode="json")
                ),
            ),
            request=request,
            ctx=route_context,
        )
    assert unsupported.value.status_code == 409
    assert unsupported.value.code == "decision_institutional_event_kind_not_supported"
    assert service._state.load_packet(str(packet_ref.artifact_id)).lifecycle_events == []
    first_route_result = apply_institutional_event_intake(
        packet_ref=str(packet_ref.artifact_id),
        body=route_body,
        request=request,
        ctx=route_context,
    )
    second_route_result = apply_institutional_event_intake(
        packet_ref=str(packet_ref.artifact_id),
        body=route_body,
        request=request,
        ctx=route_context,
    )
    assert first_route_result
    assert isinstance(second_route_result, list)
    summary = service.get_summary(str(packet_ref.artifact_id), force=True)
    assert summary["status"] == "requires_human_review"
    events = summary["lifecycle"]["events"]
    assert len({event["event_id"] for event in events}) == len(events)
    admitted = next(
        event for event in events if event["source_ref"] == str(first_event_ref.artifact_id)
    )
    assert admitted["status"] == "requires_human_review"
    assert admitted["payload"]["response_owner_id"] == "district-safety-reviewer"
    warning = next(
        event for event in events if event["source_ref"] == str(first_unverified_ref.artifact_id)
    )
    assert warning["status"] == "warning"
    assert warning["payload"]["authority_status"] == "unverified_warning_only"
    assert warning["payload"]["declared_response_owner_id"] == "untrusted-declared-owner"
    assert "response_owner_id" not in warning["payload"]

    unrelated_summary = service.get_summary(str(unrelated_packet_ref.artifact_id), force=True)
    assert unrelated_summary["status"] == "active"
    assert unrelated_summary["lifecycle"]["events"] == []

    reopened = DecisionValidityService(
        tenant_store,
        institutional_event_intake_reader=trusted_reader,
    )
    reopened_summary = reopened.get_summary(str(packet_ref.artifact_id), force=True)
    reopened_unrelated = reopened.get_summary(str(unrelated_packet_ref.artifact_id), force=True)
    assert reopened_summary["status"] == "requires_human_review"
    assert len(reopened_summary["lifecycle"]["events"]) == len(events)
    assert reopened_unrelated["status"] == "active"
    assert reopened_unrelated["lifecycle"]["events"] == []

    # Reopen successive signed cuts. Only the current harm signal can be
    # withdrawn, and the institution cannot close the owner's review.
    fixture = InstitutionalIntakeFixture(tenant_store, first_scope)
    source = fixture.add_source(
        "revision-owner",
        permissions=("harm_signal", "correction", "withdrawal"),
        harm_review_owner_id="district-safety-reviewer",
    )

    def at(hour: int) -> datetime:
        return EVENT_FIXTURE_START + timedelta(hours=hour)

    def apply_cut(hour: int) -> ArtifactRef:
        source.seal(at(hour))
        ref, trust = fixture.publish(at(hour))
        trusted_results[str(ref.artifact_id)] = (ref, trust)
        body = InstitutionalIntakeApplyRequest(
            packet_ref=packet_ref.artifact_id,
            intake_result_ref=InstitutionalIntakeSelection.model_validate(
                ref.model_dump(mode="json")
            ),
        )
        for _ in range(2):
            apply_institutional_event_intake(
                packet_ref=str(packet_ref.artifact_id),
                body=body,
                request=request,
                ctx=route_context,
            )
        return ref

    signal = InstitutionalHarmSignal(
        signal_id="cluster-revisions",
        severity="serious",
        concern_code="adverse-event-cluster",
        response_owner_id="district-safety-reviewer",
        review_by=at(24),
    )
    original = source.record(signal, received_at=at(1))
    first_cut = apply_cut(2)
    corrected = source.record(
        InstitutionalCorrection(
            target_event_ref=original,
            replacement=signal.model_copy(update={"severity": "critical"}),
            reason="Revised clinical count",
        ),
        received_at=at(3),
    )
    second_cut = apply_cut(4)
    withdrawn = source.record(
        InstitutionalWithdrawal(target_event_ref=corrected, reason="Retracted source evidence"),
        issued_at=at(5),
        received_at=at(6),
        effective_at=at(7),
    )
    third_cut = apply_cut(8)
    history = [
        trusted_reader.read_verified_intake(ref) for ref in (first_cut, second_cut, third_cut)
    ]
    assert [[r.event_ref for r in cut.active_events] for cut in history] == [
        [original],
        [corrected],
        [withdrawn],
    ]
    assert history[1].active_events[0].event.fact.target_event_ref == original
    assert history[2].active_events[0].event.fact.target_event_ref == corrected
    replayed = DecisionValidityService(
        tenant_store, institutional_event_intake_reader=trusted_reader
    )
    after = replayed.get_summary(str(packet_ref.artifact_id), force=True)
    assert after["status"] == "requires_human_review"
    assert len(after["lifecycle"]["events"]) == len(events) + 3
    by_source = {event["source_ref"]: event for event in after["lifecycle"]["events"]}
    assert by_source[str(original.artifact_id)]["payload"]["severity"] == "serious"
    assert by_source[str(corrected.artifact_id)]["payload"]["severity"] == "critical"
    removal = by_source[str(withdrawn.artifact_id)]
    assert removal["reason"] == "institutional_harm_withdrawal_requires_owner_review"
    assert removal["payload"]["withdrawn_event_ref"] == corrected.model_dump(mode="json")
    assert removal["payload"]["issued_at"] == at(5).isoformat()
    assert removal["payload"]["received_at"] == at(6).isoformat()
    assert removal["payload"]["effective_at"] == at(7).isoformat()
    assert "severity" not in removal["payload"]
    assert (
        replayed.get_summary(str(unrelated_packet_ref.artifact_id), force=True)["status"]
        == "active"
    )

    other = InstitutionalIntakeFixture(tenant_store, first_scope)
    other_source = other.add_source("intent-owner", permissions=("intent", "withdrawal"))
    intent = other_source.record(InstitutionalIntent(intent_code="announce"), received_at=at(1))
    other_source.record(
        InstitutionalWithdrawal(target_event_ref=intent, reason="Ended intention"),
        received_at=at(2),
    )
    other_source.seal(at(3))
    other_ref, other_trust = other.publish(at(3))
    trusted_results[str(other_ref.artifact_id)] = (other_ref, other_trust)
    assert trusted_reader.read_verified_intake(other_ref).active_events[0].fact.kind == "withdrawal"
    with pytest.raises(ValueError, match="decision_institutional_event_kind_not_supported"):
        replayed.apply_institutional_event_intake(str(packet_ref.artifact_id), other_ref)
    assert (
        replayed.get_summary(str(packet_ref.artifact_id), force=True)["lifecycle"]["events"]
        == after["lifecycle"]["events"]
    )


def test_decision_lineage_requires_the_exact_scope_and_selected_packet(tmp_path: Path) -> None:
    root = FileSystemCAS(tmp_path)
    scopes = (("tenant-a", "cell-a"), ("tenant-b", "cell-a"), ("tenant-a", "cell-b"))
    stores = [root.for_tenant(*scope) for scope in scopes]
    authorities = [DecisionValidityService(store) for store in stores]
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="equal-policy-fingerprint",
        policy_fingerprint="equal-policy-fingerprint",
        data_basis=DecisionBasisSection(
            dependencies=[DecisionDependencyRef(kind=DecisionDependencyKind.DATASET, key="shared")]
        ),
    )
    changed = envelope.model_copy(
        update={"decision_lineage_key": "changed-policy", "policy_fingerprint": "changed-policy"}
    )

    def create_packet(
        index: int, run_id: str, *, current: DecisionValidityEnvelope = envelope
    ) -> ArtifactRef:
        tenant_id, cell_id = scopes[index]
        return stores[index].put_json(
            {
                "run_id": run_id,
                "policy_id": "programme_17",
                "decision_validity_envelope": current.model_dump(mode="json"),
            },
            PutOptions(
                kind="scientist.decision_packet",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.scientist.DecisionPacket", version="3.4"),
                tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
            ),
            return_selected_profile=True,
        )

    def register(
        index: int,
        packet: ArtifactRef,
        *,
        current: DecisionValidityEnvelope = envelope,
        expected: ArtifactRef | None = None,
    ) -> DecisionValidityEvaluation:
        return authorities[index].register_decision_packet(
            packet_ref=str(packet.artifact_id),
            envelope=current,
            baseline=DecisionValidityEvaluation(
                decision_lineage_key=current.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
            ),
            selected_packet_ref=packet,
            expected_head_packet_ref=expected,
        )

    original = create_packet(0, "a-first")
    initial_bytes = stores[0].get_bytes(original)
    original_id = str(original.artifact_id)
    assert register(0, original).supersedes_decision_ref is None
    peers: list[ArtifactRef] = []
    for index, label in enumerate(("b-first", "a-other-cell"), start=1):
        peer = create_packet(index, label)
        peers.append(peer)
        with pytest.raises(ValueError, match="decision_validity_expected_head_not_established"):
            register(index, peer, expected=original)
        assert register(index, peer).supersedes_decision_ref is None

        same_bytes = create_packet(index, "a-first")
        assert same_bytes.artifact_id == original.artifact_id
        assert same_bytes.manifest_profile_sha256 != original.manifest_profile_sha256
        assert stores[index].verify(same_bytes).ok
        with pytest.raises(ValueError, match="decision_validity_packet_scope_mismatch"):
            register(index, same_bytes)
        with pytest.raises(ValueError, match="decision_validity_packet_scope_mismatch"):
            authorities[index].read_current_projection(original_id)

    with tenant_scope(None, tenant_id=scopes[1][0], cell_id=scopes[1][1]):
        with pytest.raises(ValueError, match="decision_validity_packet_scope_mismatch"):
            authorities[0].read_current_projection(original_id)

    candidate = create_packet(0, "a-changed-policy", current=changed)
    with pytest.raises(ValueError, match="decision_validity_expected_head_not_established"):
        register(0, candidate, current=changed, expected=original)
    assert register(0, candidate, current=changed).supersedes_decision_ref is None
    fresh_owner = DecisionValidityService(root.for_tenant(*scopes[0]))
    assert fresh_owner.read_current_projection(original_id).status == DecisionValidityStatus.ACTIVE

    continuation = create_packet(0, "a-same-lineage")
    assert register(0, continuation, expected=original).supersedes_decision_ref == original_id
    assert (
        fresh_owner.read_current_projection(original_id).status == DecisionValidityStatus.SUPERSEDED
    )
    assert (
        fresh_owner.read_current_projection(str(candidate.artifact_id)).supersedes_decision_ref
        is None
    )
    assert stores[0].get_bytes(original) == initial_bytes

    legacy = create_packet(0, "a-legacy")
    legacy_id = str(legacy.artifact_id)
    authorities[0].register_decision_packet(
        packet_ref=legacy_id,
        envelope=envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key, status=DecisionValidityStatus.ACTIVE
        ),
    )
    assert fresh_owner.read_current_projection(legacy_id).status == DecisionValidityStatus.ACTIVE
    peer_legacy = create_packet(1, "b-legacy", current=changed)
    peer_legacy_id = str(peer_legacy.artifact_id)
    authorities[1].register_decision_packet(
        packet_ref=peer_legacy_id,
        envelope=changed,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=changed.decision_lineage_key, status=DecisionValidityStatus.ACTIVE
        ),
    )
    # An older blob-only copy does not give A access to B's selected packet view.
    root.record_artifact_owner(
        peer_legacy.artifact_id,
        tenant_id=scopes[0][0],
        cell_id=scopes[0][1],
        writer="tests.decision_validity.legacy_copy",
    )
    with pytest.raises(ArtifactOwnershipError):
        stores[0].verify(peer_legacy)
    event = DecisionDependencyEvent(
        event_id="shared-event",
        dedupe_key="shared-event",
        trigger_type=DecisionTriggerType.DATA_INVALIDATION,
        status=DecisionValidityStatus.STALE,
        reason="A source correction requires review",
        dependency_keys=envelope.dependency_keys(),
    )
    # An earlier event may already have completed for just one owned packet.
    authorities[0]._apply_event_to_packet(packet_ref=legacy_id, event=event)
    DecisionValidityService(root)._state.save_dedupe_event_id(event.dedupe_key, event.event_id)
    legacy_state_path = fresh_owner._state._packet_path(legacy_id)
    legacy_history = legacy_state_path.read_bytes()
    assert {
        row.decision_packet_ref for row in authorities[0].record_dependency_event(event=event)
    } == {original_id, legacy_id, str(continuation.artifact_id), str(candidate.artifact_id)}
    assert legacy_state_path.read_bytes() == legacy_history
    b_packet_id, other_cell_packet_id = (str(peer.artifact_id) for peer in peers)
    assert (
        authorities[1].read_current_projection(b_packet_id).status == DecisionValidityStatus.ACTIVE
    )
    assert (
        authorities[1].read_current_projection(peer_legacy_id).status
        == DecisionValidityStatus.ACTIVE
    )
    b_updates = authorities[1].record_dependency_event(event=event)
    assert {row.decision_packet_ref for row in b_updates} == {b_packet_id, peer_legacy_id}
    assert all(row.status == DecisionValidityStatus.STALE for row in b_updates)
    assert authorities[2].read_current_projection(other_cell_packet_id).status == (
        DecisionValidityStatus.ACTIVE
    )


def test_scoped_hte_retry_keeps_legacy_target_denominator_unresolved(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    event = DecisionDependencyEvent(
        event_id="existing-hte-event",
        dedupe_key="existing-hte-dedupe",
        trigger_type=DecisionTriggerType.METRIC_INVALIDATION,
        status=DecisionValidityStatus.STALE,
        reason="completed_hte_source_owner_selection_updated",
        dependency_keys=["hte_completed_source_run:historical"],
        source_ref="sha256:" + "a" * 64,
        payload={"source_run_id": "historical"},
    )
    legacy = DecisionValidityService(store)._state
    legacy.save_completed_hte_application(
        _CompletedHteValidityApplication(event=event, packet_refs=("sha256:" + "b" * 64,))
    )
    path = legacy._dedupe_path(event.dedupe_key)
    retained = path.read_bytes()
    scoped = DecisionValidityService(store.for_tenant("tenant-a", "cell-a"))
    with pytest.raises(ValueError, match="completed_hte_validity_legacy_scope_not_established"):
        scoped.apply_completed_hte_source_validity_event(event=event)
    assert path.read_bytes() == retained
    assert not scoped._state._dedupe_path(event.dedupe_key).exists()


def test_concurrent_same_packet_persistence_has_no_fixed_temp_collision(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _DecisionValidityStateStore(FileSystemCAS(tmp_path))
    dedupe_key = "concurrent-packet-dedupe"
    destination = state._dedupe_path(dedupe_key)
    replace_barrier = threading.Barrier(2)
    original_replace = Path.replace
    errors: list[BaseException] = []

    def synchronized_replace(source: Path, target: Path) -> Path:
        if target == destination:
            replace_barrier.wait(5)
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", synchronized_replace)

    def persist(event_id: str) -> None:
        try:
            state.save_dedupe_event_id(dedupe_key, event_id)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    event_ids = ("event-one", "event-two")
    writers = [threading.Thread(target=persist, args=(event_id,)) for event_id in event_ids]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(5)

    assert all(not writer.is_alive() for writer in writers)
    assert errors == []
    assert state.load_dedupe_event_id(dedupe_key) in event_ids
    assert [item for item in destination.parent.iterdir() if item.suffix == ".tmp"] == []


def test_atomic_dedupe_write_failure_cleans_only_owned_temp(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _DecisionValidityStateStore(FileSystemCAS(tmp_path))
    dedupe_key = "failed-packet-dedupe"
    destination = state._dedupe_path(dedupe_key)
    unrelated = destination.parent / ".unrelated.tmp"
    unrelated_payload = b"unrelated-temp-contents"
    unrelated.write_bytes(unrelated_payload)
    failure = OSError("injected_atomic_replace_failure")
    owned_temps: list[Path] = []
    original_replace = Path.replace

    def fail_destination_replace(source: Path, target: Path) -> Path:
        if target == destination:
            owned_temps.append(source)
            raise failure
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", fail_destination_replace)

    with pytest.raises(OSError, match="injected_atomic_replace_failure") as caught:
        state.save_dedupe_event_id(dedupe_key, "event-failed")

    assert caught.value is failure
    assert not destination.exists()
    assert state.load_dedupe_event_id(dedupe_key) is None
    assert len(owned_temps) == 1
    assert owned_temps[0].parent == destination.parent
    assert owned_temps[0].suffix == ".tmp"
    assert not owned_temps[0].exists()
    assert unrelated.read_bytes() == unrelated_payload


def test_epoch_batch_rejects_fake_verifier_provenance_without_state(tmp_path) -> None:
    """A caller-shaped receipt cannot create the owner batch state."""

    store = FileSystemCAS(tmp_path)

    class _FakeVerifier:
        def verify(self, **_kwargs):
            return EpochTransitionVerificationReceipt(
                transition_artifact_ref=_put_json(
                    store,
                    {"transition": "fake"},
                    kind="chronology.epoch_transition",
                ),
                transition_content_hash="sha256:" + "1" * 64,
                requested_query_context_ref="sha256:" + "2" * 64,
                authority_purpose="decision_validity_epoch_transition",
                verifier_provenance_ref=_put_json(
                    store,
                    {"verifier": "caller"},
                    kind="chronology.epoch_transition_verifier",
                ),
                dependency_keys=("epoch::fixture",),
                dependency_denominator_ref="sha256:" + "3" * 64,
                adjudication_denominator_ref="sha256:" + "4" * 64,
                targets=(
                    EpochValidityBatchTarget(
                        packet_ref="sha256:" + "5" * 64,
                        decision_lineage_key="lineage_fixture",
                        dependency_key="epoch::fixture",
                        status=DecisionValidityStatus.STALE,
                        reason="epoch_advanced",
                    ),
                ),
                predicate_class="consumer_asserted",
            )

    service = DecisionValidityService(store, epoch_transition_verifier=_FakeVerifier())
    with pytest.raises(ValueError, match="verifier_provenance_untrusted"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=_put_json(
                store,
                {"transition": "fake"},
                kind="chronology.epoch_transition",
            ),
            requested_query_context_ref="sha256:" + "2" * 64,
        )
    assert service.state_generation() == 0


def test_epoch_batch_rejects_corrupt_appointed_verifier_provenance_without_batch_state(
    tmp_path,
) -> None:
    store, service, verifier, transition, query_ref, _ = _epoch_batch_fixture(
        tmp_path,
        packet_count=1,
    )
    assert verifier.verifier_provenance_ref is not None
    before_generation = service.state_generation()
    provenance_blob, _ = store._paths(verifier.verifier_provenance_ref.artifact_id)
    provenance_blob.write_bytes(b"corrupt-appointed-verifier")

    with pytest.raises(ValueError, match="verifier_provenance_untrusted"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )

    assert service.state_generation() == before_generation
    assert service._state.list_epoch_pending() == ()


class _AppointedEpochVerifier:
    def __init__(self, verifier_provenance_ref) -> None:
        self.verifier_provenance_ref = verifier_provenance_ref
        self.receipt: EpochTransitionVerificationReceipt | None = None

    def verify(self, **_kwargs):
        assert self.receipt is not None
        return self.receipt


def _epoch_batch_fixture(
    tmp_path,
    *,
    packet_count: int = 2,
    store: FileSystemCAS | None = None,
):
    owner_scoped_fixture = store is not None
    store = store or FileSystemCAS(tmp_path)
    provenance = _put_json(
        store,
        {"verifier": "appointed"},
        kind="chronology.epoch_transition_verifier",
    )
    verifier = _AppointedEpochVerifier(provenance)
    service = DecisionValidityService(store, epoch_transition_verifier=verifier)
    packet_rows = []
    for ordinal in range(packet_count):
        envelope = DecisionValidityEnvelope(
            decision_lineage_key=f"epoch_lineage_{ordinal}",
            policy_fingerprint=f"epoch_policy_{ordinal}",
            knowledge_basis=DecisionBasisSection(
                dependencies=[
                    DecisionDependencyRef(
                        kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                        key="epoch::owner-fixture",
                        artifact_id="epoch-owner-fixture",
                    )
                ]
            ),
        )
        baseline = DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
            dependency_keys=envelope.dependency_keys(),
        )
        packet_payload = {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        }
        packet = (
            store.put_json(
                packet_payload,
                PutOptions(
                    kind="scientist.decision_packet",
                    media_type="application/json",
                    schema=SchemaInfo(name="scientist.decision_packet", version="1.0"),
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            if owner_scoped_fixture
            else _put_json(store, packet_payload, kind="scientist.decision_packet")
        )
        packet_ref = str(packet.artifact_id)
        if owner_scoped_fixture:
            service.register_decision_packet(
                packet_ref=packet_ref,
                envelope=envelope,
                baseline=baseline,
                selected_packet_ref=packet,
            )
        else:
            service.register_decision_packet(
                packet_ref=packet_ref,
                envelope=envelope,
                baseline=baseline,
            )
        packet_rows.append((packet_ref, envelope.decision_lineage_key))
    transition = _put_json(
        store,
        {"transition": "epoch-owner-fixture"},
        kind="chronology.epoch_transition",
    )
    raw = store.get_bytes(transition.artifact_id)
    _, denominator_ref = service._resolve_epoch_target_denominator(
        dependency_keys=("epoch::owner-fixture",)
    )
    query_ref = "sha256:" + "2" * 64
    verifier.receipt = EpochTransitionVerificationReceipt(
        transition_artifact_ref=transition,
        transition_content_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
        requested_query_context_ref=query_ref,
        authority_purpose="decision_validity_epoch_transition",
        verifier_provenance_ref=provenance,
        dependency_keys=("epoch::owner-fixture",),
        dependency_denominator_ref=denominator_ref,
        adjudication_denominator_ref="sha256:" + "4" * 64,
        targets=tuple(
            EpochValidityBatchTarget(
                packet_ref=packet_ref,
                decision_lineage_key=lineage,
                dependency_key="epoch::owner-fixture",
                status=DecisionValidityStatus.STALE,
                reason="epoch_advanced",
            )
            for packet_ref, lineage in packet_rows
        ),
        predicate_class="independently_reconciled",
    )
    return store, service, verifier, transition, query_ref, packet_rows


def _before_epoch_owner_state(
    service: DecisionValidityService,
    packet_refs: tuple[str, ...],
):
    """Capture every Decision-Validity value a refused sidecar must preserve."""

    packet_state = []
    for packet_ref in packet_refs:
        state = service._state.load_packet(packet_ref)
        assert state is not None
        packet_state.append(
            (
                service.read_current_projection(packet_ref),
                tuple(state.lifecycle_events),
                tuple(state.lifecycle_jobs),
                tuple(state.transition_history),
            )
        )
    return (
        tuple(packet_state),
        service._state.list_epoch_pending(),
        service.enumerate_completed_epoch_batch_evidence(),
        service._state.list_epoch_reconciliation_admission_bindings(),
    )


def _register_reconciliation_packet(
    service: DecisionValidityService,
    store: FileSystemCAS,
    *,
    dependency_key: str,
    dependency_artifact_id: str,
    lineage_key: str,
    policy_fingerprint: str | None = None,
) -> str:
    """Register one real semantic-epoch packet for reconciliation coverage."""

    envelope = DecisionValidityEnvelope(
        decision_lineage_key=lineage_key,
        policy_fingerprint=policy_fingerprint or f"policy_{lineage_key}",
        knowledge_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                    key=dependency_key,
                    artifact_id=dependency_artifact_id,
                )
            ]
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        store,
        {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )
    packet_ref = str(packet.artifact_id)
    service.register_decision_packet(
        packet_ref=packet_ref,
        envelope=envelope,
        baseline=baseline,
    )
    return packet_ref


def test_legacy_hte_projection_without_completed_source_basis_remains_read_limited(
    tmp_path: Path,
) -> None:
    """Legacy report-shaped HTE data does not become a completed-source authority."""
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="legacy_hte_lineage",
        policy_fingerprint="legacy_hte_policy",
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        store,
        {
            "schema_version": "3.4",
            "hte": {"result_ref": "sha256:" + "a" * 64},
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )

    evaluation, _ = service.get_evaluation(str(packet.artifact_id), force=True)

    assert evaluation.status == DecisionValidityStatus.ACTIVE
    assert not any(
        trigger.trigger_type == DecisionTriggerType.METRIC_INVALIDATION
        and trigger.reason.startswith("completed_hte_")
        for trigger in evaluation.triggers
    )


def test_requested_hte_without_selected_owner_warns_from_persisted_typed_basis(
    tmp_path: Path,
) -> None:
    """The current service consumes the same typed request basis as the packet baseline."""
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="completed_hte_missing_owner_lineage",
        policy_fingerprint="completed_hte_missing_owner_policy",
        data_basis=DecisionBasisSection(
            summary={
                "completed_hte_source_status": "verification_missing",
                "completed_hte_request_status": "requested",
                "completed_hte_requested_source_run_id": "R_requested_unowned",
                "completed_hte_limitation_code": "completed_hte_selection_owner_not_established",
                "completed_hte_authority_purpose": "candidate_method_evidence",
                "completed_hte_publication_authorization": "not_established",
            }
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        store,
        {
            "schema_version": "3.4",
            "hte": None,
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )

    evaluation, _ = service.get_evaluation(str(packet.artifact_id), force=True)

    assert evaluation.status == DecisionValidityStatus.WARNING
    assert "completed_hte_selection_owner_not_established" in evaluation.reasons
    trigger = next(
        item
        for item in evaluation.triggers
        if item.trigger_type == DecisionTriggerType.METRIC_INVALIDATION
    )
    assert trigger.details["request_status"] == "requested"
    assert trigger.details["selection_status"] == "verification_missing"
    assert trigger.details["requested_source_run_id"] == "R_requested_unowned"
    assert trigger.details["publication_authorization"] == "not_established"


def _register_completed_hte_target(
    service: DecisionValidityService, store: FileSystemCAS, *, lineage_key: str
) -> ArtifactRef:
    dependency_key = "hte_completed_source_run:source-run"
    envelope = DecisionValidityEnvelope(
        decision_lineage_key=lineage_key,
        policy_fingerprint="hte_followup_event_policy",
        data_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.ECONOMETRIC_EVIDENCE,
                    key=dependency_key,
                    label="runtime_current_completed_hte_source",
                    metadata={
                        "source_run_id": "source-run",
                        "source_job_id": "source-job",
                        "source_attempt": 1,
                        "completed_event_id": 3,
                        "completed_event_payload_sha256": "sha256:" + "b" * 64,
                    },
                )
            ]
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        store,
        {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )
    service.register_decision_packet(
        packet_ref=str(packet.artifact_id),
        envelope=envelope,
        baseline=baseline,
    )
    return packet


def test_completed_hte_dependency_event_invalidates_registered_packet(tmp_path: Path) -> None:
    """DecisionValidity consumes a completed-HTE dependency event for its indexed packet."""
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    dependency_key = "hte_completed_source_run:source-run"
    packet = _register_completed_hte_target(
        service, store, lineage_key="hte_followup_event_lineage"
    )
    packet_ref = str(packet.artifact_id)

    evaluations = service.mark_dependency_trigger(
        dependency_key=dependency_key,
        trigger=DecisionTriggerRecord(
            trigger_type=DecisionTriggerType.METRIC_INVALIDATION,
            status=DecisionValidityStatus.STALE,
            reason="completed_hte_source_changed",
            dependency_key=dependency_key,
            source_ref="source-job:3",
            details={"payload_sha256": "sha256:" + "b" * 64},
        ),
    )

    assert len(evaluations) == 1
    assert evaluations[0].decision_packet_ref == packet_ref
    assert evaluations[0].status == DecisionValidityStatus.STALE
    assert any(
        trigger.reason == "completed_hte_source_changed" for trigger in evaluations[0].triggers
    )


def _completed_hte_application_event() -> DecisionDependencyEvent:
    dedupe_key = "completed_hte_validity_source_selection"
    event_hash = "sha256:" + "c" * 64
    return DecisionDependencyEvent(
        event_id="decision_evt_" + hashlib.sha256(dedupe_key.encode()).hexdigest(),
        dedupe_key=dedupe_key,
        occurred_at=datetime(2026, 11, 11, 13, 0, tzinfo=UTC),
        recorded_at=datetime(2026, 11, 11, 13, 1, tzinfo=UTC),
        trigger_type=DecisionTriggerType.METRIC_INVALIDATION,
        status=DecisionValidityStatus.STALE,
        reason="completed_hte_source_owner_selection_updated",
        dependency_keys=["hte_completed_source_run:source-run"],
        source_ref=f"control-job-event:source-job:4:{event_hash}",
        payload={
            "source_run_id": "source-run",
            "source_job_id": "source-job",
            "source_attempt": 2,
            "completed_event_id": 4,
            "completed_event_payload_sha256": event_hash,
        },
    )


def test_completed_hte_reopens_frozen_target_order_and_original_outcomes(tmp_path: Path) -> None:
    """A fresh owner finishes the frozen scope and preserves each historical outcome."""
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    first = _register_completed_hte_target(service, store, lineage_key="hte-first")
    second = _register_completed_hte_target(service, store, lineage_key="hte-second")
    event = _completed_hte_application_event()
    dependency = service._state.load_dependency(event.dependency_keys[0])
    assert dependency is not None
    packet_refs = tuple(dependency.packet_refs)
    assert set(packet_refs) == {str(first.artifact_id), str(second.artifact_id)}
    application = _CompletedHteValidityApplication(event=event, packet_refs=packet_refs)
    service._state.save_completed_hte_application(application)
    first_outcome = service._apply_event_to_packet(
        packet_ref=packet_refs[0], event=event, bind_hte_evaluation=True
    )
    first_state = service._state.load_packet(packet_refs[0])
    assert first_state is not None
    first_transition = first_state.hte_pending_transitions[event.event_id]
    first_evaluation_ref = first_state.hte_transition_evaluations[event.event_id]
    assert first_evaluation_ref.manifest_profile_sha256 is not None
    assert first_outcome.status == DecisionValidityStatus.STALE
    assert first_transition.packet_ref == packet_refs[0]
    assert first_transition.previous_status == DecisionValidityStatus.ACTIVE
    assert first_transition.current_status == DecisionValidityStatus.STALE
    assert first_transition.reason == event.reason
    assert first_transition.triggered_by_event_id == event.event_id
    assert first_transition.evaluation_ref == str(first_evaluation_ref.artifact_id)
    assert first_transition.review_required == first_outcome.review_required

    fresh_store = FileSystemCAS(tmp_path)
    fresh = DecisionValidityService(fresh_store)
    late_packet = _register_completed_hte_target(fresh, fresh_store, lineage_key="hte-late")
    latest = fresh.mark_packet_trigger(
        packet_ref=packet_refs[0],
        trigger=DecisionTriggerRecord(
            trigger_type=DecisionTriggerType.METRIC_INVALIDATION,
            status=DecisionValidityStatus.WITHDRAWN,
            reason="later_owner_observation",
        ),
    )
    assert latest.status == DecisionValidityStatus.WITHDRAWN

    retry = event.model_copy(update={"recorded_at": datetime(2026, 11, 12, tzinfo=UTC)})
    result = fresh.apply_completed_hte_source_validity_event(event=retry)
    assert tuple(row.decision_packet_ref for row in result) == packet_refs
    assert result[0] == first_outcome
    assert all(row.status == DecisionValidityStatus.STALE for row in result)
    assert fresh.read_current_projection(packet_refs[0]).status == DecisionValidityStatus.WITHDRAWN
    assert fresh._state.load_completed_hte_application(event.dedupe_key) == application
    for packet_ref in packet_refs:
        state = fresh._state.load_packet(packet_ref)
        assert state is not None
        assert [row for row in state.lifecycle_events if row.event_id == event.event_id] == [event]
        assert (
            len(
                [
                    row
                    for row in state.transition_history
                    if row.triggered_by_event_id == event.event_id
                ]
            )
            == 1
        )
    first_after = fresh._state.load_packet(packet_refs[0])
    assert first_after is not None
    first_after_hte_transition = next(
        row for row in first_after.transition_history if row.triggered_by_event_id == event.event_id
    )
    assert first_after_hte_transition == first_transition
    assert first_after.current_status == DecisionValidityStatus.WITHDRAWN
    assert first_after.hte_transition_evaluations[event.event_id] == first_evaluation_ref
    late_state = fresh._state.load_packet(str(late_packet.artifact_id))
    assert late_state is not None
    assert late_state.lifecycle_events == []

    completed = tuple(fresh._state._packet_path(ref).read_bytes() for ref in packet_refs)
    assert fresh.apply_completed_hte_source_validity_event(event=retry) == result
    assert tuple(fresh._state._packet_path(ref).read_bytes() for ref in packet_refs) == completed
    with pytest.raises(ValueError, match="completed_hte_validity_event_conflict"):
        fresh.apply_completed_hte_source_validity_event(
            event=event.model_copy(update={"occurred_at": datetime(2026, 11, 12, tzinfo=UTC)})
        )


@pytest.mark.parametrize("profile_condition", ["wrong-input", "wrong-schema", "withdrawn"])
def test_completed_hte_replay_requires_exact_target_evaluation_profile(
    tmp_path: Path, profile_condition: str
) -> None:
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    packet = _register_completed_hte_target(service, store, lineage_key="hte-profile")
    packet_ref = str(packet.artifact_id)
    event = _completed_hte_application_event()
    (evaluation,) = service.apply_completed_hte_source_validity_event(event=event)
    state = service._state.load_packet(packet_ref)
    assert state is not None
    selected_ref = state.hte_transition_evaluations[event.event_id]
    assert selected_ref.manifest_profile_sha256 is not None
    if profile_condition == "withdrawn":
        selected_path = store._layout.view_manifest_path(
            selected_ref.artifact_id, selected_ref.manifest_profile_sha256
        )
        selected_path.rename(selected_path.with_suffix(".held"))
        assert store.get_manifest(selected_ref.artifact_id).artifact_id == selected_ref.artifact_id
    else:
        profile_packet = packet
        if profile_condition == "wrong-input":
            profile_packet = _register_completed_hte_target(
                service, store, lineage_key="hte-other-profile"
            )
        wrong_profile = store.put_json(
            evaluation.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind=selected_ref.kind,
                media_type=selected_ref.media_type,
                schema=SchemaInfo(
                    name="polisyos.scientist.DecisionValidityEvaluation",
                    version="2.0" if profile_condition == "wrong-schema" else "1.0",
                ),
                inputs=[InputRef(artifact_id=profile_packet.artifact_id, role="decision_packet")],
            ),
            return_selected_profile=True,
        )
        assert wrong_profile.artifact_id == selected_ref.artifact_id
        assert wrong_profile.manifest_profile_sha256 != selected_ref.manifest_profile_sha256
        service._state.save_packet(
            state.model_copy(update={"hte_transition_evaluations": {event.event_id: wrong_profile}})
        )

    fresh = DecisionValidityService(FileSystemCAS(tmp_path))
    packet_path = fresh._state._packet_path(packet_ref)
    before = packet_path.read_bytes()
    with pytest.raises(RuntimeError, match="completed_hte_validity_target_evaluation_unresolved"):
        fresh.apply_completed_hte_source_validity_event(event=event)
    assert packet_path.read_bytes() == before


def test_completed_hte_legacy_dedupe_requires_original_denominator(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    packet = _register_completed_hte_target(service, store, lineage_key="hte-legacy")
    packet_ref = str(packet.artifact_id)
    event = _completed_hte_application_event()
    service._state.save_dedupe_event_id(event.dedupe_key, event.event_id)
    dedupe_path = service._state._dedupe_path(event.dedupe_key)
    legacy_record = dedupe_path.read_bytes()
    before = service._state.load_packet(packet_ref)

    with pytest.raises(
        RuntimeError, match="completed_hte_validity_historical_denominator_not_established"
    ):
        service.apply_completed_hte_source_validity_event(event=event)

    assert dedupe_path.read_bytes() == legacy_record
    assert service._state.load_packet(packet_ref) == before


def _semantic_epoch_manifest(
    *,
    scope: semantic_epoch_runtime.EpochScopeIdentity,
    label: str,
    requested_query_context_ref: str,
    predecessor_refs: tuple[str, ...],
) -> semantic_epoch_runtime.SemanticEpochManifest:
    """Build one valid, self-bound manifest for a Runtime transition fixture."""

    def digest(value: str) -> str:
        return "sha256:" + hashlib.sha256(value.encode()).hexdigest()

    values: dict[str, object] = {
        "schema_version": "polisyos.epoch.semantic-manifest.v1",
        "scope_identity": scope.model_dump(mode="json"),
        "authority_purpose": "decision_validity_epoch_transition",
        "valid_effect_coordinate_ref": digest("valid-effect"),
        "visibility_knowledge_cutoff_ref": digest("knowledge-cutoff"),
        "purpose_admission_cutoff_ref": digest("purpose-cutoff"),
        "requested_query_context_ref": requested_query_context_ref,
        "boundary_registry_content_hash": digest("boundary-registry"),
        "facet_registry_content_hash": digest("facet-registry"),
        "boundary_denominator_hash": digest(f"boundary:{label}"),
        "facet_denominator_hash": digest("facet-denominator"),
        "boundary_semantic_hashes": [digest(f"boundary-semantic:{label}")],
        "facet_semantic_hashes": [digest("facet-semantic")],
        "predecessor_refs": list(predecessor_refs),
    }
    manifest_content_hash = semantic_epoch_runtime._model_hash(
        semantic_epoch_runtime._MANIFEST_PREFIX,
        values,
    )
    return semantic_epoch_runtime.SemanticEpochManifest(
        **values,
        manifest_content_hash=manifest_content_hash,
        epoch_ref=semantic_epoch_runtime._sha256(
            semantic_epoch_runtime._EPOCH_PREFIX,
            manifest_content_hash.encode(),
        ),
    )


@dataclass(frozen=True)
class _RuntimeReconciliationFixture:
    store: FileSystemCAS
    provenance: ArtifactRef
    verifier: _AppointedEpochVerifier
    service: DecisionValidityService
    transition_ref: ArtifactRef
    transition_raw_hash: str
    query_ref: str
    snapshot: object
    reader: object
    producer: object
    runtime_targets: tuple[ArtifactRef, ...]
    packet_refs: tuple[str, ...]


def _runtime_reconciliation_fixture(
    tmp_path: Path,
    *,
    runtime_target_count: int = 1,
    zero_impact_target_indices: tuple[int, ...] = (),
    certificate_membership: str | None = None,
) -> _RuntimeReconciliationFixture:
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        EpochTransitionDenominatorReconciliationProducer,
        EpochTransitionDenominatorReconciliationReader,
    )
    from polisyos.runtime.quality.epoch_validity_cascade import (
        DerivationRecipeBinding,
        bind_certificate_to_epoch,
        epoch_dependency_outer_denominator_ref,
    )

    store = FileSystemCAS(tmp_path / "cas")
    provenance = _put_json(
        store,
        {"verifier": "appointed"},
        kind="chronology.epoch_transition_verifier",
    )
    verifier = _AppointedEpochVerifier(provenance)
    service = DecisionValidityService(store, epoch_transition_verifier=verifier)
    query_ref = "sha256:" + "2" * 64
    authority_purpose = "decision_validity_epoch_transition"
    runtime_source = _put_json(
        store,
        {"runtime": "epoch-source"},
        kind="runtime.epoch_dependency_source",
    )
    runtime_targets = tuple(
        _put_json(
            store,
            {"runtime": f"epoch-target-{ordinal}"},
            kind="runtime.epoch_dependency_target",
        )
        for ordinal in range(runtime_target_count)
    )
    graph_edges = tuple(
        EpochDependencyEdge(
            source_ref=runtime_source,
            target_ref=target,
            relation="invalidates",
            authority_purpose=authority_purpose,
        )
        for target in runtime_targets
    )
    graph = EpochDependencyGraph(
        edges=graph_edges,
        denominator_ref=_semantic_hash(
            "polisyos.epoch.dependency-graph.v1",
            {"edges": graph_edges},
        ),
    )
    epoch_scope = semantic_epoch_runtime.build_epoch_scope_identity(
        schema_profile="polisyos.epoch.decision-validity-test-scope.v1",
        identity_bytes=b"epoch-denominator-focused-falsifier",
    )
    previous_epoch = _semantic_epoch_manifest(
        scope=epoch_scope,
        label="focused-previous",
        requested_query_context_ref=query_ref,
        predecessor_refs=(),
    )
    current_epoch = _semantic_epoch_manifest(
        scope=epoch_scope,
        label="focused-current",
        requested_query_context_ref=query_ref,
        predecessor_refs=(previous_epoch.epoch_ref,),
    )
    certificates = ()
    if certificate_membership is not None:
        recipe = DerivationRecipeBinding(
            recipe_ref=_put_json(
                store,
                {"recipe": "reconciliation-certificate"},
                kind="epoch.derivation_recipe",
            ),
            recipe_content_hash="sha256:" + "5" * 64,
            recipe_schema_profile_ref="sha256:" + "6" * 64,
            input_roles=("certificate",),
        )
        certificate_rows = tuple(
            bind_certificate_to_epoch(
                certificate_ref=_put_json(
                    store,
                    {"certificate": ordinal},
                    kind="decision.certificate",
                ),
                certificate_content_hash="sha256:" + str(ordinal + 7) * 64,
                epoch=previous_epoch,
                input_certificate_refs=(),
                recipe=recipe,
                canonical_producer_ref="producer://decision-validity",
                authority_purpose=authority_purpose,
                native_coordinate_refs=("sha256:" + "a" * 64,),
                rule_schema_profile_refs=("sha256:" + "b" * 64,),
            )
            for ordinal in range(2)
        )
        canonical_certificates = tuple(
            sorted(
                certificate_rows,
                key=lambda row: (
                    str(row.certificate_ref.artifact_id),
                    row.certificate_ref.kind,
                    row.certificate_ref.media_type,
                ),
            )
        )
        certificates = (
            (canonical_certificates[0], canonical_certificates[0])
            if certificate_membership == "duplicate"
            else tuple(reversed(canonical_certificates))
        )
    outer_ref = epoch_dependency_outer_denominator_ref(
        certificate_bindings=certificates,
        dependency_graph=graph,
    )
    transition = build_epoch_validity_transition(
        previous_epoch=previous_epoch,
        current_epoch=current_epoch,
        certificates=certificates,
        dependency_graph=graph,
        target_vector=resolve_owner_target_dispositions(
            advisory_events=(),
            owner_dispositions=(),
            dependency_graph=graph,
        ),
        dependency_denominator_ref=outer_ref,
        adjudication_denominator_ref="sha256:" + "4" * 64,
        requested_query_context_ref=query_ref,
        authority_purpose=authority_purpose,
    )
    transition_ref = store.put_bytes(
        _canonical_bytes(transition),
        _epoch_transition_artifact_write_options(),
    )
    transition_raw_hash = (
        "sha256:" + hashlib.sha256(store.get_bytes(transition_ref.artifact_id)).hexdigest()
    )

    dependency_key = "epoch::focused-owner"
    packet_ref = _register_reconciliation_packet(
        service,
        store,
        dependency_key=dependency_key,
        dependency_artifact_id=str(runtime_targets[0].artifact_id),
        lineage_key="epoch_lineage_focused_owner",
    )
    dependency_keys = [dependency_key]
    for target_index in zero_impact_target_indices:
        zero_key = f"epoch::zero-impact-{target_index}"
        service._state.save_dependency(
            _DecisionDependencyIndex(
                dependency_key=zero_key,
                dependency_kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                artifact_id=str(runtime_targets[target_index].artifact_id),
                packet_refs=[],
                lineage_keys=[],
            )
        )
        dependency_keys.append(zero_key)
    sorted_dependency_keys = tuple(sorted(dependency_keys))
    snapshot = service.persist_epoch_impact_snapshot(
        dependency_keys=sorted_dependency_keys,
        requested_query_context_ref=query_ref,
    )
    verifier.receipt = EpochTransitionVerificationReceipt(
        transition_artifact_ref=transition_ref,
        transition_content_hash=transition_raw_hash,
        requested_query_context_ref=query_ref,
        authority_purpose=authority_purpose,
        verifier_provenance_ref=provenance,
        dependency_keys=sorted_dependency_keys,
        dependency_denominator_ref=snapshot.snapshot.decision_impact_denominator_ref,
        adjudication_denominator_ref=transition.adjudication_denominator_ref,
        targets=(
            EpochValidityBatchTarget(
                packet_ref=packet_ref,
                decision_lineage_key="epoch_lineage_focused_owner",
                dependency_key=dependency_key,
                status=DecisionValidityStatus.STALE,
                reason="epoch_advanced",
            ),
        ),
        predicate_class="independently_reconciled",
    )
    reader = EpochTransitionDenominatorReconciliationReader(
        store=store,
        verifier_provenance_ref=provenance,
    )
    producer = EpochTransitionDenominatorReconciliationProducer(
        store=store,
        verifier_provenance_ref=provenance,
    )
    return _RuntimeReconciliationFixture(
        store=store,
        provenance=provenance,
        verifier=verifier,
        service=service,
        transition_ref=transition_ref,
        transition_raw_hash=transition_raw_hash,
        query_ref=query_ref,
        snapshot=snapshot,
        reader=reader,
        producer=producer,
        runtime_targets=runtime_targets,
        packet_refs=(packet_ref,),
    )


def _valid_epoch_impact_snapshot_contract():
    from polisyos.core.contracts.decision_validity import (
        DecisionValidityEpochImpactOwnerRow,
        DecisionValidityEpochImpactSnapshot,
        DecisionValidityEpochImpactTarget,
    )

    owner_rows = (
        DecisionValidityEpochImpactOwnerRow(
            dependency_key="epoch::a",
            dependency_kind=DecisionDependencyKind.SEMANTIC_EPOCH,
            artifact_id="sha256:" + "a" * 64,
            packet_refs=("packet-a",),
            lineage_keys=("lineage-a",),
        ),
        DecisionValidityEpochImpactOwnerRow(
            dependency_key="epoch::b",
            dependency_kind=DecisionDependencyKind.SEMANTIC_EPOCH,
            artifact_id="sha256:" + "b" * 64,
            packet_refs=("packet-b",),
            lineage_keys=("lineage-b",),
        ),
    )
    targets = (
        DecisionValidityEpochImpactTarget(
            packet_ref="packet-a",
            dependency_key="epoch::a",
            decision_lineage_key="lineage-a",
        ),
        DecisionValidityEpochImpactTarget(
            packet_ref="packet-b",
            dependency_key="epoch::b",
            decision_lineage_key="lineage-b",
        ),
    )
    return DecisionValidityEpochImpactSnapshot.build(
        requested_query_context_ref="sha256:" + "c" * 64,
        requested_dependency_keys=("epoch::a", "epoch::b"),
        owner_rows=owner_rows,
        targets=targets,
    )


@pytest.mark.parametrize(
    "case",
    [
        "requested-key-order",
        "requested-key-duplicate",
        "owner-row-order",
        "owner-row-duplicate",
        "packet-order",
        "packet-duplicate",
        "lineage-order",
        "lineage-duplicate",
        "target-order",
        "target-duplicate",
        "wrong-kind",
        "self-hash",
    ],
)
def test_epoch_impact_snapshot_contract_rejects_noncanonical_members(case: str) -> None:
    """Canonical snapshot membership cannot be reordered, duplicated, or substituted."""

    from pydantic import ValidationError

    from polisyos.core.contracts.decision_validity import DecisionValidityEpochImpactSnapshot

    valid = _valid_epoch_impact_snapshot_contract()
    payload = valid.model_dump(mode="json")
    if case == "requested-key-order":
        payload["requested_dependency_keys"] = list(reversed(payload["requested_dependency_keys"]))
    elif case == "requested-key-duplicate":
        payload["requested_dependency_keys"] = ["epoch::a", "epoch::a"]
    elif case == "owner-row-order":
        payload["owner_rows"] = list(reversed(payload["owner_rows"]))
    elif case == "owner-row-duplicate":
        payload["owner_rows"] = [payload["owner_rows"][0], payload["owner_rows"][0]]
    elif case == "packet-order":
        payload["owner_rows"][0]["packet_refs"] = ["packet-z", "packet-a"]
    elif case == "packet-duplicate":
        payload["owner_rows"][0]["packet_refs"] = ["packet-a", "packet-a"]
    elif case == "lineage-order":
        payload["owner_rows"][0]["lineage_keys"] = ["lineage-z", "lineage-a"]
    elif case == "lineage-duplicate":
        payload["owner_rows"][0]["lineage_keys"] = ["lineage-a", "lineage-a"]
    elif case == "target-order":
        payload["targets"] = list(reversed(payload["targets"]))
    elif case == "target-duplicate":
        payload["targets"] = [payload["targets"][0], payload["targets"][0]]
    elif case == "wrong-kind":
        payload["owner_rows"][0]["dependency_kind"] = DecisionDependencyKind.DATASET.value
    else:
        payload["snapshot_content_hash"] = "sha256:" + "f" * 64

    with pytest.raises(ValidationError):
        DecisionValidityEpochImpactSnapshot.model_validate(payload)


def test_epoch_impact_snapshot_persists_exact_manifest_and_readback(tmp_path) -> None:
    """Snapshot authority is exact CAS bytes plus its fixed manifest profile."""

    store = FileSystemCAS(tmp_path / "cas")
    service = DecisionValidityService(store)
    epoch_owner = _put_json(store, {"epoch": "owner"}, kind="runtime.epoch_target")
    packet_ref = _register_reconciliation_packet(
        service,
        store,
        dependency_key="epoch::snapshot",
        dependency_artifact_id=str(epoch_owner.artifact_id),
        lineage_key="lineage-snapshot",
    )

    persisted = service.persist_epoch_impact_snapshot(
        dependency_keys=("epoch::snapshot",),
        requested_query_context_ref="sha256:" + "c" * 64,
    )
    exact = service.resolve_epoch_impact_snapshot(handle=persisted.handle)
    manifest = store.get_manifest(persisted.handle.snapshot_ref.artifact_id)

    assert exact == persisted
    assert exact.snapshot_bytes == store.get_bytes(persisted.handle.snapshot_ref.artifact_id)
    assert exact.snapshot_bytes == to_canonical_bytes(
        exact.snapshot.model_dump(mode="json"), CanonSpec()
    )
    assert exact.handle.snapshot_content_hash == exact.snapshot.snapshot_content_hash
    assert exact.snapshot.targets[0].packet_ref == packet_ref
    assert exact.handle.snapshot_ref.kind == "scientist.decision_validity_epoch_impact_snapshot"
    assert exact.handle.snapshot_ref.media_type == "application/json"
    assert manifest.kind == exact.handle.snapshot_ref.kind
    assert manifest.media_type == exact.handle.snapshot_ref.media_type
    assert manifest.artifact_schema == SchemaInfo(
        name="polisyos.decision-validity.epoch-impact-snapshot.v1",
        version="1.0",
    )
    assert manifest.canon == CanonInfo.from_spec(CanonSpec())
    assert str(exact.handle.snapshot_ref.artifact_id) == (
        "sha256:" + hashlib.sha256(exact.snapshot_bytes).hexdigest()
    )

    for bad_ref in (
        exact.handle.snapshot_ref.model_copy(update={"kind": "wrong.kind"}),
        exact.handle.snapshot_ref.model_copy(update={"media_type": "application/octet-stream"}),
    ):
        with pytest.raises(
            RuntimeError,
            match="decision_validity_epoch_impact_snapshot_unresolved",
        ):
            service.resolve_epoch_impact_snapshot(
                handle=exact.handle.model_copy(update={"snapshot_ref": bad_ref})
            )


def test_epoch_impact_snapshot_for_targets_enumerates_all_owner_keys(tmp_path) -> None:
    """A verifier cannot omit a second owner key for the same Runtime target."""

    store = FileSystemCAS(tmp_path / "cas")
    service = DecisionValidityService(store)
    target = _put_json(store, {"target": "selected"}, kind="runtime.epoch_target")
    outside = _put_json(store, {"target": "outside"}, kind="runtime.epoch_target")
    selected_packets = {
        _register_reconciliation_packet(
            service,
            store,
            dependency_key=key,
            dependency_artifact_id=str(target.artifact_id),
            lineage_key=f"lineage-{key}",
        )
        for key in ("epoch::a", "epoch::b")
    }
    _register_reconciliation_packet(
        service,
        store,
        dependency_key="epoch::outside",
        dependency_artifact_id=str(outside.artifact_id),
        lineage_key="lineage-outside",
    )
    service._state.save_dependency(
        _DecisionDependencyIndex(
            dependency_key="epoch::zero-impact",
            dependency_kind=DecisionDependencyKind.SEMANTIC_EPOCH,
            artifact_id=str(target.artifact_id),
        )
    )

    persisted = service.persist_epoch_impact_snapshot_for_targets(
        target_refs=(target,),
        requested_query_context_ref="sha256:" + "c" * 64,
    )

    assert persisted.snapshot.requested_dependency_keys == (
        "epoch::a",
        "epoch::b",
        "epoch::zero-impact",
    )
    assert {row.packet_ref for row in persisted.snapshot.targets} == selected_packets
    assert service.resolve_epoch_impact_snapshot(handle=persisted.handle) == persisted


@pytest.mark.parametrize("corruption", ["unreadable-row", "missing-row", "wrong-filename"])
def test_epoch_impact_snapshot_for_targets_refuses_incomplete_owner_index(
    tmp_path, corruption: str
) -> None:
    """A hidden or malformed owner member cannot turn a partial scan into complete evidence."""

    store = FileSystemCAS(tmp_path / "cas")
    service = DecisionValidityService(store)
    target = _put_json(store, {"target": "selected"}, kind="runtime.epoch_target")
    _register_reconciliation_packet(
        service,
        store,
        dependency_key="epoch::selected",
        dependency_artifact_id=str(target.artifact_id),
        lineage_key="lineage-selected",
    )
    owner_path = service._state._dependency_path("epoch::selected")
    if corruption == "unreadable-row":
        (owner_path.parent / "unclassified.json").write_text("{", encoding="utf-8")
    elif corruption == "missing-row":
        owner_path.unlink()
    else:
        owner_path.rename(owner_path.parent / "wrong-owner-key.json")

    with pytest.raises(RuntimeError, match="^decision_validity_owner_state_corrupt$"):
        service.persist_epoch_impact_snapshot_for_targets(
            target_refs=(target,),
            requested_query_context_ref="sha256:" + "c" * 64,
        )


def test_epoch_impact_snapshot_for_targets_rejects_false_artifact_profile(tmp_path) -> None:
    """Target selection resolves actual bytes and manifest instead of trusting an ID label."""

    store = FileSystemCAS(tmp_path / "cas")
    service = DecisionValidityService(store)
    target = _put_json(store, {"target": "selected"}, kind="runtime.epoch_target")
    with pytest.raises(ValueError, match="^dependency_denominator_unresolved$"):
        service.persist_epoch_impact_snapshot_for_targets(
            target_refs=(target.model_copy(update={"kind": "wrong.target"}),),
            requested_query_context_ref="sha256:" + "c" * 64,
        )


def test_epoch_impact_snapshot_resolver_normalizes_backend_key_error(tmp_path) -> None:
    """A backend lookup miss remains inside the snapshot resolver error boundary."""

    from polisyos.core.contracts.decision_validity import (
        DecisionValidityEpochImpactSnapshotHandle,
    )

    class _ManifestMissCAS(FileSystemCAS):
        def get_manifest(self, artifact_id):
            raise KeyError(str(artifact_id))

    service = DecisionValidityService(_ManifestMissCAS(tmp_path / "cas"))
    handle = DecisionValidityEpochImpactSnapshotHandle(
        snapshot_ref=ArtifactRef(
            artifact_id="sha256:" + "a" * 64,
            kind="scientist.decision_validity_epoch_impact_snapshot",
            media_type="application/json",
        ),
        snapshot_content_hash="sha256:" + "b" * 64,
    )

    with pytest.raises(
        RuntimeError,
        match="^decision_validity_epoch_impact_snapshot_unresolved$",
    ):
        service.resolve_epoch_impact_snapshot(handle=handle)


def test_epoch_impact_snapshot_preserves_two_packets_in_one_lineage(tmp_path) -> None:
    """The owner keeps both packet targets while deduplicating their shared lineage."""

    store = FileSystemCAS(tmp_path / "cas")
    service = DecisionValidityService(store)
    epoch_owner = _put_json(store, {"epoch": "owner"}, kind="runtime.epoch_target")
    packet_refs = tuple(
        sorted(
            _register_reconciliation_packet(
                service,
                store,
                dependency_key="epoch::shared-lineage",
                dependency_artifact_id=str(epoch_owner.artifact_id),
                lineage_key="lineage-shared",
                policy_fingerprint=f"policy-shared-{version}",
            )
            for version in ("v1", "v2")
        )
    )
    assert len(set(packet_refs)) == 2

    persisted = service.persist_epoch_impact_snapshot(
        dependency_keys=("epoch::shared-lineage",),
        requested_query_context_ref="sha256:" + "c" * 64,
    )

    assert persisted.snapshot.owner_rows[0].packet_refs == packet_refs
    assert persisted.snapshot.owner_rows[0].lineage_keys == ("lineage-shared",)
    assert tuple(
        (target.packet_ref, target.decision_lineage_key) for target in persisted.snapshot.targets
    ) == tuple((packet_ref, "lineage-shared") for packet_ref in packet_refs)


@pytest.mark.parametrize("profile_failure", ["schema", "canon", "noncanonical-bytes"])
def test_epoch_impact_snapshot_exact_reader_rejects_profile_or_byte_drift(
    tmp_path,
    profile_failure: str,
) -> None:
    """A shaped snapshot DTO cannot substitute for exact manifest and byte verification."""

    from polisyos.core.contracts.decision_validity import DecisionValidityEpochImpactSnapshotHandle

    snapshot = _valid_epoch_impact_snapshot_contract()
    canonical = to_canonical_bytes(snapshot.model_dump(mode="json"), CanonSpec())
    raw = canonical if profile_failure != "noncanonical-bytes" else b" " + canonical
    schema = SchemaInfo(
        name=(
            "wrong.snapshot.schema"
            if profile_failure == "schema"
            else "polisyos.decision-validity.epoch-impact-snapshot.v1"
        ),
        version="1.0",
    )
    canon = CanonInfo.from_spec(
        CanonSpec(forbid_floats=False) if profile_failure == "canon" else CanonSpec()
    )
    store = FileSystemCAS(tmp_path / profile_failure)
    ref = store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind="scientist.decision_validity_epoch_impact_snapshot",
            media_type="application/json",
            schema=schema,
            canon=canon,
        ),
    )
    service = DecisionValidityService(store)

    with pytest.raises(
        RuntimeError,
        match="decision_validity_epoch_impact_snapshot_unresolved",
    ):
        service.resolve_epoch_impact_snapshot(
            handle=DecisionValidityEpochImpactSnapshotHandle(
                snapshot_ref=ref,
                snapshot_content_hash=snapshot.snapshot_content_hash,
            )
        )


def test_strict_snapshot_refuses_nullable_owner_but_legacy_digest_is_unchanged(tmp_path) -> None:
    """Strict persistence must not strengthen the nullable legacy owner resolver."""

    store = FileSystemCAS(tmp_path / "cas")
    service = DecisionValidityService(store)
    packet_ref = _register_reconciliation_packet(
        service,
        store,
        dependency_key="epoch::nullable",
        dependency_artifact_id="sha256:" + "a" * 64,
        lineage_key="lineage-nullable",
    )
    owner = service._state.load_dependency("epoch::nullable")
    assert owner is not None
    service._state.save_dependency(owner.model_copy(update={"artifact_id": None}))
    expected_rows = [
        {
            "dependency_key": "epoch::nullable",
            "dependency_kind": "semantic_epoch",
            "artifact_id": None,
            "packet_refs": [packet_ref],
            "lineage_keys": ["lineage-nullable"],
        }
    ]
    expected_digest = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(expected_rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    )

    targets, digest = service._resolve_epoch_target_denominator(
        dependency_keys=("epoch::nullable",)
    )
    assert targets == {(packet_ref, "epoch::nullable", "lineage-nullable")}
    assert digest == expected_digest
    before_ids = tuple(store.iter_artifact_ids())

    with pytest.raises(ValueError, match="epoch_impact_snapshot_artifact_id_unresolved"):
        service.persist_epoch_impact_snapshot(
            dependency_keys=("epoch::nullable",),
            requested_query_context_ref="sha256:" + "c" * 64,
        )

    assert tuple(store.iter_artifact_ids()) == before_ids


def _valid_epoch_reconciliation_binding(*, batch_id: str = "batch-a", **updates):
    from polisyos.core.contracts.decision_validity import (
        EpochDenominatorReconciliationAdmissionBinding,
    )

    values = {
        "batch_id": batch_id,
        "transition_artifact_ref": ArtifactRef(
            artifact_id="sha256:" + "1" * 64,
            kind="polisyos.epoch.validity_transition",
            media_type="application/vnd.polisyos.chronology+json",
        ),
        "transition_content_hash": "sha256:" + "2" * 64,
        "requested_query_context_ref": "sha256:" + "3" * 64,
        "decision_impact_denominator_ref": "sha256:" + "4" * 64,
        "scientist_snapshot_ref": ArtifactRef(
            artifact_id="sha256:" + "5" * 64,
            kind="scientist.decision_validity_epoch_impact_snapshot",
            media_type="application/json",
        ),
        "scientist_snapshot_content_hash": "sha256:" + "6" * 64,
        "verifier_provenance_ref": ArtifactRef(
            artifact_id="sha256:" + "7" * 64,
            kind="chronology.epoch_transition_verifier",
            media_type="application/json",
        ),
        "reconciliation_receipt_ref": ArtifactRef(
            artifact_id="sha256:" + "8" * 64,
            kind="polisyos.epoch.transition_denominator_reconciliation_receipt",
            media_type="application/vnd.polisyos.chronology+json",
        ),
        "reconciliation_receipt_content_hash": "sha256:" + "9" * 64,
    }
    values.update(updates)
    return EpochDenominatorReconciliationAdmissionBinding.build(**values)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        (
            "transition_artifact_ref",
            ArtifactRef(
                artifact_id="sha256:" + "a" * 64,
                kind="polisyos.epoch.validity_transition",
                media_type="application/vnd.polisyos.chronology+json",
            ),
        ),
        ("transition_content_hash", "sha256:" + "a" * 64),
        ("requested_query_context_ref", "sha256:" + "a" * 64),
        ("decision_impact_denominator_ref", "sha256:" + "a" * 64),
        (
            "scientist_snapshot_ref",
            ArtifactRef(
                artifact_id="sha256:" + "a" * 64,
                kind="scientist.decision_validity_epoch_impact_snapshot",
                media_type="application/json",
            ),
        ),
        ("scientist_snapshot_content_hash", "sha256:" + "a" * 64),
        (
            "verifier_provenance_ref",
            ArtifactRef(
                artifact_id="sha256:" + "a" * 64,
                kind="chronology.epoch_transition_verifier",
                media_type="application/json",
            ),
        ),
        (
            "reconciliation_receipt_ref",
            ArtifactRef(
                artifact_id="sha256:" + "a" * 64,
                kind="polisyos.epoch.transition_denominator_reconciliation_receipt",
                media_type="application/vnd.polisyos.chronology+json",
            ),
        ),
        ("reconciliation_receipt_content_hash", "sha256:" + "a" * 64),
    ],
)
def test_epoch_reconciliation_admission_binding_is_idempotent_and_conflicts(
    tmp_path,
    field: str,
    replacement: object,
) -> None:
    """The first valid binding wins; identical retries alone are idempotent."""

    state = _DecisionValidityStateStore(FileSystemCAS(tmp_path / field))
    binding = _valid_epoch_reconciliation_binding()
    with state.owner_transaction(), state.epoch_batch_transaction():
        assert state.save_epoch_reconciliation_admission_binding(binding) == binding
        assert state.save_epoch_reconciliation_admission_binding(binding) == binding
        with pytest.raises(
            ValueError,
            match="epoch_denominator_reconciliation_admission_conflict",
        ):
            state.save_epoch_reconciliation_admission_binding(
                _valid_epoch_reconciliation_binding(**{field: replacement})
            )
    assert state.load_epoch_reconciliation_admission_binding(binding.batch_id) == binding
    assert state.list_epoch_reconciliation_admission_bindings() == (binding,)
    assert binding.handle.reconciliation_receipt_ref == binding.reconciliation_receipt_ref
    assert "handle" not in binding.model_dump(mode="json")


def test_epoch_reconciliation_admission_binding_supports_path_state_store(tmp_path) -> None:
    """The write-once binding works with the state store's accepted Path constructor."""

    state = _DecisionValidityStateStore(tmp_path)
    binding = _valid_epoch_reconciliation_binding()

    with state.owner_transaction(), state.epoch_batch_transaction():
        assert state.save_epoch_reconciliation_admission_binding(binding) == binding

    assert state.load_epoch_reconciliation_admission_binding(binding.batch_id) == binding


def test_epoch_reconciliation_admission_binding_two_writers_keep_one_winner(
    tmp_path,
) -> None:
    """Independent writers retain one durable binding without replacement or temp residue."""

    state_a = _DecisionValidityStateStore(tmp_path)
    state_b = _DecisionValidityStateStore(tmp_path)
    binding_a = _valid_epoch_reconciliation_binding()
    binding_b = _valid_epoch_reconciliation_binding(transition_content_hash="sha256:" + "a" * 64)
    barrier = threading.Barrier(2)
    result_lock = threading.Lock()
    outcomes: list[tuple[object, object]] = []

    def write_binding(
        state: _DecisionValidityStateStore,
        binding: object,
    ) -> None:
        try:
            barrier.wait(5)
            result = state.save_epoch_reconciliation_admission_binding(binding)
        except BaseException as exc:
            result = exc
        with result_lock:
            outcomes.append((binding, result))

    writers = (
        threading.Thread(target=write_binding, args=(state_a, binding_a)),
        threading.Thread(target=write_binding, args=(state_b, binding_b)),
    )
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(10)
    assert all(not writer.is_alive() for writer in writers)

    successes = tuple(
        (submitted, result)
        for submitted, result in outcomes
        if not isinstance(result, BaseException)
    )
    conflicts = tuple(result for _, result in outcomes if isinstance(result, BaseException))
    assert len(successes) == 1
    assert successes[0][1] == successes[0][0]
    assert len(conflicts) == 1
    assert isinstance(conflicts[0], ValueError)
    assert str(conflicts[0]) == "epoch_denominator_reconciliation_admission_conflict"

    winner = successes[0][0]
    loser = binding_b if winner == binding_a else binding_a
    binding_path = state_a._epoch_reconciliation_admissions / (
        f"{state_a.make_key(binding_a.batch_id)}.json"
    )
    winner_bytes = binding_path.read_bytes()
    reopened = _DecisionValidityStateStore(tmp_path)
    assert reopened.load_epoch_reconciliation_admission_binding(binding_a.batch_id) == winner
    with pytest.raises(
        ValueError,
        match="^epoch_denominator_reconciliation_admission_conflict$",
    ):
        reopened.save_epoch_reconciliation_admission_binding(loser)
    assert binding_path.read_bytes() == winner_bytes
    assert tuple(binding_path.parent.glob(f".{binding_path.name}.*.tmp")) == ()


@pytest.mark.parametrize("corruption", ["malformed", "noncanonical", "address", "self-hash"])
def test_epoch_reconciliation_admission_binding_rejects_corrupt_winner(
    tmp_path,
    corruption: str,
) -> None:
    """Malformed, noncanonical, or misaddressed winner state is owner corruption."""

    state = _DecisionValidityStateStore(FileSystemCAS(tmp_path / corruption))
    requested = _valid_epoch_reconciliation_binding(batch_id="batch-requested")
    path = state._epoch_reconciliation_admissions / (f"{state.make_key(requested.batch_id)}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    if corruption == "malformed":
        path.write_bytes(b"{not-json")
    elif corruption == "noncanonical":
        path.write_bytes(json.dumps(requested.model_dump(mode="json"), indent=2).encode("utf-8"))
    else:
        winner = _valid_epoch_reconciliation_binding(
            batch_id=("batch-requested" if corruption == "self-hash" else "batch-other")
        )
        winner_payload = winner.model_dump(mode="json")
        if corruption == "self-hash":
            winner_payload["binding_content_hash"] = "sha256:" + "f" * 64
        path.write_bytes(to_canonical_bytes(winner_payload, CanonSpec()))

    with pytest.raises(RuntimeError, match="decision_validity_owner_state_corrupt"):
        state.load_epoch_reconciliation_admission_binding(requested.batch_id)


def test_no_reconciliation_reader_preserves_legacy_admission_and_lazy_state(tmp_path) -> None:
    """A reader-unaware service retains legacy admission behavior and filesystem effects."""

    store, service, _, transition, query_ref, packet_rows = _epoch_batch_fixture(
        tmp_path,
        packet_count=1,
    )
    binding_dir = tmp_path / "decision_validity" / "epoch_reconciliation_admissions"
    assert not binding_dir.exists()
    assert all(
        store.get_manifest(artifact_id).kind != "scientist.decision_validity_epoch_impact_snapshot"
        for artifact_id in store.iter_artifact_ids()
    )

    receipt = service.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )
    restarted = DecisionValidityService(store)

    assert receipt.schema_version == "polisyos.decision-validity.epoch-batch-receipt.v1"
    assert (
        receipt.dependency_denominator_ref
        == service._resolve_epoch_target_denominator(dependency_keys=("epoch::owner-fixture",))[1]
    )
    assert service._state.list_epoch_pending() == ()
    assert service._state.list_epoch_reconciliation_admission_bindings() == ()
    assert not binding_dir.exists()
    assert all(
        store.get_manifest(artifact_id).kind != "scientist.decision_validity_epoch_impact_snapshot"
        for artifact_id in store.iter_artifact_ids()
    )
    assert service.read_current_projection(packet_rows[0][0]).status == DecisionValidityStatus.STALE
    with pytest.raises(ValueError, match="verifier_not_configured"):
        restarted.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )


@pytest.mark.parametrize("runtime_membership", ["empty", "other"])
def test_epoch_reconciliation_receipt_rejects_unmapped_zero_impact_owner(
    runtime_membership: str,
) -> None:
    """Every Scientist owner artifact must join Runtime even without impact targets."""

    from pydantic import ValidationError

    from polisyos.core.contracts.decision_validity import (
        DecisionValidityEpochImpactOwnerRow,
        DecisionValidityEpochImpactSnapshot,
        EpochTransitionDenominatorReconciliationReceipt,
    )

    owner = DecisionValidityEpochImpactOwnerRow(
        dependency_key="epoch::zero-impact",
        dependency_kind=DecisionDependencyKind.SEMANTIC_EPOCH,
        artifact_id="sha256:" + "a" * 64,
        packet_refs=(),
        lineage_keys=(),
    )
    snapshot = DecisionValidityEpochImpactSnapshot.build(
        requested_query_context_ref="sha256:" + "b" * 64,
        requested_dependency_keys=(owner.dependency_key,),
        owner_rows=(owner,),
        targets=(),
    )
    runtime_target_refs = (
        ()
        if runtime_membership == "empty"
        else (
            ArtifactRef(
                artifact_id="sha256:" + "c" * 64,
                kind="runtime.epoch_dependency_target",
                media_type="application/json",
            ),
        )
    )

    with pytest.raises(ValidationError, match="epoch_denominator_membership_mismatch"):
        EpochTransitionDenominatorReconciliationReceipt.build(
            requested_query_context_ref=snapshot.requested_query_context_ref,
            verifier_provenance_ref=ArtifactRef(
                artifact_id="sha256:" + "d" * 64,
                kind="chronology.epoch_transition_verifier",
                media_type="application/json",
            ),
            transition_artifact_ref=ArtifactRef(
                artifact_id="sha256:" + "e" * 64,
                kind="polisyos.epoch.validity_transition",
                media_type="application/vnd.polisyos.chronology+json",
            ),
            transition_content_hash="sha256:" + "f" * 64,
            epoch_dependency_denominator_ref="sha256:" + "1" * 64,
            runtime_target_refs=runtime_target_refs,
            scientist_snapshot_ref=ArtifactRef(
                artifact_id="sha256:" + "2" * 64,
                kind="scientist.decision_validity_epoch_impact_snapshot",
                media_type="application/json",
            ),
            scientist_snapshot_content_hash=snapshot.snapshot_content_hash,
            decision_impact_denominator_ref=snapshot.decision_impact_denominator_ref,
            requested_dependency_keys=snapshot.requested_dependency_keys,
            scientist_owner_rows=snapshot.owner_rows,
            scientist_targets=snapshot.targets,
            mapping_rows=(),
        )


def test_epoch_denominator_reconciliation_receipt_refuses_distinct_member_sets(
    tmp_path,
) -> None:
    """A valid pair of owner projections cannot coerce a false member join."""

    store = FileSystemCAS(tmp_path / "cas")
    provenance = _put_json(
        store,
        {"verifier": "appointed"},
        kind="chronology.epoch_transition_verifier",
    )
    verifier = _AppointedEpochVerifier(provenance)
    service = DecisionValidityService(store, epoch_transition_verifier=verifier)
    query_ref = "sha256:" + "2" * 64
    authority_purpose = "decision_validity_epoch_transition"
    runtime_source = _put_json(
        store,
        {"runtime": "epoch-source"},
        kind="runtime.epoch_dependency_source",
    )
    runtime_target = _put_json(
        store,
        {"runtime": "epoch-target"},
        kind="runtime.epoch_dependency_target",
    )
    graph_edges = (
        EpochDependencyEdge(
            source_ref=runtime_source,
            target_ref=runtime_target,
            relation="invalidates",
            authority_purpose=authority_purpose,
        ),
    )
    graph = EpochDependencyGraph(
        edges=graph_edges,
        denominator_ref=_semantic_hash(
            "polisyos.epoch.dependency-graph.v1",
            {"edges": graph_edges},
        ),
    )
    runtime_denominator_payload = {
        "certificate_bindings": (),
        "dependency_graph": graph,
        "target_refs": (runtime_target,),
    }
    runtime_denominator = EpochDependencyDenominatorReceipt(
        denominator_ref=_semantic_hash(
            "polisyos.epoch.dependency-denominator.v1",
            runtime_denominator_payload,
        ),
        **runtime_denominator_payload,
        predicate_class="independently_reconciled",
    )
    target_vector = resolve_owner_target_dispositions(
        advisory_events=(),
        owner_dispositions=(),
        dependency_graph=graph,
    )
    transition_payload = {
        "previous_epoch_ref": "sha256:" + "1" * 64,
        "current_epoch_ref": "sha256:" + "3" * 64,
        "certificate_bindings": (),
        "dependency_graph": graph,
        "target_vector": target_vector,
        "dependency_denominator_ref": runtime_denominator.denominator_ref,
        "adjudication_denominator_ref": "sha256:" + "4" * 64,
        "requested_query_context_ref": query_ref,
        "authority_purpose": authority_purpose,
    }
    transition = EpochValidityTransitionArtifact(
        **transition_payload,
        transition_content_hash=_semantic_hash(
            "polisyos.epoch.validity-transition.v1",
            transition_payload,
        ),
    )
    transition_ref = store.put_bytes(
        _canonical_bytes(transition),
        _epoch_transition_artifact_write_options(),
    )
    transition_bytes = store.get_bytes(transition_ref.artifact_id)
    assert store.verify(transition_ref.artifact_id).ok
    assert EpochValidityTransitionArtifact.model_validate_json(transition_bytes) == transition

    distinct_scientist_owner = _put_json(
        store,
        {"scientist": "different-semantic-epoch-owner"},
        kind="scientist.semantic_epoch_owner",
    )
    assert str(distinct_scientist_owner.artifact_id) != str(runtime_target.artifact_id)
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="epoch_lineage_distinct_member_set",
        policy_fingerprint="epoch_policy_distinct_member_set",
        knowledge_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                    key="epoch::distinct-member-set",
                    artifact_id=str(distinct_scientist_owner.artifact_id),
                )
            ]
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        store,
        {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )
    packet_ref = str(packet.artifact_id)
    service.register_decision_packet(
        packet_ref=packet_ref,
        envelope=envelope,
        baseline=baseline,
    )
    scientist_targets, scientist_digest = service._resolve_epoch_target_denominator(
        dependency_keys=("epoch::distinct-member-set",),
    )
    assert scientist_targets == {
        (
            packet_ref,
            "epoch::distinct-member-set",
            "epoch_lineage_distinct_member_set",
        )
    }
    assert {str(runtime_target.artifact_id)} != {str(distinct_scientist_owner.artifact_id)}
    assert runtime_denominator.denominator_ref != scientist_digest

    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        EpochDenominatorReconciliationNonReceipt,
        EpochTransitionDenominatorReconciliationProducer,
        EpochTransitionDenominatorReconciliationReader,
    )

    snapshot = service.persist_epoch_impact_snapshot(
        dependency_keys=("epoch::distinct-member-set",),
        requested_query_context_ref=query_ref,
    )
    assert snapshot.snapshot.decision_impact_denominator_ref == scientist_digest
    assert {
        (target.packet_ref, target.dependency_key, target.decision_lineage_key)
        for target in snapshot.snapshot.targets
    } == scientist_targets
    verifier.receipt = EpochTransitionVerificationReceipt(
        transition_artifact_ref=transition_ref,
        transition_content_hash="sha256:" + hashlib.sha256(transition_bytes).hexdigest(),
        requested_query_context_ref=query_ref,
        authority_purpose=authority_purpose,
        verifier_provenance_ref=provenance,
        dependency_keys=("epoch::distinct-member-set",),
        dependency_denominator_ref=snapshot.snapshot.decision_impact_denominator_ref,
        adjudication_denominator_ref=transition.adjudication_denominator_ref,
        targets=tuple(
            EpochValidityBatchTarget(
                packet_ref=target.packet_ref,
                decision_lineage_key=target.decision_lineage_key,
                dependency_key=target.dependency_key,
                status=DecisionValidityStatus.STALE,
                reason="epoch_advanced",
            )
            for target in snapshot.snapshot.targets
        ),
        predicate_class="independently_reconciled",
    )
    before = _before_epoch_owner_state(service, (packet_ref,))

    outcome = EpochTransitionDenominatorReconciliationProducer(
        store=store,
        verifier_provenance_ref=provenance,
    ).produce_and_persist(
        transition_artifact_ref=transition_ref,
        scientist_snapshot_handle=snapshot.handle,
        requested_query_context_ref=query_ref,
        authority_purpose=authority_purpose,
    )

    assert isinstance(outcome, EpochDenominatorReconciliationNonReceipt)
    assert outcome.status == "rejected"
    assert outcome.code == "epoch_denominator_membership_mismatch"
    assert outcome.reconciliation_handle is None
    assert _before_epoch_owner_state(service, (packet_ref,)) == before
    assert all(
        store.get_manifest(artifact_id).kind
        != "polisyos.epoch.transition_denominator_reconciliation_receipt"
        for artifact_id in store.iter_artifact_ids()
    )

    configured = DecisionValidityService(
        store,
        epoch_transition_verifier=verifier,
        epoch_denominator_reconciliation_reader=(
            EpochTransitionDenominatorReconciliationReader(
                store=store,
                verifier_provenance_ref=provenance,
            )
        ),
    )
    configured_before = _before_epoch_owner_state(configured, (packet_ref,))
    with pytest.raises(
        ValueError,
        match="^epoch_denominator_membership_mismatch$",
    ):
        configured.admit_epoch_validity_batch(
            transition_artifact_ref=transition_ref,
            requested_query_context_ref=query_ref,
        )
    assert _before_epoch_owner_state(configured, (packet_ref,)) == configured_before
    assert configured._state.list_epoch_pending() == ()
    assert configured.enumerate_completed_epoch_batch_evidence() == ()
    assert all(
        store.get_manifest(artifact_id).kind
        != "polisyos.epoch.transition_denominator_reconciliation_receipt"
        for artifact_id in store.iter_artifact_ids()
    )


def test_epoch_denominator_reconciliation_receipt_bridges_both_owner_definitions(
    tmp_path,
) -> None:
    """One Runtime target can reconcile to two frozen Scientist members."""

    store = FileSystemCAS(tmp_path / "cas")
    provenance = _put_json(
        store,
        {"verifier": "appointed"},
        kind="chronology.epoch_transition_verifier",
    )
    verifier = _AppointedEpochVerifier(provenance)
    service = DecisionValidityService(store, epoch_transition_verifier=verifier)
    epoch_key = "epoch::reconciliation-owner"
    query_ref = "sha256:" + "2" * 64
    authority_purpose = "decision_validity_epoch_transition"
    runtime_source = _put_json(
        store,
        {"runtime": "epoch-source"},
        kind="runtime.epoch_dependency_source",
    )
    runtime_target = _put_json(
        store,
        {"runtime": "epoch-target"},
        kind="runtime.epoch_dependency_target",
    )
    graph_edges = (
        EpochDependencyEdge(
            source_ref=runtime_source,
            target_ref=runtime_target,
            relation="invalidates",
            authority_purpose=authority_purpose,
        ),
    )
    graph = EpochDependencyGraph(
        edges=graph_edges,
        denominator_ref=_semantic_hash(
            "polisyos.epoch.dependency-graph.v1",
            {"edges": graph_edges},
        ),
    )
    runtime_denominator_payload = {
        "certificate_bindings": (),
        "dependency_graph": graph,
        "target_refs": (runtime_target,),
    }
    runtime_denominator = EpochDependencyDenominatorReceipt(
        denominator_ref=_semantic_hash(
            "polisyos.epoch.dependency-denominator.v1",
            runtime_denominator_payload,
        ),
        **runtime_denominator_payload,
        predicate_class="independently_reconciled",
    )
    epoch_scope = semantic_epoch_runtime.build_epoch_scope_identity(
        schema_profile="polisyos.epoch.decision-validity-test-scope.v1",
        identity_bytes=b"epoch-denominator-reconciliation",
    )
    previous_epoch = _semantic_epoch_manifest(
        scope=epoch_scope,
        label="reconciliation-previous",
        requested_query_context_ref=query_ref,
        predecessor_refs=(),
    )
    current_epoch = _semantic_epoch_manifest(
        scope=epoch_scope,
        label="reconciliation-current",
        requested_query_context_ref=query_ref,
        predecessor_refs=(previous_epoch.epoch_ref,),
    )
    assert previous_epoch.epoch_ref != current_epoch.epoch_ref
    transition = build_epoch_validity_transition(
        previous_epoch=previous_epoch,
        current_epoch=current_epoch,
        certificates=(),
        dependency_graph=graph,
        target_vector=resolve_owner_target_dispositions(
            advisory_events=(),
            owner_dispositions=(),
            dependency_graph=graph,
        ),
        dependency_denominator_ref=runtime_denominator.denominator_ref,
        adjudication_denominator_ref="sha256:" + "4" * 64,
        requested_query_context_ref=query_ref,
        authority_purpose=authority_purpose,
    )
    transition_ref = store.put_bytes(
        _canonical_bytes(transition),
        _epoch_transition_artifact_write_options(),
    )
    transition_bytes = store.get_bytes(transition_ref.artifact_id)
    transition_raw_hash = "sha256:" + hashlib.sha256(transition_bytes).hexdigest()
    assert store.verify(transition_ref.artifact_id).ok
    assert EpochValidityTransitionArtifact.model_validate_json(transition_bytes) == transition

    packet_refs = tuple(
        _register_reconciliation_packet(
            service,
            store,
            dependency_key=epoch_key,
            dependency_artifact_id=str(runtime_target.artifact_id),
            lineage_key=f"epoch_lineage_reconciliation_{ordinal}",
        )
        for ordinal in range(2)
    )
    scientist_targets, scientist_digest = service._resolve_epoch_target_denominator(
        dependency_keys=(epoch_key,)
    )
    assert scientist_targets == {
        (packet_refs[0], epoch_key, "epoch_lineage_reconciliation_0"),
        (packet_refs[1], epoch_key, "epoch_lineage_reconciliation_1"),
    }
    assert len(scientist_targets) == 2
    assert len({target[0] for target in scientist_targets}) == 2
    assert len({target[2] for target in scientist_targets}) == 2
    assert runtime_denominator.denominator_ref != scientist_digest

    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        EpochTransitionDenominatorReconciliationHandle,
        EpochTransitionDenominatorReconciliationProducer,
        EpochTransitionDenominatorReconciliationReader,
        PersistedEpochTransitionDenominatorReconciliation,
    )

    snapshot = service.persist_epoch_impact_snapshot(
        dependency_keys=(epoch_key,),
        requested_query_context_ref=query_ref,
    )
    assert snapshot.snapshot.decision_impact_denominator_ref == scientist_digest
    assert {
        (target.packet_ref, target.dependency_key, target.decision_lineage_key)
        for target in snapshot.snapshot.targets
    } == scientist_targets

    verifier.receipt = EpochTransitionVerificationReceipt(
        transition_artifact_ref=transition_ref,
        transition_content_hash=transition_raw_hash,
        requested_query_context_ref=query_ref,
        authority_purpose=authority_purpose,
        verifier_provenance_ref=provenance,
        dependency_keys=(epoch_key,),
        dependency_denominator_ref=snapshot.snapshot.decision_impact_denominator_ref,
        adjudication_denominator_ref=transition.adjudication_denominator_ref,
        targets=tuple(
            EpochValidityBatchTarget(
                packet_ref=target.packet_ref,
                decision_lineage_key=target.decision_lineage_key,
                dependency_key=target.dependency_key,
                status=DecisionValidityStatus.STALE,
                reason="epoch_advanced",
            )
            for target in snapshot.snapshot.targets
        ),
        predicate_class="independently_reconciled",
    )
    producer = EpochTransitionDenominatorReconciliationProducer(
        store=store,
        verifier_provenance_ref=provenance,
    )
    produced = producer.produce_and_persist(
        transition_artifact_ref=transition_ref,
        scientist_snapshot_handle=snapshot.handle,
        requested_query_context_ref=query_ref,
        authority_purpose=authority_purpose,
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)
    first_handle = produced.handle
    reader = EpochTransitionDenominatorReconciliationReader(
        store=store,
        verifier_provenance_ref=provenance,
    )

    # The first sidecar is resolved from CAS, not reconstructed from a DTO.
    first_exact = reader.resolve_exact(handle=first_handle)
    first_receipt = first_exact.receipt
    assert first_exact.receipt_bytes == store.get_bytes(
        first_handle.reconciliation_receipt_ref.artifact_id
    )
    assert first_receipt.transition_artifact_ref == transition_ref
    assert first_receipt.transition_content_hash == transition_raw_hash
    assert first_receipt.scientist_snapshot_ref == snapshot.handle.snapshot_ref
    assert first_receipt.scientist_snapshot_content_hash == snapshot.handle.snapshot_content_hash
    assert first_receipt.epoch_dependency_denominator_ref == runtime_denominator.denominator_ref
    assert first_receipt.decision_impact_denominator_ref == (
        snapshot.snapshot.decision_impact_denominator_ref
    )
    assert (
        first_receipt.epoch_dependency_denominator_ref
        != first_receipt.decision_impact_denominator_ref
    )
    assert tuple(row.runtime_target_ref for row in first_receipt.mapping_rows) == (
        runtime_target,
        runtime_target,
    )
    assert {
        (row.packet_ref, row.dependency_key, row.decision_lineage_key)
        for row in first_receipt.mapping_rows
    } == scientist_targets
    assert {row.dependency_artifact_id for row in first_receipt.mapping_rows} == {
        str(runtime_target.artifact_id)
    }

    service = DecisionValidityService(
        store,
        epoch_transition_verifier=verifier,
        epoch_denominator_reconciliation_reader=reader,
    )
    receipt = service.admit_epoch_validity_batch(
        transition_artifact_ref=transition_ref,
        requested_query_context_ref=query_ref,
    )
    binding_rows = service._state.list_epoch_reconciliation_admission_bindings()
    assert len(binding_rows) == 1
    binding = binding_rows[0]
    assert binding.batch_id == receipt.batch_id
    assert binding.reconciliation_receipt_ref == first_handle.reconciliation_receipt_ref
    assert binding.reconciliation_receipt_content_hash == (
        first_handle.reconciliation_receipt_content_hash
    )
    assert binding.scientist_snapshot_ref == snapshot.handle.snapshot_ref
    assert receipt.dependency_denominator_ref == snapshot.snapshot.decision_impact_denominator_ref
    assert receipt.dependency_denominator_ref != first_receipt.epoch_dependency_denominator_ref
    assert receipt.targets == tuple(
        EpochValidityBatchTarget(
            packet_ref=target.packet_ref,
            decision_lineage_key=target.decision_lineage_key,
            dependency_key=target.dependency_key,
            status=DecisionValidityStatus.STALE,
            reason="epoch_advanced",
        )
        for target in snapshot.snapshot.targets
    )
    assert all(
        service.read_current_projection(packet_ref).status == DecisionValidityStatus.STALE
        for packet_ref in packet_refs
    )
    assert service._state.list_epoch_pending() == ()
    completed = service.enumerate_completed_epoch_batch_evidence()
    assert len(completed) == 1
    assert completed[0].receipt == receipt

    late_packet_ref = _register_reconciliation_packet(
        service,
        store,
        dependency_key=epoch_key,
        dependency_artifact_id=str(runtime_target.artifact_id),
        lineage_key="epoch_lineage_reconciliation_late_live",
    )
    assert service.read_current_projection(late_packet_ref).status == DecisionValidityStatus.ACTIVE
    later_snapshot = service.persist_epoch_impact_snapshot(
        dependency_keys=(epoch_key,),
        requested_query_context_ref=query_ref,
    )
    assert len(later_snapshot.snapshot.targets) == 3
    assert later_snapshot.snapshot.decision_impact_denominator_ref != scientist_digest
    later = producer.produce_and_persist(
        transition_artifact_ref=transition_ref,
        scientist_snapshot_handle=later_snapshot.handle,
        requested_query_context_ref=query_ref,
        authority_purpose=authority_purpose,
    )
    assert isinstance(later, PersistedEpochTransitionDenominatorReconciliation)
    assert later.handle != first_handle
    later_exact = reader.resolve_exact(handle=later.handle)
    assert later_exact.handle == later.handle
    assert later_exact.receipt_bytes == store.get_bytes(
        later.handle.reconciliation_receipt_ref.artifact_id
    )
    assert later_exact.receipt.transition_artifact_ref == transition_ref
    assert later_exact.receipt.transition_content_hash == transition_raw_hash
    assert later_exact.receipt.scientist_snapshot_ref == later_snapshot.handle.snapshot_ref
    assert later_exact.receipt.scientist_snapshot_content_hash == (
        later_snapshot.handle.snapshot_content_hash
    )
    assert later_exact.receipt.verifier_provenance_ref == provenance
    assert {
        (row.packet_ref, row.dependency_key, row.decision_lineage_key)
        for row in later_exact.receipt.mapping_rows
    } == {
        (target.packet_ref, target.dependency_key, target.decision_lineage_key)
        for target in later_snapshot.snapshot.targets
    }
    restarted_reader = EpochTransitionDenominatorReconciliationReader(
        store=store,
        verifier_provenance_ref=provenance,
    )
    restarted = DecisionValidityService(
        store,
        epoch_transition_verifier=verifier,
        epoch_denominator_reconciliation_reader=restarted_reader,
    )
    before_replay = _before_epoch_owner_state(
        restarted,
        (*packet_refs, late_packet_ref),
    )
    repeated = restarted.admit_epoch_validity_batch(
        transition_artifact_ref=transition_ref,
        requested_query_context_ref=query_ref,
    )
    after_replay = _before_epoch_owner_state(
        restarted,
        (*packet_refs, late_packet_ref),
    )

    assert repeated == receipt
    assert after_replay == before_replay
    assert restarted._state.list_epoch_pending() == ()
    assert restarted._state.list_epoch_reconciliation_admission_bindings() == (binding,)
    assert restarted.enumerate_completed_epoch_batch_evidence()[0].receipt == receipt
    assert (
        restarted.read_current_projection(late_packet_ref).status == DecisionValidityStatus.ACTIVE
    )
    replay_binding = restarted._state.list_epoch_reconciliation_admission_bindings()[0]
    replay_exact = restarted_reader.resolve_exact(
        handle=EpochTransitionDenominatorReconciliationHandle(
            reconciliation_receipt_ref=replay_binding.reconciliation_receipt_ref,
            reconciliation_receipt_content_hash=replay_binding.reconciliation_receipt_content_hash,
        )
    )
    assert replay_exact.handle == first_handle
    assert replay_exact.receipt_bytes == first_exact.receipt_bytes
    assert replay_exact.receipt == first_exact.receipt
    assert replay_binding.reconciliation_receipt_ref != later.handle.reconciliation_receipt_ref


def test_epoch_reconciliation_fresh_scan_retains_unmapped_runtime_target(
    tmp_path: Path,
) -> None:
    """A reader created before publication scans fresh and preserves Runtime surplus."""

    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path, runtime_target_count=2)
    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)

    resolved = fixture.reader.resolve_for_first_admission(
        transition_artifact_ref=fixture.transition_ref,
        transition_content_hash=fixture.transition_raw_hash,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
        scientist_snapshot_handle=fixture.snapshot.handle,
    )

    assert resolved.handle == produced.handle
    assert resolved.receipt.runtime_target_refs == tuple(
        sorted(
            fixture.runtime_targets,
            key=lambda ref: (str(ref.artifact_id), ref.kind, ref.media_type),
        )
    )
    assert tuple(row.runtime_target_ref for row in resolved.receipt.mapping_rows) == (
        fixture.runtime_targets[0],
    )


def test_epoch_reconciliation_maps_zero_impact_owner_without_coercion(
    tmp_path: Path,
) -> None:
    """Every owner row joins exactly once even when it contributes no packet target."""

    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(
        tmp_path,
        runtime_target_count=2,
        zero_impact_target_indices=(1,),
    )
    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )

    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)
    assert len(produced.receipt.scientist_owner_rows) == 2
    assert len(produced.receipt.scientist_targets) == 1
    assert len(produced.receipt.mapping_rows) == 1
    assert produced.receipt.runtime_target_refs == tuple(
        sorted(
            fixture.runtime_targets,
            key=lambda ref: (str(ref.artifact_id), ref.kind, ref.media_type),
        )
    )


def test_epoch_reconciliation_fresh_scan_zero_candidate_is_unavailable(
    tmp_path: Path,
) -> None:
    fixture = _runtime_reconciliation_fixture(tmp_path)

    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unavailable"):
        fixture.reader.resolve_for_first_admission(
            transition_artifact_ref=fixture.transition_ref,
            transition_content_hash=fixture.transition_raw_hash,
            requested_query_context_ref=fixture.query_ref,
            authority_purpose="decision_validity_epoch_transition",
            scientist_snapshot_handle=fixture.snapshot.handle,
        )


def test_epoch_reconciliation_fresh_scan_duplicate_candidate_is_ambiguous(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        EpochTransitionDenominatorReconciliationReader,
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)

    class _DuplicateEnumerationStore:
        root = fixture.store.root

        def __getattr__(self, name: str):
            return getattr(fixture.store, name)

        def iter_artifact_ids(self):
            return [
                *fixture.store.iter_artifact_ids(),
                produced.handle.reconciliation_receipt_ref.artifact_id,
            ]

    reader = EpochTransitionDenominatorReconciliationReader(
        store=_DuplicateEnumerationStore(),
        verifier_provenance_ref=fixture.provenance,
    )
    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_ambiguous"):
        reader.resolve_for_first_admission(
            transition_artifact_ref=fixture.transition_ref,
            transition_content_hash=fixture.transition_raw_hash,
            requested_query_context_ref=fixture.query_ref,
            authority_purpose="decision_validity_epoch_transition",
            scientist_snapshot_handle=fixture.snapshot.handle,
        )


def test_epoch_reconciliation_fresh_scan_malformed_same_kind_is_unresolved(
    tmp_path: Path,
) -> None:
    fixture = _runtime_reconciliation_fixture(tmp_path)
    fixture.store.put_bytes(
        b"{}",
        ArtifactWriteOptions(
            kind="polisyos.epoch.transition_denominator_reconciliation_receipt",
            media_type="application/vnd.polisyos.chronology+json",
            schema=SchemaInfo(
                name="polisyos.epoch-transition-denominator-reconciliation.v1",
                version="1.0",
            ),
            canon=CanonInfo.from_spec(CanonSpec()),
        ),
    )

    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unresolved"):
        fixture.reader.resolve_for_first_admission(
            transition_artifact_ref=fixture.transition_ref,
            transition_content_hash=fixture.transition_raw_hash,
            requested_query_context_ref=fixture.query_ref,
            authority_purpose="decision_validity_epoch_transition",
            scientist_snapshot_handle=fixture.snapshot.handle,
        )


def test_epoch_reconciliation_refuses_wrong_transition_profile_and_provenance(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        EpochTransitionDenominatorReconciliationProducer,
        EpochTransitionDenominatorReconciliationReader,
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    wrong_transition_ref = fixture.transition_ref.model_copy(
        update={"kind": "polisyos.epoch.not-a-validity-transition"}
    )
    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unresolved"):
        fixture.producer.produce_and_persist(
            transition_artifact_ref=wrong_transition_ref,
            scientist_snapshot_handle=fixture.snapshot.handle,
            requested_query_context_ref=fixture.query_ref,
            authority_purpose="decision_validity_epoch_transition",
        )

    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)
    other_provenance = _put_json(
        fixture.store,
        {"verifier": "other-appointed"},
        kind="chronology.epoch_transition_verifier",
    )
    wrong_reader = EpochTransitionDenominatorReconciliationReader(
        store=fixture.store,
        verifier_provenance_ref=other_provenance,
    )
    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unresolved"):
        wrong_reader.resolve_exact(handle=produced.handle)
    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unavailable"):
        EpochTransitionDenominatorReconciliationProducer(
            store=fixture.store,
            verifier_provenance_ref=None,
        ).produce_and_persist(
            transition_artifact_ref=fixture.transition_ref,
            scientist_snapshot_handle=fixture.snapshot.handle,
            requested_query_context_ref=fixture.query_ref,
            authority_purpose="decision_validity_epoch_transition",
        )


@pytest.mark.parametrize("coordinate", ["transition_hash", "query", "purpose"])
def test_epoch_reconciliation_refuses_wrong_source_coordinate(
    tmp_path: Path,
    coordinate: str,
) -> None:
    fixture = _runtime_reconciliation_fixture(tmp_path)
    transition_hash = fixture.transition_raw_hash
    query_ref = fixture.query_ref
    authority_purpose = "decision_validity_epoch_transition"
    if coordinate == "transition_hash":
        transition_hash = "sha256:" + "7" * 64
    elif coordinate == "query":
        query_ref = "sha256:" + "8" * 64
    else:
        authority_purpose = "wrong_authority_purpose"

    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unresolved"):
        fixture.reader.resolve_for_first_admission(
            transition_artifact_ref=fixture.transition_ref,
            transition_content_hash=transition_hash,
            requested_query_context_ref=query_ref,
            authority_purpose=authority_purpose,
            scientist_snapshot_handle=fixture.snapshot.handle,
        )


@pytest.mark.parametrize("certificate_membership", ["duplicate", "out_of_order"])
def test_epoch_reconciliation_exact_transition_rejects_noncanonical_certificates(
    tmp_path: Path,
    certificate_membership: str,
) -> None:
    from polisyos.runtime.quality.epoch_validity_cascade import (
        EpochDependencyDenominatorReceipt,
        _epoch_dependency_target_refs,
    )

    fixture = _runtime_reconciliation_fixture(
        tmp_path,
        certificate_membership=certificate_membership,
    )
    transition = EpochValidityTransitionArtifact.model_validate_json(
        fixture.store.get_bytes(fixture.transition_ref.artifact_id)
    )
    assert fixture.store.verify(fixture.transition_ref.artifact_id).ok
    with pytest.raises(
        ValueError,
        match="epoch_dependency_certificate_denominator_mismatch",
    ):
        EpochDependencyDenominatorReceipt(
            denominator_ref=transition.dependency_denominator_ref,
            certificate_bindings=transition.certificate_bindings,
            dependency_graph=transition.dependency_graph,
            target_refs=_epoch_dependency_target_refs(transition.dependency_graph),
            predicate_class="independently_reconciled",
        )
    before_receipts = tuple(
        artifact_id
        for artifact_id in fixture.store.iter_artifact_ids()
        if fixture.store.get_manifest(artifact_id).kind
        == "polisyos.epoch.transition_denominator_reconciliation_receipt"
    )
    assert before_receipts == ()

    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unresolved"):
        fixture.producer.produce_and_persist(
            transition_artifact_ref=fixture.transition_ref,
            scientist_snapshot_handle=fixture.snapshot.handle,
            requested_query_context_ref=fixture.query_ref,
            authority_purpose="decision_validity_epoch_transition",
        )
    after_receipts = tuple(
        artifact_id
        for artifact_id in fixture.store.iter_artifact_ids()
        if fixture.store.get_manifest(artifact_id).kind
        == "polisyos.epoch.transition_denominator_reconciliation_receipt"
    )
    assert after_receipts == ()


@pytest.mark.parametrize("drift", ["profile", "handle_hash"])
def test_epoch_reconciliation_refuses_snapshot_profile_or_handle_hash(
    tmp_path: Path,
    drift: str,
) -> None:
    from polisyos.core.contracts.decision_validity import (
        DecisionValidityEpochImpactSnapshotHandle,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    if drift == "profile":
        alternate_snapshot = fixture.snapshot.snapshot.model_copy(
            update={"requested_query_context_ref": "sha256:" + "8" * 64}
        )
        alternate_raw = to_canonical_bytes(
            alternate_snapshot.model_dump(mode="json"),
            CanonSpec(),
        )
        alternate_ref = fixture.store.put_bytes(
            alternate_raw,
            ArtifactWriteOptions(
                kind="scientist.decision_validity_epoch_impact_snapshot",
                media_type="application/json",
                schema=SchemaInfo(name="wrong.snapshot.schema", version="1.0"),
                canon=CanonInfo.from_spec(CanonSpec()),
            ),
        )
        alternate_handle = DecisionValidityEpochImpactSnapshotHandle(
            snapshot_ref=alternate_ref,
            snapshot_content_hash=alternate_snapshot.snapshot_content_hash,
        )
    else:
        alternate_handle = DecisionValidityEpochImpactSnapshotHandle(
            snapshot_ref=fixture.snapshot.handle.snapshot_ref,
            snapshot_content_hash="sha256:" + "9" * 64,
        )

    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unresolved"):
        fixture.producer.produce_and_persist(
            transition_artifact_ref=fixture.transition_ref,
            scientist_snapshot_handle=alternate_handle,
            requested_query_context_ref=fixture.query_ref,
            authority_purpose="decision_validity_epoch_transition",
        )


@pytest.mark.parametrize(
    "drift",
    [
        "receipt_schema",
        "receipt_media",
        "receipt_canon",
        "receipt_inputs",
        "receipt_bytes",
        "transition_bytes",
        "snapshot_bytes",
    ],
)
def test_epoch_reconciliation_exact_reader_refuses_profile_or_source_drift(
    tmp_path: Path,
    drift: str,
) -> None:
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)
    if drift.startswith("receipt_") and drift != "receipt_bytes":
        _, manifest_path = fixture.store._paths(
            produced.handle.reconciliation_receipt_ref.artifact_id
        )
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if drift == "receipt_schema":
            payload["schema"]["name"] = "wrong.reconciliation.schema"
        elif drift == "receipt_media":
            payload["media_type"] = "application/json"
        elif drift == "receipt_canon":
            payload["canon"]["version"] = "9.9.9"
        else:
            payload["inputs"] = []
        manifest_path.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
    elif drift == "receipt_bytes":
        receipt_path, _ = fixture.store._paths(
            produced.handle.reconciliation_receipt_ref.artifact_id
        )
        receipt_path.write_bytes(b" " + produced.receipt_bytes)
    elif drift == "transition_bytes":
        transition_path, _ = fixture.store._paths(fixture.transition_ref.artifact_id)
        transition_path.write_bytes(b"corrupt-transition-source")
    else:
        snapshot_path, _ = fixture.store._paths(fixture.snapshot.handle.snapshot_ref.artifact_id)
        snapshot_path.write_bytes(b"corrupt-scientist-snapshot")

    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unresolved"):
        fixture.reader.resolve_exact(handle=produced.handle)


@pytest.mark.parametrize("mapping_drift", ["omitted", "extra", "duplicate"])
def test_epoch_reconciliation_contract_refuses_mapping_denominator_drift(
    tmp_path: Path,
    mapping_drift: str,
) -> None:
    from pydantic import ValidationError

    from polisyos.core.contracts.decision_validity import (
        EpochTransitionDenominatorReconciliationReceipt,
    )
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)
    payload = produced.receipt.model_dump(mode="json")
    mapping_rows = list(payload["mapping_rows"])
    if mapping_drift == "omitted":
        mapping_rows = []
    elif mapping_drift == "duplicate":
        mapping_rows.append(dict(mapping_rows[0]))
    else:
        extra = dict(mapping_rows[0])
        extra["packet_ref"] = "sha256:" + "6" * 64
        extra["decision_lineage_key"] = "epoch_lineage_extra"
        mapping_rows.append(extra)
    payload["mapping_rows"] = mapping_rows

    with pytest.raises(
        ValidationError,
        match="epoch_reconciliation_mapping_denominator_mismatch",
    ):
        EpochTransitionDenominatorReconciliationReceipt.model_validate(payload)


def test_epoch_reconciliation_binding_only_crash_restarts_exact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)
    service = DecisionValidityService(
        fixture.store,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=fixture.reader,
    )
    original_save_pending = service._state.save_epoch_pending

    def crash_before_pending(_pending):
        raise RuntimeError("injected_crash_after_binding")

    monkeypatch.setattr(service._state, "save_epoch_pending", crash_before_pending)
    with pytest.raises(RuntimeError, match="injected_crash_after_binding"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=fixture.transition_ref,
            requested_query_context_ref=fixture.query_ref,
        )
    assert len(service._state.list_epoch_reconciliation_admission_bindings()) == 1
    assert service._state.list_epoch_pending() == ()

    monkeypatch.setattr(service._state, "save_epoch_pending", original_save_pending)
    restarted = DecisionValidityService(
        fixture.store,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=fixture.reader,
    )

    def forbid_fresh_lookup(**_kwargs):
        raise AssertionError("binding replay consulted fresh candidate enumeration")

    def forbid_live_snapshot(**_kwargs):
        raise AssertionError("binding replay consulted live Scientist owner state")

    monkeypatch.setattr(
        fixture.reader,
        "resolve_for_first_admission",
        forbid_fresh_lookup,
    )
    monkeypatch.setattr(
        restarted,
        "persist_epoch_impact_snapshot",
        forbid_live_snapshot,
    )
    receipt = restarted.admit_epoch_validity_batch(
        transition_artifact_ref=fixture.transition_ref,
        requested_query_context_ref=fixture.query_ref,
    )
    assert receipt.state == "completed"
    assert restarted._state.list_epoch_pending() == ()


@pytest.mark.parametrize("existing_state", ["pending", "completed"])
def test_epoch_reconciliation_configured_replay_refuses_missing_binding(
    tmp_path: Path,
    existing_state: str,
) -> None:
    fixture = _runtime_reconciliation_fixture(tmp_path)
    assert fixture.verifier.receipt is not None
    if existing_state == "pending":
        fixture.service._state.save_epoch_pending(
            fixture.service._epoch_pending_from_verification(
                batch_id=_epoch_batch_id(
                    transition_artifact_ref=fixture.transition_ref,
                    requested_query_context_ref=fixture.query_ref,
                ),
                receipt=fixture.verifier.receipt,
            )
        )
    else:
        fixture.service.admit_epoch_validity_batch(
            transition_artifact_ref=fixture.transition_ref,
            requested_query_context_ref=fixture.query_ref,
        )

    configured = DecisionValidityService(
        fixture.store,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=fixture.reader,
    )
    with pytest.raises(ValueError, match="epoch_denominator_reconciliation_unavailable"):
        configured.admit_epoch_validity_batch(
            transition_artifact_ref=fixture.transition_ref,
            requested_query_context_ref=fixture.query_ref,
        )


def test_epoch_reconciliation_conflicting_bound_coordinates_refuse_without_mutation(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)
    service = DecisionValidityService(
        fixture.store,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=fixture.reader,
    )
    service.admit_epoch_validity_batch(
        transition_artifact_ref=fixture.transition_ref,
        requested_query_context_ref=fixture.query_ref,
    )
    before = _before_epoch_owner_state(service, fixture.packet_refs)
    assert fixture.verifier.receipt is not None
    fixture.verifier.receipt = fixture.verifier.receipt.model_copy(
        update={"dependency_denominator_ref": "sha256:" + "9" * 64}
    )

    with pytest.raises(
        ValueError,
        match="epoch_denominator_reconciliation_admission_conflict",
    ):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=fixture.transition_ref,
            requested_query_context_ref=fixture.query_ref,
        )
    assert _before_epoch_owner_state(service, fixture.packet_refs) == before


def test_epoch_reconciliation_bound_provenance_conflicts_before_exact_read(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        EpochTransitionDenominatorReconciliationReader,
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    produced = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(produced, PersistedEpochTransitionDenominatorReconciliation)
    admitted = DecisionValidityService(
        fixture.store,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=fixture.reader,
    )
    admitted.admit_epoch_validity_batch(
        transition_artifact_ref=fixture.transition_ref,
        requested_query_context_ref=fixture.query_ref,
    )
    before = _before_epoch_owner_state(admitted, fixture.packet_refs)
    other_provenance = _put_json(
        fixture.store,
        {"verifier": "other-appointed-reader"},
        kind="chronology.epoch_transition_verifier",
    )
    conflicting_reader = EpochTransitionDenominatorReconciliationReader(
        store=fixture.store,
        verifier_provenance_ref=other_provenance,
    )
    restarted = DecisionValidityService(
        fixture.store,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=conflicting_reader,
    )

    with pytest.raises(
        ValueError,
        match="^epoch_denominator_reconciliation_admission_conflict$",
    ):
        restarted.admit_epoch_validity_batch(
            transition_artifact_ref=fixture.transition_ref,
            requested_query_context_ref=fixture.query_ref,
        )
    assert _before_epoch_owner_state(restarted, fixture.packet_refs) == before


def test_epoch_reconciliation_valid_alternative_sidecar_conflicts_with_frozen_binding(
    tmp_path: Path,
) -> None:
    from polisyos.runtime.quality.epoch_denominator_reconciliation import (
        PersistedEpochTransitionDenominatorReconciliation,
    )

    fixture = _runtime_reconciliation_fixture(tmp_path)
    first = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=fixture.snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(first, PersistedEpochTransitionDenominatorReconciliation)
    service = DecisionValidityService(
        fixture.store,
        epoch_transition_verifier=fixture.verifier,
        epoch_denominator_reconciliation_reader=fixture.reader,
    )
    service.admit_epoch_validity_batch(
        transition_artifact_ref=fixture.transition_ref,
        requested_query_context_ref=fixture.query_ref,
    )
    assert fixture.verifier.receipt is not None
    dependency_key = fixture.verifier.receipt.dependency_keys[0]
    late_packet_ref = _register_reconciliation_packet(
        service,
        fixture.store,
        dependency_key=dependency_key,
        dependency_artifact_id=str(fixture.runtime_targets[0].artifact_id),
        lineage_key="epoch_lineage_valid_alternative",
    )
    later_snapshot = service.persist_epoch_impact_snapshot(
        dependency_keys=(dependency_key,),
        requested_query_context_ref=fixture.query_ref,
    )
    later = fixture.producer.produce_and_persist(
        transition_artifact_ref=fixture.transition_ref,
        scientist_snapshot_handle=later_snapshot.handle,
        requested_query_context_ref=fixture.query_ref,
        authority_purpose="decision_validity_epoch_transition",
    )
    assert isinstance(later, PersistedEpochTransitionDenominatorReconciliation)
    assert later.handle != first.handle
    fixture.verifier.receipt = fixture.verifier.receipt.model_copy(
        update={
            "dependency_denominator_ref": (later_snapshot.snapshot.decision_impact_denominator_ref),
            "targets": (
                *fixture.verifier.receipt.targets,
                EpochValidityBatchTarget(
                    packet_ref=late_packet_ref,
                    decision_lineage_key="epoch_lineage_valid_alternative",
                    dependency_key=dependency_key,
                    status=DecisionValidityStatus.STALE,
                    reason="epoch_advanced",
                ),
            ),
        }
    )
    before = _before_epoch_owner_state(
        service,
        (*fixture.packet_refs, late_packet_ref),
    )

    with pytest.raises(
        ValueError,
        match="^epoch_denominator_reconciliation_admission_conflict$",
    ):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=fixture.transition_ref,
            requested_query_context_ref=fixture.query_ref,
        )
    assert _before_epoch_owner_state(service, (*fixture.packet_refs, late_packet_ref)) == before
    assert service._state.list_epoch_reconciliation_admission_bindings()[0].handle == (first.handle)


def test_epoch_batch_omitted_target_fails_closed(tmp_path) -> None:
    _, service, verifier, transition, query_ref, packet_rows = _epoch_batch_fixture(tmp_path)
    assert verifier.receipt is not None
    verifier.receipt = verifier.receipt.model_copy(
        update={"targets": verifier.receipt.targets[:-1]}
    )

    with pytest.raises(ValueError, match="target_denominator_mismatch"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )

    assert service._state.list_epoch_pending() == ()
    assert all(
        service.read_current_projection(packet_ref).status == DecisionValidityStatus.ACTIVE
        for packet_ref, _ in packet_rows
    )


def test_epoch_batch_reconciles_complete_dependency_denominator(tmp_path) -> None:
    _, service, verifier, transition, query_ref, packet_rows = _epoch_batch_fixture(tmp_path)
    assert verifier.receipt is not None
    verifier.receipt = verifier.receipt.model_copy(
        update={"dependency_denominator_ref": "sha256:" + "9" * 64}
    )

    with pytest.raises(ValueError, match="dependency_denominator_unresolved"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )

    assert service._state.list_epoch_pending() == ()
    assert all(
        service.read_current_projection(packet_ref).status == DecisionValidityStatus.ACTIVE
        for packet_ref, _ in packet_rows
    )


def test_owner_denominator_is_stable_across_operational_timestamp_updates(tmp_path) -> None:
    _, service, _, _, _, _ = _epoch_batch_fixture(tmp_path, packet_count=1)
    keys = ("epoch::owner-fixture",)
    _, before = service._resolve_epoch_target_denominator(dependency_keys=keys)
    owner = service._state.load_dependency(keys[0])
    assert owner is not None
    service._state.save_dependency(owner.model_copy(update={"updated_at": datetime.now(UTC)}))
    _, after = service._resolve_epoch_target_denominator(dependency_keys=keys)

    assert after == before


def test_owner_registration_cannot_escape_a_frozen_epoch_denominator(tmp_path) -> None:
    store, service, _, transition, query_ref, _ = _epoch_batch_fixture(
        tmp_path,
        packet_count=1,
    )
    registration_service = DecisionValidityService(store)
    enumerated = threading.Event()
    release = threading.Event()
    registration_done = threading.Event()
    errors: list[BaseException] = []
    real_resolve = service._resolve_epoch_target_denominator

    def pause_after_enumeration(**kwargs):
        result = real_resolve(**kwargs)
        enumerated.set()
        assert release.wait(5)
        return result

    service._resolve_epoch_target_denominator = pause_after_enumeration  # type: ignore[method-assign]

    def admit() -> None:
        try:
            service.admit_epoch_validity_batch(
                transition_artifact_ref=transition,
                requested_query_context_ref=query_ref,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    envelope = DecisionValidityEnvelope(
        decision_lineage_key="epoch_lineage_late_concurrent",
        policy_fingerprint="epoch_policy_late_concurrent",
        knowledge_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                    key="epoch::owner-fixture",
                    artifact_id="epoch-owner-fixture",
                )
            ]
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        store,
        {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )

    def register() -> None:
        try:
            registration_service.register_decision_packet(
                packet_ref=str(packet.artifact_id),
                envelope=envelope,
                baseline=baseline,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)
        finally:
            registration_done.set()

    admit_thread = threading.Thread(target=admit)
    admit_thread.start()
    assert enumerated.wait(5)
    register_thread = threading.Thread(target=register)
    register_thread.start()
    assert not registration_done.wait(0.1)
    release.set()
    admit_thread.join(5)
    register_thread.join(5)

    assert errors == []
    assert registration_done.is_set()


def test_one_packet_with_two_epoch_keys_is_applied_once_without_losing_relation(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path)
    provenance = _put_json(
        store,
        {"verifier": "appointed"},
        kind="chronology.epoch_transition_verifier",
    )
    verifier = _AppointedEpochVerifier(provenance)
    service = DecisionValidityService(store, epoch_transition_verifier=verifier)
    keys = ("epoch::owner-a", "epoch::owner-b")
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="epoch_lineage_multi_key",
        policy_fingerprint="epoch_policy_multi_key",
        knowledge_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                    key=key,
                    artifact_id=f"artifact::{key}",
                )
                for key in keys
            ]
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        store,
        {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )
    packet_ref = str(packet.artifact_id)
    service.register_decision_packet(packet_ref=packet_ref, envelope=envelope, baseline=baseline)
    transition = _put_json(
        store,
        {"transition": "two-keys"},
        kind="chronology.epoch_transition",
    )
    transition_bytes = store.get_bytes(transition.artifact_id)
    _, denominator_ref = service._resolve_epoch_target_denominator(dependency_keys=keys)
    query_ref = "sha256:" + "2" * 64
    verifier.receipt = EpochTransitionVerificationReceipt(
        transition_artifact_ref=transition,
        transition_content_hash="sha256:" + hashlib.sha256(transition_bytes).hexdigest(),
        requested_query_context_ref=query_ref,
        authority_purpose="decision_validity_epoch_transition",
        verifier_provenance_ref=provenance,
        dependency_keys=keys,
        dependency_denominator_ref=denominator_ref,
        adjudication_denominator_ref="sha256:" + "4" * 64,
        targets=tuple(
            EpochValidityBatchTarget(
                packet_ref=packet_ref,
                decision_lineage_key=envelope.decision_lineage_key,
                dependency_key=key,
                status=DecisionValidityStatus.STALE,
                reason=f"epoch_advanced:{key}",
            )
            for key in keys
        ),
        predicate_class="independently_reconciled",
    )

    receipt = service.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )
    state = service._state.load_packet(packet_ref)

    assert receipt.affected_packet_refs == (packet_ref,)
    assert state is not None
    batch_events = [
        row
        for row in state.lifecycle_events
        if row.payload.get("epoch_batch_id") == receipt.batch_id
    ]
    assert len(batch_events) == 1
    assert tuple(batch_events[0].dependency_keys) == keys
    assert len(batch_events[0].payload["target_dispositions"]) == 2


def test_epoch_batch_persists_complete_pending_freeze_before_first_packet_write(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, service, _, transition, query_ref, packet_rows = _epoch_batch_fixture(tmp_path)
    observed = []

    def crash_before_packet_write(**_kwargs):
        observed.append(service._state.list_epoch_pending())
        raise RuntimeError("injected_crash_before_first_packet")

    monkeypatch.setattr(service, "_apply_event_to_packet", crash_before_packet_write)
    with pytest.raises(RuntimeError, match="injected_crash_before_first_packet"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )

    assert len(observed) == 1
    assert len(observed[0]) == 1
    assert {row.packet_ref for row in observed[0][0].targets} == {
        packet_ref for packet_ref, _ in packet_rows
    }
    assert all(
        service.read_current_projection(packet_ref).status == DecisionValidityStatus.STALE
        for packet_ref, _ in packet_rows
    )


def test_completed_epoch_batch_replay_is_idempotent(tmp_path) -> None:
    store, service, verifier, transition, query_ref, packet_rows = _epoch_batch_fixture(tmp_path)
    receipt = service.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )
    restarted = DecisionValidityService(store, epoch_transition_verifier=verifier)
    repeated = restarted.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )

    assert repeated == receipt
    assert restarted._state.list_epoch_pending() == ()
    assert set(receipt.affected_packet_refs) == {packet_ref for packet_ref, _ in packet_rows}
    evidence = restarted.resolve_completed_epoch_batch_evidence_by_id(batch_id=receipt.batch_id)
    assert evidence.receipt == receipt
    assert evidence.receipt.targets == verifier.receipt.targets
    assert evidence.batch_receipt_ref.kind == ("scientist.decision_validity_epoch_batch_receipt")
    assert evidence.batch_receipt_content_hash == (
        "sha256:" + hashlib.sha256(evidence.receipt_bytes).hexdigest()
    )


def test_strict_epoch_intake_fixture_does_not_establish_transition_producer(tmp_path) -> None:
    """Retain the frozen positive node as an explicit appointment residual.

    The appointed fixture proves the strict owner intake in isolation.  The
    production default separately proves that the absent transition signer and
    producer-identity authority cannot be laundered into that positive result.
    This node therefore does not close the generation-control half of GY-DEF23.
    """

    _, service, verifier, transition, query_ref, packet_rows = _epoch_batch_fixture(
        tmp_path,
        packet_count=2,
    )

    receipt = service.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )

    assert verifier.receipt is not None
    assert receipt.verifier_provenance_ref == verifier.verifier_provenance_ref
    assert receipt.affected_packet_refs == tuple(row[0] for row in packet_rows)
    assert all(
        service.read_current_projection(packet_ref).status == DecisionValidityStatus.STALE
        for packet_ref, _ in packet_rows
    )

    production_store = FileSystemCAS(tmp_path / "production-unappointed")
    production_transition = _put_json(
        production_store,
        {"transition": "unappointed"},
        kind="chronology.epoch_transition",
    )
    production_service = DecisionValidityService(production_store)
    with pytest.raises(ValueError, match="verifier_not_configured"):
        production_service.admit_epoch_validity_batch(
            transition_artifact_ref=production_transition,
            requested_query_context_ref=query_ref,
        )
    assert production_service.state_generation() == 0
    assert production_service._state.list_epoch_pending() == ()


def test_unchanged_epoch_with_new_owner_adjudication_requires_batch(tmp_path) -> None:
    _, service, verifier, transition, query_ref, _ = _epoch_batch_fixture(tmp_path)
    service.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )
    assert verifier.receipt is not None
    verifier.receipt = verifier.receipt.model_copy(
        update={"adjudication_denominator_ref": "sha256:" + "a" * 64}
    )

    with pytest.raises(
        ValueError,
        match="epoch_completed_verification_binding_mismatch",
    ):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )


def test_current_receipt_requires_matching_prior_completed_denominators(tmp_path) -> None:
    _, service, _, transition, query_ref, first_packet_rows = _epoch_batch_fixture(
        tmp_path,
        packet_count=1,
    )
    completed = service.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="epoch_lineage_late",
        policy_fingerprint="epoch_policy_late",
        knowledge_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.SEMANTIC_EPOCH,
                    key="epoch::owner-fixture",
                    artifact_id="epoch-owner-fixture",
                )
            ]
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        service._store,
        {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )
    service.register_decision_packet(
        packet_ref=str(packet.artifact_id),
        envelope=envelope,
        baseline=baseline,
    )

    repeated = service.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )

    assert repeated == completed
    assert repeated.affected_packet_refs == (first_packet_rows[0][0],)
    assert service.read_current_projection(str(packet.artifact_id)).status == (
        DecisionValidityStatus.ACTIVE
    )


def test_epoch_batch_crash_mid_batch_keeps_all_targets_non_current(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, service, verifier, transition, query_ref, packet_rows = _epoch_batch_fixture(tmp_path)
    original = service._apply_event_to_packet
    calls = 0

    def crash_on_second_packet(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected_mid_batch_crash")
        return original(**kwargs)

    monkeypatch.setattr(service, "_apply_event_to_packet", crash_on_second_packet)
    with pytest.raises(RuntimeError, match="injected_mid_batch_crash"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )

    pending = service._state.list_epoch_pending()
    assert len(pending) == 1
    assert pending[0].applied_packet_refs == (packet_rows[0][0],)
    assert all(
        service.read_current_projection(packet_ref).status == DecisionValidityStatus.STALE
        for packet_ref, _ in packet_rows
    )

    monkeypatch.undo()
    restarted = DecisionValidityService(store, epoch_transition_verifier=verifier)
    completed = restarted.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )
    assert completed.affected_packet_refs == tuple(row[0] for row in packet_rows)
    assert restarted._state.list_epoch_pending() == ()
    for packet_ref, _ in packet_rows:
        state = restarted._state.load_packet(packet_ref)
        assert state is not None
        assert (
            len(
                [
                    row
                    for row in state.lifecycle_events
                    if row.payload.get("epoch_batch_id") == completed.batch_id
                ]
            )
            == 1
        )


def test_epoch_batch_resume_is_idempotent(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, service, verifier, transition, query_ref, packet_rows = _epoch_batch_fixture(
        tmp_path,
        packet_count=1,
    )
    original_save_pending = service._state.save_epoch_pending
    save_calls = 0

    def crash_after_packet_write(batch):
        nonlocal save_calls
        save_calls += 1
        if save_calls == 2:
            raise RuntimeError("injected_crash_after_packet_write")
        original_save_pending(batch)

    monkeypatch.setattr(service._state, "save_epoch_pending", crash_after_packet_write)
    with pytest.raises(RuntimeError, match="injected_crash_after_packet_write"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )

    packet_ref = packet_rows[0][0]
    crashed_state = service._state.load_packet(packet_ref)
    assert crashed_state is not None
    assert len(crashed_state.lifecycle_events) == 1
    assert len(crashed_state.lifecycle_jobs) == 1

    monkeypatch.undo()
    restarted = DecisionValidityService(store, epoch_transition_verifier=verifier)
    completed = restarted.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )
    final_state = restarted._state.load_packet(packet_ref)

    assert final_state is not None
    assert completed.affected_packet_refs == (packet_ref,)
    assert len(final_state.lifecycle_events) == 1
    assert len(final_state.lifecycle_jobs) == 1
    assert (
        final_state.lifecycle_jobs[0].trigger_event_id == final_state.lifecycle_events[0].event_id
    )


def test_completed_batch_does_not_mask_corrupt_packet_owner_state(tmp_path) -> None:
    store, service, verifier, transition, query_ref, packet_rows = _epoch_batch_fixture(
        tmp_path,
        packet_count=1,
    )
    service.admit_epoch_validity_batch(
        transition_artifact_ref=transition,
        requested_query_context_ref=query_ref,
    )
    packet_ref = packet_rows[0][0]
    service._state._packet_path(packet_ref).write_text("{}", encoding="utf-8")
    restarted = DecisionValidityService(store, epoch_transition_verifier=verifier)

    with pytest.raises(RuntimeError, match="decision_validity_owner_state_corrupt"):
        restarted.read_current_projection(packet_ref)


def test_epoch_batch_pending_preserves_withdrawn_or_revoked_terminal(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, service, _, transition, query_ref, packet_rows = _epoch_batch_fixture(tmp_path)
    for (packet_ref, _), status in zip(
        packet_rows,
        (DecisionValidityStatus.WITHDRAWN, DecisionValidityStatus.REVOKED),
        strict=True,
    ):
        service.mark_packet_trigger(
            packet_ref=packet_ref,
            trigger=DecisionTriggerRecord(
                trigger_type=DecisionTriggerType.REVOKED,
                status=status,
                reason=f"owner_terminal:{status.value}",
            ),
        )

    def crash_before_packet_write(**_kwargs):
        raise RuntimeError("injected_pending_terminal_crash")

    monkeypatch.setattr(service, "_apply_event_to_packet", crash_before_packet_write)
    with pytest.raises(RuntimeError, match="injected_pending_terminal_crash"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )

    assert tuple(
        service.read_current_projection(packet_ref).status for packet_ref, _ in packet_rows
    ) == (DecisionValidityStatus.WITHDRAWN, DecisionValidityStatus.REVOKED)


def test_generic_event_endpoint_cannot_admit_or_clear_epoch_batch(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, service, _, transition, query_ref, packet_rows = _epoch_batch_fixture(
        tmp_path,
        packet_count=1,
    )

    def crash_before_packet_write(**_kwargs):
        raise RuntimeError("injected_generic_route_pending_batch")

    monkeypatch.setattr(service, "_apply_event_to_packet", crash_before_packet_write)
    with pytest.raises(RuntimeError, match="injected_generic_route_pending_batch"):
        service.admit_epoch_validity_batch(
            transition_artifact_ref=transition,
            requested_query_context_ref=query_ref,
        )
    frozen = service._state.list_epoch_pending()
    monkeypatch.undo()

    with pytest.raises(ValueError, match="semantic_epoch_dependency_requires_owner_batch"):
        service.record_dependency_event(
            event=DecisionDependencyEvent(
                event_id="generic_epoch_bypass",
                dedupe_key="generic_epoch_bypass",
                trigger_type=DecisionTriggerType.HISTORICAL_SEMANTIC_REVISION,
                status=DecisionValidityStatus.ACTIVE,
                reason="caller_claimed_current",
                dependency_keys=["epoch::owner-fixture"],
            )
        )
    assert service._state.list_epoch_pending() == frozen
    assert service.read_current_projection(packet_rows[0][0]).status == DecisionValidityStatus.STALE


def test_decision_validity_service_records_events_dedupes_and_tracks_monitoring(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="lineage_fixture_001",
        policy_fingerprint="policy_fixture_v1",
        normative_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.NORM_PACK,
                    key="norm::fixture_primary",
                    label="Fixture norm pack",
                )
            ]
        ),
        data_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.DATASET,
                    key="dataset::fixture_primary",
                    label="Fixture dataset",
                )
            ]
        ),
        watched_triggers=[
            DecisionTriggerSpec(
                trigger_type=DecisionTriggerType.LAW_CHANGE,
                dependency_keys=["norm::fixture_primary"],
            )
        ],
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    monitoring_contract = DecisionMonitoringContract.model_validate(
        {
            "run_id": "R_validity_fixture",
            "decision_lineage_key": envelope.decision_lineage_key,
            "anchor_at": "2026-03-12T12:00:00Z",
            "metrics": [
                {
                    "metric_id": "policy_cost",
                    "source_metric_id": "policy_cost",
                    "baseline_value": 100.0,
                    "confirm_range": {"lower": 90.0, "upper": 110.0},
                    "refute_range": {"lower": 80.0, "upper": 120.0},
                    "window": {"start_offset_days": 0, "end_offset_days": 30, "grace_days": 7},
                }
            ],
        }
    )
    monitoring_contract_ref = _put_json(
        store,
        monitoring_contract.model_dump(mode="json"),
        kind="scientist.decision_monitoring_contract",
    )
    packet_ref = _put_json(
        store,
        {
            "schema_version": "3.4",
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )

    service.register_decision_packet(
        packet_ref=str(packet_ref.artifact_id),
        envelope=envelope,
        baseline=baseline,
        monitoring_contract_ref=str(monitoring_contract_ref.artifact_id),
    )

    initial_summary = service.get_summary(str(packet_ref.artifact_id))
    assert initial_summary["status"] == "active"
    assert initial_summary["lifecycle"]["scheduled_jobs"] == []
    assert initial_summary["lifecycle"]["monitoring_consent"] is None

    event = DecisionDependencyEvent(
        event_id="decision_evt_fixture_001",
        dedupe_key="decision_evt_fixture_law_change",
        occurred_at=datetime(2026, 3, 12, 13, 0, tzinfo=UTC),
        trigger_type=DecisionTriggerType.LAW_CHANGE,
        status=DecisionValidityStatus.REQUIRES_HUMAN_REVIEW,
        reason="fixture_law_changed",
        dependency_keys=["norm::fixture_primary"],
        source_ref="law://fixture/2026-03-12",
    )

    first = service.record_dependency_event(event=event)
    second = service.record_dependency_event(event=event)

    assert len(first) == 1
    assert len(second) == 1
    assert first[0].status == DecisionValidityStatus.REQUIRES_HUMAN_REVIEW

    summary = service.get_summary(str(packet_ref.artifact_id), force=True)
    assert summary["status"] == "requires_human_review"
    assert len(summary["lifecycle"]["events"]) == 1
    assert len(summary["lifecycle"]["transitions"]) == 1
    assert summary["lifecycle"]["pending_reviews"][0]["trigger_type"] == "law_change"
    assert summary["recommended_action"] == "human_review"

    monitoring_report_ref = _put_json(
        store,
        {"schema_version": "1.0", "overall_verdict": "refuted"},
        kind="scientist.decision_monitoring_report",
    )
    reissue_plan_ref = _put_json(
        store,
        {"schema_version": "1.0", "candidate_action": "refresh_decision"},
        kind="scientist.decision_reissue_plan",
    )
    service.update_feedback_refs(
        str(packet_ref.artifact_id),
        monitoring_contract_ref=str(monitoring_contract_ref.artifact_id),
        monitoring_report_ref=str(monitoring_report_ref.artifact_id),
        reissue_plan_ref=str(reissue_plan_ref.artifact_id),
    )

    refreshed_summary = service.get_summary(str(packet_ref.artifact_id))
    assert not any(
        job["job_kind"] == "scheduled_monitoring"
        for job in refreshed_summary["lifecycle"]["scheduled_jobs"]
    )
    assert refreshed_summary["lifecycle"]["reissue_candidates"] == [
        {"artifact_id": str(reissue_plan_ref.artifact_id)}
    ]


def test_decision_validity_service_applies_sticky_triggers_to_legacy_packets(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    packet_ref = _put_json(
        store,
        {
            "schema_version": "3.4",
            "run_id": "R_legacy_fixture",
            "artifacts": {},
        },
        kind="scientist.decision_packet",
    )

    evaluation = service.mark_packet_trigger(
        packet_ref=str(packet_ref.artifact_id),
        trigger=DecisionTriggerRecord(
            trigger_type=DecisionTriggerType.CONTEXT_PROFILE_DRIFT,
            status=DecisionValidityStatus.REQUIRES_HUMAN_REVIEW,
            reason="target_applicability_changed",
        ),
    )

    assert evaluation.status == DecisionValidityStatus.REQUIRES_HUMAN_REVIEW
    summary = service.get_summary(str(packet_ref.artifact_id), force=True)
    assert summary["status"] == "requires_human_review"
    assert summary["review_required"] is True
    assert summary["lifecycle"]["pending_reviews"][0]["trigger_type"] == "context_profile_drift"


def test_decision_validity_service_accepts_protocol_store_proxy(tmp_path) -> None:
    base_store = FileSystemCAS(tmp_path)
    store = _StoreWithRootProxy(base_store)
    service = DecisionValidityService(store)
    packet_ref = _put_json(
        base_store,
        {"schema_version": "3.4", "run_id": "R_proxy_fixture", "artifacts": {}},
        kind="scientist.decision_packet",
    )

    evaluation = service.mark_packet_trigger(
        packet_ref=str(packet_ref.artifact_id),
        trigger=DecisionTriggerRecord(
            trigger_type=DecisionTriggerType.CONTEXT_PROFILE_DRIFT,
            status=DecisionValidityStatus.REQUIRES_HUMAN_REVIEW,
            reason="proxy_store_support",
        ),
    )

    assert evaluation.status == DecisionValidityStatus.REQUIRES_HUMAN_REVIEW


def test_decision_validity_state_store_load_model_assertion_is_not_swallowed(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "lineage.json"
    path.write_text("{}", encoding="utf-8")

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("lineage-model-broken")

    monkeypatch.setattr(_DecisionLineageState, "model_validate", _boom)

    with pytest.raises(AssertionError, match="lineage-model-broken"):
        _DecisionValidityStateStore._load_model(path, _DecisionLineageState)


def test_load_envelope_assertion_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("envelope-broken")

    monkeypatch.setattr(DecisionValidityEnvelope, "model_validate", _boom)

    with pytest.raises(AssertionError, match="envelope-broken"):
        _load_envelope({"decision_validity_envelope": {}})


def test_load_baseline_assertion_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("baseline-broken")

    monkeypatch.setattr(DecisionValidityEvaluation, "model_validate", _boom)

    with pytest.raises(AssertionError, match="baseline-broken"):
        _load_baseline({"decision_validity_baseline": {}})


def test_partial_typed_hte_request_without_selection_status_warns_from_persisted_basis(
    tmp_path: Path,
) -> None:
    # This is the field-removal falsifier through the persisted service consumer.
    store = FileSystemCAS(tmp_path)
    service = DecisionValidityService(store)
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="completed_hte_partial_request_lineage",
        policy_fingerprint="completed_hte_partial_request_policy",
        data_basis=DecisionBasisSection(
            summary={
                "completed_hte_request_status": "requested",
                "completed_hte_requested_source_run_id": "R_requested_without_selection",
            }
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    packet = _put_json(
        store,
        {
            "schema_version": "3.4",
            "hte": None,
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        kind="scientist.decision_packet",
    )

    evaluation, _ = service.get_evaluation(str(packet.artifact_id), force=True)

    assert evaluation.status == DecisionValidityStatus.WARNING
    assert "completed_hte_selection_status_not_established" in evaluation.reasons
    trigger = next(
        item
        for item in evaluation.triggers
        if item.trigger_type == DecisionTriggerType.METRIC_INVALIDATION
        and item.reason == "completed_hte_selection_status_not_established"
    )
    assert trigger.details["request_status"] == "requested"
    assert trigger.details["selection_status"] is None
    assert trigger.details["requested_source_run_id"] == "R_requested_without_selection"
