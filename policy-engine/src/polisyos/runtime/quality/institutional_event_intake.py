"""Admit typed institutional facts from independently pinned source cuts."""

from __future__ import annotations

from decimal import Decimal
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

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

if TYPE_CHECKING:
    from collections.abc import Iterable

    from polisyos.core.artifacts import FileSystemCAS, InputRef

_PRODUCER = ProducerInfo(component=__name__, version="1.1")
_APPOINTMENT = "runtime.quality.institutional_event_appointment"
_INSTRUMENT = "runtime.quality.institutional_act_instrument"
_EVENT = "runtime.quality.institutional_evidence_event"
_CUT = "runtime.quality.institutional_source_cut"
_RESULT = "runtime.quality.institutional_event_intake"
_CURRENT_SCHEMA_VERSION = {_APPOINTMENT: "1.1", _EVENT: "1.1", _RESULT: "1.1"}
_READABLE_SCHEMA_VERSIONS = {
    _APPOINTMENT: frozenset({"1.0", "1.1"}),
    _INSTRUMENT: frozenset({"1.0"}),
    _EVENT: frozenset({"1.0", "1.1"}),
    _CUT: frozenset({"1.0"}),
    _RESULT: frozenset({"1.0", "1.1"}),
}
_READABLE_PRODUCER_VERSIONS = frozenset({"1.0", "1.1"})
_Name = Annotated[str, Field(min_length=1, max_length=192, pattern=r"^\S(?:.*\S)?$")]
_Count = Annotated[int, Field(strict=True, ge=1)]
_Act = Literal["adopted", "duty_transferred"]
_Permission = Literal[
    "intent",
    "act",
    "duty_transferred",
    "execution",
    "outcome",
    "harm_signal",
    "correction",
    "withdrawal",
    "appeal",
]
_Identity = tuple[str, str, str, str | None]
_MAX_SOURCE_CUTS = 64


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class InstitutionalEventScope(_Record):
    """Select one exact policy revision and purpose-bound institutional subject."""

    tenant_id: _Name
    cell_id: _Name
    case_id: _Name
    policy_ref: ArtifactRef
    action_id: _Name
    jurisdiction: _Name
    territory: _Name
    population: _Name
    purpose: _Name
    recipient: _Name
    audience: _Name = "expert"


class InstitutionalEventAppointment(_Record):
    """Registrar-issued competence for a specific source, issuer, and event purpose."""

    source_id: _Name
    institution: _Name
    issuer_id: _Name
    issuer_public_key_pem: str = Field(min_length=1, max_length=4096)
    scope: InstitutionalEventScope
    permissions: tuple[_Permission, ...] = Field(min_length=1, max_length=9)
    harm_review_owner_id: _Name | None = None
    valid_from: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def _valid_interval(self) -> Self:
        if self.valid_from >= self.valid_until or (
            len(set(self.permissions)) != len(self.permissions)
        ):
            raise ValueError("institutional_event_appointment_invalid")
        if ("harm_signal" in self.permissions) != (self.harm_review_owner_id is not None):
            raise ValueError("institutional_harm_review_owner_appointment_invalid")
        return self


class InstitutionalActInstrument(_Record):
    """Exact supporting instrument for an institution's adopted act or transfer."""

    instrument_id: _Name
    version: _Name
    scope: InstitutionalEventScope
    issuer_id: _Name
    decision: _Act
    issued_at: AwareDatetime
    norm_id: _Name | None = None
    provision_id: _Name | None = None
    from_owner: _Name | None = None
    to_owner: _Name | None = None


class InstitutionalIntent(_Record):
    """A declared intention with its own evidence status."""

    kind: Literal["intent"] = "intent"
    intent_code: _Name


