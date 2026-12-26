"""Project independently reviewed document assertions into scoped claims."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    CanonInfo,
    SchemaInfo,
    SignatureVerificationStatus,
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.fabric import (
    SourceAccessRefusal,
    SourceDateWindow,
    SourceUseRequest,
)
from polisyos.fabric.docs import DocumentSpan, read_document_span
from polisyos.scientist.evidence.claims.ledger import (
    _claim_ledger_inputs,
    _load_claim_ledger,
)
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSourceClass,
    ClaimSupportStatus,
    ClaimType,
    ClaimUse,
)
from polisyos.scientist.evidence.claims.readiness import normalize_claim_readiness
from polisyos.scientist.evidence.decision_readiness import DecisionReadiness

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from polisyos.core.artifacts import ArtifactSigner, Ed25519Verifier, FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.fabric.docs import AuthorizedDocumentSpan
    from polisyos.fabric.ingestion import SourceRightsJournal


ClaimEvidenceRole = Literal[
    "factual", "causal", "legal", "participation", "expertise", "preference", "feasibility"
]
_SOURCE_CLASS: dict[ClaimEvidenceRole, str] = {
    "factual": "official_statistics",
    "causal": "peer_reviewed_study",
    "legal": "statute",
    "participation": "participation_record",
    "expertise": "expert_assessment",
    "preference": "preference_record",
    "feasibility": "implementation_assessment",
}
_CLAIM_TYPE: dict[ClaimEvidenceRole, ClaimType] = {
    "factual": ClaimType.FACTUAL,
    "causal": ClaimType.CAUSAL,
    "legal": ClaimType.LEGAL,
    "participation": ClaimType.FACTUAL,
    "expertise": ClaimType.SOURCE_QUALITY,
    "preference": ClaimType.NORMATIVE,
    "feasibility": ClaimType.IMPLEMENTATION,
}
_CANDIDATE = "scientist.source_claim_candidate"
_REVIEW = "scientist.source_claim_review"
_CONTEXT_CANDIDATE = "runtime.model_context.candidate"
_SOURCE_CLAIM_CANON = CanonSpec(exclude_none=False)
_LEGACY_SOURCE_CLAIM_CANON = CanonInfo.from_spec(CanonSpec())
_Name = Annotated[str, Field(min_length=1)]
_Direction = Literal["increase", "decrease", "none", "level"]


class _SourceClaimModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FactualMeasure(_SourceClaimModel):
    """Factual result with the exact observed scope and denominator."""

    role: Literal["factual"] = "factual"
    measure: _Name
    population: _Name
    observation_window: SourceDateWindow
    numerator: int = Field(ge=0, strict=True)
    denominator: int = Field(gt=0, strict=True)
    unit: _Name
    direction: _Direction
    applicability: _Name

    @model_validator(mode="after")
    def _within_denominator(self) -> FactualMeasure:
        if self.numerator > self.denominator:
            raise ValueError("source_claim_count_exceeds_denominator")
        return self


class CausalEstimate(_SourceClaimModel):
    """Study estimate for one intervention, contrast and follow-up horizon."""

    role: Literal["causal"] = "causal"
    study_design: _Name
    identification: Literal["identified_within_study", "association_only", "unresolved"]
    intervention: _Name
    comparison: _Name
    measure: _Name
    population: _Name
    observation_window: SourceDateWindow
    horizon_days: int = Field(gt=0, strict=True)
    denominator: int = Field(gt=0, strict=True)
    value: Annotated[str, Field(pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")]
    unit: _Name
    direction: Literal["increase", "decrease", "none"]
    applicability: _Name

    @model_validator(mode="after")
    def _signed_direction(self) -> CausalEstimate:
        estimate = Decimal(self.value)
        direction = "increase" if estimate > 0 else "decrease" if estimate < 0 else "none"
        if self.direction != direction:
            raise ValueError("source_claim_effect_direction_mismatch")
        return self


class LegalApplicability(_SourceClaimModel):
    """Exact instrument and jurisdiction with an explicit applicability carveout."""

    role: Literal["legal"] = "legal"
    instrument: _Name
    jurisdiction: _Name
    effective_window: SourceDateWindow
    included_group: _Name
    excluded_group: _Name | None
    consequence: _Name


class ParticipationOccurrence(_SourceClaimModel):
    """Named input from one occurrence for use as participation context."""

    role: Literal["participation"] = "participation"
    occurrence_id: _Name
    occurred_on: date
    participant_id: _Name | None
    capacity: _Name
    statement: _Name


class ExpertAssessment(_SourceClaimModel):
    """Attributed sector knowledge for a declared method and use."""

    role: Literal["expertise"] = "expertise"
    expert_id: _Name
    competence_scope: _Name
    evidence_window: SourceDateWindow
    method: _Name
    conclusion: _Name


class ExpressedPreference(_SourceClaimModel):
    """One stated preference with its options, distinct from an authorized mandate."""

    role: Literal["preference"] = "preference"
    occurrence_id: _Name
    occurred_on: date
    respondent_id: _Name | None
    preferred_option: _Name
    alternative_option: _Name


class FeasibilityAssessment(_SourceClaimModel):
    """Describe one actor's capacity or commitment in the selected conditions."""

    role: Literal["feasibility"] = "feasibility"
    actor: _Name
    operation: _Name
    constraint: _Name
    evidence_window: SourceDateWindow
    evidence_kind: Literal["observed_capacity", "stated_commitment"]


