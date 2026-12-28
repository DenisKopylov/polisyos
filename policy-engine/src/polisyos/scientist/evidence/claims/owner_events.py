"""Content-bound supersession candidates and independently signed owner acts.

Production supplies no appointment. Persisting a candidate never grants authority;
the Claim owner independently verifies a separately signed, scoped appointment and
the event signature before admitting the append-only lifecycle effect.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts as core_artifacts
from polisyos.core import canon as core_canon
from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger
from polisyos.scientist.evidence.claims.head_index import ClaimLedgerOwnerKey, _read_exact_artifact
from polisyos.scientist.evidence.claims.lifecycle import (
    AppendOnlyClaimLedger,
    ClaimLifecycleAction,
    ClaimLifecycleEvent,
    append_lifecycle_event,
)
from polisyos.scientist.evidence.claims.models import ClaimRecord

ArtifactRef = core_artifacts.ArtifactRef
ArtifactWriteOptions = core_artifacts.ArtifactWriteOptions
Ed25519Signer = core_artifacts.Ed25519Signer
Ed25519Verifier = core_artifacts.Ed25519Verifier
FileSystemCAS = core_artifacts.FileSystemCAS
SchemaInfo = core_artifacts.SchemaInfo
SignatureVerificationStatus = core_artifacts.SignatureVerificationStatus
CanonSpec = core_canon.CanonSpec
from_canonical_bytes = core_canon.from_canonical_bytes
to_canonical_bytes = core_canon.to_canonical_bytes

if TYPE_CHECKING:
    from polisyos.scientist.governance.human_review.models import (
        HumanReviewDecision,
        HumanReviewPacket,
    )

OWNER_EVENT_KIND = "scientist.claims.supersession_owner_event"
OWNER_EVENT_BRIDGE_KIND = "scientist.claims.owner_event_bridge"
_EVENT_SCHEMA = SchemaInfo(name="polisyos.claim-ledger.supersession-owner-event.v1", version="1")
_SUCCESSOR_KIND = "scientist.claims.supersession_successor_candidate"
_SUCCESSOR_SCHEMA = SchemaInfo(name="polisyos.claim-ledger.supersession-successor.v1", version="1")
_APPOINTMENT_KIND = "scientist.claims.supersession_appointment"
_APPOINTMENT_SCHEMA = SchemaInfo(
    name="polisyos.claim-ledger.supersession-appointment.v1", version="1"
)
CLAIM_OBJECTION_EVENT_KIND = "scientist.claims.objection_owner_event"
CLAIM_OBJECTION_APPOINTMENT_KIND = "scientist.claims.objection_appointment"
_OBJECTION_EVENT_SCHEMA = SchemaInfo(
    name="polisyos.claim-ledger.objection-owner-event.v1", version="1"
)
_OBJECTION_APPOINTMENT_SCHEMA = SchemaInfo(
    name="polisyos.claim-ledger.objection-appointment.v1", version="1"
)
_OBJECTION_PACKET_SCHEMA = SchemaInfo(
    name="polisyos.scientist.governance.human_review.HumanReviewPacket", version="1.0"
)
_OBJECTION_DECISION_SCHEMA = SchemaInfo(
    name="polisyos.scientist.governance.human_review.HumanReviewDecision", version="1.0"
)
_CANON = CanonSpec(forbid_floats=False)


class _EventModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ClaimSupersessionAppointment(_EventModel):
    """Externally signed grant for one owner scope and one exact authority purpose."""

    schema_version: Literal["polisyos.claim-ledger.supersession-appointment.v1"] = (
        "polisyos.claim-ledger.supersession-appointment.v1"
    )
    authority_purpose: Literal["claim_supersession"] = "claim_supersession"
    owner_key: ClaimLedgerOwnerKey
    signer_key_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    signer_identity: str = Field(min_length=1)
    valid_from: datetime
    valid_until: datetime

    @model_validator(mode="after")
    def _valid_time_window(self) -> ClaimSupersessionAppointment:
        if (
            self.valid_from.tzinfo is None
            or self.valid_until.tzinfo is None
            or self.valid_until <= self.valid_from
        ):
            raise ValueError("claim_supersession_appointment_time_invalid")
        return self


@dataclass(frozen=True, slots=True)
class ClaimSupersessionAuthority:
    """Explicit trust dependencies; an absent slot never acquires default trust.

    The appointment verifier authenticates the institutional grant. The event
    verifier authenticates its grantee. They must resolve different signing keys.
    Merely constructing this dependency does not make either signature valid.
    """

    appointment_ref: ArtifactRef
    appointment_verifier: Ed25519Verifier
    event_verifier: Ed25519Verifier


class ClaimSupersessionOwnerEvent(_EventModel):
    """Candidate legal/policy replacement, authoritative only after independent verification."""

    schema_version: Literal["polisyos.claim-ledger.supersession-owner-event.v1"] = (
        "polisyos.claim-ledger.supersession-owner-event.v1"
    )
    authority_purpose: Literal["claim_supersession"] = "claim_supersession"
    rule_version: Literal["claim-supersession.v1"] = "claim-supersession.v1"
    candidate_status: Literal["candidate"] = "candidate"
    owner_key: ClaimLedgerOwnerKey
    decision_packet_ref: ArtifactRef
    monitor_event_ref: ArtifactRef
    monitor_event_content_hash: str
    prior_ledger_ref: ArtifactRef
    prior_ledger_content_hash: str
    predecessor_claim_id: str = Field(min_length=1)
    successor_claim_ref: ArtifactRef
    successor_claim_content_hash: str
    successor_claim_id: str = Field(min_length=1)
    legal_evidence_ref: ArtifactRef
    legal_evidence_content_hash: str
    effective_at: datetime

    @model_validator(mode="after")
    def _aware_effective_time(self) -> ClaimSupersessionOwnerEvent:
        if self.effective_at.tzinfo is None:
            raise ValueError("claim_supersession_effective_time_invalid")
        return self


class ClaimSupersessionBridgeStatement(_EventModel):
    """Exact replay witness for one independently verified owner-event append."""

    schema_version: Literal["polisyos.claim-ledger.owner-event-bridge.v1"] = (
        "polisyos.claim-ledger.owner-event-bridge.v1"
    )
    owner_key: ClaimLedgerOwnerKey
    owner_event_ref: ArtifactRef
    owner_event_content_hash: str
    appointment_ref: ArtifactRef
    appointment_content_hash: str
    decision_packet_ref: ArtifactRef
    prior_ledger_ref: ArtifactRef
    prior_ledger_content_hash: str
    next_ledger_ref: ArtifactRef
    next_ledger_content_hash: str


class ClaimObjectionAppointment(_EventModel):
    """Institution-signed grant for one exact reviewer, packet, and claim objection."""

    schema_version: Literal["polisyos.claim-ledger.objection-appointment.v1"] = (
        "polisyos.claim-ledger.objection-appointment.v1"
    )
    authority_purpose: Literal["claim_objection"] = "claim_objection"
    owner_key: ClaimLedgerOwnerKey
    decision_packet_ref: ArtifactRef
    review_packet_ref: ArtifactRef
    target_claim_id: str = Field(min_length=1)
    reviewer_key_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    reviewer_id: str = Field(min_length=1)
    valid_from: datetime
    valid_until: datetime

    @model_validator(mode="after")
    def _valid_time_window(self) -> ClaimObjectionAppointment:
        if (
            self.valid_from.tzinfo is None
            or self.valid_until.tzinfo is None
            or self.valid_until <= self.valid_from
        ):
            raise ValueError("claim_objection_appointment_time_invalid")
        return self


@dataclass(frozen=True, slots=True)
class ClaimObjectionAuthority:
    """Explicit institution and reviewer trust dependencies for claim objections."""

    appointment_ref: ArtifactRef
    appointment_verifier: Ed25519Verifier
    reviewer_verifier: Ed25519Verifier


class ClaimObjectionOwnerEvent(_EventModel):
    """Candidate objection bound to a persisted review packet and signed decision."""

    schema_version: Literal["polisyos.claim-ledger.objection-owner-event.v1"] = (
        "polisyos.claim-ledger.objection-owner-event.v1"
    )
    authority_purpose: Literal["claim_objection"] = "claim_objection"
    rule_version: Literal["claim-objection.v1"] = "claim-objection.v1"
    candidate_status: Literal["candidate"] = "candidate"
    owner_key: ClaimLedgerOwnerKey
    decision_packet_ref: ArtifactRef
    review_packet_ref: ArtifactRef
    review_packet_content_hash: str
    review_decision_ref: ArtifactRef
    review_decision_content_hash: str
    prior_ledger_ref: ArtifactRef
    prior_ledger_content_hash: str
    target_claim_id: str = Field(min_length=1)
    action: Literal["reject", "request_rerun"]
    reviewer_id: str = Field(min_length=1)
    decided_at: datetime
    recorded_at: datetime

    @model_validator(mode="after")
    def _aware_objection_times(self) -> ClaimObjectionOwnerEvent:
        if self.decided_at.tzinfo is None or self.recorded_at.tzinfo is None:
            raise ValueError("claim_objection_time_invalid")
        return self


def _persist(
    store: FileSystemCAS, value: BaseModel, *, kind: str, schema: SchemaInfo
) -> ArtifactRef:
    return store.put_bytes(
        to_canonical_bytes(value.model_dump(mode="json"), _CANON),
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/json",
            schema=schema,
            canon=core_artifacts.CanonInfo.from_spec(_CANON),
        ),
    )


def _read(store: FileSystemCAS, ref: ArtifactRef, *, kind: str, schema: SchemaInfo) -> bytes:
    raw = _read_exact_artifact(
        store=store,
        ref=ref,
        expected_kind=kind,
        expected_media_type="application/json",
        expected_schema=schema,
    )
    return core_artifacts.read_core_json_artifact_bytes(store, ref, raw_payload_bytes=raw)


def _read_claim_successor(store: FileSystemCAS, ref: ArtifactRef) -> ClaimRecord:
    """Resolve a proposed replacement from the selected typed publication."""
    return ClaimRecord.model_validate(
        from_canonical_bytes(_read(store, ref, kind=_SUCCESSOR_KIND, schema=_SUCCESSOR_SCHEMA))
    )


def persist_claim_supersession_successor(
    *, store: FileSystemCAS, claim: ClaimRecord
) -> ArtifactRef:
    """Persist actual typed replacement content as a candidate, without signing it."""

    checked = ClaimRecord.model_validate(claim.model_dump(mode="json"))
    return _persist(store, checked, kind=_SUCCESSOR_KIND, schema=_SUCCESSOR_SCHEMA)


def persist_claim_supersession_appointment(
    *,
    store: FileSystemCAS,
    appointment: ClaimSupersessionAppointment,
    signer: Ed25519Signer,
    signer_identity: str,
) -> ArtifactRef:
    """Persist an explicitly supplied institution's signed grant; never create a default grant."""

    checked = ClaimSupersessionAppointment.model_validate(appointment.model_dump(mode="json"))
    ref = _persist(store, checked, kind=_APPOINTMENT_KIND, schema=_APPOINTMENT_SCHEMA)
    store.sign_artifact(ref.artifact_id, signer, signer_identity=signer_identity)
    return ref


