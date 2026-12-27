"""Signed local observations over an actual retained rollout comparison."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from polisyos.core.artifacts import Ed25519Signer, KeyPair
from polisyos.runtime.quality.rollout_evaluation import (
    RolloutEvaluationTrust,
    read_rollout_evaluation,
)
from polisyos.runtime.quality.study_protocol import (
    StudyAssignment,
    StudyExposure,
    StudyExposureUnit,
    StudyMetric,
    StudyOutcome,
    StudyOutcomeUnit,
    StudyProtocolRequest,
    StudyProtocolTrust,
    StudyRegistration,
    StudyStoppingRule,
    StudyVerifier,
    StudyWindow,
    persist_study_exposure,
    persist_study_outcome,
    persist_study_registration,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.runtime.quality.policy_trajectory import PolicyTrajectoryTrust
    from polisyos.runtime.quality.rollout_evaluation import RolloutEvaluationRead


@dataclass(frozen=True, slots=True)
class StudyCase:
    """Registered study, signed inputs, and test-held independent source keys."""

    store: FileSystemCAS
    rollout: RolloutEvaluationRead
    registration: StudyRegistration
    exposure: StudyExposure
    returns: tuple[StudyOutcome, StudyOutcome]
    request: StudyProtocolRequest
    trust: StudyProtocolTrust
    keys: dict[str, KeyPair]

    def sign(
        self, role: Literal["registration", "exposure", "outcome", "instrument"], ref: ArtifactRef
    ) -> ArtifactRef:
        """Sign an exact selected record as one independent local source owner."""
        return _sign(self.store, self.keys, role, ref)


def _sign(
    store: FileSystemCAS, keys: dict[str, KeyPair], role: str, ref: ArtifactRef
) -> ArtifactRef:
    store.sign_artifact(
        ref,
        Ed25519Signer(keys[role].private_key),
        signer_identity=f"controlled-{role}-custodian",
    )
    return ref


def make_study_case(
    store: FileSystemCAS, *, rollout_ref: ArtifactRef, trajectory_trust: PolicyTrajectoryTrust
) -> StudyCase:
    """Issue an independent registration, exposure witness, and two owner returns."""
    verified = read_rollout_evaluation(
        store, rollout_ref, trust=RolloutEvaluationTrust(trajectory=trajectory_trust)
    )
    assert verified.selected_program_ref is not None
    assert verified.first_start_on is not None
    assert verified.study.identifiability_status == "conditional"
    first = datetime.combine(verified.first_start_on, time(9), UTC)
    observed = datetime.combine(verified.study.observation_on, time(12), UTC)
    assert first < observed
    windows = (
        StudyWindow(
            window_id="first",
            start_at=observed,
            end_at=observed + timedelta(hours=1),
        ),
        StudyWindow(
            window_id="second",
            start_at=observed + timedelta(hours=2),
            end_at=observed + timedelta(hours=3),
        ),
    )
    assignments = (
        *(
            StudyAssignment(
                unit_id=f"treatment-{n}", group=verified.study.target_group, arm="treatment"
            )
            for n in range(verified.study.treated_n)
        ),
        *(
            StudyAssignment(
                unit_id=f"comparison-{n}", group=verified.study.comparison_group, arm="comparison"
            )
            for n in range(verified.study.comparison_n)
        ),
    )
    keys = {
        role: KeyPair.generate() for role in ("registration", "exposure", "outcome", "instrument")
    }
    verifiers = {
        role: StudyVerifier(
            identity=f"controlled-{role}-custodian",
            public_key_pem=key.public_pem().decode(),
            permitted_from=first - timedelta(days=1),
            permitted_until=max(windows[1].end_at, datetime.now(UTC)) + timedelta(days=5),
        )
        for role, key in keys.items()
    }
    trust = StudyProtocolTrust(
        trajectory=trajectory_trust,
        registration=verifiers["registration"],
        exposure=verifiers["exposure"],
        outcome=verifiers["outcome"],
        instrument=verifiers["instrument"],
    )
    registration = StudyRegistration(
        study_id="controlled-delivery-measurement",
        revision=1,
        rollout_ref=rollout_ref,
        policy_ref=verified.selected_program_ref,
        strategy_id=verified.selected_strategy_id,
        case_id=verified.case_id,
        scope=verified.scope,
        registered_at=first - timedelta(minutes=30),
        metric=StudyMetric(
            metric_id=verified.study.outcome_id,
            definition_version="definition-one",
            unit=verified.request.profile.outcome_unit,
            observed_field="Y",
            definition="Points from the frozen local observation rubric before rescaling.",
        ),
        receipt_field="X",
        windows=windows,
        assignments=assignments,
        stopping=StudyStoppingRule(
            minimum_per_arm=verified.study.required_n_per_arm,
            maximum_missing=0,
            maximum_assignment_deviations=0,
            maximum_measurement_width=Decimal(0),
            allowed_exclusions=("ineligible_on_baseline",),
        ),
    )
    registration_ref = _sign(
        store, keys, "registration", persist_study_registration(store, registration)
    )
    exposure = StudyExposure(
        registration_ref=registration_ref,
        policy_ref=registration.policy_ref,
        scope=registration.scope,
        strategy_id=registration.strategy_id,
        registration_seen_at=first - timedelta(minutes=15),
        first_at=first,
        observed_until=windows[1].end_at,
        recorded_at=windows[1].end_at + timedelta(minutes=5),
        units=tuple(
            StudyExposureUnit(
                unit_id=row.unit_id,
                receipt_status="received" if row.arm == "treatment" else "not_received",
                received_at=first if row.arm == "treatment" else None,
            )
            for row in registration.assignments
        ),
    )
    exposure_ref = _sign(store, keys, "exposure", persist_study_exposure(store, exposure))
    returns = tuple(
        StudyOutcome(
            registration_ref=registration_ref,
            exposure_ref=exposure_ref,
            policy_ref=registration.policy_ref,
            strategy_id=registration.strategy_id,
            scope=registration.scope,
            metric=registration.metric,
            window=window,
            recorded_at=window.end_at + timedelta(minutes=10),
            units=tuple(
                StudyOutcomeUnit(
                    unit_id=row.unit_id,
                    status="observed",
                    measured_at=window.start_at + timedelta(minutes=20),
                    lower=Decimal(0 if i == 0 else (4 if row.arm == "treatment" else 2)),
                    upper=Decimal(0 if i == 0 else (4 if row.arm == "treatment" else 2)),
                )
                for row in registration.assignments
            ),
            look=1,
        )
        for i, window in enumerate(windows)
    )
    first_return, second_return = returns
    result_refs = tuple(
        _sign(store, keys, "outcome", persist_study_outcome(store, result)) for result in returns
    )
    request = StudyProtocolRequest(
        rollout_ref=rollout_ref,
        registration_ref=registration_ref,
        exposure_ref=exposure_ref,
        outcome_refs=result_refs,
        known_at=windows[1].end_at + timedelta(hours=1),
    )
    return StudyCase(
        store, verified, registration, exposure, (first_return, second_return), request, trust, keys
    )