SourceClaimSemantics = Annotated[
    FactualMeasure
    | CausalEstimate
    | LegalApplicability
    | ParticipationOccurrence
    | ExpertAssessment
    | ExpressedPreference
    | FeasibilityAssessment,
    Field(discriminator="role"),
]
_SEMANTICS_ADAPTER: TypeAdapter[SourceClaimSemantics] = TypeAdapter(SourceClaimSemantics)


class SourceClaimCandidate(_SourceClaimModel):
    """Proposed assertion against one document span and exact source-use grant."""

    schema_version: Literal["1"] = "1"
    claim_id: _Name
    revision: int = Field(ge=1, strict=True)
    run_id: _Name
    candidate_submitter_id: _Name | None = None
    assertion: SourceClaimSemantics
    representation_ref: ArtifactRef
    source_request: SourceUseRequest
    span: DocumentSpan
    context_spans: tuple[DocumentSpan, ...] = Field(default=(), max_length=8)


class SourceClaimReview(_SourceClaimModel):
    """Independent reading of an exact candidate and the selected source context."""

    schema_version: Literal["1"] = "1"
    candidate_ref: ArtifactRef
    reviewer_id: _Name
    verdict: Literal["support", "refute", "unknown"]
    observed: SourceClaimSemantics | None

    @model_validator(mode="after")
    def _require_observation(self) -> SourceClaimReview:
        if self.verdict != "unknown" and self.observed is None:
            raise ValueError("source_claim_review_observation_missing")
        return self


class SourceClaimReviewAppointment(_SourceClaimModel):
    """Locally configured reviewer competence for one source holder and use."""

    tenant_id: _Name
    cell_id: _Name
    holder_issuer_id: _Name
    reviewer_id: _Name
    role: ClaimEvidenceRole
    purpose: _Name
    audience: _Name
    valid_until: AwareDatetime


class SourceClaimTarget(_SourceClaimModel):
    """The consumer's intended group, time and applicable use."""

    group: _Name
    as_of: date
    measure: _Name | None = None
    applicability: _Name | None = None
    intervention: _Name | None = None
    comparison: _Name | None = None
    horizon_days: int | None = Field(default=None, gt=0)
    jurisdiction: _Name | None = None
    is_member_of_excluded_group: bool | None = None


def _record_options(
    kind: str,
    source_ref: ArtifactRef,
    *,
    role: str,
    context_candidate_ref: ArtifactRef | None = None,
) -> ArtifactWriteOptions:
    inputs = [input_ref_from_artifact_ref(source_ref, role=role)]
    if context_candidate_ref is not None:
        inputs.append(input_ref_from_artifact_ref(context_candidate_ref, role="context_candidate"))
    return ArtifactWriteOptions(
        kind=kind,
        media_type="application/json",
        schema=SchemaInfo(name=f"polisyos.{kind}", version="1"),
        inputs=inputs,
    )


def persist_source_claim_candidate(
    store: FileSystemCAS,
    candidate: SourceClaimCandidate,
    *,
    rights: SourceRightsJournal,
    scope: AccessScope,
    context_candidate_ref: ArtifactRef | None = None,
) -> ArtifactRef:
    """Persist a candidate after resolving its source and optional context-candidate origin."""
    if candidate.candidate_submitter_id is not None and (
        scope.principal_type != "user" or candidate.candidate_submitter_id != scope.user_sub
    ):
        raise ValueError("source_claim_candidate_submitter_mismatch")
    if context_candidate_ref is not None and (
        context_candidate_ref.kind != _CONTEXT_CANDIDATE
        or context_candidate_ref.manifest_profile_sha256 is None
    ):
        raise ValueError("source_claim_context_candidate_profile_required")
    source = _read_candidate_source(store, candidate, rights=rights, scope=scope)
    if source.source_type != _SOURCE_CLASS[candidate.assertion.role]:
        raise ValueError("source_claim_source_class_mismatch")
    with rights.admit(scope, candidate.source_request, ("store",)):
        ref = store.put_json(
            candidate,
            _record_options(
                _CANDIDATE,
                candidate.representation_ref,
                role="source_representation",
                context_candidate_ref=context_candidate_ref,
            ),
            canon_spec=_SOURCE_CLAIM_CANON,
            return_selected_profile=True,
        )
    rights.bind_artifacts(scope, candidate.source_request, (ref,))
    return ref


def persist_source_claim_review(
    store: FileSystemCAS,
    review: SourceClaimReview,
    *,
    signer: ArtifactSigner,
    rights: SourceRightsJournal,
    scope: AccessScope,
) -> ArtifactRef:
    """Persist the exact independent reading signed by its reviewer."""
    candidate = _load_selected(store, review.candidate_ref, _CANDIDATE, SourceClaimCandidate)
    if candidate.candidate_submitter_id == review.reviewer_id:
        raise ValueError("source_claim_reviewer_is_candidate_submitter")
    with rights.admit(scope, candidate.source_request, ("read", "derive", "store")):
        ref = store.put_json(
            review,
            _record_options(_REVIEW, review.candidate_ref, role="reviewed_candidate"),
            canon_spec=_SOURCE_CLAIM_CANON,
            return_selected_profile=True,
        )
        signature = signer.sign(
            ref.artifact_id,
            store.get_bytes(ref),
            store.get_manifest_bytes(ref),
            signer_identity=review.reviewer_id,
        )
        store.put_signature(ref, signature)
    rights.bind_artifacts(scope, candidate.source_request, (ref,))
    return ref


