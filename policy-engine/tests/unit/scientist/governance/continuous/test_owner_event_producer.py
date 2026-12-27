"""Behavioral witnesses for Claim supersession owner-event production."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import ArtifactRef, ArtifactWriteOptions, ProducerInfo, SchemaInfo
from polisyos.core.artifacts.signing import Ed25519Signer, Ed25519Verifier
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.core.contracts.decision_validity import (
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.scientist.evidence.claims.export import ClaimExportAudience, ClaimLedgerExport
from polisyos.scientist.evidence.claims.head_index import (
    ArtifactStoreDecisionPacketRootRepository,
    ClaimLedgerHeadAdvanced,
    ClaimLedgerHeadResolutionNonReceipt,
    FilesystemArtifactStoreClaimRootWalk,
    _RepositoryClaimLedgerOwner,
    project_claim_ledger_current_head,
)
from polisyos.scientist.evidence.claims.lifecycle import ClaimLifecycleAction
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.evidence.claims.owner_events import (
    CLAIM_OBJECTION_EVENT_KIND,
    OWNER_EVENT_KIND,
    ClaimObjectionAppointment,
    ClaimObjectionAuthority,
    ClaimSupersessionAppointment,
    ClaimSupersessionAuthority,
    _validate_candidate_content,
    persist_claim_objection_appointment,
    persist_claim_supersession_appointment,
    persist_claim_supersession_successor,
    produce_claim_objection_owner_event,
    produce_claim_supersession_owner_event,
    read_claim_objection_candidate,
    read_claim_supersession_candidate,
    resolve_claim_objection_owner_event,
)
from polisyos.scientist.evidence.decision_readiness import DecisionReadiness
from polisyos.scientist.governance.continuous.lifecycle_bridge import (
    build_epoch_claim_lifecycle_bridge,
    load_lifecycle_bridge_result,
)
from polisyos.scientist.governance.continuous.monitors import (
    GovernanceMonitorEvent,
    LegalChangePerturbation,
    SupersessionCandidateRequest,
    persist_governance_monitor_event,
)
from polisyos.scientist.governance.human_review.decisions import persist_review_decision
from polisyos.scientist.governance.human_review.models import (
    HumanReviewDecision,
    HumanReviewPacket,
    ReviewAction,
    ReviewAssignment,
    ReviewAssignmentStatus,
    ReviewerSignature,
)
from polisyos.scientist.governance.human_review.packets import persist_review_packet
from polisyos.scientist.orchestration.orchestrator.decision_card import DecisionCard
from polisyos.scientist.publishing.publisher import (
    _blocked_summary_from_export,
    _claim_summary_from_export,
)
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests.unit.scientist.evidence.claims.test_head_index import (
    _fixture_policy,
    _FixtureIssuanceVerifier,
    _FixturePolicyResolver,
    _FixtureRootIssuer,
    _initialize_owner_from_ledger,
    _initialize_owner_ledger,
)


@pytest.fixture
def owner_event_case(tmp_path: Path):
    """Use explicit synthetic root authority; production defaults remain unappointed."""

    return _build_owner_event_case(tmp_path, store=FileSystemCAS(tmp_path / "cas"))


@pytest.fixture
def claim_objection_case(tmp_path: Path):
    """Use explicit currentness and reviewer appointment fixtures for one objection."""

    with tenant_scope(None, tenant_id="tenant-claim-objection", cell_id="cell-claim-objection"):
        yield _build_claim_objection_case(tmp_path)


def _build_claim_objection_case(tmp_path: Path):
    """Build the scoped owners and exact signed objection artifacts."""

    store = FileSystemCAS(
        tmp_path / "objection-cas",
        tenant_id="tenant-claim-objection",
        cell_id="cell-claim-objection",
        ownership_enforced=True,
    )
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "objection-heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
    )
    run_id = "claim-objection-probe"
    evidence_ref = store.put_bytes(
        b"The fixture evidence resolves for both claims.",
        ArtifactWriteOptions(kind="fixture.claim_objection_evidence", media_type="text/plain"),
    )
    ledger = ClaimLedger(
        run_id=run_id,
        claims=[
            ClaimRecord(
                claim_id=claim_id,
                run_id=run_id,
                claim_type=ClaimType.FACTUAL,
                text=f"Current owner claim {claim_id}.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=[evidence_ref],
            )
            for claim_id in ("target", "sibling")
        ],
    )
    prepared, decision_packet_ref, initial = _initialize_owner_from_ledger(
        owner=owner,
        store=store,
        ledger=ledger,
        selected_packet=True,
    )
    validity_envelope = DecisionValidityEnvelope(
        decision_lineage_key="claim-objection-probe-lineage",
        policy_fingerprint="claim-objection-probe-policy",
    )
    validity = DecisionValidityService(store)
    validity.register_decision_packet(
        packet_ref=str(decision_packet_ref.artifact_id),
        envelope=validity_envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=validity_envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
        ),
        selected_packet_ref=decision_packet_ref,
    )
    assert validity.is_current_selected_packet(decision_packet_ref)
    owner = replace(
        owner,
        completed_batches=validity,
        decision_packet_currentness_reader=validity,
    )
    review_packet = HumanReviewPacket(
        packet_id="review-claim-objection-probe",
        run_id=run_id,
        decision_packet_ref=decision_packet_ref,
        claims_ref=prepared.initial_ledger_ref,
        blocked_claim_ids=["target"],
        assignments=[
            ReviewAssignment(
                assignment_id="review-assignment-1",
                packet_id="review-claim-objection-probe",
                reviewer_id="reviewer-a",
                status=ReviewAssignmentStatus.COMPLETED,
            )
        ],
    )
    review_packet_ref = persist_review_packet(store, review_packet)
    reviewer_key = Ed25519PrivateKey.generate()
    reviewer_signer = Ed25519Signer(reviewer_key)
    reviewer_verifier = Ed25519Verifier()
    reviewer_verifier.add_trusted_key(reviewer_key.public_key(), identity="reviewer-a")

    def persist_decision(action: ReviewAction, decision_id: str) -> ArtifactRef:
        decision = HumanReviewDecision(
            decision_id=decision_id,
            packet_id=review_packet.packet_id,
            run_id=run_id,
            reviewer_id="reviewer-a",
            action=action,
            rationale="The selected claim requires objection review.",
            requested_changes=(
                ["Recheck the claim against its cited evidence."]
                if action is ReviewAction.REQUEST_RERUN
                else []
            ),
            signature=ReviewerSignature(
                reviewer_id="reviewer-a",
                attestation="I reviewed the exact packet.",
            ),
            packet_ref=review_packet_ref,
        )
        ref = persist_review_decision(store, decision)
        store.sign_artifact(ref, reviewer_signer, signer_identity="reviewer-a")
        return ref

    review_decision_ref = persist_decision(ReviewAction.REJECT, "review-decision-1")
    institution_key = Ed25519PrivateKey.generate()
    institution_signer = Ed25519Signer(institution_key)
    institution_verifier = Ed25519Verifier()
    institution_verifier.add_trusted_key(
        institution_key.public_key(), identity="fixture-review-institution"
    )
    now = datetime.now(UTC)
    appointment_ref = persist_claim_objection_appointment(
        store=store,
        appointment=ClaimObjectionAppointment(
            owner_key=prepared.owner_key,
            decision_packet_ref=decision_packet_ref,
            review_packet_ref=review_packet_ref,
            target_claim_id="target",
            reviewer_key_id=reviewer_signer.key_id,
            reviewer_id="reviewer-a",
            valid_from=now - timedelta(minutes=1),
            valid_until=now + timedelta(hours=1),
        ),
        signer=institution_signer,
        signer_identity="fixture-review-institution",
    )
    authority = ClaimObjectionAuthority(
        appointment_ref=appointment_ref,
        appointment_verifier=institution_verifier,
        reviewer_verifier=reviewer_verifier,
    )
    owner = replace(owner, claim_objection_authority=authority)
    return {
        "store": store,
        "decision_validity": validity,
        "validity_envelope": validity_envelope,
        "owner": owner,
        "prepared": prepared,
        "decision_packet_ref": decision_packet_ref,
        "initial": initial,
        "review_packet_ref": review_packet_ref,
        "review_decision_ref": review_decision_ref,
        "reviewer_signer": reviewer_signer,
        "reviewer_verifier": reviewer_verifier,
        "institution_signer": institution_signer,
        "institution_verifier": institution_verifier,
        "persist_decision": persist_decision,
    }


def _build_owner_event_case(tmp_path: Path, *, store):
    """Use the same explicit test authority with the caller's real CAS composition."""

    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store, artifact_root=store.root
        ),
    )
    prepared, packet_ref, initial = _initialize_owner_ledger(
        owner=owner,
        store=store,
        run_id="owner-event-probe",
        claim_id="predecessor",
    )
    evidence_ref = store.put_bytes(
        b"A legal change has been observed, but replacement authority is unappointed.",
        ArtifactWriteOptions(kind="fixture.legal_change", media_type="text/plain"),
    )
    monitor = GovernanceMonitorEvent(
        event_id="supersession-owner-event-probe",
        decision_packet_ref=packet_ref,
        event_type="policy_context_drift",
        severity="block",
        affected_claim_ids=["predecessor"],
        reason="A caller claims that a replacement has been verified.",
        occurred_at=datetime.now(UTC),
        observed_epoch_ref="sha256:" + "e" * 64,
        perturbation=LegalChangePerturbation(legal_change_evidence_ref=evidence_ref),
        metadata={"superseded_by_claim_id": "absent-successor"},
    )
    persisted_monitor = persist_governance_monitor_event(store, monitor)
    from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger

    ledger = _load_append_only_claim_ledger(store, prepared.initial_ledger_ref)
    successor = ledger.current_claims[0].model_copy(
        update={"claim_id": "actual-successor", "text": "The resolved replacement claim."}
    )
    successor_ref = persist_claim_supersession_successor(store=store, claim=successor)
    return store, owner, prepared, initial, persisted_monitor, successor_ref