def persist_claim_objection_appointment(
    *,
    store: FileSystemCAS,
    appointment: ClaimObjectionAppointment,
    signer: Ed25519Signer,
    signer_identity: str,
) -> ArtifactRef:
    """Persist a separately signed, exact-scope objection appointment."""

    checked = ClaimObjectionAppointment.model_validate(appointment.model_dump(mode="json"))
    ref = _persist(
        store,
        checked,
        kind=CLAIM_OBJECTION_APPOINTMENT_KIND,
        schema=_OBJECTION_APPOINTMENT_SCHEMA,
    )
    store.sign_artifact(ref.artifact_id, signer, signer_identity=signer_identity)
    return ref


def read_claim_supersession_candidate(
    *, store: FileSystemCAS, owner_event_ref: ArtifactRef
) -> ClaimSupersessionOwnerEvent:
    """Read exact candidate vocabulary without conferring owner authority."""

    raw = _read(store, owner_event_ref, kind=OWNER_EVENT_KIND, schema=_EVENT_SCHEMA)
    event = ClaimSupersessionOwnerEvent.model_validate(from_canonical_bytes(raw))
    if to_canonical_bytes(event.model_dump(mode="json"), _CANON) != raw:
        raise ValueError("claim_supersession_event_noncanonical")
    return event