def _load_selected[T: BaseModel](
    store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]
) -> T:
    manifest = store.get_manifest(ref)
    schema = manifest.artifact_schema
    if (
        ref.manifest_profile_sha256 is None
        or ref != artifact_ref_for_manifest(manifest)
        or ref.kind != kind
        or schema is None
        or schema.name != f"polisyos.{kind}"
        or schema.version != "1"
    ):
        raise ValueError("source_claim_selected_artifact_mismatch")
    payload = load_core_json_artifact(store, ref)
    if manifest.canon == _LEGACY_SOURCE_CLAIM_CANON and isinstance(payload, dict):
        _recover_legacy_contextual_nulls(kind, payload)
    return model.model_validate(payload)


def _recover_legacy_contextual_nulls(kind: str, payload: dict[str, object]) -> None:
    """Recover non-authorizing nulls omitted by the original persisted profile."""
    if kind == _REVIEW and payload.get("verdict") == "unknown":
        payload.setdefault("observed", None)
    assertion = payload.get("assertion" if kind == _CANDIDATE else "observed")
    if isinstance(assertion, dict):
        if assertion.get("role") == "participation":
            assertion.setdefault("participant_id", None)
        elif assertion.get("role") == "preference":
            assertion.setdefault("respondent_id", None)
    # Legal exclusions require an explicit stored value.


def _read_candidate_source(
    store: FileSystemCAS,
    candidate: SourceClaimCandidate,
    *,
    rights: SourceRightsJournal,
    scope: AccessScope,
) -> AuthorizedDocumentSpan:
    def read_span(span: DocumentSpan) -> AuthorizedDocumentSpan:
        return read_document_span(
            cas=store,
            rights=rights,
            scope=scope,
            request=candidate.source_request,
            representation_ref=candidate.representation_ref,
            span=span,
        )

    source = read_span(candidate.span)
    for span in candidate.context_spans:
        read_span(span)
    return source


def _binding_matches(
    rights: SourceRightsJournal,
    ref: ArtifactRef,
    request: SourceUseRequest,
) -> bool:
    binding = rights.source_binding_for_ref(ref)
    return binding is not None and (
        binding.grant_id,
        binding.source_id,
        binding.source_sha256,
    ) == (request.grant_id, request.source_id, request.source_sha256)


def source_claim_use_request(store: FileSystemCAS, candidate_ref: ArtifactRef) -> SourceUseRequest:
    """Resolve the claim owner's exact grant selection for a guarded delivery."""
    return _load_selected(store, candidate_ref, _CANDIDATE, SourceClaimCandidate).source_request


def _within_source_window(candidate: SourceClaimCandidate) -> bool:
    assertion = candidate.assertion
    granted = candidate.source_request.window
    if isinstance(assertion, (ParticipationOccurrence, ExpressedPreference)):
        return granted.start <= assertion.occurred_on <= granted.end
    if isinstance(assertion, LegalApplicability):
        observed_window = assertion.effective_window
    elif isinstance(assertion, (ExpertAssessment, FeasibilityAssessment)):
        observed_window = assertion.evidence_window
    else:
        observed_window = assertion.observation_window
    return granted.start <= observed_window.start <= observed_window.end <= granted.end