def _bridge(case, owner=None):
    store, default_owner, _, _, monitor, _ = case
    return build_epoch_claim_lifecycle_bridge(
        completed_batches=None,
        claim_owner=owner or default_owner,
        artifacts=store,
    ).bridge_monitor_event(
        monitor_event_ref=monitor.event_ref,
        actor_id="runtime.control.decision_validity.monitor_event",
    )


def _event(case, *, signer=None):
    store, _, prepared, _, monitor, successor_ref = case
    return produce_claim_supersession_owner_event(
        store=store,
        owner_key=prepared.owner_key,
        monitor_event_ref=monitor.event_ref,
        prior_ledger_ref=prepared.initial_ledger_ref,
        predecessor_claim_id="predecessor",
        successor_claim_ref=successor_ref,
        effective_at=datetime.now(UTC),
        signer=signer,
        signer_identity="fixture-supersession-owner" if signer else None,
    )


def _signed_authority(case, *, wrong_scope=False):
    store, owner, prepared, _, _, _ = case
    grant_key = Ed25519PrivateKey.generate()
    event_key = Ed25519PrivateKey.generate()
    grant_signer, event_signer = Ed25519Signer(grant_key), Ed25519Signer(event_key)
    grant_verifier, event_verifier = Ed25519Verifier(), Ed25519Verifier()
    grant_verifier.add_trusted_key(
        grant_key.public_key(), identity="fixture-appointing-institution"
    )
    event_verifier.add_trusted_key(event_key.public_key(), identity="fixture-supersession-owner")
    scope = prepared.owner_key
    if wrong_scope:
        scope = scope.model_copy(update={"claim_owner_ref": "a-different-owner"})
    now = datetime.now(UTC)
    grant = ClaimSupersessionAppointment(
        owner_key=scope,
        signer_key_id=event_signer.key_id,
        signer_identity="fixture-supersession-owner",
        valid_from=now - timedelta(days=1),
        valid_until=now + timedelta(days=1),
    )
    grant_ref = persist_claim_supersession_appointment(
        store=store,
        appointment=grant,
        signer=grant_signer,
        signer_identity="fixture-appointing-institution",
    )
    authority = ClaimSupersessionAuthority(
        appointment_ref=grant_ref,
        appointment_verifier=grant_verifier,
        event_verifier=event_verifier,
    )
    return replace(owner, owner_event_authority=authority), event_signer


def _requested_case(case, *, effective_at: datetime | None = None):
    store, owner, prepared, initial, monitor, successor_ref = case
    requested = monitor.event.model_copy(
        update={
            "supersession_candidate": SupersessionCandidateRequest(
                predecessor_claim_id="predecessor",
                successor_claim_ref=successor_ref,
                effective_at=effective_at or datetime.now(UTC),
            )
        }
    )
    persisted = persist_governance_monitor_event(store, requested)
    return store, owner, prepared, initial, persisted, successor_ref