def read_claim_objection_candidate(
    *, store: FileSystemCAS, owner_event_ref: ArtifactRef
) -> ClaimObjectionOwnerEvent:
    """Read one objection candidate without treating its bytes as authority."""

    raw = _read(
        store,
        owner_event_ref,
        kind=CLAIM_OBJECTION_EVENT_KIND,
        schema=_OBJECTION_EVENT_SCHEMA,
    )
    event = ClaimObjectionOwnerEvent.model_validate(from_canonical_bytes(raw))
    if to_canonical_bytes(event.model_dump(mode="json"), _CANON) != raw:
        raise ValueError("claim_objection_event_noncanonical")
    return event


def produce_claim_supersession_owner_event(
    *,
    store: FileSystemCAS,
    owner_key: ClaimLedgerOwnerKey,
    monitor_event_ref: ArtifactRef,
    prior_ledger_ref: ArtifactRef,
    predecessor_claim_id: str,
    successor_claim_ref: ArtifactRef,
    effective_at: datetime,
    signer: Ed25519Signer | None = None,
    signer_identity: str | None = None,
) -> ArtifactRef:
    """Emit a persisted replacement candidate from resolved content, optionally externally signed.

    Signing capability must be explicitly supplied. An unsigned result remains a
    usable candidate but cannot advance a Claim head.
    """

    from polisyos.scientist.governance.continuous.monitors import (
        LegalChangePerturbation,
        resolve_governance_monitor_event,
    )

    monitor = resolve_governance_monitor_event(store, monitor_event_ref).event
    if not isinstance(monitor.perturbation, LegalChangePerturbation):
        raise ValueError("claim_supersession_legal_basis_missing")
    successor = _read_claim_successor(store, successor_claim_ref)
    legal_ref = monitor.perturbation.legal_change_evidence_ref
    if not store.verify(legal_ref).ok:
        raise ValueError("claim_supersession_legal_basis_unresolved")
    event = ClaimSupersessionOwnerEvent(
        owner_key=owner_key,
        decision_packet_ref=monitor.decision_packet_ref,
        monitor_event_ref=monitor_event_ref,
        monitor_event_content_hash=str(monitor_event_ref.artifact_id),
        prior_ledger_ref=prior_ledger_ref,
        prior_ledger_content_hash=str(prior_ledger_ref.artifact_id),
        predecessor_claim_id=predecessor_claim_id,
        successor_claim_ref=successor_claim_ref,
        successor_claim_content_hash=str(successor_claim_ref.artifact_id),
        successor_claim_id=successor.claim_id,
        legal_evidence_ref=legal_ref,
        legal_evidence_content_hash=str(legal_ref.artifact_id),
        effective_at=effective_at,
    )
    _validate_candidate_content(store=store, event=event)
    ref = _persist(store, event, kind=OWNER_EVENT_KIND, schema=_EVENT_SCHEMA)
    if signer is not None:
        if not signer_identity:
            raise ValueError("claim_supersession_signer_identity_missing")
        store.sign_artifact(ref.artifact_id, signer, signer_identity=signer_identity)
    if read_claim_supersession_candidate(store=store, owner_event_ref=ref) != event:
        raise ValueError("claim_supersession_event_readback_mismatch")
    return ref


