"""Resolve a policy step against selected Lex sources and a local institutional docket."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from hashlib import sha256
from typing import TYPE_CHECKING, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

import polisyos.ir.world as world
from polisyos.core import RunManifest
from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import ExecPlan, ProgramGraph
from polisyos.foundry import read_legal_correspondence_result
from polisyos.ir import NormPack, PolicySpec, TrinityBundle
from polisyos.lex import LegalCorpusTrust, read_legal_corpus_review
from polisyos.scientist.governance.continuous import (
    PublicationLegalApplicabilityCheck,
    PublicationLegalApplicabilityEvidence,
)
from polisyos.scientist.orchestration.engine import (
    REPORT_LEGAL_REPORT_REF,
    ExperimentState,
    WorkflowReport,
    WorkflowStateFinalization,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Protocol

    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.data_forge.read_api.legal import LegalSourceRelationReceipt
    from polisyos.lex import LegalCorpusRead

    class _CorpusDependency(Protocol):
        @property
        def requirement_id(self) -> str: ...

    class _CorpusRow(Protocol):
        @property
        def requirement_id(self) -> str: ...
        @property
        def status(self) -> str: ...
        @property
        def relation(self) -> LegalSourceRelationReceipt | None: ...
        @property
        def dependencies(self) -> tuple[_CorpusDependency, ...]: ...

    class _CorpusSegment(Protocol):
        @property
        def rows(self) -> tuple[_CorpusRow, ...]: ...

        @property
        def required_by_action(self) -> dict[str, tuple[str, ...]]: ...


_COMPONENT = "polisyos.runtime.quality.legal_action_applicability"
_RULE_VERSION = "legal-action-applicability.v1"
_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
_PRODUCER = ProducerInfo(component=_COMPONENT, version="1.0")
_DOCKET = "runtime.quality.legal_action_docket"
_APPOINTMENT = "runtime.quality.legal_competence_appointment"
_WITHDRAWAL = "runtime.quality.legal_appointment_withdrawal"
_RULE = "runtime.quality.legal_action_rule"
_ACT = "runtime.quality.legal_institutional_act"
_ACT_INSTRUMENT = "runtime.quality.legal_act_instrument"
_NOTICE = "runtime.quality.legal_notice_acknowledgement"
_MANDATE = "runtime.quality.legal_check_review_mandate"
_REVIEW = "runtime.quality.legal_check_review"
_RESULT = "runtime.quality.legal_action_applicability"
_LEGAL_CHECK_NODE = "scientist.node_legal_check@1.0.1"
_POLICY_KINDS = frozenset(
    {"ir.policy_spec", "ir.trinity_bundle", "foundry.program_graph", "foundry.exec_plan"}
)
_Role = Literal["issuer", "provision_reviewer", "recipient", "legal_check_reviewer"]
_ExecutionStatus = Literal[
    "absent", "link_only", "not_executed", "executed_without_report", "executed_with_report"
]
_ArtifactKey = tuple[str, str, str, str | None]
_QualifiedActs = dict[_ArtifactKey, tuple[ArtifactRef, "LegalInstitutionalAct"]]
_UNVERIFIED = (KeyError, OSError, TypeError, ValueError)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class LegalActionScope(_Model):
    """Match the selected territory, population, recipient and purpose explicitly."""

    jurisdiction: str = Field(min_length=1)
    territory: str = Field(min_length=1)
    population: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    recipient: str = Field(min_length=1)
    audience: str = Field(default="expert", min_length=1)


class LegalActionTarget(_Model):
    """Select one action of one program edition and one required Lex source row."""

    step_id: str = Field(min_length=1)
    policy_ref: ArtifactRef
    requirement_id: str = Field(min_length=1)
    scope: LegalActionScope


class LegalCompetenceAppointment(_Model):
    """An appointment from the independently trusted local delegation owner."""

    role: _Role
    institution: str = Field(min_length=1)
    holder: str = Field(min_length=1)
    holder_public_key_pem: str = Field(min_length=1)
    scope: LegalActionScope
    action_ids: tuple[str, ...] = Field(min_length=1)
    appointing_instrument_ref: ArtifactRef
    delegation_ref: ArtifactRef | None = None
    valid_from: date
    valid_until: date

    @model_validator(mode="after")
    def _check_interval(self) -> Self:
        if self.valid_from >= self.valid_until or len(set(self.action_ids)) != len(self.action_ids):
            raise ValueError("legal_appointment_interval_or_action_set_invalid")
        return self


class LegalAppointmentWithdrawal(_Model):
    """An independent registrar record ending a selected delegation."""

    appointment_ref: ArtifactRef
    instrument_ref: ArtifactRef
    recorded_at: AwareDatetime
    effective_from: date
    reason: str = Field(min_length=1)


class LegalCompetenceWindow(_Model):
    """One reviewed transition interval for the exact scope of a provision-to-action rule."""

    from_on: date
    until_on: date
    external_owner: str = Field(min_length=1)
    requires_act: bool
    requires_notice: bool
    reason: str = Field(min_length=1)
    continuing_appointment_required: bool = False

    @model_validator(mode="after")
    def _check_interval(self) -> Self:
        if self.from_on >= self.until_on or (
            not self.requires_act and (self.requires_notice or self.continuing_appointment_required)
        ):
            raise ValueError("legal_competence_window_invalid")
        return self


class LegalActionRule(_Model):
    """A reviewed interpretation for one exact policy step and selected Lex relation."""

    target: LegalActionTarget
    relation_ref: ArtifactRef
    review_appointment_ref: ArtifactRef
    reviewed_at: AwareDatetime
    rule_version: str = Field(min_length=1)
    commencement_on: date
    repeal_on: date | None = None
    correspondence_ref: ArtifactRef | None = None
    windows: tuple[LegalCompetenceWindow, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_windows(self) -> Self:
        prior_end = self.commencement_on
        for window in self.windows:
            if window.from_on < prior_end or (
                self.repeal_on is not None and window.until_on > self.repeal_on
            ):
                raise ValueError("legal_competence_windows_overlap_or_cross_law_boundary")
            prior_end = window.until_on
        if self.correspondence_ref is not None and any(
            not window.requires_act for window in self.windows
        ):
            raise ValueError("legal_subject_correspondence_requires_scoped_ruling")
        return self


class _ActTerms(_Model):
    target: LegalActionTarget
    rule_ref: ArtifactRef
    operation: Literal["allow", "deny", "revoke"]
    revokes_ref: ArtifactRef | None = None
    issued_at: AwareDatetime
    effective_from: date
    effective_until: date

    @model_validator(mode="after")
    def _check_interval_and_revocation(self) -> Self:
        if (
            self.effective_from >= self.effective_until
            or self.issued_at.date() > self.effective_from
            or (self.operation == "revoke") != (self.revokes_ref is not None)
        ):
            raise ValueError("legal_act_time_or_revocation_scope_invalid")
        return self


class LegalActInstrument(_ActTerms):
    """The actual recorded act signed by the local competent holder."""

    issuer: str = Field(min_length=1)
    record_id: str = Field(min_length=1)


class LegalInstitutionalAct(_ActTerms):
    """A scoped submission linking the original act and the competence evidence."""

    appointment_ref: ArtifactRef
    instrument_ref: ArtifactRef


class LegalNoticeAcknowledgement(_Model):
    """A recipient's signed acknowledgement of one exact act."""

    act_ref: ArtifactRef
    target: LegalActionTarget
    appointment_ref: ArtifactRef
    noticed_at: AwareDatetime


class LegalCheckReviewSelection(_Model):
    """Name the exact native calculation, rule, NormPack and governed action scope."""

    target: LegalActionTarget
    run_id: str = Field(min_length=1)
    rule_id: str = Field(min_length=1)
    as_of: date
    run_ref: ArtifactRef | None = None
    finalization_ref: ArtifactRef | None = None
    report_ref: ArtifactRef | None = None
    norm_pack_ref: ArtifactRef | None = None
    lex_relation_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    threshold_claim_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _check_source_basis(self) -> Self:
        if (self.lex_relation_ref is None) != (self.threshold_claim_ref is None):
            raise ValueError("legal_check_source_basis_incomplete")
        return self