def test_monitor_metadata_cannot_advance_current_claim_head(owner_event_case, monkeypatch) -> None:
    """Real monitor/CAS bridge preserves the head despite a claimed replacement."""

    store, owner, prepared, initial, _, _ = owner_event_case
    predecessor_bytes = store.get_bytes(prepared.initial_ledger_ref.artifact_id)
    calls = []
    real_append = _RepositoryClaimLedgerOwner.append_verified_owner_event

    def counted_append(self, **kwargs):
        calls.append(kwargs)
        return real_append(self, **kwargs)

    monkeypatch.setattr(_RepositoryClaimLedgerOwner, "append_verified_owner_event", counted_append)
    result = _bridge(owner_event_case)
    assert load_lifecycle_bridge_result(store, result.result_ref) == result.result
    assert result.result.updated_ledger.events[-1].action == ClaimLifecycleAction.REVIEW_REQUIRED
    assert store.get_bytes(prepared.initial_ledger_ref.artifact_id) == predecessor_bytes
    assert owner.resolve_current(owner_key=prepared.owner_key) == initial.new_head
    assert calls == []


def test_unsigned_candidate_reaches_consumer_with_empty_appointment(owner_event_case) -> None:
    owner_event_case = _requested_case(owner_event_case)
    store, owner, prepared, initial, _, _ = owner_event_case
    result = _bridge(owner_event_case)
    event_ref = ArtifactRef.model_validate(result.result.metadata["owner_event_ref"])
    candidate = read_claim_supersession_candidate(store=store, owner_event_ref=event_ref)
    assert candidate.candidate_status == "candidate"
    assert candidate.successor_claim_id == "actual-successor"
    assert result.result.metadata["owner_event_ref"] == event_ref.model_dump(mode="json")
    assert result.result.owner_event_outcome.code == "claim_owner_event_authority_unappointed"
    assert owner.owner_event_authority is None
    assert owner.resolve_current(owner_key=prepared.owner_key) == initial.new_head


def _assert_signed_owner_event_round_trip(owner_event_case) -> None:
    """Exercise the source producer, independent signatures, CAS append, and current export."""
    owner_event_case = _requested_case(owner_event_case)
    store, _, prepared, initial, _, _ = owner_event_case
    owner, signer = _signed_authority(owner_event_case)
    old_bytes = store.get_bytes(prepared.initial_ledger_ref.artifact_id)
    candidate_bridge = _bridge(owner_event_case, owner)
    event_ref = ArtifactRef.model_validate(candidate_bridge.result.metadata["owner_event_ref"])
    assert candidate_bridge.result.owner_event_outcome.code == "claim_owner_event_rejected"
    store.sign_artifact(event_ref.artifact_id, signer, signer_identity="fixture-supersession-owner")
    bridged = _bridge(owner_event_case, owner)
    assert bridged.result.owner_event_outcome.result_kind == "advanced"
    assert bridged.result.monitor_projection_authority == "advisory"
    assert bridged.result.updated_ledger.events[-1].action is ClaimLifecycleAction.REVIEW_REQUIRED
    assert load_lifecycle_bridge_result(store, bridged.result_ref) == bridged.result
    export = owner.export_current(owner_key=prepared.owner_key, audience=ClaimExportAudience.EXPERT)
    assert isinstance(export, ClaimLedgerExport)
    assert export.superseded_claim_ids == ["predecessor"]
    assert "actual-successor" not in {claim.claim_id for claim in export.claims}
    public = owner.export_current(owner_key=prepared.owner_key, audience=ClaimExportAudience.PUBLIC)
    assert isinstance(public, ClaimLedgerExport)
    assert "actual-successor" not in {claim.claim_id for claim in public.claims}
    current = owner.resolve_current(owner_key=prepared.owner_key)
    assert current.statement.generation == initial.new_head.statement.generation + 1
    assert store.get_bytes(prepared.initial_ledger_ref.artifact_id) == old_bytes
    again = owner.append_verified_owner_event(
        owner_key=prepared.owner_key, owner_event_ref=event_ref
    )
    assert again.new_head == current


def test_signed_owner_event_reaches_current_export_without_editing_predecessor(
    owner_event_case,
) -> None:
    _assert_signed_owner_event_round_trip(owner_event_case)


def test_late_observed_legal_change_keeps_effective_time_separate(owner_event_case) -> None:
    """A retroactive effective date does not reorder the observed lifecycle log."""
    from polisyos.scientist.evidence.claims.lifecycle import ClaimLifecycleEvent

    monitor_time = owner_event_case[4].event.occurred_at
    effective_at = monitor_time - timedelta(hours=1)
    requested_case = _requested_case(owner_event_case, effective_at=effective_at)
    store, _, prepared, _, monitor, _ = requested_case
    owner, signer = _signed_authority(requested_case)
    candidate_bridge = _bridge(requested_case, owner)
    event_ref = ArtifactRef.model_validate(candidate_bridge.result.metadata["owner_event_ref"])
    store.sign_artifact(event_ref.artifact_id, signer, signer_identity="fixture-supersession-owner")

    bridged = _bridge(requested_case, owner)

    assert bridged.result.owner_event_outcome.result_kind == "advanced"
    export = owner.export_current(owner_key=prepared.owner_key, audience=ClaimExportAudience.EXPERT)
    event_rows = [
        ClaimLifecycleEvent.model_validate(row) for row in export.metadata["lifecycle_events"]
    ]
    superseded = next(row for row in event_rows if row.action is ClaimLifecycleAction.SUPERSEDED)
    assert superseded.occurred_at == monitor.event.occurred_at
    assert superseded.effective_at == effective_at
    assert superseded.occurred_at > superseded.effective_at