def _validate_candidate_content(
    *, store: FileSystemCAS, event: ClaimSupersessionOwnerEvent
) -> ClaimRecord:
    from polisyos.scientist.governance.continuous.monitors import (
        LegalChangePerturbation,
        resolve_governance_monitor_event,
    )

    monitor = resolve_governance_monitor_event(store, event.monitor_event_ref).event
    ledger = _load_append_only_claim_ledger(store, event.prior_ledger_ref)
    successor = _read_claim_successor(store, event.successor_claim_ref)
    prior_ids = {claim.claim_id for claim in ledger.current_claims}
    legal_manifest = store.get_manifest(event.legal_evidence_ref)
    if (
        not isinstance(monitor.perturbation, LegalChangePerturbation)
        or monitor.perturbation.legal_change_evidence_ref != event.legal_evidence_ref
        or monitor.decision_packet_ref != event.decision_packet_ref
        or event.predecessor_claim_id not in monitor.affected_claim_ids
        or event.predecessor_claim_id not in prior_ids
        or successor.claim_id in prior_ids
        or successor.claim_id != event.successor_claim_id
        or successor.run_id != ledger.run_id
        or (ledger.events and monitor.occurred_at < ledger.events[-1].occurred_at)
        or event.monitor_event_content_hash != str(event.monitor_event_ref.artifact_id)
        or event.prior_ledger_content_hash != str(event.prior_ledger_ref.artifact_id)
        or event.successor_claim_content_hash != str(event.successor_claim_ref.artifact_id)
        or event.legal_evidence_content_hash != str(event.legal_evidence_ref.artifact_id)
        or not store.verify(event.legal_evidence_ref).ok
        or legal_manifest.kind != event.legal_evidence_ref.kind
        or legal_manifest.media_type != event.legal_evidence_ref.media_type
    ):
        raise ValueError("claim_supersession_candidate_binding_rejected")
    return successor