def read_source_claim(
    store: FileSystemCAS,
    candidate_ref: ArtifactRef,
    *,
    review_ref: ArtifactRef | None,
    rights: SourceRightsJournal,
    scope: AccessScope,
    verifier: Ed25519Verifier,
    appointments: Sequence[SourceClaimReviewAppointment],
) -> ClaimRecord:
    """Resolve source and reviewer authority and return the current bounded ClaimRecord.

    The applied semantics are available in metadata for a research consumer
    only after an independent exact-scope review. Source access and reviewer
    appointment are checked again on each read.
    """
    candidate = _load_selected(store, candidate_ref, _CANDIDATE, SourceClaimCandidate)
    role = candidate.assertion.role
    record = ClaimRecord(
        claim_id=candidate.claim_id,
        run_id=candidate.run_id,
        text="Source assertion pending verification",
        claim_type=_CLAIM_TYPE[role],
        claim_use=ClaimUse.CONTEXT_ONLY,
        support_status=ClaimSupportStatus.NOT_EVALUABLE,
        publishability=ClaimPublishability.DRAFT,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        provenance_ref=candidate_ref,
        metadata={"source_evidence_role": role, "source_claim_revision": candidate.revision},
    )
    if not _binding_matches(rights, candidate_ref, candidate.source_request):
        record.blocked_reasons.append("source_claim_candidate_unbound")
        return normalize_claim_readiness(record)
    try:
        source = _read_candidate_source(store, candidate, rights=rights, scope=scope)
    except SourceAccessRefusal:
        record.blocked_reasons.append("source_claim_current_source_unavailable")
        return normalize_claim_readiness(record)

    if review_ref is None:
        record.blocked_reasons.append("source_claim_review_missing")
        return normalize_claim_readiness(record)
    review = _load_selected(store, review_ref, _REVIEW, SourceClaimReview)
    result = store.verify_signature(review_ref, verifier, strict_identity=True)
    now = datetime.now(UTC)
    if (
        review.candidate_ref != candidate_ref
        or not _binding_matches(rights, review_ref, candidate.source_request)
        or source.source_type != _SOURCE_CLASS[role]
        or not _within_source_window(candidate)
        or result.status is not SignatureVerificationStatus.VALID
        or result.expected_identity != review.reviewer_id
        or result.signer_identity != review.reviewer_id
        or not _reviewer_is_appointed(
            appointments,
            scope=scope,
            request=candidate.source_request,
            holder_issuer_id=source.holder.issuer_id,
            reviewer_id=review.reviewer_id,
            candidate_submitter_id=candidate.candidate_submitter_id,
            role=role,
            now=now,
        )
    ):
        record.blocked_reasons.append("source_claim_review_authority_unresolved")
        return normalize_claim_readiness(record)

    record.reviewer_refs.append(review_ref)
    if review.verdict == "unknown":
        record.blocked_reasons.append("source_claim_observed_semantics_unknown")
    elif review.verdict == "refute" or review.observed != candidate.assertion:
        record.support_status = ClaimSupportStatus.REFUTED
        record.counterevidence_refs.extend((candidate.representation_ref, review_ref))
        record.blocked_reasons.append("source_claim_semantics_refuted")
    else:
        record.text = candidate.span.quote
        assertion = candidate.assertion
        if isinstance(assertion, (ParticipationOccurrence, ExpressedPreference)):
            record.claim_use = ClaimUse.PARTICIPATION_CONTEXT
        elif isinstance(assertion, FeasibilityAssessment):
            if assertion.evidence_kind == "observed_capacity":
                record.claim_use = ClaimUse.IMPLEMENTATION_READINESS
            else:
                record.metadata["source_claim_limitation"] = "execution_capacity_unverified"
        elif isinstance(assertion, ExpertAssessment):
            record.claim_use = ClaimUse.CONTEXT_ONLY
        elif isinstance(assertion, CausalEstimate):
            if assertion.identification == "identified_within_study":
                record.claim_use = ClaimUse.DECISION_SUPPORT
            else:
                record.support_status = ClaimSupportStatus.WEAKLY_SUPPORTED
                record.metadata["source_claim_limitation"] = "causal_identification_not_established"
        else:
            record.claim_use = ClaimUse.DECISION_SUPPORT
        record.decomposition_source_class = ClaimSourceClass.HUMAN_REVIEWER
        record.evidence_refs.append(candidate.representation_ref)
        record.source_attribution.append(source.canonical_url)
        if record.support_status is not ClaimSupportStatus.WEAKLY_SUPPORTED:
            record.support_status = ClaimSupportStatus.SUPPORTED
            record.metadata["applied_source_semantics"] = assertion.model_dump(mode="json")
        record.metadata["source_rights_event_sha256"] = source.grant_event_sha256
    return normalize_claim_readiness(record)


def read_scoped_source_claim(
    store: FileSystemCAS,
    candidate_ref: ArtifactRef,
    *,
    target: SourceClaimTarget,
    review_ref: ArtifactRef | None,
    rights: SourceRightsJournal,
    scope: AccessScope,
    verifier: Ed25519Verifier,
    appointments: Sequence[SourceClaimReviewAppointment],
) -> FactualMeasure | CausalEstimate | LegalApplicability | None:
    """Recompute a verified claim and select its result for the requested scope."""
    record = read_source_claim(
        store,
        candidate_ref,
        review_ref=review_ref,
        rights=rights,
        scope=scope,
        verifier=verifier,
        appointments=appointments,
    )
    return _project_scoped_source_claim(record, target=target)


def read_source_claim_view(
    store: FileSystemCAS,
    candidate_ref: ArtifactRef,
    *,
    review_ref: ArtifactRef | None,
    rights: SourceRightsJournal,
    scope: AccessScope,
    verifier: Ed25519Verifier,
    appointments: Sequence[SourceClaimReviewAppointment],
    target: SourceClaimTarget | None,
) -> tuple[ClaimRecord, FactualMeasure | CausalEstimate | LegalApplicability | None]:
    """Return one consistent typed record and scoped result from the same fresh source read."""
    record = read_source_claim(
        store,
        candidate_ref,
        review_ref=review_ref,
        rights=rights,
        scope=scope,
        verifier=verifier,
        appointments=appointments,
    )
    return record, _project_scoped_source_claim(record, target=target) if target else None


def _project_scoped_source_claim(
    record: ClaimRecord, *, target: SourceClaimTarget
) -> FactualMeasure | CausalEstimate | LegalApplicability | None:
    payload = record.metadata.get("applied_source_semantics")
    if record.support_status is not ClaimSupportStatus.SUPPORTED or payload is None:
        return None
    assertion = _SEMANTICS_ADAPTER.validate_python(payload)
    if isinstance(assertion, LegalApplicability):
        if (
            assertion.jurisdiction == target.jurisdiction
            and assertion.included_group == target.group
            and (assertion.excluded_group is None or target.is_member_of_excluded_group is False)
            and assertion.effective_window.start <= target.as_of <= assertion.effective_window.end
        ):
            return assertion
    elif isinstance(assertion, (FactualMeasure, CausalEstimate)):
        if (
            assertion.population == target.group
            and assertion.measure == target.measure
            and assertion.applicability == target.applicability
            and assertion.observation_window.start
            <= target.as_of
            <= assertion.observation_window.end
            and (
                not isinstance(assertion, CausalEstimate)
                or (
                    assertion.identification == "identified_within_study"
                    and assertion.horizon_days == target.horizon_days
                    and assertion.intervention == target.intervention
                    and assertion.comparison == target.comparison
                )
            )
        ):
            return assertion
    return None