def test_owner_event_current_export_respects_its_original_appointment_window(
    owner_event_case, monkeypatch
) -> None:
    """Replay the same admitted event only while its signed appointment is valid."""
    import polisyos.scientist.evidence.claims.owner_events as owner_events_module

    requested_case = _requested_case(owner_event_case)
    store, _, prepared, initial, _, _ = requested_case
    owner, signer = _signed_authority(requested_case)
    old_bytes = store.get_bytes(prepared.initial_ledger_ref)
    candidate_bridge = _bridge(requested_case, owner)
    event_ref = ArtifactRef.model_validate(candidate_bridge.result.metadata["owner_event_ref"])
    assert candidate_bridge.result.owner_event_outcome.code == "claim_owner_event_rejected"
    store.sign_artifact(event_ref.artifact_id, signer, signer_identity="fixture-supersession-owner")
    bridged = _bridge(requested_case, owner)
    assert bridged.result.owner_event_outcome.result_kind == "advanced"

    current = owner.resolve_current(owner_key=prepared.owner_key)
    assert not isinstance(current, ClaimLedgerHeadResolutionNonReceipt)
    assert current.statement.generation == initial.new_head.statement.generation + 1
    original_export = owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.EXPERT
    )
    assert isinstance(original_export, ClaimLedgerExport)
    assert original_export.superseded_claim_ids == ["predecessor"]

    authority = owner.owner_event_authority
    assert authority is not None
    appointment_ref = authority.appointment_ref
    appointment = ClaimSupersessionAppointment.model_validate_json(store.get_bytes(appointment_ref))
    event = read_claim_supersession_candidate(store=store, owner_event_ref=event_ref)
    assert event.effective_at <= appointment.valid_until
    retained_refs = (
        appointment_ref,
        event_ref,
        current.head_ref,
        current.statement.ledger_artifact_ref,
        prepared.initial_ledger_ref,
        *current.statement.bridge_result_refs,
    )
    retained_by_identity = {ref.model_dump_json(): ref for ref in retained_refs}
    retained_bytes = {
        identity: store.get_bytes(ref) for identity, ref in retained_by_identity.items()
    }

    replay_at = appointment.valid_until - timedelta(microseconds=1)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return replay_at if tz is None else replay_at.astimezone(tz)

    monkeypatch.setattr(owner_events_module, "datetime", FrozenDateTime)
    assert event.effective_at < replay_at < appointment.valid_until
    replayed = owner.resolve_current(owner_key=prepared.owner_key)
    assert replayed == current
    replayed_export = owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.EXPERT
    )
    assert replayed_export == original_export
    assert (
        owner.append_verified_owner_event(
            owner_key=prepared.owner_key, owner_event_ref=event_ref
        ).new_head
        == current
    )

    replay_at = appointment.valid_until
    expired_head = owner.resolve_current(owner_key=prepared.owner_key)
    assert isinstance(expired_head, ClaimLedgerHeadResolutionNonReceipt)
    assert expired_head.status == "rejected"
    assert expired_head.code == "claim_head_content_mismatch"
    expired_export = owner.export_current(
        owner_key=prepared.owner_key, audience=ClaimExportAudience.EXPERT
    )
    assert isinstance(expired_export, ClaimLedgerHeadResolutionNonReceipt)
    assert expired_export.code == expired_head.code
    assert {
        identity: store.get_bytes(ref) for identity, ref in retained_by_identity.items()
    } == retained_bytes
    assert store.get_bytes(prepared.initial_ledger_ref) == old_bytes


def test_current_head_replay_cannot_substitute_a_new_matching_appointment(owner_event_case) -> None:
    store, _, prepared, _, _, _ = owner_event_case
    owner, signer = _signed_authority(owner_event_case)
    event_ref = _event(owner_event_case, signer=signer)
    admitted = owner.append_verified_owner_event(
        owner_key=prepared.owner_key, owner_event_ref=event_ref
    )
    assert admitted.result_kind == "advanced"
    original = ClaimSupersessionAppointment.model_validate_json(
        store.get_bytes(owner.owner_event_authority.appointment_ref.artifact_id)
    )
    replacement = original.model_copy(
        update={"valid_until": original.valid_until + timedelta(hours=1)}
    )
    grant_key = Ed25519PrivateKey.generate()
    grant_verifier = Ed25519Verifier()
    grant_verifier.add_trusted_key(grant_key.public_key(), identity="fixture-new-institution")
    replacement_ref = persist_claim_supersession_appointment(
        store=store,
        appointment=replacement,
        signer=Ed25519Signer(grant_key),
        signer_identity="fixture-new-institution",
    )
    rebound = replace(
        owner,
        owner_event_authority=replace(
            owner.owner_event_authority,
            appointment_ref=replacement_ref,
            appointment_verifier=grant_verifier,
        ),
    )
    current = rebound.resolve_current(owner_key=prepared.owner_key)
    assert isinstance(current, ClaimLedgerHeadResolutionNonReceipt)
    assert current.code == "claim_head_content_mismatch"


@pytest.mark.parametrize(
    "failure", ["unsigned", "wrong_scope", "revoked", "fake_successor", "wrong_vocabulary"]
)
def test_owner_event_verification_rejects_present_but_unproven_evidence(
    owner_event_case, failure
) -> None:
    store, _, prepared, initial, _, _ = owner_event_case
    owner, signer = _signed_authority(owner_event_case, wrong_scope=failure == "wrong_scope")
    event_ref = _event(owner_event_case, signer=None if failure == "unsigned" else signer)
    if failure == "revoked":
        owner.owner_event_authority.event_verifier.add_revoked_key_id(signer.key_id)
    if failure == "fake_successor":
        event = read_claim_supersession_candidate(store=store, owner_event_ref=event_ref)
        fake = event.model_copy(update={"successor_claim_id": "invented-successor"})
        event_ref = store.put_bytes(
            to_canonical_bytes(fake.model_dump(mode="json"), CanonSpec(forbid_floats=False)),
            ArtifactWriteOptions(
                kind=OWNER_EVENT_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.claim-ledger.supersession-owner-event.v1",
                    version="1",
                ),
            ),
        )
        store.sign_artifact(
            event_ref.artifact_id, signer, signer_identity="fixture-supersession-owner"
        )
    if failure == "wrong_vocabulary":
        event = read_claim_supersession_candidate(store=store, owner_event_ref=event_ref)
        sibling = event.model_dump(mode="json")
        sibling["effective_at"] = datetime.now(UTC).isoformat()
        event_ref = store.put_bytes(
            to_canonical_bytes(sibling, CanonSpec(forbid_floats=False)),
            ArtifactWriteOptions(
                kind="scientist.claims.a_sibling_vocabulary",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.claim-ledger.supersession-owner-event.v1", version="1"
                ),
            ),
        )
        store.sign_artifact(
            event_ref.artifact_id, signer, signer_identity="fixture-supersession-owner"
        )
    outcome = owner.append_verified_owner_event(
        owner_key=prepared.owner_key, owner_event_ref=event_ref
    )
    assert isinstance(outcome, ClaimLedgerHeadResolutionNonReceipt)
    assert outcome.code == "claim_owner_event_rejected"
    assert owner.resolve_current(owner_key=prepared.owner_key) == initial.new_head