def resolve_claim_supersession_owner_event(
    *,
    store: FileSystemCAS,
    owner_event_ref: ArtifactRef,
    authority: ClaimSupersessionAuthority | None,
    expected_owner_key: ClaimLedgerOwnerKey,
) -> ClaimSupersessionOwnerEvent:
    """Verify actual appointment and event signatures, then recompute all source bindings."""

    if authority is None:
        raise ValueError("claim_owner_event_authority_unappointed")
    event = read_claim_supersession_candidate(store=store, owner_event_ref=owner_event_ref)
    appointment = ClaimSupersessionAppointment.model_validate(
        from_canonical_bytes(
            _read(
                store, authority.appointment_ref, kind=_APPOINTMENT_KIND, schema=_APPOINTMENT_SCHEMA
            )
        )
    )
    grant_signature = store.verify_signature(
        authority.appointment_ref.artifact_id, authority.appointment_verifier, strict_identity=True
    )
    event_signature = store.verify_signature(
        owner_event_ref.artifact_id, authority.event_verifier, strict_identity=True
    )
    now = datetime.now(UTC)
    if (
        grant_signature.status is not SignatureVerificationStatus.VALID
        or event_signature.status is not SignatureVerificationStatus.VALID
        or grant_signature.key_id == event_signature.key_id
        or event_signature.key_id != appointment.signer_key_id
        or event_signature.signer_identity != appointment.signer_identity
        or event.owner_key != expected_owner_key
        or appointment.owner_key != expected_owner_key
        or not appointment.valid_from <= event.effective_at <= now < appointment.valid_until
    ):
        raise ValueError("claim_supersession_signature_or_scope_rejected")
    _validate_candidate_content(store=store, event=event)
    return event


def apply_claim_supersession_owner_event(
    *,
    store: FileSystemCAS,
    ledger: AppendOnlyClaimLedger,
    event: ClaimSupersessionOwnerEvent,
    owner_event_ref: ArtifactRef,
) -> AppendOnlyClaimLedger:
    """Recompute the exact append while retaining the predecessor claim and its bytes."""

    _validate_candidate_content(store=store, event=event)
    from polisyos.scientist.governance.continuous.monitors import (
        resolve_governance_monitor_event,
    )

    if ledger != _load_append_only_claim_ledger(store, event.prior_ledger_ref):
        raise ValueError("claim_supersession_prior_ledger_mismatch")
    monitor = resolve_governance_monitor_event(store, event.monitor_event_ref).event
    # This act admits the relation only. Successor evidence, readiness and
    # publication status require their own Claim issuance authority.
    return append_lifecycle_event(
        ledger,
        ClaimLifecycleEvent(
            event_id="claim_owner_event_" + owner_event_ref.artifact_id.hex,
            claim_id=event.predecessor_claim_id,
            run_id=ledger.run_id,
            action=ClaimLifecycleAction.SUPERSEDED,
            occurred_at=monitor.occurred_at,
            effective_at=event.effective_at,
            actor_id="claim_supersession_owner",
            reason="Independently verified owner supersession act.",
            previous_claim_ref=event.prior_ledger_ref,
            next_claim_ref=event.successor_claim_ref,
            evidence_refs=[event.monitor_event_ref, event.legal_evidence_ref, owner_event_ref],
            metadata={
                "superseded_by_claim_id": event.successor_claim_id,
                "owner_event_ref": owner_event_ref.model_dump(mode="json"),
                "rule_version": event.rule_version,
                "predicate_class": "independently_reconciled",
            },
        ),
    )