def _reviewer_is_appointed(
    appointments: Sequence[SourceClaimReviewAppointment],
    *,
    scope: AccessScope,
    request: SourceUseRequest,
    holder_issuer_id: str,
    reviewer_id: str,
    candidate_submitter_id: str | None,
    role: ClaimEvidenceRole,
    now: datetime,
) -> bool:
    return any(
        appointment.tenant_id == scope.tenant_id
        and appointment.cell_id == scope.cell_id
        and appointment.holder_issuer_id == holder_issuer_id
        and appointment.reviewer_id == reviewer_id
        and reviewer_id != holder_issuer_id
        and reviewer_id != candidate_submitter_id
        and appointment.role == role
        and appointment.purpose == request.purpose
        and appointment.audience == request.audience
        and appointment.valid_until > now
        for appointment in appointments
    )


def _source_claim_projection(record: ClaimRecord, candidate_ref: ArtifactRef) -> ClaimLedger:
    source_refs = [candidate_ref, *record.evidence_refs, *record.reviewer_refs]
    source_refs.extend(ref for ref in record.counterevidence_refs if ref not in source_refs)
    return ClaimLedger(
        run_id=record.run_id,
        claims=[record],
        source_artifact_refs=source_refs,
        created_by_node_id="scientist.evidence.claims.source_semantics",
    )