def test_signed_claim_objection_advances_only_the_exact_claim_and_replays(
    claim_objection_case,
) -> None:
    """An appointed reviewer objection limits one current claim without rewriting siblings."""

    case = claim_objection_case
    store = case["store"]
    owner = case["owner"]
    prepared = case["prepared"]
    initial = case["initial"]
    candidate = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="target",
    )
    assert isinstance(candidate, ArtifactRef)
    assert candidate.kind == CLAIM_OBJECTION_EVENT_KIND
    event = read_claim_objection_candidate(store=store, owner_event_ref=candidate)
    assert event.authority_purpose == "claim_objection"
    assert event.target_claim_id == "target"
    assert event.decision_packet_ref == case["decision_packet_ref"]
    assert event.review_decision_ref == case["review_decision_ref"]
    old_ledger_bytes = store.get_bytes(prepared.initial_ledger_ref)

    held_owner = replace(owner, claim_objection_authority=None)
    held = held_owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=candidate,
    )
    assert isinstance(held, ClaimLedgerHeadResolutionNonReceipt)
    assert held.code == "claim_objection_authority_unappointed"
    assert owner.resolve_current(owner_key=prepared.owner_key) == initial.new_head

    admitted = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=candidate,
    )
    assert isinstance(admitted, ClaimLedgerHeadAdvanced)
    current = owner.resolve_current(owner_key=prepared.owner_key)
    assert not isinstance(current, ClaimLedgerHeadResolutionNonReceipt)
    assert current.statement.generation == initial.new_head.statement.generation + 1

    from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger

    old_ledger = _load_append_only_claim_ledger(store, prepared.initial_ledger_ref)
    current_ledger = _load_append_only_claim_ledger(store, current.statement.ledger_artifact_ref)
    assert current_ledger.current_claims == old_ledger.current_claims
    assert [claim.claim_id for claim in current_ledger.current_claims] == ["target", "sibling"]
    objection = current_ledger.events[-1]
    assert objection.action is ClaimLifecycleAction.REVIEW_REQUIRED
    assert objection.claim_id == "target"
    assert objection.effective_at == event.decided_at
    assert objection.reviewer_refs == [case["review_decision_ref"]]
    assert store.get_bytes(prepared.initial_ledger_ref) == old_ledger_bytes

    public_export = owner.export_current(
        owner_key=prepared.owner_key,
        audience=ClaimExportAudience.PUBLIC,
    )
    assert isinstance(public_export, ClaimLedgerExport)
    assert public_export.metadata["lifecycle_limitation_by_claim"] == {"target": "review_required"}
    public_claims = {claim.claim_id: claim for claim in public_export.claims}
    assert public_claims["target"].visible is False
    assert public_claims["sibling"].visible is True

    current_head = owner.resolve_current(owner_key=prepared.owner_key)
    assert not isinstance(current_head, ClaimLedgerHeadResolutionNonReceipt)
    current_projection = project_claim_ledger_current_head(
        head=current_head,
        claim_export=public_export,
    )
    card_payload = {
        "schema_version": "1.1",
        "run_id": public_export.run_id,
        "audience": "public",
        "continuous_governance": {"status": "valid"},
        "trust_provenance": {"continuous_governance_status": "valid"},
        "claim_current_head": current_projection.model_dump(mode="json"),
        "claim_ledger_summary": _claim_summary_from_export(public_export),
        "blocked_claim_summary": _blocked_summary_from_export(public_export),
        "claim_ledger_export": public_export.model_dump(mode="json"),
    }
    card = DecisionCard.from_decision_grade_export(
        SimpleNamespace(run_id=public_export.run_id, audience="public", payload=card_payload)
    )
    assert card.decision_status == "valid"
    assert card.decision_suitability == "limited"
    assert card.decision_can_authorize_action is False
    assert "claim_ledger_summary.review_required_claim_ids=present" in card.decision_warnings

    expert_export = owner.export_current(
        owner_key=prepared.owner_key,
        audience=ClaimExportAudience.EXPERT,
    )
    assert isinstance(expert_export, ClaimLedgerExport)
    expert_claims = {claim.claim_id: claim for claim in expert_export.claims}
    assert expert_claims["target"].visible is True
    assert expert_claims["sibling"].visible is True
    assert expert_export.metadata["lifecycle_limitation_by_claim"] == {"target": "review_required"}
    replayed = owner.resolve_current(owner_key=prepared.owner_key)
    assert replayed == current
    duplicate = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=candidate,
    )
    assert isinstance(duplicate, ClaimLedgerHeadAdvanced)
    assert duplicate.new_head == current

    validity = case["decision_validity"]
    successor_packet_ref = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "packet_revision": "superseding-duplicate-replay",
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
        return_selected_profile=True,
    )
    envelope = case["validity_envelope"]
    validity.register_decision_packet(
        packet_ref=str(successor_packet_ref.artifact_id),
        envelope=envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
        ),
        selected_packet_ref=successor_packet_ref,
        expected_head_packet_ref=case["decision_packet_ref"],
    )
    assert not validity.is_current_selected_packet(event.decision_packet_ref)
    replay_after_supersession = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=candidate,
    )
    assert isinstance(replay_after_supersession, ClaimLedgerHeadAdvanced)
    assert replay_after_supersession.new_head == current


def test_claim_objection_requires_the_exact_registered_current_packet_head(
    claim_objection_case,
) -> None:
    case = claim_objection_case
    store = case["store"]
    owner = case["owner"]
    packet_ref = case["decision_packet_ref"]
    validity = case["decision_validity"]
    prepared = case["prepared"]

    candidate = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="target",
    )
    assert isinstance(candidate, ArtifactRef)
    assert validity.is_current_selected_packet(packet_ref)
    default_view = ArtifactRef(
        artifact_id=packet_ref.artifact_id,
        kind=packet_ref.kind,
        media_type=packet_ref.media_type,
    )
    assert not validity.is_current_selected_packet(default_view)

    missing_reader = replace(owner, decision_packet_currentness_reader=None)
    missing = missing_reader.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=candidate,
    )
    assert isinstance(missing, ClaimLedgerHeadResolutionNonReceipt)
    assert (missing.status, missing.code) == (
        "not_established",
        "claim_objection_decision_currentness_not_established",
    )

    changed_unregistered_packet = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "packet_revision": "unregistered",
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
        return_selected_profile=True,
    )
    assert not validity.is_current_selected_packet(changed_unregistered_packet)

    current_packet = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "packet_revision": "successor",
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
        return_selected_profile=True,
    )
    envelope = case["validity_envelope"]
    validity.register_decision_packet(
        packet_ref=str(current_packet.artifact_id),
        envelope=envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
        ),
        selected_packet_ref=current_packet,
        expected_head_packet_ref=packet_ref,
    )
    assert validity.is_current_selected_packet(current_packet)
    assert not validity.is_current_selected_packet(packet_ref)
    assert resolve_claim_objection_owner_event(
        store=store,
        owner_event_ref=candidate,
        authority=owner.claim_objection_authority,
        expected_owner_key=prepared.owner_key,
    )

    stale = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=candidate,
    )
    assert isinstance(stale, ClaimLedgerHeadResolutionNonReceipt)
    assert stale.code == "claim_objection_decision_packet_not_current"
    assert owner.resolve_current(owner_key=prepared.owner_key) == case["initial"].new_head