class InstitutionalAct(_Record):
    """A reported act that must match the issuer's exact instrument."""

    kind: Literal["act"] = "act"
    decision: _Act
    instrument_ref: ArtifactRef
    norm_id: _Name | None = None
    provision_id: _Name | None = None
    from_owner: _Name | None = None
    to_owner: _Name | None = None

    @model_validator(mode="after")
    def _selected_act_fields(self) -> Self:
        if (self.norm_id is None) != (self.provision_id is None):
            raise ValueError("institutional_act_norm_and_provision_must_be_paired")
        if self.decision == "duty_transferred":
            if self.from_owner is None or self.to_owner is None or self.from_owner == self.to_owner:
                raise ValueError("institutional_act_distinct_transfer_owners_required")
        elif self.from_owner is not None or self.to_owner is not None:
            raise ValueError("institutional_act_transfer_owners_unexpected")
        return self


class InstitutionalExecution(_Record):
    """Observed performance of an adopted act with an exact predecessor."""

    kind: Literal["execution"] = "execution"
    operation_code: _Name
    units: _Count
    act_ref: ArtifactRef


class InstitutionalOutcome(_Record):
    """A measured result with its exact metric version and execution basis."""

    kind: Literal["outcome"] = "outcome"
    metric_id: _Name
    definition_version: _Name | None = None
    value: Decimal = Field(allow_inf_nan=False)
    unit: _Name
    denominator: _Count
    measured_at: AwareDatetime
    execution_ref: ArtifactRef


class InstitutionalHarmSignal(_Record):
    """An appointed issuer's scoped signal requiring time-bounded human review."""

    kind: Literal["harm_signal"] = "harm_signal"
    signal_id: _Name
    severity: Literal["serious", "critical"]
    concern_code: _Name
    response_owner_id: _Name
    review_by: AwareDatetime


_Original = Annotated[
    InstitutionalIntent
    | InstitutionalAct
    | InstitutionalExecution
    | InstitutionalOutcome
    | InstitutionalHarmSignal,
    Field(discriminator="kind"),
]


class InstitutionalCorrection(_Record):
    """Correct the substantive body of a previously admitted, exact occurrence."""

    kind: Literal["correction"] = "correction"
    target_event_ref: ArtifactRef
    replacement: _Original
    reason: _Name


class InstitutionalWithdrawal(_Record):
    """Withdraw a specifically identified occurrence without deleting history."""

    kind: Literal["withdrawal"] = "withdrawal"
    target_event_ref: ArtifactRef
    reason: _Name


class InstitutionalAppeal(_Record):
    """Record an observed appeal against an exact occurrence."""

    kind: Literal["appeal"] = "appeal"
    target_event_ref: ArtifactRef
    reason: _Name


_Fact = Annotated[
    InstitutionalIntent
    | InstitutionalAct
    | InstitutionalExecution
    | InstitutionalOutcome
    | InstitutionalHarmSignal
    | InstitutionalCorrection
    | InstitutionalWithdrawal
    | InstitutionalAppeal,
    Field(discriminator="kind"),
]


class InstitutionalEvidenceEvent(_Record):
    """Externally signed basis with distinct issue, receipt, and effect times."""

    source_id: _Name
    issuer_id: _Name
    sequence: _Count
    scope: InstitutionalEventScope
    appointment_ref: ArtifactRef
    issued_at: AwareDatetime
    received_at: AwareDatetime
    effective_at: AwareDatetime
    fact: _Fact

    @model_validator(mode="after")
    def _receipt_after_issue(self) -> Self:
        if self.received_at < self.issued_at:
            raise ValueError("institutional_event_received_before_issue")
        return self


class InstitutionalSourceMember(_Record):
    """Bind one expected sequence position to exact received content and time."""

    sequence: _Count
    event_ref: ArtifactRef
    received_at: AwareDatetime


class InstitutionalSourceWindow(_Record):
    """Authenticated complete denominator for one bounded receipt-time window."""

    window_id: _Name
    start: AwareDatetime
    end: AwareDatetime
    members: tuple[InstitutionalSourceMember, ...] = Field(default=(), max_length=512)

    @model_validator(mode="after")
    def _valid_range(self) -> Self:
        if self.start >= self.end or any(
            not self.start <= member.received_at < self.end for member in self.members
        ):
            raise ValueError("institutional_source_window_invalid")
        return self