class LegalCheckReviewMandate(_Model):
    """Bind one independent appointment to the exact calculation before admission."""

    selection: LegalCheckReviewSelection
    review_appointment_ref: ArtifactRef
    valid_from: date
    valid_until: date

    @model_validator(mode="after")
    def _check_window(self) -> Self:
        if self.valid_from >= self.valid_until:
            raise ValueError("legal_check_review_mandate_window_invalid")
        return self


class LegalCheckReviewDecision(_Model):
    """Record the appointed holder's vetted finding for a selected mandate."""

    mandate_ref: ArtifactRef
    reviewed_at: AwareDatetime
    disposition: Literal["confirm", "limit", "reject"]


class LegalCheckReviewInput(_Model):
    """Supply independently selectable execution and review evidence."""

    selection: LegalCheckReviewSelection
    mandate_ref: ArtifactRef | None = None
    decision_ref: ArtifactRef | None = None


class LegalCheckReviewResult(_Model):
    """Keep execution and admission separate, including link-only and skipped cases."""

    selection: LegalCheckReviewSelection
    execution_status: _ExecutionStatus
    authority_status: Literal["blocked", "confirmed", "limited", "rejected"] = "blocked"
    reason: str
    external_owner: str | None = None
    run_finished_at: AwareDatetime | None = None
    rule_finding_status: str | None = None
    verified_mandate_ref: ArtifactRef | None = None
    verified_decision_ref: ArtifactRef | None = None


class LegalActionDocket(_Model):
    """Append-only owner register for the selected local institutional profile."""

    profile: str = Field(min_length=1)
    published_at: AwareDatetime
    previous_ref: ArtifactRef | None = None
    appointment_refs: tuple[ArtifactRef, ...]
    rule_refs: tuple[ArtifactRef, ...]
    act_refs: tuple[ArtifactRef, ...]
    notice_refs: tuple[ArtifactRef, ...]
    withdrawal_refs: tuple[ArtifactRef, ...] = ()
    mandate_refs: tuple[ArtifactRef, ...] = ()
    decision_refs: tuple[ArtifactRef, ...] = ()


class LegalActionTrust(_Model):
    """Pin a local registrar and the exact owner-assigned docket generation."""

    profile: str = Field(min_length=1)
    corpus_trust: LegalCorpusTrust
    registrar: str = Field(min_length=1)
    registrar_public_key_pem: str = Field(min_length=1)
    head_docket_ref: ArtifactRef


class LegalActionApplicabilityRequest(_Model):
    """Assess a finite list of actions at one legal and one knowledge time."""

    corpus_ref: ArtifactRef
    docket_ref: ArtifactRef
    as_of: date
    known_at: AwareDatetime
    targets: tuple[LegalActionTarget, ...] = Field(min_length=1)
    legal_checks: tuple[LegalCheckReviewInput, ...] = ()

    @model_validator(mode="after")
    def _check_unique_steps(self) -> Self:
        keys = [(artifact_ref_identity_key(row.policy_ref), row.step_id) for row in self.targets]
        if len(set(keys)) != len(keys):
            raise ValueError("legal_action_target_repeated")
        if any(
            not any(_same_target(check.selection.target, target) for target in self.targets)
            for check in self.legal_checks
        ):
            raise ValueError("legal_check_target_outside_assessment")
        return self


class LegalActionResult(_Model):
    """Scoped legal finding with separate source, effect, competence and notice states."""

    target: LegalActionTarget
    status: Literal["admissible", "conditional", "inapplicable", "contested"]
    reason: str
    external_owner: str | None = None
    source_status: str
    effect_status: Literal["not_established", "future", "effective", "expired", "repealed"] = (
        "not_established"
    )
    competence_status: Literal["not_established", "verified", "contested"] = "not_established"
    notice_status: Literal["not_established", "not_required", "required", "acknowledged"] = (
        "not_established"
    )
    relation_ref: ArtifactRef | None = None
    rule_ref: ArtifactRef | None = None
    correspondence_ref: ArtifactRef | None = None
    rule_version: str | None = None
    publication_on: date | None = None
    commencement_on: date | None = None
    effective_from: date | None = None
    effective_until: date | None = None
    repeal_on: date | None = None
    transition: LegalCompetenceWindow | None = None
    act_refs: tuple[ArtifactRef, ...] = ()
    notice_refs: tuple[ArtifactRef, ...] = ()
    withdrawal_refs: tuple[ArtifactRef, ...] = ()
    expired_appointment_refs: tuple[ArtifactRef, ...] = ()


class _StoredAssessment(_Model):
    request: LegalActionApplicabilityRequest
    source_knowledge_cutoff: AwareDatetime
    actions: tuple[LegalActionResult, ...]
    legal_checks: tuple[LegalCheckReviewResult, ...] = ()
    rule_version: Literal["legal-action-applicability.v1"] = _RULE_VERSION
    authoritative_for: Literal["local_scoped_legal_applicability"] = (
        "local_scoped_legal_applicability"
    )
    may_not_use_for: tuple[str, ...] = (
        "external_legal_determination",
        "unscoped_current_law",
        "causal_population_membership",
        "publication",
    )


class LegalActionApplicabilityRead(_StoredAssessment):
    """A verified scoped result. An earlier selection remains available as history."""

    result_ref: ArtifactRef
    docket_state: Literal["current_in_selected_profile", "historical"]


def _edge(ref: ArtifactRef, role: str) -> InputRef:
    if ref.manifest_profile_sha256 is None or ref.media_type != "application/json":
        raise ValueError("legal_action_exact_input_required")
    return input_ref_from_artifact_ref(ref, role=role)


