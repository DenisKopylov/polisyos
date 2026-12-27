"""Join scoped study and institutional actuals to O1 diagnosis and its write hold."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal  # noqa: TC003 - Runtime Pydantic field type.
from fractions import Fraction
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
from polisyos.core.canon import content_hash, to_canonical_bytes
from polisyos.core.contracts import MonitoringVerdict  # noqa: TC001 - Pydantic field type.
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalEventTrust,
    InstitutionalExecution,
    InstitutionalOutcome,
    read_institutional_event_intake,
)
from polisyos.runtime.quality.rollout_evaluation import RolloutEvaluationRequest
from polisyos.runtime.quality.sealed_diagnosis import (
    DiagnosisFeatures,
    DiagnosisFinding,
    DiagnosisHoldoutTrust,
    diagnose,
    read_diagnosis_assessment,
    read_diagnosis_design,
    read_diagnosis_holdout,
)
from polisyos.runtime.quality.study_protocol import (
    StudyExposure,
    StudyOutcome,
    StudyProtocolTrust,
    read_study_protocol,
)
from polisyos.runtime.quality.world_model_record import load_world_model_record
from polisyos.scientist import compare_observed_metric

if TYPE_CHECKING:
    from collections.abc import Iterable

    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.runtime.quality.institutional_event_intake import AdmittedInstitutionalEvent
    from polisyos.runtime.quality.study_protocol import StudyProtocolRead, StudyWindow

_RULE = "o1.evidence_contrast.v1"
_VERSION = "1.0"
_OWNER = ProducerInfo(component="polisyos.runtime.quality.confirmatory_feedback", version=_VERSION)
_CONTEXT = "runtime.quality.confirmatory_observation_context"
_RESULT = "runtime.quality.confirmatory_feedback"
_RESULT_VERSION = "1.1"
_RESULT_OWNER = ProducerInfo(
    component="polisyos.runtime.quality.confirmatory_feedback", version=_RESULT_VERSION
)
_Name = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^\S(?:.*\S)?$")]
_VerifierState = Literal["recomputed", "independently_reconciled", "not_established"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class ConfirmatoryObservationContext(_Model):
    """A separately attested comparison of context for one exact observation join."""

    protocol_ref: ArtifactRef
    event_intake_ref: ArtifactRef
    outcome_event_ref: ArtifactRef
    study_outcome_ref: ArtifactRef
    forecast_ref: ArtifactRef
    world_ref: ArtifactRef | None = None
    compared_at: AwareDatetime
    expected_environment: _Name | None = None
    observed_environment: _Name | None = None
    interference_detected: Annotated[bool, Field(strict=True)] | None = None


class ConfirmatoryContextVerifier(_Model):
    """Configure an independent observer for the exact local operating context."""

    identity: _Name
    public_key_pem: str = Field(min_length=1, max_length=4096)


class ConfirmatoryFeedbackTrust(_Model):
    """Supply exact upstream trust profiles and independent local context authority."""

    protocol: StudyProtocolTrust
    events: InstitutionalEventTrust
    holdout: DiagnosisHoldoutTrust
    context: ConfirmatoryContextVerifier | None = None


class ConfirmatoryFeedbackRequest(_Model):
    """Select the recorded forecast, actuals, and verified AS2 report for O1."""

    protocol_ref: ArtifactRef
    event_intake_ref: ArtifactRef
    outcome_event_ref: ArtifactRef
    assessment_ref: ArtifactRef
    window_id: _Name
    as_of: AwareDatetime
    known_at: AwareDatetime
    context_ref: ArtifactRef | None = None
    world_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _time_cut(self) -> Self:
        if self.known_at < self.as_of:
            raise ValueError("confirmatory_knowledge_precedes_effective_cut")
        return self


class ConfirmatoryCausalBasis(_Model):
    """Expose which load-bearing predicates were reconstructed for this review."""

    intervention_version: _VerifierState
    execution: _VerifierState
    measurement: _VerifierState
    population: _VerifierState
    context_and_interference: _VerifierState
    identified_comparison: _VerifierState
    as2_assessment: _VerifierState
    activation: Literal["not_established"] = "not_established"


class ConfirmatoryActivationPacket(_Model):
    """Record exact evidence to review under the current WP-01 and WP-02 hold."""

    registration_ref: ArtifactRef
    forecast_ref: ArtifactRef
    event_intake_ref: ArtifactRef
    measured_outcome_ref: ArtifactRef | None = None
    execution_ref: ArtifactRef | None = None
    assessment_ref: ArtifactRef
    context_ref: ArtifactRef | None = None
    responsible_review_owner: _Name
    jurisdiction: _Name
    territory: _Name
    case_id: _Name
    action_id: _Name
    reasons: tuple[str, ...]


class ConfirmatoryDiagnosisCalibration(_Model):
    """Show the independently reviewed rule, denominator, operating point, and scope."""

    design_ref: ArtifactRef
    corpus_ref: ArtifactRef
    evaluation_ref: ArtifactRef
    profile: _Name
    rule_sha256: str
    denominator: int
    coverage: tuple[int, int]
    conditional_risk: tuple[int, int] | None
    mean_loss: tuple[int, int]
    baseline_loss: tuple[int, int]
    qualified: bool
    authority_purpose: Literal["local_diagnosis_validation"] = "local_diagnosis_validation"


class _ConfirmatoryDenominatorAccounting(_Model):
    """Keep classifier development, measured study, and blind validation counts distinct."""

    design_ref: ArtifactRef
    registration_ref: ArtifactRef
    outcome_ref: ArtifactRef | None = None
    assessment_ref: ArtifactRef
    holdout_evaluation_ref: ArtifactRef
    holdout_corpus_ref: ArtifactRef
    monitoring_case_id: _Name
    development_roster_established: Annotated[bool, Field(strict=True)]
    development_declared_case_count: Annotated[int, Field(strict=True, ge=0)]
    monitoring_intended_unit_count: Annotated[int, Field(strict=True, ge=0)]
    monitoring_observed_unit_count: Annotated[int, Field(strict=True, ge=0)]
    holdout_case_count: Annotated[int, Field(strict=True, gt=0)]
    development_case_overlap: Annotated[bool, Field(strict=True)]
    holdout_case_overlap: Annotated[bool, Field(strict=True)]

    @model_validator(mode="after")
    def _monitoring_roster_is_bounded(self) -> Self:
        if self.monitoring_observed_unit_count > self.monitoring_intended_unit_count:
            raise ValueError("confirmatory_monitoring_denominator_exceeds_registered_roster")
        return self


class _StoredFeedback(DiagnosisFinding):
    request: ConfirmatoryFeedbackRequest
    policy_ref: ArtifactRef
    population: _Name
    metric_id: _Name
    measurement_unit: _Name
    as_of: AwareDatetime
    known_at: AwareDatetime
    predicted: Decimal | None = None
    realized: Decimal | None = None
    observed_count: int = Field(ge=0)
    comparison_verdict: MonitoringVerdict | None = None
    causal_basis: ConfirmatoryCausalBasis
    as2: ConfirmatoryDiagnosisCalibration
    denominator_accounting: _ConfirmatoryDenominatorAccounting | None = None
    activation_packet: ConfirmatoryActivationPacket
    rule_version: Literal["o1.evidence_contrast.v1"] = _RULE
    posterior_disposition: Literal["withheld"] = "withheld"
    world_mutated: Literal[False] = False
    authoritative_for: Literal["scoped_post_deployment_diagnosis"] = (
        "scoped_post_deployment_diagnosis"
    )
    may_not_use_for: tuple[str, ...] = (
        "operative_posterior",
        "effect_validation",
        "world_write",
        "institutional_authority",
        "publication",
    )


class ConfirmatoryFeedbackRead(_StoredFeedback):
    """Read the exact selected O1 diagnosis and activation packet without world mutation."""

    result_ref: ArtifactRef


def _identity(ref: ArtifactRef) -> tuple[str, str, str, str | None]:
    if ref.manifest_profile_sha256 is None:
        raise ValueError("confirmatory_exact_profile_required")
    return artifact_ref_identity_key(ref)


def _same(left: ArtifactRef | None, right: ArtifactRef | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return _identity(left) == _identity(right)


def _edges(**selected: ArtifactRef | None) -> list[InputRef]:
    refs = [(role, ref) for role, ref in selected.items() if ref is not None]
    for _, ref in refs:
        _identity(ref)
    return [input_ref_from_artifact_ref(ref, role=role) for role, ref in refs]


def _persist(
    store: FileSystemCAS,
    record: _Model,
    kind: str,
    *,
    inputs: list[InputRef],
    version: str = _VERSION,
    producer: ProducerInfo = _OWNER,
) -> ArtifactRef:
    return store.put_json(
        record.model_dump(mode="json", exclude_none=True),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version=version),
            producer=producer,
            inputs=inputs,
        ),
        return_selected_profile=True,
    )


def _load[T: _Model](
    store: FileSystemCAS,
    ref: ArtifactRef,
    kind: str,
    model: type[T],
    *,
    schemas: tuple[tuple[str, ProducerInfo], ...] = ((_VERSION, _OWNER),),
) -> T:
    _identity(ref)
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or (
            manifest.artifact_schema,
            manifest.producer,
        )
        not in tuple(
            (SchemaInfo(name=kind, version=version), producer) for version, producer in schemas
        )
        or not store.verify(ref).ok
    ):
        raise ValueError("confirmatory_artifact_unverified")
    return model.model_validate(load_core_json_artifact(store, ref))


def _context_edges(context: ConfirmatoryObservationContext) -> list[InputRef]:
    return _edges(
        protocol=context.protocol_ref,
        event_intake=context.event_intake_ref,
        outcome=context.outcome_event_ref,
        measurement=context.study_outcome_ref,
        forecast=context.forecast_ref,
        world=context.world_ref,
    )


def persist_confirmatory_observation_context(
    store: FileSystemCAS, context: ConfirmatoryObservationContext
) -> ArtifactRef:
    """Prepare source-qualified context for the independent verifier's signature."""
    context = ConfirmatoryObservationContext.model_validate(context)
    return _persist(store, context, _CONTEXT, inputs=_context_edges(context))


