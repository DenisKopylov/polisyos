"""Build signed O1 comparisons from ordinary rollout, study, and event producers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import TYPE_CHECKING, Literal

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from polisyos.runtime.quality.confirmatory_feedback import (
    ConfirmatoryContextVerifier,
    ConfirmatoryFeedbackRequest,
    ConfirmatoryFeedbackTrust,
    ConfirmatoryObservationContext,
    persist_confirmatory_observation_context,
)
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalEventScope,
    InstitutionalExecution,
    InstitutionalOutcome,
)
from polisyos.runtime.quality.sealed_diagnosis import (
    DiagnosisAnswer,
    DiagnosisDesign,
    DiagnosisFeatures,
    DiagnosisHoldoutRequest,
    DiagnosisHoldoutTrust,
    execute_diagnosis_holdout,
    persist_diagnosis_design,
    read_diagnosis_assessment,
    score_diagnosis_holdout,
    seal_diagnosis_holdout,
)
from polisyos.runtime.quality.study_protocol import (
    execute_study_protocol,
    persist_study_exposure,
    persist_study_outcome,
)
from tests._helpers.institutional_event_intake import (
    InstitutionalIntakeFixture,
    InstitutionalTestSigner,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from tests._helpers.study_protocol import StudyCase


@dataclass(frozen=True, slots=True)
class ConfirmatoryCase:
    """An O1 selection backed by reproducible source artifacts and fixture trust."""

    store: FileSystemCAS
    request: ConfirmatoryFeedbackRequest
    trust: ConfirmatoryFeedbackTrust
    context_signer: InstitutionalTestSigner


def make_open_diagnosis_assessment(
    store: FileSystemCAS, journal_path: Path
) -> tuple[ArtifactRef, DiagnosisHoldoutTrust]:
    """Supply a real AS2 read chain for tests using open development cases."""
    reviewer = InstitutionalTestSigner("open-diagnosis-test-reviewer")
    design = DiagnosisDesign(
        design_id="open-o1-test",
        profile="open-o1-test",
        registered_at=datetime.now(UTC) - timedelta(minutes=1),
        rule_version="o1.evidence_contrast.v1",
        rule_sha256="a" * 64,
        minimum_observations=4,
        minimum_unexpected_delta=Decimal(1),
        minimum_holdout_cases=4,
        minimum_coverage=(1, 2),
        maximum_risk=(1, 5),
        abstention_loss=(1, 2),
        look_limit=1,
        development_case_ids=(),
    )
    design_ref = persist_diagnosis_design(store, design)
    trust = DiagnosisHoldoutTrust(
        design_ref=design_ref,
        reviewer_identity=reviewer.identity,
        reviewer_public_key_pem=reviewer.pem,
        journal_path=journal_path,
    )
    samples = tuple(
        DiagnosisFeatures(
            case_id=f"open-test-{i}",
            predicted=Decimal(1),
            realized=Decimal(0),
            observed_count=8,
            planned_exposures=4,
            delivered_exposures=4,
            measurement_expected="version-one",
            measurement_observed="version-one",
            population_expected="baseline-cohort",
            population_observed="baseline-cohort",
            context_expected="site-environment",
            context_observed="site-environment" if i < 3 else None,
            interference=False,
            identification_supported=True,
        )
        for i in range(4)
    )
    labels = tuple(
        DiagnosisAnswer(
            case_id=sample.case_id,
            classification="prediction_error"
            if sample.context_observed
            else "diagnosis_unresolved",
        )
        for sample in samples
    )
    secret = AESGCM.generate_key(bit_length=256)
    enrollment_ref = reviewer.sign(
        store,
        seal_diagnosis_holdout(
            store,
            design_ref,
            samples,
            labels,
            holdout_id=design.design_id,
            sealed_at=datetime.now(UTC),
            oracle_key=secret,
        ),
    )
    evaluation_ref = execute_diagnosis_holdout(
        store, DiagnosisHoldoutRequest(enrollment_ref=enrollment_ref), trust=trust
    )
    assessment_ref = reviewer.sign(
        store,
        score_diagnosis_holdout(
            store, evaluation_ref, trust=trust, oracle_key=secret, assessed_at=datetime.now(UTC)
        ),
    )
    assert read_diagnosis_assessment(store, assessment_ref, trust=trust).qualified
    return assessment_ref, trust


def _signed_study_ref(
    case: StudyCase, role: Literal["exposure", "outcome"], ref: ArtifactRef
) -> ArtifactRef:
    if not case.store.has_signature(ref):
        case.sign(role, ref)
    return ref


def make_confirmatory_case(
    case: StudyCase,
    assessment_ref: ArtifactRef,
    holdout_trust: DiagnosisHoldoutTrust,
    *,
    world_ref: ArtifactRef | None = None,
    changed_measurement: bool = False,
    changed_population: bool = False,
    delivery: Literal["complete", "short", "unknown", "conflicting"] = "complete",
    outcome_value: Decimal = Decimal(0),
    outcome_denominator: int | None = None,
    outcome_definition_version: str | None = None,
    omit_outcome_definition_version: bool = False,
    execution_operation_code: str | None = None,
    prior: ConfirmatoryCase | None = None,
) -> ConfirmatoryCase:
    """Vary a signed predicate while retaining the same declared metric and delta."""
    store = case.store
    assessment = read_diagnosis_assessment(store, assessment_ref, trust=holdout_trust)
    known_at = max(case.request.known_at, assessment.assessed_at)
    opening, later = case.returns
    window = opening.window
    treatment_ids = tuple(
        row.unit_id for row in case.registration.assignments if row.arm == "treatment"
    )
    registration = case.registration
    registration_ref = case.request.registration_ref
    assert case.rollout.request.as_of <= registration.registered_at < case.exposure.first_at
    exposure_units = tuple(
        unit.model_copy(update={"receipt_status": "not_received", "received_at": None})
        if delivery == "short" and unit.unit_id == treatment_ids[-1]
        else unit.model_copy(update={"receipt_status": "unknown", "received_at": None})
        if delivery == "unknown" and unit.unit_id == treatment_ids[-1]
        else unit
        for unit in case.exposure.units
    )
    exposure = case.exposure.model_copy(update={"units": exposure_units})
    exposure_ref = _signed_study_ref(case, "exposure", persist_study_exposure(store, exposure))
    opening_units = tuple(
        unit.model_copy(
            update={
                "unit_id": "external-cohort-member"
                if changed_population and unit.unit_id == treatment_ids[-1]
                else unit.unit_id,
                "lower": outcome_value if unit.unit_id in treatment_ids else Decimal(0),
                "upper": outcome_value if unit.unit_id in treatment_ids else Decimal(0),
            }
        )
        for unit in opening.units
    )
    metric = (
        registration.metric.model_copy(update={"definition_version": "definition-two"})
        if changed_measurement
        else registration.metric
    )
    opening = opening.model_copy(update={"metric": metric, "units": opening_units})
    outcome_refs = tuple(
        _signed_study_ref(
            case,
            "outcome",
            persist_study_outcome(
                store,
                observation.model_copy(
                    update={"registration_ref": registration_ref, "exposure_ref": exposure_ref}
                ),
            ),
        )
        for observation in (opening, later)
    )
    protocol_request = case.request.model_copy(
        update={
            "registration_ref": registration_ref,
            "exposure_ref": exposure_ref,
            "outcome_refs": outcome_refs,
            "known_at": known_at,
        }
    )
    protocol_ref = execute_study_protocol(store, protocol_request, trust=case.trust)
    measured_at = window.start_at + timedelta(minutes=20)
    if prior is None:
        events = InstitutionalIntakeFixture(
            store,
            InstitutionalEventScope(
                tenant_id="controlled-local",
                cell_id="controlled-local-implementation",
                case_id=registration.case_id,
                policy_ref=registration.policy_ref,
                action_id=registration.strategy_id,
                jurisdiction="controlled-local-jurisdiction",
                territory=registration.scope.district,
                population=registration.scope.group,
                purpose="scoped-post-deployment-review",
                recipient="scientist",
            ),
            start=registration.registered_at - timedelta(hours=1),
        )
        fixture_id = sha256(events.registrar.key.public_pem()).hexdigest()[:12]
        operations = events.add_source(
            f"o1-institution-operations-{fixture_id}", permissions=("act", "execution")
        )
        measurement = events.add_source(
            f"o1-institution-measurement-{fixture_id}", permissions=("outcome",)
        )
        act_ref = operations.record(
            operations.act(registration.registered_at), received_at=registration.registered_at
        )
        execution_ref = operations.record(
            InstitutionalExecution(
                operation_code=(
                    execution_operation_code
                    if execution_operation_code is not None
                    else registration.strategy_id
                ),
                units=len(treatment_ids) - (delivery != "complete"),
                act_ref=act_ref,
            ),
            received_at=case.exposure.first_at,
        )
        outcome_event_ref = measurement.record(
            InstitutionalOutcome(
                metric_id=registration.metric.metric_id,
                definition_version=(
                    None
                    if omit_outcome_definition_version
                    else (
                        outcome_definition_version
                        if outcome_definition_version is not None
                        else registration.metric.definition_version
                    )
                ),
                value=outcome_value,
                unit=registration.metric.unit,
                denominator=(
                    outcome_denominator if outcome_denominator is not None else len(opening.units)
                ),
                measured_at=measured_at,
                execution_ref=execution_ref,
            ),
            received_at=measured_at + timedelta(minutes=5),
            effective_at=measured_at,
        )
        for source in (operations, measurement):
            source.seal(known_at)
        intake_ref, event_trust = events.publish(known_at, as_of=window.end_at)
        contextual = InstitutionalTestSigner("independent-local-o1-context")
    else:
        assert (
            prior.store is store and prior.request.known_at == known_at and delivery == "complete"
        )
        intake_ref = prior.request.event_intake_ref
        outcome_event_ref = prior.request.outcome_event_ref
        event_trust = prior.trust.events
        contextual = prior.context_signer
    context_ref = persist_confirmatory_observation_context(
        store,
        ConfirmatoryObservationContext(
            protocol_ref=protocol_ref,
            event_intake_ref=intake_ref,
            outcome_event_ref=outcome_event_ref,
            study_outcome_ref=outcome_refs[0],
            forecast_ref=case.request.rollout_ref,
            world_ref=world_ref,
            compared_at=max(measured_at + timedelta(minutes=10), opening.recorded_at),
            expected_environment="frozen-local-environment",
            observed_environment="frozen-local-environment",
            interference_detected=False,
        ),
    )
    if not store.has_signature(context_ref):
        contextual.sign(store, context_ref)
    return ConfirmatoryCase(
        store=store,
        request=ConfirmatoryFeedbackRequest(
            protocol_ref=protocol_ref,
            event_intake_ref=intake_ref,
            outcome_event_ref=outcome_event_ref,
            assessment_ref=assessment_ref,
            window_id=window.window_id,
            as_of=window.end_at,
            known_at=known_at,
            context_ref=context_ref,
            world_ref=world_ref,
        ),
        trust=ConfirmatoryFeedbackTrust(
            protocol=case.trust,
            events=event_trust,
            holdout=holdout_trust,
            context=ConfirmatoryContextVerifier(
                identity=contextual.identity, public_key_pem=contextual.pem
            ),
        ),
        context_signer=contextual,
    )
