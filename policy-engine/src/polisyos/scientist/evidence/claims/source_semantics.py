"""Project independently reviewed document assertions into scoped claims."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, date, datetime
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


def _record_options(kind: str, source_ref: ArtifactRef, *, role: str) -> ArtifactWriteOptions:
    return ArtifactWriteOptions(
        kind=kind,
        media_type="application/json",
        schema=SchemaInfo(name=f"polisyos.{kind}", version="1"),
        inputs=[input_ref_from_artifact_ref(source_ref, role=role)],
    )


def persist_source_claim_candidate(
    store: FileSystemCAS,
    candidate: SourceClaimCandidate,
    *,
    rights: SourceRightsJournal,
    scope: AccessScope,
) -> ArtifactRef:
    """Persist a candidate only after resolving the authorized exact source slice."""
    _read_candidate_source(store, candidate, rights=rights, scope=scope)
    with rights.admit(scope, candidate.source_request, ("store",)):
        ref = store.put_json(
            candidate,
            _record_options(_CANDIDATE, candidate.representation_ref, role="source_representation"),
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
    role: ClaimEvidenceRole,
    now: datetime,
) -> bool:
    return any(
        appointment.tenant_id == scope.tenant_id
        and appointment.cell_id == scope.cell_id
        and appointment.holder_issuer_id == holder_issuer_id
        and appointment.reviewer_id == reviewer_id
        and reviewer_id != holder_issuer_id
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