class InstitutionalSourceCut(_Record):
    """Catalog-signed complete finite source cut and its append-only predecessor."""

    source_id: _Name
    institution: _Name
    scope: InstitutionalEventScope
    sealed_at: AwareDatetime
    previous_ref: ArtifactRef | None = None
    windows: tuple[InstitutionalSourceWindow, ...] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def _ordered_denominator(self) -> Self:
        ids = [window.window_id for window in self.windows]
        if len(ids) != len(set(ids)) or self.windows[-1].end > self.sealed_at:
            raise ValueError("institutional_source_window_identity_invalid")
        if any(left.end != right.start for left, right in pairwise(self.windows)):
            raise ValueError("institutional_source_window_chain_incomplete")
        members = [member for window in self.windows for member in window.members]
        if len(members) > 2048 or any(
            member.sequence != index for index, member in enumerate(members, start=1)
        ):
            raise ValueError("institutional_source_denominator_not_contiguous")
        if len({_key(member.event_ref) for member in members}) != len(members):
            raise ValueError("institutional_source_member_repeated")
        if any(left.received_at > right.received_at for left, right in pairwise(members)):
            raise ValueError("institutional_source_receipts_out_of_order")
        return self


class InstitutionalSourceTrust(_Record):
    """Independently configured source custodian and exact selected current cut."""

    source_id: _Name
    institution: _Name
    custodian_id: _Name
    custodian_public_key_pem: str = Field(min_length=1, max_length=4096)
    head_ref: ArtifactRef


class InstitutionalEventTrust(_Record):
    """Operator-supplied trust roots and source heads for one bounded subject."""

    scope: InstitutionalEventScope
    registrar_id: _Name
    registrar_public_key_pem: str = Field(min_length=1, max_length=4096)
    sources: tuple[InstitutionalSourceTrust, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def _unique_sources(self) -> Self:
        if len({source.source_id for source in self.sources}) != len(self.sources):
            raise ValueError("institutional_event_trust_source_repeated")
        return self


class InstitutionalSourceSelection(_Record):
    """Select one sealed cut and the source occurrences actually delivered."""

    source_id: _Name
    cut_ref: ArtifactRef
    delivered_event_refs: tuple[ArtifactRef, ...] = Field(default=(), max_length=2048)


class InstitutionalEventIntakeRequest(_Record):
    """Review the same selected scope at distinct effective and knowledge times."""

    scope: InstitutionalEventScope
    as_of: AwareDatetime
    known_at: AwareDatetime
    sources: tuple[InstitutionalSourceSelection, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def _unique_sources(self) -> Self:
        if len({source.source_id for source in self.sources}) != len(self.sources):
            raise ValueError("institutional_event_source_repeated")
        return self


class AdmittedInstitutionalEvent(_Record):
    """A scoped institutional fact and the exact content and verification inputs."""

    event_ref: ArtifactRef
    event: InstitutionalEvidenceEvent
    fact: _Fact
    appointment_ref: ArtifactRef
    cut_ref: ArtifactRef


class InstitutionalEventRefusal(_Record):
    """One delivered record held by its deciding admission predicate."""

    source_id: _Name
    sequence: _Count
    event_ref: ArtifactRef
    reason: str
    received_at: AwareDatetime | None = None
    candidate_kind: Literal["unverified_harm_signal"] | None = None
    declared_response_owner_id: _Name | None = None
    declared_review_by: AwareDatetime | None = None


class InstitutionalWindowCoverage(_Record):
    """Reconcile one complete expected window with actual admitted rows."""

    window_id: _Name
    start: AwareDatetime
    end: AwareDatetime
    expected: int
    received: int
    admitted: int
    missing_sequences: tuple[int, ...]
    refused_sequences: tuple[int, ...]


class InstitutionalSourceCoverage(_Record):
    """Bound verification to the source-specific cut and contiguous prefix."""

    source_id: _Name
    cut_ref: ArtifactRef
    sealed_at: AwareDatetime
    cursor_sequence: int
    windows: tuple[InstitutionalWindowCoverage, ...]
    status: Literal["complete_for_selected_cut", "limited"]


class _IntakeProjection(_Record):
    request: InstitutionalEventIntakeRequest
    events: tuple[AdmittedInstitutionalEvent, ...]
    active_events: tuple[AdmittedInstitutionalEvent, ...]
    coverage: tuple[InstitutionalSourceCoverage, ...]
    refused: tuple[InstitutionalEventRefusal, ...]
    transition_status: Literal["reconciled", "limited"]
    authoritative_for: Literal["institutional_evidence_for_selected_subject"] = (
        "institutional_evidence_for_selected_subject"
    )
    may_not_use_for: tuple[str, ...] = (
        "exercising_external_authority",
        "causal_effect_identification",
        "publication",
    )


class InstitutionalEventIntakeRead(_IntakeProjection):
    """Verified evidence history and current facts for the selected local scope."""

    result_ref: ArtifactRef


def _key(ref: ArtifactRef) -> _Identity:
    if ref.manifest_profile_sha256 is None:
        raise ValueError("institutional_event_exact_profile_required")
    return artifact_ref_identity_key(ref)


def _edges(refs: Iterable[tuple[str, ArtifactRef]]) -> list[InputRef]:
    inputs = []
    for role, ref in refs:
        _key(ref)
        inputs.append(input_ref_from_artifact_ref(ref, role=role))
    return inputs


def _put(
    store: FileSystemCAS, kind: str, model: _Record, refs: Iterable[tuple[str, ArtifactRef]]
) -> ArtifactRef:
    return store.put_json(
        model.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version=_CURRENT_SCHEMA_VERSION.get(kind, "1.0")),
            producer=_PRODUCER,
            inputs=_edges(refs),
        ),
        return_selected_profile=True,
    )