def test_claim_objection_appointment_rotation_replays_history_and_limits_old_scope(
    claim_objection_case,
) -> None:
    """A later exact appointment can write while prior grants remain replayable."""

    case = claim_objection_case
    store = case["store"]
    owner = case["owner"]
    prepared = case["prepared"]
    first_candidate = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="target",
    )
    assert isinstance(first_candidate, ArtifactRef)
    first = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=first_candidate,
    )
    assert isinstance(first, ClaimLedgerHeadAdvanced)
    after_first = owner.resolve_current(owner_key=prepared.owner_key)
    assert not isinstance(after_first, ClaimLedgerHeadResolutionNonReceipt)

    review_packet = HumanReviewPacket(
        packet_id="review-claim-objection-rotated",
        run_id="claim-objection-probe",
        decision_packet_ref=case["decision_packet_ref"],
        claims_ref=after_first.statement.ledger_artifact_ref,
        blocked_claim_ids=["sibling"],
        assignments=[
            ReviewAssignment(
                assignment_id="review-assignment-rotated",
                packet_id="review-claim-objection-rotated",
                reviewer_id="reviewer-a",
                status=ReviewAssignmentStatus.COMPLETED,
            )
        ],
    )
    review_packet_ref = persist_review_packet(store, review_packet)
    decision = HumanReviewDecision(
        decision_id="review-decision-rotated",
        packet_id=review_packet.packet_id,
        run_id=review_packet.run_id,
        reviewer_id="reviewer-a",
        action=ReviewAction.REQUEST_RERUN,
        rationale="The sibling needs its own exact review decision.",
        requested_changes=["Recheck the sibling claim against its cited evidence."],
        signature=ReviewerSignature(
            reviewer_id="reviewer-a",
            attestation="I reviewed the rotated packet.",
        ),
        packet_ref=review_packet_ref,
    )
    decision_ref = persist_review_decision(store, decision)
    store.sign_artifact(
        decision_ref,
        case["reviewer_signer"],
        signer_identity="reviewer-a",
    )
    institution_key = case["institution_signer"]
    now = datetime.now(UTC)
    appointment_ref = persist_claim_objection_appointment(
        store=store,
        appointment=ClaimObjectionAppointment(
            owner_key=prepared.owner_key,
            decision_packet_ref=case["decision_packet_ref"],
            review_packet_ref=review_packet_ref,
            target_claim_id="sibling",
            reviewer_key_id=case["reviewer_signer"].key_id,
            reviewer_id="reviewer-a",
            valid_from=now - timedelta(minutes=1),
            valid_until=now + timedelta(hours=1),
        ),
        signer=institution_key,
        signer_identity="fixture-review-institution",
    )
    rotated_authority = ClaimObjectionAuthority(
        appointment_ref=appointment_ref,
        appointment_verifier=case["institution_verifier"],
        reviewer_verifier=case["reviewer_verifier"],
    )
    second_candidate = produce_claim_objection_owner_event(
        store=store,
        owner_key=prepared.owner_key,
        prior_ledger_ref=after_first.statement.ledger_artifact_ref,
        review_packet_ref=review_packet_ref,
        review_decision_ref=decision_ref,
        target_claim_id="sibling",
    )

    old_scope_write = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=second_candidate,
    )
    assert isinstance(old_scope_write, ClaimLedgerHeadResolutionNonReceipt)
    assert old_scope_write.code == "claim_objection_rejected"
    assert owner.resolve_current(owner_key=prepared.owner_key) == after_first

    rotated_owner = replace(owner, claim_objection_authority=rotated_authority)
    second = rotated_owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=second_candidate,
    )
    assert isinstance(second, ClaimLedgerHeadAdvanced)
    current = rotated_owner.resolve_current(owner_key=prepared.owner_key)
    assert not isinstance(current, ClaimLedgerHeadResolutionNonReceipt)
    assert current.statement.generation == after_first.statement.generation + 1

    from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger

    current_ledger = _load_append_only_claim_ledger(store, current.statement.ledger_artifact_ref)
    assert [(event.claim_id, event.action) for event in current_ledger.events[-2:]] == [
        ("target", ClaimLifecycleAction.REVIEW_REQUIRED),
        ("sibling", ClaimLifecycleAction.REVIEW_REQUIRED),
    ]
    assert rotated_owner.resolve_current(owner_key=prepared.owner_key) == current


def test_claim_objection_rejects_unsupported_action_and_out_of_scope_claim(
    claim_objection_case,
) -> None:
    case = claim_objection_case
    owner = case["owner"]
    prepared = case["prepared"]
    initial = case["initial"]
    unsupported_ref = case["persist_decision"](ReviewAction.APPROVE, "review-approve-1")
    unsupported = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=unsupported_ref,
        target_claim_id="target",
    )
    assert isinstance(unsupported, ClaimLedgerHeadResolutionNonReceipt)
    assert unsupported.code == "claim_objection_candidate_rejected"

    out_of_scope = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="sibling",
    )
    assert isinstance(out_of_scope, ClaimLedgerHeadResolutionNonReceipt)
    assert out_of_scope.code == "claim_objection_candidate_rejected"
    assert owner.resolve_current(owner_key=prepared.owner_key) == initial.new_head


def test_claim_objection_refuses_supersession_appointment_for_cross_purpose_reuse(
    claim_objection_case,
) -> None:
    case = claim_objection_case
    store = case["store"]
    owner = case["owner"]
    prepared = case["prepared"]
    candidate = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="target",
    )
    assert isinstance(candidate, ArtifactRef)
    grant_ref = persist_claim_supersession_appointment(
        store=store,
        appointment=ClaimSupersessionAppointment(
            owner_key=prepared.owner_key,
            signer_key_id=case["reviewer_signer"].key_id,
            signer_identity="reviewer-a",
            valid_from=datetime.now(UTC) - timedelta(minutes=1),
            valid_until=datetime.now(UTC) + timedelta(hours=1),
        ),
        signer=case["institution_signer"],
        signer_identity="fixture-review-institution",
    )
    cross_purpose_authority = ClaimObjectionAuthority(
        appointment_ref=grant_ref,
        appointment_verifier=case["institution_verifier"],
        reviewer_verifier=case["reviewer_verifier"],
    )
    with pytest.raises((KeyError, OSError, ValueError)):
        resolve_claim_objection_owner_event(
            store=store,
            owner_event_ref=candidate,
            authority=cross_purpose_authority,
            expected_owner_key=prepared.owner_key,
        )
    assert owner.resolve_current(owner_key=prepared.owner_key) == case["initial"].new_head