def produce_claim_objection_owner_event(
    *,
    store: FileSystemCAS,
    owner_key: ClaimLedgerOwnerKey,
    prior_ledger_ref: ArtifactRef,
    review_packet_ref: ArtifactRef,
    review_decision_ref: ArtifactRef,
    target_claim_id: str,
    recorded_at: datetime | None = None,
) -> ArtifactRef:
    """Persist a claim-scoped objection candidate from exact review artifacts.

    The reviewer's signature and a separate institution-signed appointment are
    checked by ``resolve_claim_objection_owner_event``. This producer only
    binds candidate content; it does not create either signature or authority.
    """

    from polisyos.scientist.governance.human_review.models import (
        HUMAN_REVIEW_DECISION_KIND,
        HumanReviewDecision,
        ReviewAction,
    )
    from polisyos.scientist.governance.human_review.packets import (
        HUMAN_REVIEW_PACKET_KIND,
        HumanReviewPacket,
    )

    packet_raw = _read(
        store,
        review_packet_ref,
        kind=HUMAN_REVIEW_PACKET_KIND,
        schema=_OBJECTION_PACKET_SCHEMA,
    )
    decision_raw = _read(
        store,
        review_decision_ref,
        kind=HUMAN_REVIEW_DECISION_KIND,
        schema=_OBJECTION_DECISION_SCHEMA,
    )
    packet = HumanReviewPacket.model_validate(from_canonical_bytes(packet_raw))
    decision = HumanReviewDecision.model_validate(from_canonical_bytes(decision_raw))
    if decision.action not in {ReviewAction.REJECT, ReviewAction.REQUEST_RERUN}:
        raise ValueError("claim_objection_review_action_unsupported")
    event = ClaimObjectionOwnerEvent(
        owner_key=owner_key,
        decision_packet_ref=packet.decision_packet_ref,
        review_packet_ref=review_packet_ref,
        review_packet_content_hash=str(review_packet_ref.artifact_id),
        review_decision_ref=review_decision_ref,
        review_decision_content_hash=str(review_decision_ref.artifact_id),
        prior_ledger_ref=prior_ledger_ref,
        prior_ledger_content_hash=str(prior_ledger_ref.artifact_id),
        target_claim_id=target_claim_id,
        action=decision.action.value,
        reviewer_id=decision.reviewer_id,
        decided_at=decision.decided_at,
        recorded_at=recorded_at or datetime.now(UTC),
    )
    _validate_claim_objection_content(store=store, event=event)
    ref = _persist(
        store,
        event,
        kind=CLAIM_OBJECTION_EVENT_KIND,
        schema=_OBJECTION_EVENT_SCHEMA,
    )
    if read_claim_objection_candidate(store=store, owner_event_ref=ref) != event:
        raise ValueError("claim_objection_event_readback_mismatch")
    return ref