def _verified_artifact(store: FileSystemCAS, ref: ArtifactRef) -> None:
    _key(ref)
    if not store.verify(ref).ok:
        raise ValueError("institutional_event_selected_artifact_unverified")


def _read[T: _Record](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    _verified_artifact(store, ref)
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or manifest.artifact_schema.name != kind
        or manifest.artifact_schema.version not in _READABLE_SCHEMA_VERSIONS[kind]
        or manifest.producer.component != _PRODUCER.component
        or manifest.producer.version not in _READABLE_PRODUCER_VERSIONS
    ):
        raise ValueError("institutional_event_owner_schema_mismatch")
    return model.model_validate(load_core_json_artifact(store, ref))


def _check_edges(
    store: FileSystemCAS, ref: ArtifactRef, refs: Iterable[tuple[str, ArtifactRef]]
) -> None:
    if list(store.get_manifest(ref).inputs) != _edges(refs):
        raise ValueError("institutional_event_manifest_lineage_mismatch")


def _signature(store: FileSystemCAS, ref: ArtifactRef, *, issuer: str, pem: str) -> str:
    verifier = Ed25519Verifier(strict_identity=True)
    key_id = verifier.load_trusted_key_pem(pem.encode(), identity=issuer)
    verified = store.verify_signature(ref, verifier)
    if not verified.ok or verified.key_id != key_id or verified.signer_identity != issuer:
        raise ValueError("institutional_event_signature_unverified")
    return key_id


def _policy_edge(scope: InstitutionalEventScope) -> tuple[str, ArtifactRef]:
    return "policy_revision", scope.policy_ref


def persist_institutional_event_appointment(
    store: FileSystemCAS, record: InstitutionalEventAppointment
) -> ArtifactRef:
    """Prepare issuer appointment content for signature by its separate registrar."""
    return _put(store, _APPOINTMENT, record, [_policy_edge(record.scope)])


def persist_institutional_act_instrument(
    store: FileSystemCAS, record: InstitutionalActInstrument
) -> ArtifactRef:
    """Persist exact external institutional instrument content before admission."""
    return _put(store, _INSTRUMENT, record, [_policy_edge(record.scope)])


def _event_edges(event: InstitutionalEvidenceEvent) -> list[tuple[str, ArtifactRef]]:
    edges = [_policy_edge(event.scope), ("appointment", event.appointment_ref)]
    fact = event.fact
    if isinstance(fact, (InstitutionalCorrection, InstitutionalWithdrawal, InstitutionalAppeal)):
        edges.append(("prior_occurrence", fact.target_event_ref))
    if isinstance(fact, InstitutionalCorrection):
        fact = fact.replacement
    match fact:
        case InstitutionalAct():
            edges.append(("act_instrument", fact.instrument_ref))
        case InstitutionalExecution():
            edges.append(("executed_act", fact.act_ref))
        case InstitutionalOutcome():
            edges.append(("observed_execution", fact.execution_ref))
    return edges