def test_claim_objection_rejects_review_decision_outside_appointment_window(
    claim_objection_case,
) -> None:
    case = claim_objection_case
    store = case["store"]
    owner = case["owner"]
    prepared = case["prepared"]
    candidate = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="target",
    )
    assert isinstance(candidate, ArtifactRef)
    authority = owner.claim_objection_authority
    assert authority is not None
    original = ClaimObjectionAppointment.model_validate_json(
        store.get_bytes(authority.appointment_ref)
    )
    future_from = datetime.now(UTC) + timedelta(hours=1)
    future_appointment_ref = persist_claim_objection_appointment(
        store=store,
        appointment=original.model_copy(
            update={
                "valid_from": future_from,
                "valid_until": future_from + timedelta(hours=1),
            }
        ),
        signer=case["institution_signer"],
        signer_identity="fixture-review-institution",
    )
    future_authority = replace(authority, appointment_ref=future_appointment_ref)
    with pytest.raises(ValueError, match="claim_objection_signature_or_scope_rejected"):
        resolve_claim_objection_owner_event(
            store=store,
            owner_event_ref=candidate,
            authority=future_authority,
            expected_owner_key=prepared.owner_key,
        )
    assert owner.resolve_current(owner_key=prepared.owner_key) == case["initial"].new_head


def test_claim_objection_rechecks_appointment_at_admission_and_keeps_exact_replay(
    claim_objection_case, monkeypatch
) -> None:
    """Future-dated signed fields cannot make a not-yet-active grant admit now."""
    import polisyos.scientist.evidence.claims.head_index as head_index_module

    case = claim_objection_case
    store = case["store"]
    owner = case["owner"]
    prepared = case["prepared"]
    original_decision = HumanReviewDecision.model_validate(
        from_canonical_bytes(store.get_bytes(case["review_decision_ref"]))
    )
    future_start = datetime.now(UTC) + timedelta(minutes=5)
    future_decision = original_decision.model_copy(
        update={
            "decided_at": future_start + timedelta(seconds=1),
            "signature": original_decision.signature.model_copy(
                update={"signed_at": future_start + timedelta(seconds=1)}
            ),
        }
    )
    future_decision_ref = persist_review_decision(store, future_decision)
    store.sign_artifact(
        future_decision_ref,
        case["reviewer_signer"],
        signer_identity="reviewer-a",
    )
    authority = owner.claim_objection_authority
    assert authority is not None
    original_appointment = ClaimObjectionAppointment.model_validate_json(
        store.get_bytes(authority.appointment_ref)
    )
    future_appointment_ref = persist_claim_objection_appointment(
        store=store,
        appointment=original_appointment.model_copy(
            update={
                "valid_from": future_start,
                "valid_until": future_start + timedelta(hours=1),
            }
        ),
        signer=case["institution_signer"],
        signer_identity="fixture-review-institution",
    )
    future_authority = replace(authority, appointment_ref=future_appointment_ref)
    candidate = produce_claim_objection_owner_event(
        store=store,
        owner_key=prepared.owner_key,
        prior_ledger_ref=case["prepared"].initial_ledger_ref,
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=future_decision_ref,
        target_claim_id="target",
        recorded_at=future_start + timedelta(seconds=2),
    )

    result = replace(
        owner, claim_objection_authority=future_authority
    ).append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=candidate,
    )
    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.code == "claim_objection_rejected"
    assert owner.resolve_current(owner_key=prepared.owner_key) == case["initial"].new_head

    # Exact replay is checked against the accepted bridge before current-time
    # admission. It remains idempotent after the signed appointment expires.
    accepted_candidate = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="target",
    )
    accepted = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=accepted_candidate,
    )
    assert isinstance(accepted, ClaimLedgerHeadAdvanced)
    appointment = ClaimObjectionAppointment.model_validate_json(
        store.get_bytes(authority.appointment_ref)
    )
    expired_at = appointment.valid_until + timedelta(seconds=1)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return expired_at if tz is None else expired_at.astimezone(tz)

    monkeypatch.setattr(head_index_module, "datetime", FrozenDateTime)
    replayed = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=accepted_candidate,
    )
    assert isinstance(replayed, ClaimLedgerHeadAdvanced)
    assert replayed.new_head == accepted.new_head


def test_claim_objection_rechecks_selected_decision_at_head_admission(
    claim_objection_case, monkeypatch
) -> None:
    """A successor selected during preparation blocks the stale objection."""

    case = claim_objection_case
    store = case["store"]
    owner = case["owner"]
    prepared = case["prepared"]
    validity = case["decision_validity"]
    successor_packet_ref = store.put_json(
        {
            "schema_version": "fixture.decision-packet.v1",
            "packet_revision": "selected-during-objection-admission",
        },
        ArtifactWriteOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            schema=SchemaInfo(name="fixture.decision-packet", version="1"),
        ),
        return_selected_profile=True,
    )
    envelope = case["validity_envelope"]
    current_check = validity.is_current_selected_packet
    calls = 0

    def select_successor_after_first_check(packet_ref: ArtifactRef) -> bool:
        nonlocal calls
        calls += 1
        current = current_check(packet_ref)
        if calls == 1:
            validity.register_decision_packet(
                packet_ref=str(successor_packet_ref.artifact_id),
                envelope=envelope,
                baseline=DecisionValidityEvaluation(
                    decision_lineage_key=envelope.decision_lineage_key,
                    status=DecisionValidityStatus.ACTIVE,
                ),
                selected_packet_ref=successor_packet_ref,
                expected_head_packet_ref=case["decision_packet_ref"],
            )
        return current

    monkeypatch.setattr(validity, "is_current_selected_packet", select_successor_after_first_check)
    candidate = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="target",
    )

    result = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=candidate,
    )
    assert isinstance(result, ClaimLedgerHeadResolutionNonReceipt)
    assert result.code == "claim_objection_decision_packet_not_current"
    assert calls == 2
    assert owner.resolve_current(owner_key=prepared.owner_key) == case["initial"].new_head