def _validate_claim_objection_content(
    *, store: FileSystemCAS, event: ClaimObjectionOwnerEvent
) -> tuple[HumanReviewPacket, HumanReviewDecision, AppendOnlyClaimLedger]:
    """Reconcile a candidate with one exact packet, signed-decision payload, and ledger."""

    from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger
    from polisyos.scientist.governance.human_review.models import (
        HUMAN_REVIEW_DECISION_KIND,
        HumanReviewDecision,
        ReviewAction,
        ReviewAssignmentStatus,
    )
    from polisyos.scientist.governance.human_review.packets import (
        HUMAN_REVIEW_PACKET_KIND,
        HumanReviewPacket,
    )

    packet_raw = _read(
        store,
        event.review_packet_ref,
        kind=HUMAN_REVIEW_PACKET_KIND,
        schema=_OBJECTION_PACKET_SCHEMA,
    )
    decision_raw = _read(
        store,
        event.review_decision_ref,
        kind=HUMAN_REVIEW_DECISION_KIND,
        schema=_OBJECTION_DECISION_SCHEMA,
    )
    packet = HumanReviewPacket.model_validate(from_canonical_bytes(packet_raw))
    decision = HumanReviewDecision.model_validate(from_canonical_bytes(decision_raw))
    ledger = _load_append_only_claim_ledger(store, event.prior_ledger_ref)
    if (
        not decision.rationale.strip()
        or not decision.signature.attestation.strip()
        or any(not requested_change.strip() for requested_change in decision.requested_changes)
    ):
        raise ValueError("claim_objection_review_text_invalid")
    matching_assignments = [
        assignment
        for assignment in packet.assignments
        if assignment.reviewer_id == decision.reviewer_id
    ]
    if (
        packet.decision_packet_ref != event.decision_packet_ref
        or packet.claims_ref != event.prior_ledger_ref
        or packet.run_id != ledger.run_id
        or decision.run_id != ledger.run_id
        or decision.packet_id != packet.packet_id
        or decision.packet_ref != event.review_packet_ref
        or decision.action.value != event.action
        or decision.reviewer_id != event.reviewer_id
        or decision.decided_at != event.decided_at
        or decision.action not in {ReviewAction.REJECT, ReviewAction.REQUEST_RERUN}
        or decision.decided_at.tzinfo is None
        or decision.signature.signed_at.tzinfo is None
        or event.recorded_at.tzinfo is None
        or event.recorded_at < decision.decided_at
        or event.recorded_at < decision.signature.signed_at
        or event.review_packet_content_hash != str(event.review_packet_ref.artifact_id)
        or event.review_decision_content_hash != str(event.review_decision_ref.artifact_id)
        or event.prior_ledger_content_hash != str(event.prior_ledger_ref.artifact_id)
        or event.target_claim_id not in packet.blocked_claim_ids
        or event.target_claim_id not in {claim.claim_id for claim in ledger.current_claims}
        or len(matching_assignments) != 1
        or matching_assignments[0].role is not decision.signature.role
        or matching_assignments[0].status is not ReviewAssignmentStatus.COMPLETED
        or (ledger.events and event.recorded_at < ledger.events[-1].occurred_at)
    ):
        raise ValueError("claim_objection_candidate_binding_rejected")
    return packet, decision, ledger