def persist_institutional_evidence_event(
    store: FileSystemCAS, record: InstitutionalEvidenceEvent
) -> ArtifactRef:
    """Persist source event content for detached institutional signature."""
    return _put(store, _EVENT, record, _event_edges(record))


def _cut_edges(cut: InstitutionalSourceCut) -> list[tuple[str, ArtifactRef]]:
    edges = [_policy_edge(cut.scope)]
    if cut.previous_ref is not None:
        edges.append(("previous_cut", cut.previous_ref))
    edges.extend(
        ("expected_occurrence", member.event_ref)
        for window in cut.windows
        for member in window.members
    )
    return edges


def persist_institutional_source_cut(
    store: FileSystemCAS, cut: InstitutionalSourceCut
) -> ArtifactRef:
    """Persist the bounded source denominator for its appointed custodian's signature."""
    return _put(store, _CUT, cut, _cut_edges(cut))


def _selected_cut(
    store: FileSystemCAS,
    scope: InstitutionalEventScope,
    source: InstitutionalSourceTrust,
    selection: InstitutionalSourceSelection,
    request: InstitutionalEventIntakeRequest,
) -> tuple[InstitutionalSourceCut, str]:
    ref = source.head_ref
    newest = None
    resolved = None
    for _ in range(_MAX_SOURCE_CUTS):
        cut = _read(store, ref, _CUT, InstitutionalSourceCut)
        cut_key = _signature(
            store, ref, issuer=source.custodian_id, pem=source.custodian_public_key_pem
        )
        _check_edges(store, ref, _cut_edges(cut))
        if (cut.source_id, cut.institution, cut.scope) != (
            source.source_id,
            source.institution,
            scope,
        ):
            raise ValueError("institutional_source_cut_out_of_scope")
        if newest is not None and (
            cut.sealed_at >= newest.sealed_at
            or len(cut.windows) >= len(newest.windows)
            or newest.windows[: len(cut.windows)] != cut.windows
            or any(
                member.received_at < cut.sealed_at
                for window in newest.windows[len(cut.windows) :]
                for member in window.members
            )
        ):
            raise ValueError("institutional_source_cut_history_changed")
        if resolved is None and cut.sealed_at <= request.known_at:
            if _key(ref) != _key(selection.cut_ref):
                raise ValueError("institutional_source_cut_not_selected_as_known")
            resolved = (cut, cut_key)
        if cut.previous_ref is None:
            if resolved is not None:
                return resolved
            raise ValueError("institutional_source_cut_unavailable_as_known")
        newest = cut
        ref = cut.previous_ref
    raise ValueError("institutional_source_cut_ancestry_limit")


def _permission(fact: _Fact) -> _Permission:
    if isinstance(fact, InstitutionalAct) and fact.decision == "duty_transferred":
        return "duty_transferred"
    return fact.kind


def _trusted_event(
    store: FileSystemCAS,
    trust: InstitutionalEventTrust,
    source: InstitutionalSourceTrust,
    cut_key: str,
    member: InstitutionalSourceMember,
) -> tuple[InstitutionalEvidenceEvent, str, InstitutionalEventAppointment]:
    ref = member.event_ref
    event = _read(store, ref, _EVENT, InstitutionalEvidenceEvent)
    _check_edges(store, ref, _event_edges(event))
    if (event.scope, event.source_id, event.sequence, event.received_at) != (
        trust.scope,
        source.source_id,
        member.sequence,
        member.received_at,
    ):
        raise ValueError("institutional_event_source_occurrence_mismatch")
    appointment = _read(store, event.appointment_ref, _APPOINTMENT, InstitutionalEventAppointment)
    _check_edges(store, event.appointment_ref, [_policy_edge(appointment.scope)])
    registrar_key = _signature(
        store,
        event.appointment_ref,
        issuer=trust.registrar_id,
        pem=trust.registrar_public_key_pem,
    )
    issuer_key = _signature(
        store, ref, issuer=event.issuer_id, pem=appointment.issuer_public_key_pem
    )
    if (
        len({issuer_key, registrar_key, cut_key}) != 3
        or len({event.issuer_id, trust.registrar_id, source.custodian_id}) != 3
    ):
        raise ValueError("institutional_event_authority_not_independent")
    needed = {_permission(event.fact)}
    if isinstance(event.fact, InstitutionalCorrection):
        needed.add(_permission(event.fact.replacement))
    if (
        (appointment.scope, appointment.source_id, appointment.institution, appointment.issuer_id)
        != (event.scope, event.source_id, source.institution, event.issuer_id)
        or not appointment.valid_from <= event.issued_at < appointment.valid_until
        or not needed.issubset(appointment.permissions)
    ):
        raise ValueError("institutional_event_competence_unestablished")
    return event, appointment.issuer_public_key_pem, appointment