@pytest.mark.parametrize(
    ("action", "invalid_field"),
    [
        (ReviewAction.REJECT, "rationale"),
        (ReviewAction.REJECT, "attestation"),
        (ReviewAction.REQUEST_RERUN, "requested_changes"),
    ],
)
def test_claim_objection_rejects_blank_signed_review_text(
    claim_objection_case,
    action: ReviewAction,
    invalid_field: str,
) -> None:
    """A signed review needs readable reasons and requested changes."""

    case = claim_objection_case
    store = case["store"]
    decision_ref = case["persist_decision"](action, f"review-blank-{invalid_field}")
    decision = HumanReviewDecision.model_validate(
        from_canonical_bytes(store.get_bytes(decision_ref))
    )
    if invalid_field == "rationale":
        invalid = decision.model_copy(update={"rationale": " \t "})
    elif invalid_field == "attestation":
        invalid = decision.model_copy(
            update={"signature": decision.signature.model_copy(update={"attestation": " \n "})}
        )
    else:
        invalid = decision.model_copy(update={"requested_changes": [" \n "]})
    invalid_ref = persist_review_decision(store, invalid)
    store.sign_artifact(
        invalid_ref,
        case["reviewer_signer"],
        signer_identity="reviewer-a",
    )

    with pytest.raises(ValueError, match="claim_objection_review_text_invalid"):
        produce_claim_objection_owner_event(
            store=store,
            owner_key=case["prepared"].owner_key,
            prior_ledger_ref=case["prepared"].initial_ledger_ref,
            review_packet_ref=case["review_packet_ref"],
            review_decision_ref=invalid_ref,
            target_claim_id="target",
        )
    assert case["owner"].resolve_current(owner_key=case["prepared"].owner_key) == (
        case["initial"].new_head
    )


def test_claim_objection_stale_prior_head_is_rejected_without_a_second_advance(
    claim_objection_case,
) -> None:
    case = claim_objection_case
    store = case["store"]
    owner = case["owner"]
    prepared = case["prepared"]
    initial = case["initial"]
    first = owner.produce_claim_objection_candidate(
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=case["review_decision_ref"],
        target_claim_id="target",
    )
    assert isinstance(first, ArtifactRef)
    admitted = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=first,
    )
    assert isinstance(admitted, ClaimLedgerHeadAdvanced)
    current = owner.resolve_current(owner_key=prepared.owner_key)
    assert not isinstance(current, ClaimLedgerHeadResolutionNonReceipt)

    stale_decision_ref = case["persist_decision"](
        ReviewAction.REQUEST_RERUN,
        "review-decision-stale-head",
    )
    stale_event_ref = produce_claim_objection_owner_event(
        store=store,
        owner_key=prepared.owner_key,
        prior_ledger_ref=prepared.initial_ledger_ref,
        review_packet_ref=case["review_packet_ref"],
        review_decision_ref=stale_decision_ref,
        target_claim_id="target",
    )
    rejected = owner.append_verified_claim_objection(
        owner_key=prepared.owner_key,
        owner_event_ref=stale_event_ref,
    )
    assert isinstance(rejected, ClaimLedgerHeadResolutionNonReceipt)
    assert rejected.code == "claim_objection_rejected"
    assert owner.resolve_current(owner_key=prepared.owner_key) == current
    assert current.statement.generation == initial.new_head.statement.generation + 1


def _selected_and_missing_profile(
    store: FileSystemCAS, ref: ArtifactRef
) -> tuple[ArtifactRef, ArtifactRef, bytes]:
    manifest = store.get_manifest(ref)
    raw = store.get_bytes(ref)
    selected = store.put_bytes(
        raw,
        ArtifactWriteOptions(
            kind=ref.kind,
            media_type=ref.media_type,
            schema=manifest.artifact_schema,
            producer=ProducerInfo(component="tests.r9.profile_probe", version="2"),
            env=manifest.env,
            inputs=manifest.inputs,
            canon=manifest.canon,
            governance=manifest.governance,
            tenant_context=manifest.tenant_context,
            same_input_closure=manifest.same_input_closure,
            authority=manifest.authority,
        ),
    )
    assert selected.artifact_id == ref.artifact_id
    assert selected.kind == ref.kind
    assert selected.media_type == ref.media_type
    assert selected.manifest_profile_sha256 != ref.manifest_profile_sha256
    assert store.get_bytes(selected) == raw
    present_profiles = {ref.manifest_profile_sha256, selected.manifest_profile_sha256}
    absent_profile = next(
        f"sha256:{digit * 64}"
        for digit in "0123456789abcdef"
        if f"sha256:{digit * 64}" not in present_profiles
        and not store.has_manifest_view(ref.artifact_id, f"sha256:{digit * 64}")
    )
    assert not store.has_manifest_view(ref.artifact_id, absent_profile)
    missing = selected.model_copy(update={"manifest_profile_sha256": absent_profile})
    assert missing.artifact_id == ref.artifact_id
    assert missing.kind == ref.kind
    assert missing.media_type == ref.media_type
    return selected, missing, raw


def test_owner_event_reads_preserve_selected_legal_evidence_profile(owner_event_case) -> None:
    store, owner, prepared, initial, persisted_monitor, successor_ref = owner_event_case
    original_ref = persisted_monitor.event.perturbation.legal_change_evidence_ref
    selected_ref, missing_ref, _ = _selected_and_missing_profile(store, original_ref)

    selected_event = persisted_monitor.event.model_copy(
        update={
            "perturbation": persisted_monitor.event.perturbation.model_copy(
                update={"legal_change_evidence_ref": selected_ref}
            )
        }
    )
    selected_monitor = persist_governance_monitor_event(store, selected_event)
    selected_case = (store, owner, prepared, initial, selected_monitor, successor_ref)
    candidate_ref = _event(selected_case)
    candidate = read_claim_supersession_candidate(store=store, owner_event_ref=candidate_ref)
    assert candidate.legal_evidence_ref == selected_ref
    _validate_candidate_content(store=store, event=candidate)

    missing_event = selected_event.model_copy(
        update={
            "perturbation": selected_event.perturbation.model_copy(
                update={"legal_change_evidence_ref": missing_ref}
            )
        }
    )
    missing_monitor = persist_governance_monitor_event(store, missing_event)
    missing_candidate = candidate.model_copy(
        update={
            "monitor_event_ref": missing_monitor.event_ref,
            "monitor_event_content_hash": str(missing_monitor.event_ref.artifact_id),
            "legal_evidence_ref": missing_ref,
            "legal_evidence_content_hash": str(missing_ref.artifact_id),
        }
    )
    with pytest.raises((KeyError, OSError, ValueError)):
        produce_claim_supersession_owner_event(
            store=store,
            owner_key=prepared.owner_key,
            monitor_event_ref=missing_monitor.event_ref,
            prior_ledger_ref=prepared.initial_ledger_ref,
            predecessor_claim_id="predecessor",
            successor_claim_ref=successor_ref,
            effective_at=datetime.now(UTC),
        )
    with pytest.raises((KeyError, OSError, ValueError)):
        _validate_candidate_content(store=store, event=missing_candidate)