def _context(
    store: FileSystemCAS,
    request: ConfirmatoryFeedbackRequest,
    trust: ConfirmatoryFeedbackTrust,
    outcome: AdmittedInstitutionalEvent | None,
    study_measurement_ref: ArtifactRef | None,
    measurement: StudyOutcome | None,
    forecast_ref: ArtifactRef,
) -> ConfirmatoryObservationContext | None:
    ref = request.context_ref
    if ref is None:
        return None
    context = _load(store, ref, _CONTEXT, ConfirmatoryObservationContext)
    if not all(
        _same(actual, expected)
        for actual, expected in (
            (context.protocol_ref, request.protocol_ref),
            (context.event_intake_ref, request.event_intake_ref),
            (context.outcome_event_ref, request.outcome_event_ref),
            (context.study_outcome_ref, study_measurement_ref),
            (context.forecast_ref, forecast_ref),
            (context.world_ref, request.world_ref),
        )
    ) or list(store.get_manifest(ref).inputs) != _context_edges(context):
        raise ValueError("confirmatory_context_lineage_mismatch")
    if (
        outcome is None
        or measurement is None
        or not outcome.event.received_at <= context.compared_at <= request.known_at
        or measurement.recorded_at > context.compared_at
        or trust.context is None
    ):
        return None
    verifier = Ed25519Verifier(strict_identity=True)
    key = verifier.load_trusted_key_pem(
        trust.context.public_key_pem.encode(), identity=trust.context.identity
    )
    signature = store.verify_signature(ref, verifier)
    if (
        not signature.ok
        or signature.key_id != key
        or signature.signer_identity != trust.context.identity
    ):
        return None
    return context