def _prior(
    event: InstitutionalEvidenceEvent,
    evidence: dict[_Identity, AdmittedInstitutionalEvent],
    ref: ArtifactRef,
) -> AdmittedInstitutionalEvent:
    predecessor = evidence.get(_key(ref))
    if predecessor is None or (
        predecessor.event.scope != event.scope
        or predecessor.event.received_at >= event.received_at
        or predecessor.event.effective_at > event.effective_at
    ):
        raise ValueError("institutional_event_prior_occurrence_unverified")
    return predecessor


def _qualified_fact(
    store: FileSystemCAS,
    event: InstitutionalEvidenceEvent,
    evidence: dict[_Identity, AdmittedInstitutionalEvent],
    superseded: set[_Identity],
    *,
    issuer_pem: str,
    appointment: InstitutionalEventAppointment,
) -> _Fact:
    fact = event.fact
    if isinstance(fact, (InstitutionalCorrection, InstitutionalWithdrawal, InstitutionalAppeal)):
        target = _prior(event, evidence, fact.target_event_ref)
        if not isinstance(fact, InstitutionalAppeal):
            if target.event.source_id != event.source_id:
                raise ValueError("institutional_event_foreign_source_revision")
            if _key(fact.target_event_ref) in superseded:
                raise ValueError("institutional_event_revision_target_already_superseded")
        if isinstance(target.fact, (InstitutionalWithdrawal, InstitutionalAppeal)):
            raise ValueError("institutional_event_revision_target_invalid")
        if isinstance(fact, InstitutionalCorrection):
            if _permission(target.fact) != _permission(fact.replacement):
                raise ValueError("institutional_event_correction_changes_fact_kind")
            if isinstance(target.fact, InstitutionalOutcome) and (
                not isinstance(fact.replacement, InstitutionalOutcome)
                or (
                    target.fact.metric_id,
                    target.fact.definition_version,
                    target.fact.unit,
                    _key(target.fact.execution_ref),
                )
                != (
                    fact.replacement.metric_id,
                    fact.replacement.definition_version,
                    fact.replacement.unit,
                    _key(fact.replacement.execution_ref),
                )
            ):
                raise ValueError("institutional_event_correction_changes_outcome_identity")
            if isinstance(target.fact, InstitutionalHarmSignal) and (
                not isinstance(fact.replacement, InstitutionalHarmSignal)
                or target.fact.signal_id != fact.replacement.signal_id
            ):
                raise ValueError("institutional_event_correction_changes_harm_signal_identity")
            fact = fact.replacement
    match fact:
        case InstitutionalAct():
            instrument = _read(store, fact.instrument_ref, _INSTRUMENT, InstitutionalActInstrument)
            _check_edges(store, fact.instrument_ref, [_policy_edge(instrument.scope)])
            _signature(store, fact.instrument_ref, issuer=event.issuer_id, pem=issuer_pem)
            if (
                instrument.scope != event.scope
                or instrument.issuer_id != event.issuer_id
                or instrument.issued_at > event.issued_at
                or (
                    instrument.decision,
                    instrument.norm_id,
                    instrument.provision_id,
                    instrument.from_owner,
                    instrument.to_owner,
                )
                != (fact.decision, fact.norm_id, fact.provision_id, fact.from_owner, fact.to_owner)
            ):
                raise ValueError("institutional_act_instrument_mismatch")
        case InstitutionalExecution():
            prior = _prior(event, evidence, fact.act_ref)
            if not isinstance(prior.fact, InstitutionalAct) or prior.fact.decision != "adopted":
                raise ValueError("institutional_execution_adopted_act_required")
        case InstitutionalOutcome():
            prior = _prior(event, evidence, fact.execution_ref)
            if not isinstance(prior.fact, InstitutionalExecution) or not (
                prior.event.effective_at <= fact.measured_at <= event.issued_at
            ):
                raise ValueError("institutional_outcome_measurement_basis_unestablished")
        case InstitutionalHarmSignal():
            if appointment.harm_review_owner_id != fact.response_owner_id:
                raise ValueError("institutional_harm_response_owner_unestablished")
    return fact