def resolve_claim_objection_owner_event(
    *,
    store: FileSystemCAS,
    owner_event_ref: ArtifactRef,
    authority: ClaimObjectionAuthority | None,
    expected_owner_key: ClaimLedgerOwnerKey,
    admitted_at: datetime | None = None,
) -> ClaimObjectionOwnerEvent:
    """Verify signatures, exact scope, and optionally current admission time.

    ``admitted_at`` is supplied by the owner immediately before a new head CAS.
    Omitting it verifies the historical signed event and preserves exact replay
    after the appointment window closes.
    """

    if authority is None:
        raise ValueError("claim_objection_authority_unappointed")
    event = read_claim_objection_candidate(store=store, owner_event_ref=owner_event_ref)
    appointment_raw = _read(
        store,
        authority.appointment_ref,
        kind=CLAIM_OBJECTION_APPOINTMENT_KIND,
        schema=_OBJECTION_APPOINTMENT_SCHEMA,
    )
    appointment = ClaimObjectionAppointment.model_validate(from_canonical_bytes(appointment_raw))
    if to_canonical_bytes(appointment.model_dump(mode="json"), _CANON) != appointment_raw:
        raise ValueError("claim_objection_appointment_noncanonical")
    packet, decision, _ = _validate_claim_objection_content(store=store, event=event)
    grant_signature = store.verify_signature(
        authority.appointment_ref.artifact_id,
        authority.appointment_verifier,
        strict_identity=True,
    )
    reviewer_signature = store.verify_signature(
        event.review_decision_ref.artifact_id,
        authority.reviewer_verifier,
        strict_identity=True,
    )
    appointment_times = (decision.signature.signed_at, event.decided_at, event.recorded_at)
    if admitted_at is not None:
        appointment_times = (*appointment_times, admitted_at)
    if (
        grant_signature.status is not SignatureVerificationStatus.VALID
        or reviewer_signature.status is not SignatureVerificationStatus.VALID
        or grant_signature.key_id == reviewer_signature.key_id
        or reviewer_signature.key_id != appointment.reviewer_key_id
        or reviewer_signature.signer_identity != appointment.reviewer_id
        or reviewer_signature.expected_identity != appointment.reviewer_id
        or event.reviewer_id != appointment.reviewer_id
        or event.owner_key != expected_owner_key
        or appointment.owner_key != expected_owner_key
        or appointment.decision_packet_ref != event.decision_packet_ref
        or appointment.review_packet_ref != event.review_packet_ref
        or appointment.target_claim_id != event.target_claim_id
        or packet.decision_packet_ref != event.decision_packet_ref
        or any(
            timestamp.tzinfo is None
            or not appointment.valid_from <= timestamp < appointment.valid_until
            for timestamp in appointment_times
        )
    ):
        raise ValueError("claim_objection_signature_or_scope_rejected")
    return event


def apply_claim_objection_owner_event(
    *,
    store: FileSystemCAS,
    ledger: AppendOnlyClaimLedger,
    event: ClaimObjectionOwnerEvent,
    owner_event_ref: ArtifactRef,
) -> AppendOnlyClaimLedger:
    """Append a review-required event while leaving claim contents and siblings intact."""

    _, decision, prior = _validate_claim_objection_content(store=store, event=event)
    if ledger != prior:
        raise ValueError("claim_objection_prior_ledger_mismatch")
    return append_lifecycle_event(
        ledger,
        ClaimLifecycleEvent(
            event_id="claim_objection_" + owner_event_ref.artifact_id.hex,
            claim_id=event.target_claim_id,
            run_id=ledger.run_id,
            action=ClaimLifecycleAction.REVIEW_REQUIRED,
            occurred_at=event.recorded_at,
            effective_at=decision.decided_at,
            actor_id="human_review:" + decision.reviewer_id,
            reason="A signed review decision requires this claim to be reviewed.",
            previous_claim_ref=event.prior_ledger_ref,
            evidence_refs=[
                event.review_packet_ref,
                event.review_decision_ref,
                owner_event_ref,
            ],
            reviewer_refs=[event.review_decision_ref],
            metadata={
                "authority_purpose": "claim_objection",
                "review_action": event.action,
                "review_packet_ref": event.review_packet_ref.model_dump(mode="json"),
                "review_decision_ref": event.review_decision_ref.model_dump(mode="json"),
                "owner_event_ref": owner_event_ref.model_dump(mode="json"),
                "rule_version": event.rule_version,
                "predicate_class": "independently_reconciled",
            },
        ),
    )


def find_claim_supersession_candidates(
    *, store: FileSystemCAS, monitor_event_ref: ArtifactRef
) -> tuple[tuple[ArtifactRef, ClaimSupersessionOwnerEvent], ...]:
    """Enumerate actual same-store event artifacts for this exact monitor input."""

    rows = []
    for artifact_id in store.iter_artifact_ids():
        manifest = store.get_manifest(artifact_id)
        if manifest.kind != OWNER_EVENT_KIND:
            continue
        ref = ArtifactRef(
            artifact_id=artifact_id, kind=manifest.kind, media_type=manifest.media_type
        )
        event = read_claim_supersession_candidate(store=store, owner_event_ref=ref)
        if event.monitor_event_ref == monitor_event_ref:
            rows.append((ref, event))
    return tuple(sorted(rows, key=lambda row: str(row[0].artifact_id)))