def _mix(scope: Iterable[tuple[str, str]]) -> str | None:
    counts = Counter(scope)
    if not counts:
        return None
    denominator = counts.total()
    shares = [
        (group, arm, str(Fraction(count, denominator)))
        for (group, arm), count in sorted(counts.items())
    ]
    return content_hash(to_canonical_bytes(shares))


def _case_membership_overlaps(
    case_id: str,
    development_case_ids: Iterable[str],
    holdout_case_ids: Iterable[str],
) -> tuple[bool, bool]:
    """Reconcile one monitoring identity with each independently declared case set."""
    return case_id in set(development_case_ids), case_id in set(holdout_case_ids)


def _scope_measurement(actual: StudyOutcome, study: StudyProtocolRead, window: StudyWindow) -> bool:
    return (
        _same(actual.registration_ref, study.registration_ref)
        and _same(actual.policy_ref, study.policy_ref)
        and _same(actual.exposure_ref, study.exposure_ref)
        and (actual.scope, actual.strategy_id, actual.window)
        == (study.scope, study.registration.strategy_id, window)
    )


def _candidate(
    store: FileSystemCAS, request: ConfirmatoryFeedbackRequest, trust: ConfirmatoryFeedbackTrust
) -> _StoredFeedback:
    assessment = read_diagnosis_assessment(store, request.assessment_ref, trust=trust.holdout)
    if assessment.assessed_at > request.known_at:
        raise ValueError("confirmatory_as2_assessment_after_knowledge_cut")
    design = read_diagnosis_design(store, assessment.design_ref)
    world = None
    if request.world_ref is not None:
        _identity(request.world_ref)
        world = load_world_model_record(store, request.world_ref)
    study = read_study_protocol(store, request.protocol_ref, trust=trust.protocol)
    intake = read_institutional_event_intake(store, request.event_intake_ref, trust=trust.events)
    if (
        not _same(study.policy_ref, intake.request.scope.policy_ref)
        or (
            study.registration.case_id,
            study.scope.district,
            study.population,
            request.as_of,
            request.known_at,
        )
        != (
            intake.request.scope.case_id,
            intake.request.scope.territory,
            intake.request.scope.population,
            intake.request.as_of,
            intake.request.known_at,
        )
        or study.request.known_at != request.known_at
    ):
        raise ValueError("confirmatory_cross_input_scope_mismatch")
    if world is not None and world.population_scope != study.population:
        raise ValueError("confirmatory_world_population_mismatch")
    windows = [window for window in study.windows if window.window_id == request.window_id]
    if len(windows) != 1:
        raise ValueError("confirmatory_registered_window_required")
    window = windows[0]
    registered_window = next(
        entry for entry in study.registration.windows if entry.window_id == request.window_id
    )
    forecast_ref = study.request.rollout_ref
    # Study replay already verifies the full selected rollout. Read its exact
    # immutable request to use the forecast assumptions from that same replay.
    forecast = RolloutEvaluationRequest.model_validate(
        load_core_json_artifact(store, forecast_ref)["request"]
    )
    profile = forecast.profile
    if (profile.outcome_id, profile.outcome_unit) != (study.metric.metric_id, study.metric.unit):
        raise ValueError("confirmatory_forecast_estimand_mismatch")
    predicted = profile.assumed_effect_per_served
    cutoff_established = (
        study.first_exposure_at is not None
        and forecast.as_of <= study.registration.registered_at < study.first_exposure_at
        and window.end_at <= request.as_of
    )
    forecast_value = predicted if cutoff_established else None
    active = {_identity(event.event_ref): event for event in intake.active_events}
    outcome = active.get(_identity(request.outcome_event_ref))
    fact = outcome.fact if outcome is not None else None
    if (
        not isinstance(fact, InstitutionalOutcome)
        or (
            fact.metric_id,
            fact.definition_version,
            fact.unit,
        )
        != (
            study.metric.metric_id,
            study.metric.definition_version,
            study.metric.unit,
        )
        or not (window.start_at <= fact.measured_at < window.end_at)
    ):
        fact = None
        outcome = None
    execution_record = active.get(_identity(fact.execution_ref)) if fact is not None else None
    execution = execution_record.fact if execution_record is not None else None
    operation = execution if isinstance(execution, InstitutionalExecution) else None
    exposure = (
        StudyExposure.model_validate(load_core_json_artifact(store, study.exposure_ref))
        if study.exposure_ref is not None and study.first_exposure_at is not None
        else None
    )
    if exposure is not None and (
        not _same(exposure.registration_ref, study.registration_ref)
        or not _same(exposure.policy_ref, study.policy_ref)
        or exposure.observed_until < window.end_at
        or (exposure.scope, exposure.strategy_id, exposure.first_at)
        != (study.scope, study.registration.strategy_id, study.first_exposure_at)
        or {unit.unit_id for unit in exposure.units}
        != {unit.unit_id for unit in study.registration.assignments}
        or any(unit.receipt_status == "unknown" for unit in exposure.units)
    ):
        exposure = None
    delivered = None
    if exposure is not None and execution_record is not None and operation is not None:
        exposure_count = sum(
            unit.received_at is not None and unit.received_at <= window.start_at
            for unit in exposure.units
        )
        if (
            execution_record.event.effective_at <= window.start_at
            and operation.operation_code == study.registration.strategy_id
            and operation.units == exposure_count
        ):
            delivered = exposure_count
    planned = sum(unit.arm == "treatment" for unit in study.registration.assignments)
    measurement = (
        StudyOutcome.model_validate(load_core_json_artifact(store, window.outcome_ref))
        if window.outcome_ref is not None
        else None
    )
    if measurement is not None and not _scope_measurement(measurement, study, registered_window):
        measurement = None
    # Compare the study's registered case identity with the exact AS2 rosters.
    # The opaque finding ID below binds this observation to its event artifact;
    # it is not a substitute for the institutional case identity.
    monitoring_case_id = study.registration.case_id
    finding_case_id = "o1-" + content_hash(str(request.outcome_event_ref.artifact_id))[:24]
    # read_diagnosis_design parses the exact stored JSON payload, so Pydantic's
    # fields_set distinguishes a declared empty roster from an absent legacy key.
    development_roster_established = "development_case_ids" in design.model_fields_set
    holdout = read_diagnosis_holdout(store, assessment.evaluation_ref, trust=trust.holdout)
    if (
        not _same(holdout.design_ref, assessment.design_ref)
        or not _same(holdout.evaluation_ref, assessment.evaluation_ref)
        or not _same(holdout.corpus_ref, assessment.corpus_ref)
        or len(holdout.findings) != assessment.denominator
    ):
        raise ValueError("confirmatory_denominator_sources_disagree")
    development_case_overlap, holdout_case_overlap = _case_membership_overlaps(
        monitoring_case_id,
        design.development_case_ids,
        (finding.case_id for finding in holdout.findings),
    )
    context = _context(
        store,
        request,
        trust,
        outcome,
        window.outcome_ref if measurement else None,
        measurement,
        forecast_ref,
    )
    observed_units = (
        tuple(unit for unit in measurement.units if unit.status == "observed")
        if measurement is not None
        else ()
    )
    measurement_tied = (
        context is not None
        and measurement is not None
        and fact is not None
        and measurement.window.start_at <= fact.measured_at < measurement.window.end_at
        and len(observed_units) == fact.denominator
        and all(
            unit.measured_at is not None and window.start_at <= unit.measured_at < window.end_at
            for unit in observed_units
        )
    )
    roster = {unit.unit_id: (unit.group, unit.arm) for unit in study.registration.assignments}
    identified = (
        cutoff_established
        and intake.transition_status == "reconciled"
        and window.status == "confirmatory_eligible"
        and window.assignment_deviations == 0
        and measurement_tied
        and context is not None
        and context.expected_environment is not None
        and context.expected_environment == context.observed_environment
        and context.interference_detected is False
        and fact is not None
        and window.observed_denominator == window.intended_denominator == fact.denominator
        and fact.value == window.mean_difference
        and delivered is not None
        and development_roster_established
        and not development_case_overlap
        and not holdout_case_overlap
    )
    features = DiagnosisFeatures(
        case_id=finding_case_id,
        predicted=forecast_value,
        realized=fact.value if fact is not None else None,
        observed_count=fact.denominator if fact is not None else 0,
        planned_exposures=planned,
        delivered_exposures=delivered,
        measurement_expected=content_hash(to_canonical_bytes(study.metric.model_dump(mode="json"))),
        measurement_observed=(
            content_hash(to_canonical_bytes(measurement.metric.model_dump(mode="json")))
            if measurement_tied and measurement is not None
            else None
        ),
        population_expected=_mix(roster.values()),
        population_observed=(
            _mix(
                roster.get(unit.unit_id, ("outside_registered_population", "unassigned"))
                for unit in observed_units
            )
            if measurement_tied
            else None
        ),
        context_expected=context.expected_environment if context is not None else None,
        context_observed=context.observed_environment if context is not None else None,
        interference=context.interference_detected if context is not None else None,
        identification_supported=identified,
    )
    finding = diagnose(features, design)
    # Use the Scientist monitor's existing exact range semantics alongside the
    # independently selected classification and its explicit causal limitations.
    comparison_verdict = None
    if forecast_value is not None:
        low = forecast_value - design.minimum_unexpected_delta
        high = forecast_value + design.minimum_unexpected_delta
        _, comparison_verdict, _ = compare_observed_metric(
            baseline=forecast_value,
            actual=features.realized,
            observed_count=features.observed_count,
            minimum_observations=design.minimum_observations,
            confirm_range=(low, high),
            refute_range=(low, high),
            inclusive=False,
        )
    failures = set(finding.limitations) | set(window.issues)
    if not assessment.qualified:
        failures.add("as2_selected_rule_not_qualified")
    if not cutoff_established:
        failures.add("o1_forecast_exposure_or_window_chronology_unestablished")
    if not development_roster_established:
        failures.add("o1_diagnosis_development_case_denominator_unestablished")
    if outcome is None:
        failures.add("o1_qualified_institutional_outcome_unavailable")
    if intake.transition_status != "reconciled":
        failures.add("o1_source_cut_incomplete")
    if development_case_overlap:
        failures.add("o1_monitoring_case_reused_for_diagnosis_development")
    if holdout_case_overlap:
        failures.add("o1_monitoring_case_reused_for_diagnosis_holdout")
    if finding.contributors:
        failures.add("w5_k03_competing_mechanism_contributors")
    if finding.classification != "prediction_error":
        failures.add("wp_01_prediction_error_not_established")
    if finding.classification == "expected_variation":
        failures.add("wp_02_routine_assimilation_withheld")
    failures.add("wp_01_02_activation_withheld")
    limits = tuple(sorted(failures))
    return _StoredFeedback(
        **finding.model_dump(exclude={"limitations"}),
        limitations=limits,
        request=request,
        policy_ref=study.policy_ref,
        population=study.population,
        metric_id=study.metric.metric_id,
        measurement_unit=study.metric.unit,
        as_of=request.as_of,
        known_at=request.known_at,
        predicted=features.predicted,
        realized=features.realized,
        observed_count=features.observed_count,
        comparison_verdict=comparison_verdict,
        as2=ConfirmatoryDiagnosisCalibration(
            design_ref=assessment.design_ref,
            corpus_ref=assessment.corpus_ref,
            evaluation_ref=assessment.evaluation_ref,
            profile=design.profile,
            rule_sha256=design.rule_sha256,
            denominator=assessment.denominator,
            coverage=assessment.coverage,
            conditional_risk=assessment.conditional_risk,
            mean_loss=assessment.mean_loss,
            baseline_loss=assessment.baseline_loss,
            qualified=assessment.qualified,
        ),
        denominator_accounting=_ConfirmatoryDenominatorAccounting(
            design_ref=assessment.design_ref,
            registration_ref=study.registration_ref,
            outcome_ref=window.outcome_ref,
            assessment_ref=request.assessment_ref,
            holdout_evaluation_ref=assessment.evaluation_ref,
            holdout_corpus_ref=assessment.corpus_ref,
            monitoring_case_id=monitoring_case_id,
            development_roster_established=development_roster_established,
            development_declared_case_count=len(design.development_case_ids),
            monitoring_intended_unit_count=window.intended_denominator,
            monitoring_observed_unit_count=window.observed_denominator,
            holdout_case_count=assessment.denominator,
            development_case_overlap=development_case_overlap,
            holdout_case_overlap=holdout_case_overlap,
        ),
        causal_basis=ConfirmatoryCausalBasis(
            intervention_version="recomputed" if cutoff_established else "not_established",
            execution="independently_reconciled" if delivered is not None else "not_established",
            measurement="independently_reconciled" if measurement_tied else "not_established",
            population="recomputed"
            if features.population_observed is not None
            else "not_established",
            context_and_interference=(
                "independently_reconciled"
                if context is not None
                and context.expected_environment is not None
                and context.observed_environment is not None
                and context.interference_detected is not None
                else "not_established"
            ),
            identified_comparison="recomputed" if identified else "not_established",
            as2_assessment="independently_reconciled"
            if assessment.qualified
            else "not_established",
        ),
        activation_packet=ConfirmatoryActivationPacket(
            registration_ref=study.registration_ref,
            forecast_ref=forecast_ref,
            event_intake_ref=request.event_intake_ref,
            measured_outcome_ref=window.outcome_ref if measurement_tied else None,
            execution_ref=execution_record.event_ref
            if delivered is not None and execution_record
            else None,
            assessment_ref=request.assessment_ref,
            context_ref=request.context_ref if context else None,
            responsible_review_owner=profile.evaluation_owner,
            jurisdiction=intake.request.scope.jurisdiction,
            territory=intake.request.scope.territory,
            case_id=study.registration.case_id,
            action_id=intake.request.scope.action_id,
            reasons=limits,
        ),
    )