def _active_events(
    evidence: Iterable[AdmittedInstitutionalEvent], as_of: AwareDatetime
) -> tuple[AdmittedInstitutionalEvent, ...]:
    active: dict[_Identity, AdmittedInstitutionalEvent] = {}
    for row in evidence:
        origin = row.event.fact
        if row.event.effective_at > as_of:
            continue
        if isinstance(origin, (InstitutionalCorrection, InstitutionalWithdrawal)):
            target_id = _key(origin.target_event_ref)
            if active.pop(target_id, None) is None:
                continue
        active[_key(row.event_ref)] = row
    return tuple(active.values())


def _coverage(
    selection: InstitutionalSourceSelection,
    cut: InstitutionalSourceCut,
    delivered: set[_Identity],
    admitted: dict[_Identity, AdmittedInstitutionalEvent],
) -> InstitutionalSourceCoverage:
    windows = []
    cursor = 0
    for window in cut.windows:
        received = tuple(member for member in window.members if _key(member.event_ref) in delivered)
        missing = tuple(
            member.sequence for member in window.members if _key(member.event_ref) not in delivered
        )
        refused = tuple(
            member.sequence for member in received if _key(member.event_ref) not in admitted
        )
        for member in received:
            if member.sequence == cursor + 1 and _key(member.event_ref) in admitted:
                cursor = member.sequence
        windows.append(
            InstitutionalWindowCoverage(
                window_id=window.window_id,
                start=window.start,
                end=window.end,
                expected=len(window.members),
                received=len(received),
                admitted=len(received) - len(refused),
                missing_sequences=missing,
                refused_sequences=refused,
            )
        )
    status = (
        "limited"
        if any(window.missing_sequences or window.refused_sequences for window in windows)
        else "complete_for_selected_cut"
    )
    return InstitutionalSourceCoverage(
        source_id=selection.source_id,
        cut_ref=selection.cut_ref,
        sealed_at=cut.sealed_at,
        cursor_sequence=cursor,
        windows=tuple(windows),
        status=status,
    )


def _result_edges(request: InstitutionalEventIntakeRequest) -> list[tuple[str, ArtifactRef]]:
    inputs = [_policy_edge(request.scope)]
    for source in request.sources:
        inputs.append(("source_cut", source.cut_ref))
        inputs.extend(("delivered_occurrence", ref) for ref in source.delivered_event_refs)
    return inputs


def _unverified_harm_annotation(
    store: FileSystemCAS, ref: ArtifactRef
) -> dict[str, object]:
    """Expose a refused harm claim as a clearly non-authoritative warning candidate."""
    try:
        event = _read(store, ref, _EVENT, InstitutionalEvidenceEvent)
    except (LookupError, OSError, TypeError, ValueError):
        return {}
    fact = event.fact.replacement if isinstance(event.fact, InstitutionalCorrection) else event.fact
    if not isinstance(fact, InstitutionalHarmSignal):
        return {}
    return {
        "candidate_kind": "unverified_harm_signal",
        "declared_response_owner_id": fact.response_owner_id,
        "declared_review_by": fact.review_by,
    }