def persist_source_claim_conflict_projection(
    store: FileSystemCAS,
    primary_candidate_ref: ArtifactRef,
    *,
    primary_review_ref: ArtifactRef | None,
    opposing_candidate_ref: ArtifactRef,
    opposing_review_ref: ArtifactRef | None,
    target: SourceClaimTarget,
    rights: SourceRightsJournal,
    scope: AccessScope,
    verifier: Ed25519Verifier,
    appointments: Sequence[SourceClaimReviewAppointment],
    prior_ledger_ref: ArtifactRef | None = None,
) -> ArtifactRef:
    """Persist one current causal-claim comparison through the existing conflict owners.

    Only a same-scope, same-unit difference between currently reviewed causal
    estimates becomes claim counterevidence. Scope and unit mismatches remain
    audit conflicts; repeated or matching results never add support mass. A
    previous ledger is linked as history but is not rewritten when either
    source later becomes unavailable.
    """
    import polisyos.ir.world as world_ir
    from polisyos.evidence import (
        ConflictResolutionRoute,
        ConflictSeverity,
        PortfolioConflictType,
        build_conflict_portfolio_index,
        build_conflict_record,
        validate_conflict_record,
    )
    from polisyos.fabric import compare_v1, conflict_key_v1

    primary_record, primary_result = read_source_claim_view(
        store,
        primary_candidate_ref,
        review_ref=primary_review_ref,
        rights=rights,
        scope=scope,
        verifier=verifier,
        appointments=appointments,
        target=target,
    )
    if not isinstance(primary_result, CausalEstimate):
        raise ValueError("source_claim_conflict_primary_not_exactly_scoped")

    opposing_record, opposing_result = read_source_claim_view(
        store,
        opposing_candidate_ref,
        review_ref=opposing_review_ref,
        rights=rights,
        scope=scope,
        verifier=verifier,
        appointments=appointments,
        target=target,
    )
    primary_candidate = _load_selected(
        store, primary_candidate_ref, _CANDIDATE, SourceClaimCandidate
    )
    opposing_candidate = _load_selected(
        store, opposing_candidate_ref, _CANDIDATE, SourceClaimCandidate
    )

    def _ref_label(ref: ArtifactRef) -> str:
        return f"{ref.kind}:{ref.artifact_id}@{ref.manifest_profile_sha256}"

    def _stable_id(prefix: str, payload: object) -> str:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return f"{prefix}.{hashlib.sha256(encoded).hexdigest()[:24]}"

    def _world_claim(
        candidate: SourceClaimCandidate,
        candidate_ref: ArtifactRef,
        assertion: CausalEstimate,
    ) -> world_ir.Claim:
        estimand = {
            "measure": assertion.measure,
            "intervention": assertion.intervention,
            "comparison": assertion.comparison,
            "horizon_days": assertion.horizon_days,
            "applicability": assertion.applicability,
        }
        window = assertion.observation_window
        return world_ir.Claim(
            claim_id=_stable_id("source-claim", candidate.claim_id),
            predicate_id=_stable_id("causal-estimand", estimand),
            subject_id=_stable_id("population", assertion.population),
            value_text=assertion.value,
            value_decimal=Decimal(assertion.value),
            unit_id=_stable_id("unit", assertion.unit),
            confidence=Decimal("0"),
            source_kind=world_ir.ClaimSourceKind.DERIVED,
            source_artifacts=[str(candidate.representation_ref.artifact_id)],
            domain="source-claim-causal-estimate",
            valid_from=datetime.combine(window.start, time.min, UTC),
            valid_to=datetime.combine(window.end, time.min, UTC),
            qualifiers={
                "measure": assertion.measure,
                "intervention": assertion.intervention,
                "comparison": assertion.comparison,
                "horizon_days": assertion.horizon_days,
                "applicability": assertion.applicability,
            },
            props={
                "candidate_artifact_id": str(candidate_ref.artifact_id),
                "study_design": assertion.study_design,
                "identification": assertion.identification,
                "denominator": assertion.denominator,
            },
        )

    def _source_details(
        candidate: SourceClaimCandidate,
        candidate_ref: ArtifactRef,
        review_ref: ArtifactRef | None,
        assertion: CausalEstimate,
    ) -> dict[str, object]:
        return {
            "claim_id": candidate.claim_id,
            "candidate_ref": candidate_ref.model_dump(mode="json"),
            "representation_ref": candidate.representation_ref.model_dump(mode="json"),
            "review_ref": review_ref.model_dump(mode="json") if review_ref else None,
            "source_id": candidate.source_request.source_id,
            "source_sha256": candidate.source_request.source_sha256,
            "population": assertion.population,
            "measure": assertion.measure,
            "observation_window": assertion.observation_window.model_dump(mode="json"),
            "intervention": assertion.intervention,
            "comparison": assertion.comparison,
            "horizon_days": assertion.horizon_days,
            "applicability": assertion.applicability,
            "study_design": assertion.study_design,
            "identification": assertion.identification,
            "denominator": assertion.denominator,
            "value": assertion.value,
            "unit": assertion.unit,
        }

    comparison = "opposing_source_unavailable"
    conflict_type: PortfolioConflictType | None = None
    resolution_route: ConflictResolutionRoute | None = None
    uses_counterevidence = False
    opposing_assertion: CausalEstimate | None = None
    if opposing_record.support_status is ClaimSupportStatus.SUPPORTED and isinstance(
        opposing_result, CausalEstimate
    ):
        opposing_assertion = opposing_result
    elif opposing_record.support_status is ClaimSupportStatus.SUPPORTED:
        payload = opposing_record.metadata.get("applied_source_semantics")
        if payload is not None:
            observed = _SEMANTICS_ADAPTER.validate_python(payload)
            if isinstance(observed, CausalEstimate):
                opposing_assertion = observed

    conflict_record_ref: ArtifactRef | None = None
    conflict_index_ref: ArtifactRef | None = None
    comparison_details: dict[str, object] = {}
    if opposing_assertion is not None:
        primary_world = _world_claim(primary_candidate, primary_candidate_ref, primary_result)
        opposing_world = _world_claim(
            opposing_candidate, opposing_candidate_ref, opposing_assertion
        )
        comparison_details = {
            "key_algorithm": "conflict_key_v1",
            "compare_algorithm": "compare_v1",
            "same_conflict_key": conflict_key_v1(primary_world) == conflict_key_v1(opposing_world),
            "primary": _source_details(
                primary_candidate, primary_candidate_ref, primary_review_ref, primary_result
            ),
            "opposing": _source_details(
                opposing_candidate,
                opposing_candidate_ref,
                opposing_review_ref,
                opposing_assertion,
            ),
            "effective_independence": "not_reconciled",
        }
        if not comparison_details["same_conflict_key"]:
            comparison = "scope_mismatch"
            conflict_type = PortfolioConflictType.SCOPE
            resolution_route = ConflictResolutionRoute.SCOPE_NARROWING
        else:
            kind = compare_v1(primary_world, opposing_world, tolerance=Decimal("0"))
            comparison_details["comparison_kind"] = kind.value
            same_source = (
                primary_candidate.source_request.source_id
                == opposing_candidate.source_request.source_id
                and primary_candidate.source_request.source_sha256
                == opposing_candidate.source_request.source_sha256
            )
            method_differs = (
                primary_result.study_design != opposing_assertion.study_design
                or primary_result.identification != opposing_assertion.identification
            )
            if kind is world_ir.ConflictKind.DUPLICATE:
                comparison = (
                    "same_source_repetition"
                    if same_source
                    else "matching_result_without_independence"
                )
            elif kind is world_ir.ConflictKind.UNIT_MISMATCH:
                comparison = "unit_mismatch"
                conflict_type = PortfolioConflictType.METHODOLOGICAL
                resolution_route = ConflictResolutionRoute.METHOD_ARBITRATION
            elif kind is world_ir.ConflictKind.VALUE_MISMATCH:
                comparison = (
                    "methodological_divergence" if method_differs else "empirical_result_divergence"
                )
                conflict_type = (
                    PortfolioConflictType.METHODOLOGICAL
                    if method_differs
                    else PortfolioConflictType.EMPIRICAL
                )
                resolution_route = (
                    ConflictResolutionRoute.METHOD_ARBITRATION
                    if method_differs
                    else ConflictResolutionRoute.NEW_EVIDENCE
                )
                uses_counterevidence = True
            else:
                comparison = "scope_mismatch"
                conflict_type = PortfolioConflictType.SCOPE
                resolution_route = ConflictResolutionRoute.SCOPE_NARROWING

    historical_conflict_refs: list[object] = []
    if prior_ledger_ref is not None:
        prior_ledger = _load_claim_ledger(store, prior_ledger_ref)
        previous = next(
            (claim for claim in prior_ledger.claims if claim.claim_id == primary_record.claim_id),
            None,
        )
        if previous is not None:
            prior_assessment = previous.metadata.get("source_conflict_assessment")
            if isinstance(prior_assessment, dict):
                historical_conflict_refs = list(
                    prior_assessment.get("historical_conflict_refs", [])
                )
                for ref_name in ("record_ref", "index_ref"):
                    ref = prior_assessment.get(ref_name)
                    if ref is not None:
                        historical_conflict_refs.append(ref)
                historical_conflict_refs = list(
                    {
                        json.dumps(ref, sort_keys=True, separators=(",", ":")): ref
                        for ref in historical_conflict_refs
                    }.values()
                )

    if conflict_type is not None and opposing_assertion is not None:
        source_refs = [
            _ref_label(primary_candidate.representation_ref),
            _ref_label(opposing_candidate.representation_ref),
        ]
        source_details = comparison_details
        signature_payload = {
            "comparison": comparison,
            "primary": source_details["primary"],
            "opposing": source_details["opposing"],
        }
        signature_bytes = json.dumps(
            signature_payload, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        raw_conflict = build_conflict_record(
            run_id=primary_record.run_id,
            claim_ids=[primary_record.claim_id, opposing_record.claim_id],
            conflict_type=conflict_type,
            severity=ConflictSeverity.MEDIUM,
            conflicting_source_refs=source_refs,
            description=(
                f"Reviewed causal source results for {primary_result.measure} differ or have "
                "incompatible scope, unit, or method; sampling uncertainty is not supplied."
            ),
            resolution_route=resolution_route,
            detected_by="conflict_detector",
            detection_phase="post_hoc_backstop",
            source_conflict_signature=hashlib.sha256(signature_bytes).hexdigest(),
            metadata={
                "detector": "polisyos.fabric.claims.conflicts.compare_v1",
                "comparison": comparison,
                "tolerance": "0",
                "uncertainty_intervals": "not_provided",
                "p14_guard": "distinct_source_refs_do_not_establish_effective_independence",
                **comparison_details,
            },
        )
        if not uses_counterevidence:
            raw_conflict["claim_registry_effect"] = "add_conflict_ref"
        conflict_record = validate_conflict_record(raw_conflict)
        record_inputs = [
            (primary_candidate_ref, "primary_candidate"),
            (primary_candidate.representation_ref, "primary_source"),
            (primary_review_ref, "primary_review"),
            (opposing_candidate_ref, "opposing_candidate"),
            (opposing_candidate.representation_ref, "opposing_source"),
            (opposing_review_ref, "opposing_review"),
        ]
        conflict_record_options = ArtifactWriteOptions(
            kind="evidence.portfolio.conflict_record",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.evidence.portfolio.conflict_record", version="1"),
            inputs=[
                input_ref_from_artifact_ref(ref, role=role)
                for ref, role in record_inputs
                if ref is not None
            ],
        )
        conflict_record_ref = store.put_json(
            conflict_record,
            conflict_record_options,
            canon_spec=_SOURCE_CLAIM_CANON,
            return_selected_profile=True,
        )
        conflict_index = build_conflict_portfolio_index(
            [conflict_record],
            index_id=f"source-conflicts.{conflict_record['conflict_id']}",
            run_id=primary_record.run_id,
        )
        conflict_index_ref = store.put_json(
            conflict_index,
            ArtifactWriteOptions(
                kind="evidence.portfolio.conflict_index",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.evidence.portfolio.conflict_index", version="1"),
                inputs=[input_ref_from_artifact_ref(conflict_record_ref, role="conflict_record")],
            ),
            canon_spec=_SOURCE_CLAIM_CANON,
            return_selected_profile=True,
        )

    metadata = dict(primary_record.metadata)
    metadata["source_conflict_assessment"] = {
        "comparison": comparison,
        "current_decision": (
            "contested"
            if uses_counterevidence
            else "primary_supported_opposing_unavailable"
            if comparison == "opposing_source_unavailable"
            else "primary_supported"
        ),
        "counterevidence_active": uses_counterevidence,
        "record_ref": (
            conflict_record_ref.model_dump(mode="json") if conflict_record_ref else None
        ),
        "index_ref": conflict_index_ref.model_dump(mode="json") if conflict_index_ref else None,
        "historical_conflict_refs": historical_conflict_refs,
        "prior_ledger_ref": (
            prior_ledger_ref.model_dump(mode="json") if prior_ledger_ref else None
        ),
        "effective_independence": "not_reconciled",
        "rights_currentness": (
            "primary_grant_bound; all available source grants rechecked during materialization"
        ),
        "comparison_details": comparison_details,
    }
    counterevidence_refs = list(primary_record.counterevidence_refs)
    if uses_counterevidence:
        for ref in (
            opposing_candidate_ref,
            opposing_candidate.representation_ref,
            opposing_review_ref,
            conflict_record_ref,
        ):
            if ref is not None and ref not in counterevidence_refs:
                counterevidence_refs.append(ref)
    current_record = primary_record.model_copy(
        update={
            "support_status": (
                ClaimSupportStatus.CONTESTED
                if uses_counterevidence
                else primary_record.support_status
            ),
            "counterevidence_refs": counterevidence_refs,
            "metadata": metadata,
        }
    )
    current_record = normalize_claim_readiness(ClaimRecord.model_validate(current_record))
    source_refs = [
        primary_candidate_ref,
        primary_candidate.representation_ref,
        primary_review_ref,
        conflict_record_ref,
        conflict_index_ref,
        prior_ledger_ref,
        *current_record.evidence_refs,
        *current_record.reviewer_refs,
        *current_record.counterevidence_refs,
    ]
    if opposing_record.support_status is ClaimSupportStatus.SUPPORTED:
        source_refs.extend(
            (
                opposing_candidate_ref,
                opposing_candidate.representation_ref,
                opposing_review_ref,
            )
        )
    unique_source_refs: list[ArtifactRef] = []
    for ref in source_refs:
        if ref is not None and ref not in unique_source_refs:
            unique_source_refs.append(ref)
    ledger = _source_claim_projection(current_record, primary_candidate_ref).model_copy(
        update={"source_artifact_refs": unique_source_refs}
    )
    from polisyos.scientist.evidence.claims.head_index import build_default_claim_ledger_owner

    persisted_ledger_ref = build_default_claim_ledger_owner(store=store).persist_candidate_ledger(
        ledger=ledger,
    )
    ledger_ref = artifact_ref_for_manifest(store.get_manifest(persisted_ledger_ref))

    bound_refs = tuple(
        ref for ref in (ledger_ref, conflict_record_ref, conflict_index_ref) if ref is not None
    )
    rights.bind_artifacts(scope, primary_candidate.source_request, bound_refs)
    return ledger_ref


@contextmanager
def hold_reviewed_factual_measure_projection(
    store: FileSystemCAS,
    candidate_ref: ArtifactRef,
    *,
    review_ref: ArtifactRef,
    ledger_ref: ArtifactRef,
    rights: SourceRightsJournal,
    scope: AccessScope,
    verifier: Ed25519Verifier,
    appointments: Sequence[SourceClaimReviewAppointment],
    target: SourceClaimTarget,
) -> Iterator[tuple[ClaimRecord, FactualMeasure]]:
    """Verify a selected internal Claim Ledger under its active source grant.

    The statement must match the fresh independent review and the requested
    observation scope. While yielding its record and applied measure, hold the
    exact current source-use grant through the caller's local effect.
    """
    candidate = _load_selected(store, candidate_ref, _CANDIDATE, SourceClaimCandidate)
    record, result = read_source_claim_view(
        store,
        candidate_ref,
        review_ref=review_ref,
        rights=rights,
        scope=scope,
        verifier=verifier,
        appointments=appointments,
        target=target,
    )
    if (
        not isinstance(result, FactualMeasure)
        or record.publishability is not ClaimPublishability.INTERNAL_ONLY
        or record.reviewer_refs != [review_ref]
        or len(record.evidence_refs) != 1
        or ledger_ref.manifest_profile_sha256 is None
    ):
        raise SourceAccessRefusal("reviewed_factual_measure_not_established")
    projection = _source_claim_projection(record, candidate_ref)
    if _load_claim_ledger(store, ledger_ref) != projection or store.get_manifest(
        ledger_ref
    ).inputs != _claim_ledger_inputs(source_artifact_refs=projection.source_artifact_refs):
        raise SourceAccessRefusal("reviewed_factual_measure_projection_mismatch")
    request = source_claim_use_request(store, candidate_ref)
    if not _binding_matches(rights, ledger_ref, request):
        raise SourceAccessRefusal("reviewed_factual_measure_ledger_unbound")
    with rights.admit(scope, request, ("read", "derive", "release", "store")) as head:
        signature = store.verify_signature(review_ref, verifier, strict_identity=True)
        now = datetime.now(UTC)
        if (
            now >= head.grant.expires_at
            or record.metadata.get("source_rights_event_sha256") != head.grant_event_sha256
            or signature.status is not SignatureVerificationStatus.VALID
            or not signature.signer_identity
            or signature.expected_identity != signature.signer_identity
            or signature.signer_identity == scope.user_sub
            or not _reviewer_is_appointed(
                appointments,
                scope=scope,
                request=request,
                holder_issuer_id=head.grant.holder.issuer_id,
                reviewer_id=signature.signer_identity,
                candidate_submitter_id=candidate.candidate_submitter_id,
                role="factual",
                now=now,
            )
        ):
            raise SourceAccessRefusal("reviewed_factual_measure_authority_unavailable")
        yield record, result


def persist_source_claim_projection(
    store: FileSystemCAS,
    candidate_ref: ArtifactRef,
    *,
    review_ref: ArtifactRef | None,
    rights: SourceRightsJournal,
    scope: AccessScope,
    verifier: Ed25519Verifier,
    appointments: Sequence[SourceClaimReviewAppointment],
) -> ArtifactRef:
    """Persist the freshly resolved bounded ClaimRecord in the native Claim Ledger."""
    record = read_source_claim(
        store,
        candidate_ref,
        review_ref=review_ref,
        rights=rights,
        scope=scope,
        verifier=verifier,
        appointments=appointments,
    )
    candidate = _load_selected(store, candidate_ref, _CANDIDATE, SourceClaimCandidate)
    with rights.admit(scope, candidate.source_request, ("store",)):
        from polisyos.scientist.evidence.claims.head_index import build_default_claim_ledger_owner

        ledger_ref = build_default_claim_ledger_owner(store=store).persist_candidate_ledger(
            ledger=_source_claim_projection(record, candidate_ref),
        )
        ref = artifact_ref_for_manifest(store.get_manifest(ledger_ref))
    rights.bind_artifacts(scope, candidate.source_request, (ref,))
    return ref