def _result_edges(record: _StoredFeedback) -> list[InputRef]:
    request = record.request
    accounting = record.denominator_accounting
    return _edges(
        protocol=request.protocol_ref,
        event_intake=request.event_intake_ref,
        outcome=request.outcome_event_ref,
        forecast=record.activation_packet.forecast_ref,
        assessment=request.assessment_ref,
        context=request.context_ref,
        world=request.world_ref,
        diagnosis_design=accounting.design_ref if accounting is not None else None,
        study_registration=accounting.registration_ref if accounting is not None else None,
        study_measurement=accounting.outcome_ref if accounting is not None else None,
        diagnosis_evaluation=accounting.holdout_evaluation_ref if accounting is not None else None,
        diagnosis_holdout=accounting.holdout_corpus_ref if accounting is not None else None,
    )


def execute_confirmatory_feedback(
    store: FileSystemCAS, request: ConfirmatoryFeedbackRequest, *, trust: ConfirmatoryFeedbackTrust
) -> ArtifactRef:
    """Persist the exact observed comparison, diagnosis, and withheld-update decision."""
    record = _candidate(
        store,
        ConfirmatoryFeedbackRequest.model_validate(request),
        ConfirmatoryFeedbackTrust.model_validate(trust),
    )
    return _persist(
        store,
        record,
        _RESULT,
        inputs=_result_edges(record),
        version=_RESULT_VERSION,
        producer=_RESULT_OWNER,
    )