def _reconcile(
    store: FileSystemCAS, request: InstitutionalEventIntakeRequest, trust: InstitutionalEventTrust
) -> _IntakeProjection:
    if request.scope != trust.scope:
        raise ValueError("institutional_event_scope_not_selected")
    _verified_artifact(store, request.scope.policy_ref)
    source_trust = {source.source_id: source for source in trust.sources}
    if source_trust.keys() != {source.source_id for source in request.sources}:
        raise ValueError("institutional_event_source_denominator_changed")
    candidates = []
    cuts = []
    for selection in request.sources:
        source = source_trust[selection.source_id]
        cut, cut_key = _selected_cut(store, request.scope, source, selection, request)
        registrar = Ed25519Verifier(strict_identity=True)
        registrar_key = registrar.load_trusted_key_pem(
            trust.registrar_public_key_pem.encode(), identity=trust.registrar_id
        )
        if source.custodian_id == trust.registrar_id or cut_key == registrar_key:
            raise ValueError("institutional_source_custody_not_independent")
        delivered = {_key(ref) for ref in selection.delivered_event_refs}
        expected = {
            _key(member.event_ref): member for window in cut.windows for member in window.members
        }
        if (
            len(delivered) != len(selection.delivered_event_refs)
            or not delivered <= expected.keys()
        ):
            raise ValueError("institutional_event_delivery_not_bound_to_cut")
        cuts.append((selection, cut, delivered))
        candidates.extend((expected[key], selection, source, cut_key) for key in delivered)
    evidence: dict[_Identity, AdmittedInstitutionalEvent] = {}
    superseded: set[_Identity] = set()
    refused = []
    for member, selection, source, cut_key in sorted(
        candidates, key=lambda row: (row[0].received_at, row[1].source_id, row[0].sequence)
    ):
        try:
            event, issuer_pem, appointment = _trusted_event(
                store, trust, source, cut_key, member
            )
            fact = _qualified_fact(
                store,
                event,
                evidence,
                superseded,
                issuer_pem=issuer_pem,
                appointment=appointment,
            )
        except (LookupError, OSError, ValueError) as error:
            warning = _unverified_harm_annotation(store, member.event_ref)
            if warning:
                warning["received_at"] = member.received_at
            refused.append(
                InstitutionalEventRefusal(
                    source_id=source.source_id,
                    sequence=member.sequence,
                    event_ref=member.event_ref,
                    reason=str(error).splitlines()[0],
                    **warning,
                )
            )
            continue
        if isinstance(event.fact, (InstitutionalCorrection, InstitutionalWithdrawal)):
            superseded.add(_key(event.fact.target_event_ref))
        evidence[_key(member.event_ref)] = AdmittedInstitutionalEvent(
            event_ref=member.event_ref,
            event=event,
            fact=fact,
            appointment_ref=event.appointment_ref,
            cut_ref=selection.cut_ref,
        )
    coverage = tuple(
        _coverage(selection, cut, delivered, evidence) for selection, cut, delivered in cuts
    )
    status = "limited" if any(row.status == "limited" for row in coverage) else "reconciled"
    return _IntakeProjection(
        request=request,
        events=tuple(evidence.values()),
        active_events=_active_events(evidence.values(), request.as_of),
        coverage=coverage,
        refused=tuple(refused),
        transition_status=status,
    )


def execute_institutional_event_intake(
    store: FileSystemCAS,
    request: InstitutionalEventIntakeRequest,
    *,
    trust: InstitutionalEventTrust,
) -> ArtifactRef:
    """Persist the verified source coverage and admitted event history for one scope."""
    projection = _reconcile(store, request, trust)
    return _put(store, _RESULT, projection, _result_edges(request))


def read_institutional_event_intake(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: InstitutionalEventTrust
) -> InstitutionalEventIntakeRead:
    """Recompute exact occurrence, competence, and bitemporal scope on fresh read."""
    prior = _read(store, ref, _RESULT, _IntakeProjection)
    _check_edges(store, ref, _result_edges(prior.request))
    replayed = _reconcile(store, prior.request, trust)
    if replayed != prior:
        raise ValueError("institutional_event_intake_replay_mismatch")
    return InstitutionalEventIntakeRead(**replayed.model_dump(), result_ref=ref)