def _put(store: FileSystemCAS, kind: str, value: BaseModel, inputs: list[InputRef]) -> ArtifactRef:
    return store.put_json(
        value.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1.0"),
            producer=_PRODUCER,
            inputs=inputs,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _load[T: BaseModel](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    _edge(ref, "selected")
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or manifest.artifact_schema != SchemaInfo(name=kind, version="1.0")
        or manifest.producer != _PRODUCER
        or not store.verify(ref).ok
    ):
        raise ValueError("legal_action_artifact_profile_mismatch")
    return model.model_validate(load_core_json_artifact(store, ref))


def _verify_inputs(store: FileSystemCAS, ref: ArtifactRef, expected: list[InputRef]) -> None:
    if list(store.get_manifest(ref).inputs) != expected:
        raise ValueError("legal_action_manifest_inputs_changed")


def _verified_signature(
    store: FileSystemCAS, ref: ArtifactRef, identity: str, public_key_pem: str
) -> str:
    verifier = Ed25519Verifier(strict_identity=True)
    fingerprint = verifier.load_trusted_key_pem(public_key_pem.encode(), identity=identity)
    receipt = store.verify_signature(ref, verifier)
    if not receipt.ok or receipt.key_id != fingerprint or receipt.signer_identity != identity:
        raise ValueError("legal_action_signature_unverified")
    return fingerprint


def _docket_edges(docket: LegalActionDocket) -> list[InputRef]:
    edges = [] if docket.previous_ref is None else [_edge(docket.previous_ref, "previous_docket")]
    for role, refs in (
        ("appointment", docket.appointment_refs),
        ("rule", docket.rule_refs),
        ("act", docket.act_refs),
        ("notice", docket.notice_refs),
        ("appointment_withdrawal", docket.withdrawal_refs),
        ("legal_check_mandate", docket.mandate_refs),
        ("legal_check_decision", docket.decision_refs),
    ):
        identities = {artifact_ref_identity_key(ref) for ref in refs}
        if len(identities) != len(refs):
            raise ValueError("legal_action_docket_entry_duplicated")
        edges.extend(_edge(ref, role) for ref in refs)
    return edges


def _appointment_edges(appointment: LegalCompetenceAppointment) -> list[InputRef]:
    edges = [_edge(appointment.appointing_instrument_ref, "appointing_instrument")]
    if appointment.delegation_ref is not None:
        edges.append(_edge(appointment.delegation_ref, "delegation"))
    return edges


def _withdrawal_edges(withdrawal: LegalAppointmentWithdrawal) -> list[InputRef]:
    return [
        _edge(withdrawal.appointment_ref, "withdrawn_appointment"),
        _edge(withdrawal.instrument_ref, "withdrawal_instrument"),
    ]


def _rule_edges(rule: LegalActionRule) -> list[InputRef]:
    edges = [
        _edge(rule.target.policy_ref, "policy_revision"),
        _edge(rule.relation_ref, "lex_relation"),
        _edge(rule.review_appointment_ref, "review_appointment"),
    ]
    if rule.correspondence_ref is not None:
        edges.append(_edge(rule.correspondence_ref, "source_relative_correspondence"))
    return edges


def _instrument_edges(act: _ActTerms) -> list[InputRef]:
    edges = [
        _edge(act.target.policy_ref, "policy_revision"),
        _edge(act.rule_ref, "action_rule"),
    ]
    if act.revokes_ref is not None:
        edges.append(_edge(act.revokes_ref, "revoked_act"))
    return edges


def _act_edges(act: LegalInstitutionalAct) -> list[InputRef]:
    return [
        *_instrument_edges(act),
        _edge(act.appointment_ref, "issuer_appointment"),
        _edge(act.instrument_ref, "act_instrument"),
    ]


def _notice_edges(notice: LegalNoticeAcknowledgement) -> list[InputRef]:
    return [
        _edge(notice.act_ref, "noticed_act"),
        _edge(notice.target.policy_ref, "policy_revision"),
        _edge(notice.appointment_ref, "recipient_appointment"),
    ]


def _review_selection_edges(selection: LegalCheckReviewSelection) -> list[InputRef]:
    return [
        _edge(ref, role)
        for ref, role in (
            (selection.target.policy_ref, "legal_check_policy_revision"),
            (selection.run_ref, "legal_check_run"),
            (selection.finalization_ref, "legal_check_finalization"),
            (selection.report_ref, "legal_check_report"),
            (selection.norm_pack_ref, "legal_check_norm_pack"),
            (selection.lex_relation_ref, "legal_check_lex_relation"),
            (selection.threshold_claim_ref, "legal_check_threshold_claim"),
        )
        if ref is not None
    ]


def _same_review_selection(
    left: LegalCheckReviewSelection, right: LegalCheckReviewSelection
) -> bool:
    """Compare every review selector field by its persisted artifact identity.

    A selected reference can be a typed subclass in a live workflow state and
    a base ``ArtifactRef`` after persistence. The wire fields and exact
    manifest profiles must match across that round trip.
    """
    return to_canonical_bytes(left.model_dump(mode="json"), _CANON) == to_canonical_bytes(
        right.model_dump(mode="json"), _CANON
    )


def _mandate_edges(mandate: LegalCheckReviewMandate) -> list[InputRef]:
    return [
        *_review_selection_edges(mandate.selection),
        _edge(mandate.review_appointment_ref, "review_appointment"),
    ]


def persist_legal_action_docket(store: FileSystemCAS, value: LegalActionDocket) -> ArtifactRef:
    """Select a docket for the registrar to sign."""
    return _put(store, _DOCKET, value, _docket_edges(value))


def persist_legal_competence_appointment(
    store: FileSystemCAS, value: LegalCompetenceAppointment
) -> ArtifactRef:
    """Select the scope-bound appointment for the independent registrar to sign."""
    return _put(store, _APPOINTMENT, value, _appointment_edges(value))


def persist_legal_appointment_withdrawal(
    store: FileSystemCAS, value: LegalAppointmentWithdrawal
) -> ArtifactRef:
    """Select the withdrawal record for the independent registrar to sign."""
    return _put(store, _WITHDRAWAL, value, _withdrawal_edges(value))


def persist_legal_action_rule(store: FileSystemCAS, value: LegalActionRule) -> ArtifactRef:
    """Select a provision-to-action interpretation for its appointed reviewer to sign."""
    return _put(store, _RULE, value, _rule_edges(value))


def persist_legal_institutional_act(
    store: FileSystemCAS, value: LegalInstitutionalAct
) -> ArtifactRef:
    """Select an authority's candidate act for detached signing."""
    return _put(store, _ACT, value, _act_edges(value))


def persist_legal_act_instrument(store: FileSystemCAS, value: LegalActInstrument) -> ArtifactRef:
    """Capture the scoped original act for direct signing by its appointed holder."""
    return _put(store, _ACT_INSTRUMENT, value, _instrument_edges(value))


def persist_legal_notice_acknowledgement(
    store: FileSystemCAS, value: LegalNoticeAcknowledgement
) -> ArtifactRef:
    """Select the acknowledgement for the actual recipient to sign."""
    return _put(store, _NOTICE, value, _notice_edges(value))


def persist_legal_check_review_mandate(
    store: FileSystemCAS, value: LegalCheckReviewMandate
) -> ArtifactRef:
    """Select a mandate for the independent registrar to sign."""
    return _put(store, _MANDATE, value, _mandate_edges(value))


def persist_legal_check_review_decision(
    store: FileSystemCAS, value: LegalCheckReviewDecision
) -> ArtifactRef:
    """Select a review decision for the appointed legal holder to sign."""
    return _put(store, _REVIEW, value, [_edge(value.mandate_ref, "legal_check_mandate")])


def _identity(ref: ArtifactRef) -> _ArtifactKey:
    return artifact_ref_identity_key(ref)


def legal_action_target_digest(target: LegalActionTarget) -> str:
    """Return the versioned content hash of one exact action target.

    The digest binds the policy edition, step, source requirement, and full
    jurisdiction, subject, recipient, and purpose scope. It is an identity
    handle for evidence reconciliation; it does not establish legal authority.
    """
    selected = LegalActionTarget.model_validate(target)
    payload = {
        "schema_version": "polisyos.legal_action_target.v1",
        "target": selected.model_dump(mode="json"),
    }
    return f"sha256:{sha256(to_canonical_bytes(payload, _CANON)).hexdigest()}"


class LegalActionPublicationApplicabilityVerifier:
    """Replay one mandate-bound action and keep local findings out of publication.

    The replay verifies the exact target, selected corpus, docket, source relation,
    and rule version. Even an admissible result remains limited because this
    assessment profile explicitly prohibits publication use.
    """

    def __init__(self, store: FileSystemCAS, trust: LegalActionTrust) -> None:
        self.store = store
        self.trust = LegalActionTrust.model_validate(trust)

    def replay(
        self,
        evidence: PublicationLegalApplicabilityEvidence,
        *,
        decision_packet_ref: ArtifactRef,
        issued_at: datetime,
    ) -> PublicationLegalApplicabilityCheck:
        """Verify exact legal evidence and return a non-publishable disposition."""
        evidence = PublicationLegalApplicabilityEvidence.model_validate(evidence)
        if issued_at.tzinfo is None:
            return PublicationLegalApplicabilityCheck(
                evidence=evidence,
                decision_packet_ref=decision_packet_ref,
                disposition="limited",
                reason_code="assessment_not_current",
            )
        try:
            read = read_legal_action_applicability(
                self.store, evidence.assessment_ref, trust=self.trust
            )
        except _UNVERIFIED:
            return PublicationLegalApplicabilityCheck(
                evidence=evidence,
                decision_packet_ref=decision_packet_ref,
                disposition="blocked",
                reason_code="assessment_replay_not_established",
            )
        if (
            read.request.corpus_ref != evidence.corpus_ref
            or read.request.docket_ref != evidence.docket_ref
            or read.rule_version != evidence.rule_version
        ):
            return PublicationLegalApplicabilityCheck(
                evidence=evidence,
                decision_packet_ref=decision_packet_ref,
                disposition="blocked",
                reason_code="assessment_binding_mismatch",
            )
        matches = [
            action
            for action in read.actions
            if legal_action_target_digest(action.target) == evidence.target_digest
        ]
        if len(matches) != 1 or matches[0].relation_ref != evidence.source_relation_ref:
            return PublicationLegalApplicabilityCheck(
                evidence=evidence,
                decision_packet_ref=decision_packet_ref,
                disposition="blocked",
                reason_code="assessment_binding_mismatch",
            )
        if (
            read.docket_state != "current_in_selected_profile"
            or read.request.as_of != issued_at.date()
            or read.request.known_at < issued_at
            or read.source_knowledge_cutoff < issued_at
        ):
            return PublicationLegalApplicabilityCheck(
                evidence=evidence,
                decision_packet_ref=decision_packet_ref,
                disposition="limited",
                reason_code="assessment_not_current",
            )
        if matches[0].status != "admissible":
            return PublicationLegalApplicabilityCheck(
                evidence=evidence,
                decision_packet_ref=decision_packet_ref,
                disposition="limited",
                reason_code="action_not_admissible",
            )
        if (
            read.authoritative_for != "local_scoped_legal_applicability"
            or "publication" not in read.may_not_use_for
        ):
            return PublicationLegalApplicabilityCheck(
                evidence=evidence,
                decision_packet_ref=decision_packet_ref,
                disposition="blocked",
                reason_code="assessment_replay_not_established",
            )
        return PublicationLegalApplicabilityCheck(
            evidence=evidence,
            decision_packet_ref=decision_packet_ref,
            disposition="limited",
            reason_code="local_assessment_not_publication_authority",
        )


def _registered(ref: ArtifactRef, refs: Iterable[ArtifactRef]) -> bool:
    return any(_identity(candidate) == _identity(ref) for candidate in refs)


def _open_docket(
    store: FileSystemCAS, requested: ArtifactRef, known_at: datetime, trust: LegalActionTrust
) -> LegalActionDocket:
    current_ref: ArtifactRef | None = trust.head_docket_ref
    child: LegalActionDocket | None = None
    selected: LegalActionDocket | None = None
    visited = set()
    while current_ref is not None:
        if _identity(current_ref) in visited or len(visited) >= 256:
            raise ValueError("legal_action_docket_history_invalid")
        visited.add(_identity(current_ref))
        docket = _load(store, current_ref, _DOCKET, LegalActionDocket)
        _verify_inputs(store, current_ref, _docket_edges(docket))
        _verified_signature(store, current_ref, trust.registrar, trust.registrar_public_key_pem)
        if docket.profile != trust.profile or (
            child is not None
            and (
                child.published_at <= docket.published_at
                or any(
                    not {_identity(ref) for ref in getattr(docket, field)}
                    <= {_identity(ref) for ref in getattr(child, field)}
                    for field in (
                        "appointment_refs",
                        "rule_refs",
                        "act_refs",
                        "notice_refs",
                        "withdrawal_refs",
                        "mandate_refs",
                        "decision_refs",
                    )
                )
            )
        ):
            raise ValueError("legal_action_docket_ancestry_mismatch")
        if docket.published_at <= known_at and selected is None:
            if _identity(current_ref) != _identity(requested):
                raise ValueError("legal_action_newer_docket_available_at_knowledge_cut")
            selected = docket
        child = docket
        current_ref = docket.previous_ref
    if selected is None:
        raise ValueError("legal_action_docket_unavailable_at_knowledge_cut")
    return selected


def _withdrawals_for(
    store: FileSystemCAS,
    docket: LegalActionDocket,
    trust: LegalActionTrust,
    appointment_ref: ArtifactRef,
    at: date,
    known_at: datetime,
) -> tuple[ArtifactRef, ...]:
    verified = []
    for ref in docket.withdrawal_refs:
        try:
            withdrawal = _load(store, ref, _WITHDRAWAL, LegalAppointmentWithdrawal)
            if (
                _identity(withdrawal.appointment_ref) != _identity(appointment_ref)
                or withdrawal.effective_from > at
                or withdrawal.recorded_at > min(known_at, docket.published_at)
            ):
                continue
            _verify_inputs(store, ref, _withdrawal_edges(withdrawal))
            _verified_signature(store, ref, trust.registrar, trust.registrar_public_key_pem)
            _verified_json(store, withdrawal.instrument_ref)
            verified.append(ref)
        except _UNVERIFIED:
            continue
    return tuple(verified)


def _verified_appointment(
    store: FileSystemCAS,
    ref: ArtifactRef,
    docket: LegalActionDocket,
    trust: LegalActionTrust,
    target: LegalActionTarget,
    role: _Role,
    at: datetime,
) -> LegalCompetenceAppointment:
    if not _registered(ref, docket.appointment_refs):
        raise ValueError("legal_action_appointment_not_registered")
    appointment = _load(store, ref, _APPOINTMENT, LegalCompetenceAppointment)
    _verify_inputs(store, ref, _appointment_edges(appointment))
    authority_key = _verified_signature(store, ref, trust.registrar, trust.registrar_public_key_pem)
    verifier = Ed25519Verifier(strict_identity=True)
    holder_key = verifier.load_trusted_key_pem(
        appointment.holder_public_key_pem.encode(), identity=appointment.holder
    )
    if (
        appointment.holder == trust.registrar
        or holder_key == authority_key
        or appointment.scope != target.scope
        or appointment.role != role
        or target.step_id not in appointment.action_ids
        or not appointment.valid_from <= at.date() < appointment.valid_until
    ):
        raise ValueError("legal_action_appointment_scope_or_time_mismatch")
    if _withdrawals_for(store, docket, trust, ref, at.date(), at):
        raise ValueError("legal_action_appointment_withdrawn")
    _verified_json(store, appointment.appointing_instrument_ref)
    if appointment.delegation_ref is not None:
        _verified_json(store, appointment.delegation_ref)
    return appointment


def _verified_json(store: FileSystemCAS, ref: ArtifactRef) -> object:
    _edge(ref, "selected")
    if not store.verify(ref).ok:
        raise ValueError("legal_action_selected_source_unverified")
    return load_core_json_artifact(store, ref)


def _policy_has_step(store: FileSystemCAS, target: LegalActionTarget) -> bool:
    ref, step_id = target.policy_ref, target.step_id
    payload = _verified_json(store, ref)
    match ref.kind:
        case "ir.policy_spec":
            interventions = PolicySpec.model_validate(payload).interventions
        case "ir.trinity_bundle":
            interventions = TrinityBundle.model_validate(payload).policy_spec.interventions
        case "foundry.program_graph":
            return any(
                node.node_id == step_id for node in ProgramGraph.model_validate(payload).nodes
            )
        case "foundry.exec_plan":
            return step_id in ExecPlan.model_validate(payload).order
        case _:
            return False
    return any(item.intervention_id == step_id for item in interventions)


def _appointment_signer(
    store: FileSystemCAS, ref: ArtifactRef, appointment: LegalCompetenceAppointment
) -> None:
    _verified_signature(store, ref, appointment.holder, appointment.holder_public_key_pem)


def _verify_original_instrument(
    store: FileSystemCAS, act: LegalInstitutionalAct, appointment: LegalCompetenceAppointment
) -> None:
    ref = act.instrument_ref
    instrument = _load(store, ref, _ACT_INSTRUMENT, LegalActInstrument)
    _verify_inputs(store, ref, _instrument_edges(instrument))
    _appointment_signer(store, ref, appointment)
    claimed = act.model_dump(mode="json", exclude={"appointment_ref", "instrument_ref"})
    original = instrument.model_dump(mode="json", exclude={"issuer", "record_id"})
    if instrument.issuer != appointment.holder or claimed != original:
        raise ValueError("legal_action_original_instrument_mismatch")


def _same_target(left: LegalActionTarget, right: LegalActionTarget) -> bool:
    return _identity(left.policy_ref) == _identity(right.policy_ref) and (
        left.step_id,
        left.requirement_id,
        left.scope,
    ) == (right.step_id, right.requirement_id, right.scope)


def _chosen_rules(
    store: FileSystemCAS,
    docket: LegalActionDocket,
    trust: LegalActionTrust,
    target: LegalActionTarget,
    relation_ref: ArtifactRef,
    known_at: AwareDatetime,
) -> list[tuple[ArtifactRef, LegalActionRule]]:
    candidates = []
    for ref in docket.rule_refs:
        try:
            rule = _load(store, ref, _RULE, LegalActionRule)
            if not _same_target(rule.target, target) or (
                _identity(rule.relation_ref) != _identity(relation_ref)
            ):
                continue
            _verify_inputs(store, ref, _rule_edges(rule))
            appointment = _verified_appointment(
                store,
                rule.review_appointment_ref,
                docket,
                trust,
                target,
                "provision_reviewer",
                rule.reviewed_at,
            )
            _appointment_signer(store, ref, appointment)
            if rule.reviewed_at <= known_at:
                candidates.append((ref, rule))
        except _UNVERIFIED:
            continue
    return candidates


def _qualified_acts(
    store: FileSystemCAS,
    request: LegalActionApplicabilityRequest,
    docket: LegalActionDocket,
    trust: LegalActionTrust,
    target: LegalActionTarget,
    rule_ref: ArtifactRef,
    window: LegalCompetenceWindow,
) -> tuple[_QualifiedActs, tuple[ArtifactRef, ...], tuple[ArtifactRef, ...]]:
    selected = {}
    expired = {}
    withdrawn = {}
    for ref in docket.act_refs:
        try:
            act = _load(store, ref, _ACT, LegalInstitutionalAct)
            if (
                not _same_target(act.target, target)
                or _identity(act.rule_ref) != _identity(rule_ref)
                or act.issued_at > min(request.known_at, docket.published_at)
                or not act.effective_from <= request.as_of < act.effective_until
            ):
                continue
            _verify_inputs(store, ref, _act_edges(act))
            appointment = _verified_appointment(
                store, act.appointment_ref, docket, trust, target, "issuer", act.issued_at
            )
            if appointment.institution != window.external_owner:
                continue
            _appointment_signer(store, ref, appointment)
            _verify_original_instrument(store, act, appointment)
            if window.continuing_appointment_required:
                if not appointment.valid_from <= request.as_of < appointment.valid_until:
                    expired[_identity(act.appointment_ref)] = act.appointment_ref
                    continue
                withdrawals = _withdrawals_for(
                    store, docket, trust, act.appointment_ref, request.as_of, request.known_at
                )
                if withdrawals:
                    withdrawn.update((_identity(item), item) for item in withdrawals)
                    continue
            selected[_identity(ref)] = (ref, act)
        except _UNVERIFIED:
            continue
    return selected, tuple(expired.values()), tuple(withdrawn.values())


def _acknowledgements(
    store: FileSystemCAS,
    request: LegalActionApplicabilityRequest,
    docket: LegalActionDocket,
    trust: LegalActionTrust,
    target: LegalActionTarget,
    acts: _QualifiedActs,
) -> dict[_ArtifactKey, tuple[ArtifactRef, ...]]:
    verified: dict[_ArtifactKey, list[ArtifactRef]] = {}
    for ref in docket.notice_refs:
        try:
            notice = _load(store, ref, _NOTICE, LegalNoticeAcknowledgement)
            identity = _identity(notice.act_ref)
            if (
                not _same_target(notice.target, target)
                or identity not in acts
                or not (
                    acts[identity][1].issued_at
                    <= notice.noticed_at
                    <= min(request.known_at, docket.published_at)
                )
                or notice.noticed_at.date() > request.as_of
            ):
                continue
            _verify_inputs(store, ref, _notice_edges(notice))
            appointment = _verified_appointment(
                store,
                notice.appointment_ref,
                docket,
                trust,
                target,
                "recipient",
                notice.noticed_at,
            )
            if appointment.institution != target.scope.recipient:
                continue
            _appointment_signer(store, ref, appointment)
            verified.setdefault(identity, []).append(ref)
        except _UNVERIFIED:
            continue
    return {key: tuple(rows) for key, rows in verified.items()}


def _live_acts(
    acts: _QualifiedActs,
) -> tuple[_QualifiedActs, tuple[ArtifactRef, ...]]:
    withdrawn = {}
    for ref, act in acts.values():
        if act.revokes_ref is None:
            continue
        identity = _identity(act.revokes_ref)
        original = acts.get(identity)
        if (
            original is not None
            and original[1].operation != "revoke"
            and original[1].issued_at < act.issued_at
        ):
            withdrawn[identity] = (original[0], ref)
    return (
        {
            key: row
            for key, row in acts.items()
            if key not in withdrawn and row[1].operation != "revoke"
        },
        tuple({_identity(ref): ref for pair in withdrawn.values() for ref in pair}.values()),
    )


def _correspondence_qualified(
    store: FileSystemCAS,
    ref: ArtifactRef,
    target: LegalActionTarget,
    relation: LegalSourceRelationReceipt,
    as_of: date,
) -> bool:
    try:
        comparison = read_legal_correspondence_result(store, ref)
    except _UNVERIFIED:
        return False
    return (
        comparison.status == "passed"
        and comparison.synthetic is False
        and comparison.comparison_predicate_provenance == "recomputed"
        and (
            comparison.request.lever_ref,
            comparison.request.lever_content_hash,
            comparison.request.norm_ref,
            comparison.request.norm_content_hash,
            comparison.request.as_of,
        )
        == (
            target.step_id,
            str(target.policy_ref.artifact_id),
            relation.target.provision_id,
            str(relation.relation_ref.artifact_id),
            as_of,
        )
    )


def _check_action(
    store: FileSystemCAS,
    request: LegalActionApplicabilityRequest,
    docket: LegalActionDocket,
    trust: LegalActionTrust,
    target: LegalActionTarget,
    segment: _CorpusSegment | None,
    updated_requirements: set[str],
) -> LegalActionResult:
    row = (
        next(
            (item for item in segment.rows if item.requirement_id == target.requirement_id),
            None,
        )
        if segment is not None
        else None
    )
    status = "source_requirement_missing" if row is None else row.status
    initial = LegalActionResult(
        target=target,
        status="conditional",
        reason="legal_source_not_established",
        source_status=status,
    )
    if target.policy_ref.kind not in _POLICY_KINDS:
        return initial.model_copy(update={"reason": "legal_action_policy_revision_invalid"})
    try:
        if not _policy_has_step(store, target):
            return initial.model_copy(update={"reason": "legal_action_step_absent_from_edition"})
    except _UNVERIFIED:
        return initial.model_copy(update={"reason": "legal_action_policy_revision_unverified"})
    if row is None or row.status not in {"verified", "repealed"} or row.relation is None:
        return initial
    if (
        updated_requirements
        and segment is not None
        and (_depends_on_updated_source(target.requirement_id, segment, updated_requirements))
    ):
        return initial.model_copy(
            update={
                "reason": "legal_action_revised_source_requires_new_selection",
                "source_status": "later_relevant_source_known",
            }
        )
    relation = row.relation
    actual_scope = relation.scope.model_dump()
    expected_scope = target.scope.model_dump(exclude={"recipient"})
    if any(actual_scope.get(key) != value for key, value in expected_scope.items()):
        return initial.model_copy(update={"reason": "legal_action_corpus_scope_mismatch"})
    relation_ref = relation.relation_ref
    published = relation.published_at
    publication_on = published.date() if published is not None else None
    initial = initial.model_copy(
        update={
            "relation_ref": relation_ref,
            "publication_on": publication_on,
            "effective_from": relation.effective_from,
            "effective_until": relation.effective_until,
        }
    )
    if publication_on is None or relation.effective_from is None:
        return initial.model_copy(update={"reason": "legal_source_calendar_not_established"})
    if publication_on > request.as_of or relation.effective_from > request.as_of:
        return initial.model_copy(
            update={"effect_status": "future", "reason": "law_not_effective_yet"}
        )
    if row.status == "repealed" and relation.event_kind == "repeal":
        return initial.model_copy(
            update={
                "status": "inapplicable",
                "effect_status": "repealed",
                "repeal_on": relation.effective_from,
                "reason": "law_repealed_by_selected_source",
            }
        )
    if relation.effective_until is not None and request.as_of >= relation.effective_until:
        return initial.model_copy(update={"effect_status": "expired", "reason": "law_effect_ended"})
    rules = _chosen_rules(
        store, docket, trust, target, relation_ref, min(request.known_at, docket.published_at)
    )
    if len(rules) > 1:
        return initial.model_copy(
            update={
                "status": "contested",
                "reason": "legal_action_interpretation_contested",
                "effect_status": "effective",
            }
        )
    if not rules:
        return initial.model_copy(
            update={"reason": "legal_action_review_not_established", "effect_status": "effective"}
        )
    rule_ref, rule = rules[0]
    initial = initial.model_copy(
        update={
            "rule_ref": rule_ref,
            "rule_version": rule.rule_version,
            "correspondence_ref": rule.correspondence_ref,
            "commencement_on": rule.commencement_on,
            "repeal_on": rule.repeal_on,
        }
    )
    if request.as_of < rule.commencement_on:
        return initial.model_copy(
            update={"effect_status": "future", "reason": "law_commencement_pending"}
        )
    if rule.repeal_on is not None and request.as_of >= rule.repeal_on:
        return initial.model_copy(
            update={"status": "inapplicable", "effect_status": "repealed", "reason": "law_repealed"}
        )
    window = next(
        (part for part in rule.windows if part.from_on <= request.as_of < part.until_on), None
    )
    initial = initial.model_copy(update={"effect_status": "effective", "transition": window})
    if window is None:
        return initial.model_copy(update={"reason": "legal_transition_scope_not_established"})
    initial = initial.model_copy(update={"external_owner": window.external_owner})
    if rule.correspondence_ref is not None and not _correspondence_qualified(
        store, rule.correspondence_ref, target, relation, request.as_of
    ):
        return initial.model_copy(update={"reason": "legal_subject_correspondence_unqualified"})
    if not window.requires_act:
        return initial.model_copy(
            update={
                "status": "admissible",
                "reason": "reviewed_scoped_exception",
                "competence_status": "verified",
                "notice_status": "not_required",
            }
        )
    qualified, expired, withdrawals = _qualified_acts(
        store, request, docket, trust, target, rule_ref, window
    )
    live, revocations = _live_acts(qualified)
    initial = initial.model_copy(
        update={
            "withdrawal_refs": withdrawals,
            "expired_appointment_refs": expired,
            "notice_status": "required" if window.requires_notice else "not_required",
        }
    )
    if not live:
        reason = "competent_scoped_act_not_established"
        if revocations:
            reason = "legal_act_revoked"
        elif withdrawals:
            reason = "legal_issuer_delegation_withdrawn"
        elif expired:
            reason = "legal_issuer_delegation_expired"
        return initial.model_copy(update={"reason": reason, "act_refs": revocations})
    initial = initial.model_copy(
        update={
            "act_refs": (*revocations, *(ref for ref, _ in live.values())),
            "competence_status": "verified",
        }
    )
    notices = _acknowledgements(store, request, docket, trust, target, live)
    effective = {
        key: row for key, row in live.items() if not window.requires_notice or key in notices
    }
    if len(effective) != len(live):
        return initial.model_copy(update={"reason": "required_notice_not_established"})
    if window.requires_notice:
        initial = initial.model_copy(
            update={
                "notice_status": "acknowledged",
                "notice_refs": tuple(ref for refs in notices.values() for ref in refs),
            }
        )
    operations = {act.operation for _, act in effective.values()}
    if len(operations) > 1:
        return initial.model_copy(
            update={
                "status": "contested",
                "reason": "legal_acts_conflict",
                "competence_status": "contested",
            }
        )
    if operations == {"deny"}:
        return initial.model_copy(
            update={"status": "inapplicable", "reason": "verified_act_denies"}
        )
    return initial.model_copy(update={"status": "admissible", "reason": "verified_scoped_act"})


def _depends_on_updated_source(
    requirement_id: str, segment: _CorpusSegment, updated: set[str]
) -> bool:
    rows = {row.requirement_id: row for row in segment.rows}
    frontier = [requirement_id]
    visited = set()
    while frontier:
        current = frontier.pop()
        if current in updated:
            return True
        if current not in visited and current in rows:
            frontier.extend(item.requirement_id for item in rows[current].dependencies)
            visited.add(current)
    return False


def _updated_source_requirements(
    corpus: LegalCorpusRead, as_of: date, known_at: datetime
) -> set[str]:
    return {
        requirement.requirement_id
        for requirement in corpus.inventory
        if any(
            corpus.request.knowledge_cutoff < version.known_at <= known_at
            and version.effective_from <= as_of
            and (version.effective_until is None or as_of < version.effective_until)
            for version in requirement.versions
        )
    }


def _native_payload(
    store: FileSystemCAS, ref: ArtifactRef, kind: str, schema_name: str, version: str
) -> object:
    if ref.kind != kind or store.get_manifest(ref).artifact_schema != SchemaInfo(
        name=schema_name, version=version
    ):
        raise ValueError("legal_check_native_artifact_profile_mismatch")
    return _verified_json(store, ref)


def _legal_node_output(
    store: FileSystemCAS, selection: LegalCheckReviewSelection
) -> tuple[_ExecutionStatus, ArtifactRef | None, datetime | None]:
    if selection.run_ref is None or selection.finalization_ref is None:
        return ("link_only" if selection.report_ref is not None else "absent", None, None)
    run_ref, finalization_ref = selection.run_ref, selection.finalization_ref
    run = RunManifest.model_validate(
        _native_payload(store, run_ref, "core.run_manifest", "polisyos.core.RunManifest", "0.1.0")
    )
    finalization = WorkflowStateFinalization.model_validate(
        _native_payload(
            store,
            finalization_ref,
            "scientist.workflow_state_finalization",
            "polisyos.scientist.orchestration.engine.WorkflowStateFinalization",
            "1.0",
        )
    )
    if (
        run.run_id != selection.run_id
        or finalization.run_id != selection.run_id
        or run.finished_at is None
        or not _registered(finalization_ref, run.outputs)
        or not _registered(finalization.final_state_ref, run.outputs)
        or not _registered(finalization.workflow_spec_ref, run.inputs)
    ):
        raise ValueError("legal_check_exact_terminal_run_not_established")
    workflow_refs = [
        item.artifact_ref
        for item in finalization.output_bindings
        if item.state_path == "reports_index.workflow_report"
    ]
    if len(workflow_refs) != 1:
        raise ValueError("legal_check_native_workflow_not_selected")
    workflow_ref = workflow_refs[0]
    if not _registered(workflow_ref, run.outputs):
        raise ValueError("legal_check_terminal_workflow_not_linked")
    workflow = WorkflowReport.model_validate(
        _native_payload(
            store,
            workflow_ref,
            "scientist.workflow_report",
            "polisyos.scientist.orchestration.engine.WorkflowReport",
            "1.0",
        )
    )
    state = ExperimentState.model_validate(_verified_json(store, finalization.final_state_ref))
    if (
        workflow.workflow_id != finalization.workflow_id
        or workflow.run_id != selection.run_id
        or state.run_id != selection.run_id
        or not isinstance(state.reports_index.get("workflow_report"), ArtifactRef)
        or not _registered(workflow_ref, [state.reports_index["workflow_report"]])
    ):
        raise ValueError("legal_check_run_state_not_bound")
    scope = store.get_manifest(run_ref).tenant_context
    if any(
        store.get_manifest(ref).tenant_context != scope
        for ref in (finalization_ref, workflow_ref, finalization.final_state_ref)
    ):
        raise ValueError("legal_check_native_run_custody_mismatch")
    nodes = [
        node
        for node in workflow.nodes
        if node.alias == "legal_check" or node.node_id == _LEGAL_CHECK_NODE
    ]
    if not nodes:
        return (
            "link_only" if selection.report_ref is not None else "absent",
            None,
            run.finished_at,
        )
    if len(nodes) != 1 or (nodes[0].alias, nodes[0].node_id) != ("legal_check", _LEGAL_CHECK_NODE):
        raise ValueError("legal_check_native_node_ambiguous")
    node = nodes[0]
    outputs = [ref for ref in node.artifacts if ref.kind == "lex.legal_report"]
    state_ref = state.reports_index.get(REPORT_LEGAL_REPORT_REF)
    if node.status == "skip" and not outputs and state_ref is None:
        return ("not_executed", None, run.finished_at)
    if node.status != "ok":
        return ("absent", None, run.finished_at)
    if (
        len(outputs) != 1
        or selection.report_ref is None
        or not isinstance(state_ref, ArtifactRef)
        or not _registered(selection.report_ref, [outputs[0]])
        or not _registered(selection.report_ref, [state_ref])
    ):
        return ("executed_without_report", None, run.finished_at)
    return ("executed_with_report", selection.report_ref, run.finished_at)


def _native_rule_status_and_comparison(
    store: FileSystemCAS, report_ref: ArtifactRef, selection: LegalCheckReviewSelection
) -> tuple[str, bool | None]:
    pack_ref = selection.norm_pack_ref
    if pack_ref is None or pack_ref.kind != "lex.norm_pack":
        raise ValueError("legal_check_exact_norm_pack_not_established")
    pack = _verified_json(store, pack_ref)
    report = _native_payload(
        store, report_ref, "lex.legal_report", "polisyos.lex.LegalReport", "1.0"
    )
    if not isinstance(report, dict) or not isinstance(pack, dict):
        raise ValueError("legal_check_report_or_norm_pack_invalid")
    native_request = report.get("request")
    policy_ref = selection.target.policy_ref
    policy_role = "trinity_bundle" if policy_ref.kind == "ir.trinity_bundle" else "policy_spec"
    edges = store.get_manifest(report_ref).inputs
    if (
        not isinstance(native_request, dict)
        or native_request.get("jurisdiction") != selection.target.scope.jurisdiction.lower()
        or native_request.get("as_of") != selection.as_of.isoformat()
        or _edge(pack_ref, "norm_pack") not in edges
        or _edge(policy_ref, policy_role) not in edges
        or not isinstance(pack.get("norms"), list)
        or sum(
            isinstance(rule, dict) and rule.get("norm_id") == selection.rule_id
            for rule in pack["norms"]
        )
        != 1
        or not isinstance(report.get("findings"), list)
    ):
        raise ValueError("legal_check_report_rule_or_scope_not_bound")
    findings = [
        row
        for row in report["findings"]
        if isinstance(row, dict) and row.get("rule_id") == selection.rule_id
    ]
    if len(findings) != 1 or findings[0].get("status") not in {
        "PASS",
        "FAIL",
        "UNKNOWN",
        "NOT_APPLICABLE",
    }:
        raise ValueError("legal_check_unique_native_finding_not_established")
    finding = findings[0]
    rationale = finding.get("rationale")
    comparison = rationale.get("comparison") if isinstance(rationale, dict) else None
    outcome = comparison.get("result") if isinstance(comparison, dict) else None
    return finding["status"], outcome if isinstance(outcome, bool) else None


def _verify_check_source_basis(
    store: FileSystemCAS,
    selection: LegalCheckReviewSelection,
    segment: _CorpusSegment | None,
    updated: set[str],
    appointment: LegalCompetenceAppointment,
    corpus_trust: LegalCorpusTrust,
) -> None:
    """Bind the exact numeric interpretation to current source use and its reviewer."""
    from polisyos.lex import applies_to_context, project_claim_norm_rule

    source_ref = selection.lex_relation_ref
    claim_ref = selection.threshold_claim_ref
    norm_pack_ref = selection.norm_pack_ref
    if source_ref is None or claim_ref is None or norm_pack_ref is None or segment is None:
        raise ValueError("legal_check_source_basis_incomplete")
    target = selection.target
    row = next(
        (item for item in segment.rows if item.requirement_id == target.requirement_id), None
    )
    if row is None or row.status != "verified" or row.relation is None:
        raise ValueError("legal_check_selected_source_unavailable")
    relation = row.relation
    scope = relation.scope.model_dump()
    if (
        _identity(relation.relation_ref) != _identity(source_ref)
        or target.requirement_id not in segment.required_by_action.get(target.step_id, ())
        or _depends_on_updated_source(target.requirement_id, segment, updated)
        or relation.published_at is None
        or relation.published_at.date() > selection.as_of
        or any(
            scope.get(key) != value
            for key, value in target.scope.model_dump(exclude={"recipient"}).items()
        )
    ):
        raise ValueError("legal_check_selected_source_mismatch")

    claim = world.Claim.model_validate(
        _native_payload(store, claim_ref, "fabric.world.claim", "polisyos.ir.world.Claim", "1.0")
    )
    signer = _verified_signature(
        store, claim_ref, appointment.holder, appointment.holder_public_key_pem
    )
    source_trust = corpus_trust.source_trust
    verifier = Ed25519Verifier(strict_identity=True)
    source_reviewers = (
        (corpus_trust.reviewer_id, corpus_trust.reviewer_public_key_pem),
        (source_trust.reviewer_id, source_trust.reviewer_public_key_pem),
    )
    if any(
        appointment.holder == identity
        or signer == verifier.load_trusted_key_pem(pem.encode(), identity=identity)
        for identity, pem in source_reviewers
    ) or any(
        appointment.holder == holder.holder.issuer_id
        or signer == "sha256:" + sha256(bytes.fromhex(holder.public_key_hex)).hexdigest()
        for holder in source_trust.holders
    ):
        raise ValueError("legal_check_threshold_reviewer_not_independent")
    effective_from, effective_until = relation.effective_from, relation.effective_until
    if (
        claim.claim_id != world.claim_id_from_payload(claim_payload=claim.model_dump())
        or claim.source_kind != world.ClaimSourceKind.DOC
        or len(claim.citations) != 1
        or (claim.jurisdiction, claim.domain)
        != (relation.scope.jurisdiction, relation.scope.domain)
        or effective_from is None
        or claim.valid_from != datetime.combine(effective_from, time.min, UTC)
        or claim.valid_to
        != (datetime.combine(effective_until, time.min, UTC) if effective_until else None)
    ):
        raise ValueError("legal_check_threshold_claim_scope_mismatch")
    citation = claim.citations[0]
    quote = relation.span.quote.encode("utf-8")
    quote_hash = "sha256:" + sha256(quote).hexdigest()
    if (
        citation.doc.doc_id != relation.source_use.source_id
        or citation.doc.doc_version_id != relation.doc_version_id
        or citation.doc.doc_version_ref != str(relation.source_ref.artifact_id)
        or citation.evidence_ref != str(source_ref.artifact_id)
        or citation.locator != relation.span.locator
        or citation.quote_hash != quote_hash
        or citation.text_hash not in (None, quote_hash)
        or citation.fragment_id
        != world.doc_fragment_id(
            doc_version_id=relation.doc_version_id,
            locator=relation.span.locator,
            text_artifact_id=quote_hash,
        )
    ):
        raise ValueError("legal_check_threshold_claim_citation_mismatch")
    role = "citation_quote" if citation.text_hash is None else "citation_text"
    claim_inputs = store.get_manifest(claim_ref).inputs
    if (
        len(claim_inputs) != 1
        or (str(claim_inputs[0].artifact_id), claim_inputs[0].role) != (quote_hash, role)
        or store.get_bytes(quote_hash) != quote
    ):
        raise ValueError("legal_check_threshold_claim_lineage_mismatch")

    pack = NormPack.model_validate(_verified_json(store, norm_pack_ref))
    jurisdiction = relation.scope.jurisdiction.lower()
    if (
        pack.jurisdiction != jurisdiction
        or date.fromisoformat(pack.effective_date) > selection.as_of
    ):
        raise ValueError("legal_check_threshold_pack_scope_mismatch")
    rule = next((item for item in pack.norms if item.norm_id == selection.rule_id), None)
    expected = project_claim_norm_rule(claim=claim, jurisdiction_norm=jurisdiction)
    if (
        rule is None
        or claim.value_decimal is None
        or not claim.value_decimal.is_finite()
        or expected.backend_metadata["operator"] not in {"<=", ">=", "=", "<", ">"}
    ):
        raise ValueError("legal_check_threshold_numeric_shape_invalid")
    if not applies_to_context(
        applicability=expected.applicability,
        jurisdiction_norm=jurisdiction,
        as_of_iso=selection.as_of.isoformat(),
    ):
        raise ValueError("legal_check_threshold_claim_not_effective_at_as_of")
    value_fields = (
        "source_claim_id",
        "predicate_id",
        "operator",
        "value_decimal",
        "value_text",
        "unit_id",
    )
    if (
        rule.norm_id != expected.norm_id
        or rule.provision_refs != expected.provision_refs
        or rule.rule_type != expected.rule_type
        or rule.applicability != expected.applicability
        or any(
            rule.backend_metadata.get(field) != expected.backend_metadata[field]
            for field in value_fields
        )
    ):
        raise ValueError("legal_check_threshold_rule_content_mismatch")


def _review_check(
    store: FileSystemCAS,
    request: LegalActionApplicabilityRequest,
    docket: LegalActionDocket,
    trust: LegalActionTrust,
    check: LegalCheckReviewInput,
    segment: _CorpusSegment | None,
    updated: set[str],
) -> LegalCheckReviewResult:
    selection = check.selection
    try:
        execution, report_ref, finished_at = _legal_node_output(store, selection)
    except _UNVERIFIED:
        execution = "link_only" if selection.report_ref else "absent"
        report_ref = None
        finished_at = None
    result = LegalCheckReviewResult(
        selection=selection,
        execution_status=execution,
        reason="legal_check_execution_unqualified",
        run_finished_at=finished_at,
    )
    if report_ref is None:
        return result
    if selection.as_of != request.as_of:
        return result.model_copy(update={"reason": "legal_check_applicability_time_mismatch"})
    if finished_at is None or finished_at.tzinfo is None or finished_at > request.known_at:
        return result.model_copy(update={"reason": "legal_check_report_after_knowledge_cutoff"})
    try:
        rule_status, comparison = _native_rule_status_and_comparison(store, report_ref, selection)
    except _UNVERIFIED:
        return result.model_copy(update={"reason": "legal_check_report_rule_or_scope_unqualified"})
    result = result.model_copy(
        update={
            "reason": "legal_check_independent_mandate_not_established",
            "rule_finding_status": rule_status,
        }
    )
    mandate_ref, decision_ref = check.mandate_ref, check.decision_ref
    if (
        mandate_ref is None
        or decision_ref is None
        or not _registered(mandate_ref, docket.mandate_refs)
        or not _registered(decision_ref, docket.decision_refs)
    ):
        return result
    try:
        mandate = _load(store, mandate_ref, _MANDATE, LegalCheckReviewMandate)
        decision = _load(store, decision_ref, _REVIEW, LegalCheckReviewDecision)
        _verify_inputs(store, mandate_ref, _mandate_edges(mandate))
        _verify_inputs(store, decision_ref, [_edge(mandate_ref, "legal_check_mandate")])
        _verified_signature(store, mandate_ref, trust.registrar, trust.registrar_public_key_pem)
        if (
            not _same_review_selection(mandate.selection, selection)
            or _identity(decision.mandate_ref) != _identity(mandate_ref)
            or decision.reviewed_at < finished_at
            or decision.reviewed_at > min(request.known_at, docket.published_at)
            or not mandate.valid_from <= decision.reviewed_at.date() < mandate.valid_until
        ):
            return result
        appointment = _verified_appointment(
            store,
            mandate.review_appointment_ref,
            docket,
            trust,
            selection.target,
            "legal_check_reviewer",
            decision.reviewed_at,
        )
        _appointment_signer(store, decision_ref, appointment)
    except _UNVERIFIED:
        return result
    reason = "legal_check_exact_independent_review_verified"
    if selection.lex_relation_ref is not None:
        try:
            if comparison is None or rule_status != ("PASS" if comparison else "FAIL"):
                raise ValueError("legal_check_numeric_outcome_unavailable")
            _verify_check_source_basis(
                store, selection, segment, updated, appointment, trust.corpus_trust
            )
        except _UNVERIFIED:
            return result.model_copy(update={"reason": "legal_check_source_claim_unqualified"})
        reason = "legal_check_exact_source_claim_review_verified"
    disposition = {"confirm": "confirmed", "limit": "limited", "reject": "rejected"}
    return result.model_copy(
        update={
            "authority_status": disposition[decision.disposition],
            "reason": reason,
            "external_owner": appointment.institution,
            "verified_mandate_ref": mandate_ref,
            "verified_decision_ref": decision_ref,
        }
    )


def _assess(
    store: FileSystemCAS, request: LegalActionApplicabilityRequest, trust: LegalActionTrust
) -> _StoredAssessment:
    docket = _open_docket(store, request.docket_ref, request.known_at, trust)
    corpus = read_legal_corpus_review(store, request.corpus_ref, trust=trust.corpus_trust)
    if corpus.request.knowledge_cutoff > request.known_at:
        raise ValueError("legal_action_corpus_unavailable_at_knowledge_cut")
    segment = next(
        (part for part in corpus.segments if part.start <= request.as_of < part.end), None
    )
    updated = _updated_source_requirements(corpus, request.as_of, request.known_at)
    return _StoredAssessment(
        request=request,
        source_knowledge_cutoff=corpus.request.knowledge_cutoff,
        actions=tuple(
            _check_action(store, request, docket, trust, target, segment, updated)
            for target in request.targets
        ),
        legal_checks=tuple(
            _review_check(store, request, docket, trust, check, segment, updated)
            for check in request.legal_checks
        ),
    )


def _assessment_inputs(request: LegalActionApplicabilityRequest) -> list[InputRef]:
    policies = {_identity(target.policy_ref): target.policy_ref for target in request.targets}
    return [
        _edge(request.corpus_ref, "selected_lex_corpus"),
        _edge(request.docket_ref, "selected_institutional_docket"),
        *(_edge(ref, "policy_revision") for ref in policies.values()),
        *(
            edge
            for check in request.legal_checks
            for edge in _review_selection_edges(check.selection)
        ),
        *(
            _edge(ref, role)
            for check in request.legal_checks
            for ref, role in (
                (check.mandate_ref, "legal_check_mandate"),
                (check.decision_ref, "legal_check_decision"),
            )
            if ref is not None
        ),
    ]


def resolve_current_legal_action(
    store: FileSystemCAS,
    *,
    corpus_ref: ArtifactRef,
    target: LegalActionTarget,
    as_of: date,
    known_at: datetime,
    trust: LegalActionTrust,
) -> LegalActionResult:
    """Read an action at the two supplied times from the current trusted docket."""
    trust = LegalActionTrust.model_validate(trust)
    request = LegalActionApplicabilityRequest(
        corpus_ref=corpus_ref,
        docket_ref=trust.head_docket_ref,
        as_of=as_of,
        known_at=known_at,
        targets=(target,),
    )
    return _assess(store, request, trust).actions[0]


def execute_legal_action_applicability(
    store: FileSystemCAS, request: LegalActionApplicabilityRequest, *, trust: LegalActionTrust
) -> ArtifactRef:
    """Resolve selected legal inputs and persist a candidate applicability result."""
    request = LegalActionApplicabilityRequest.model_validate(request)
    trust = LegalActionTrust.model_validate(trust)
    result = _assess(store, request, trust)
    return _put(store, _RESULT, result, _assessment_inputs(request))


def read_legal_action_applicability(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: LegalActionTrust
) -> LegalActionApplicabilityRead:
    """Replay the exact authority input and retain mixed outcomes for the consumer."""
    trust = LegalActionTrust.model_validate(trust)
    stored = _load(store, ref, _RESULT, _StoredAssessment)
    _verify_inputs(store, ref, _assessment_inputs(stored.request))
    recomputed = _assess(store, stored.request, trust)
    if to_canonical_bytes(recomputed.model_dump(mode="json"), _CANON) != to_canonical_bytes(
        stored.model_dump(mode="json"), _CANON
    ):
        raise ValueError("legal_action_applicability_replay_mismatch")
    current = _identity(stored.request.docket_ref) == _identity(trust.head_docket_ref)
    return LegalActionApplicabilityRead(
        **stored.model_dump(),
        result_ref=ref,
        docket_state="current_in_selected_profile" if current else "historical",
    )