def read_confirmatory_feedback(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: ConfirmatoryFeedbackTrust
) -> ConfirmatoryFeedbackRead:
    """Recompute the O1 diagnosis from its selected, revalidated inputs."""
    record = _load(
        store,
        ref,
        _RESULT,
        _StoredFeedback,
        schemas=((_VERSION, _OWNER), (_RESULT_VERSION, _RESULT_OWNER)),
    )
    if list(store.get_manifest(ref).inputs) != _result_edges(record):
        raise ValueError("confirmatory_result_lineage_mismatch")
    fresh = _candidate(store, record.request, ConfirmatoryFeedbackTrust.model_validate(trust))
    result_version = store.get_manifest(ref).artifact_schema.version
    historical = result_version == _VERSION
    fresh_payload = fresh.model_dump(mode="json")
    stored_payload = record.model_dump(mode="json")
    if historical:
        for payload in (fresh_payload, stored_payload):
            payload.pop("denominator_accounting", None)
            # The original schema predates the case-identity gate. Recompute
            # these four derivations below instead of rejecting an old result
            # solely because the stronger current gate now withholds it.
            payload.pop("classification", None)
            payload.pop("limitations", None)
            payload["causal_basis"].pop("identified_comparison", None)
            payload["activation_packet"].pop("reasons", None)
    if fresh_payload != stored_payload:
        raise ValueError("confirmatory_recomputed_diagnosis_mismatch")
    # Revalidate legacy records without rewriting them. The fresh projection
    # exposes current denominator counts and case-separation results, and marks
    # that this projection was not part of the original CAS payload.
    if historical:
        limitations = tuple(
            sorted(
                {
                    *fresh.limitations,
                    "historical_confirmatory_denominator_accounting_recomputed",
                    "historical_confirmatory_result_revalidated_under_current_case_separation",
                }
            )
        )
        fresh = fresh.model_copy(
            update={
                "limitations": limitations,
                "activation_packet": fresh.activation_packet.model_copy(
                    update={"reasons": limitations}
                ),
            }
        )
    projected = fresh if historical else record
    return ConfirmatoryFeedbackRead(
        **projected.model_dump(mode="python"),
        result_ref=ref,
    )
