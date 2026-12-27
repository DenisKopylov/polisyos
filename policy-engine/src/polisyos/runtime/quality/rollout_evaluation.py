"""Compare candidate rollout and study paths over a verified policy trajectory."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.pdc import AuthorityBoundary
from polisyos.runtime.quality.policy_trajectory import (
    PolicyTrajectoryRead,
    PolicyTrajectoryTrust,
    TrajectoryHistory,
    TrajectoryPlan,
    read_policy_trajectory,
)
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.scientist.policy_design import PolicySlice

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef


_KIND = "runtime.quality.rollout_evaluation"
_HISTORY_KIND = "runtime.quality.policy_trajectory_history"
_OBSERVE_ID = "observe_no_change"
_RULE = "rollout-evaluation.v2"
_CONTINGENT_RULE = "rollout-evaluation.v3"
_CONTINGENT_PRODUCER = ProducerInfo(
    component="polisyos.runtime.quality.rollout_evaluation", version="3.0"
)
_CONTINGENT_SCHEMA = SchemaInfo(name=f"polisyos.{_KIND}", version="1.2")
_PRODUCER = ProducerInfo(component="polisyos.runtime.quality.rollout_evaluation", version="2.0")
_LEGACY_RULE = "rollout-evaluation.v1"
_LEGACY_PRODUCER = ProducerInfo(
    component="polisyos.runtime.quality.rollout_evaluation", version="1.0"
)
_SCHEMA = SchemaInfo(name=f"polisyos.{_KIND}", version="1.1")
_LEGACY_SCHEMA = SchemaInfo(name=f"polisyos.{_KIND}", version="1.0")
_Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
_Count = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]
_PositiveAmount = Annotated[
    Decimal, Field(gt=0, allow_inf_nan=False, max_digits=16, decimal_places=6)
]
_Fraction = Annotated[
    Decimal, Field(ge=0, le=1, allow_inf_nan=False, max_digits=7, decimal_places=6)
]
_FiniteAmount = Annotated[Decimal, Field(allow_inf_nan=False, max_digits=16, decimal_places=6)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class RolloutEvaluationTrust(_Record):
    """Trust selected by the caller for the underlying signed trajectory."""

    trajectory: PolicyTrajectoryTrust


class RolloutRivalPrediction(_Record):
    """Hypothetical rival with the same pre-intervention observables."""

    id: _Name
    before_treated: _FiniteAmount
    before_comparison: _FiniteAmount
    after_treated: _FiniteAmount
    after_comparison: _FiniteAmount


class RolloutEvaluationProfile(_Record):
    """Explicit local planning inputs, never empirical or legal authority."""

    policy_owner: _Name
    evaluation_owner: _Name
    outcome_id: _Name
    outcome_unit: _Name
    target_group: _Name
    comparison_group: _Name
    observation_on: date
    decision_by: date
    report_lag_days: Annotated[int, Field(strict=True, ge=0, le=365)]
    delay_cost_minor_per_person_day: _Count
    assumed_effect_per_served: _FiniteAmount
    outcome_standard_deviation: _PositiveAmount
    decision_relevant_effect: _PositiveAmount
    intergroup_spillover_fraction: _Fraction
    exchangeability: Literal["declared_local", "not_established"]
    evaluation_required_before_expansion: bool
    rivals: tuple[RolloutRivalPrediction, RolloutRivalPrediction]

    @model_validator(mode="after")
    def _distinct_design(self) -> Self:
        if self.target_group == self.comparison_group:
            raise ValueError("rollout_target_and_comparison_must_differ")
        if self.rivals[0].id == self.rivals[1].id:
            raise ValueError("rollout_rival_ids_must_differ")
        if self.decision_by < self.observation_on:
            raise ValueError("rollout_decision_window_precedes_observation")
        return self


class RolloutEvaluationRequest(_Record):
    """Re-evaluate a selected trajectory under a declared local study profile."""

    trajectory_ref: ArtifactRef
    as_of: AwareDatetime
    profile: RolloutEvaluationProfile
    previous_ref: ArtifactRef | None = None


class RolloutStudyAssessment(_Record):
    """Finite-sample candidate design and its explicitly limited causal claim."""

    outcome_id: _Name
    estimand: str
    target_group: _Name
    comparison_group: _Name
    observation_on: date
    expected_result_on: date
    decision_by: date
    days_until_useful_result: _Count
    treated_n: _Count
    comparison_n: _Count
    eligible_total_n: _Count
    minimum_detectable_effect: Decimal | None = None
    required_n_per_arm: _Count
    rival_difference: Decimal
    rivals_match_pre_period: bool
    rival_discriminating: bool
    identifiability_status: Literal["conditional", "underpowered", "unavailable"]
    reasons: tuple[str, ...]
    assumptions: tuple[str, ...]
    stop_condition: str
    next_observable_signal: str


class RolloutArmAssessment(_Record):
    """A rollout option with common-baseline and incremental cost kept separate."""

    strategy_id: _Name
    program_ref: ArtifactRef | None = None
    route_status: Literal["feasible", "infeasible", "conditional"]
    first_start_on: date | None = None
    first_start_reversible: bool
    delivered_people: _Count
    waiting_person_days: _Count
    delay_cost_minor: _Count
    commitment_cost_minor: _Count
    cost_with_delay_minor: _Count
    open_commitment_minor: _Count
    assumed_incremental_effect: Decimal
    timely_access_by_group: dict[str, tuple[int, int]]
    peak_used_slots: _Count
    peak_operator_minutes: _Count
    study: RolloutStudyAssessment
    limitations: tuple[str, ...]


class RolloutRevision(_Record):
    """Visible comparison to the retained exact earlier appraisal."""

    previous_ref: ArtifactRef
    previous_strategy_id: _Name
    previous_cost_with_delay_minor: _Count
    previous_study_status: Literal["conditional", "underpowered", "unavailable"]
    change_reasons: tuple[str, ...]


class _Projection(_Record):
    contingent_cost_rule: Literal["policy-trajectory.v3"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    case_id: _Name
    scope: PolicySlice
    trajectory_ref: ArtifactRef
    incumbent_ref: ArtifactRef | None = None
    incumbent_periods: tuple[tuple[date, date, ArtifactRef], ...]
    incumbent_enacted_cost: Decimal | None = None
    currency: _Name
    capacity_ref: ArtifactRef
    operating_window_start: date
    operating_window_until: date
    arms: tuple[RolloutArmAssessment, ...]
    selected_strategy_id: _Name
    selected_program_ref: ArtifactRef | None = None
    selected_arm: RolloutArmAssessment
    study: RolloutStudyAssessment
    first_start_on: date | None = None
    decision_reasons: tuple[str, ...]
    previous: RolloutRevision | None = None


class _Receipt(_Record):
    rule_version: Literal["rollout-evaluation.v2", "rollout-evaluation.v3"] = _RULE
    request: RolloutEvaluationRequest
    projection: _Projection


class _LegacyReceipt(_Record):
    """Preserve v1 replay semantics for already persisted rollout decisions."""

    rule_version: Literal["rollout-evaluation.v1"] = _LEGACY_RULE
    request: RolloutEvaluationRequest
    projection: _Projection


class RolloutEvaluationRead(_Projection):
    """Fresh candidate reader with the exact lineage and non-authority boundary."""

    result_ref: ArtifactRef
    request: RolloutEvaluationRequest
    authority_boundary: AuthorityBoundary
    trajectory_selected_strategy_id: _Name
    source_rule_version: Literal[
        "rollout-evaluation.v1", "rollout-evaluation.v2", "rollout-evaluation.v3"
    ]
    equal_cost_strategy_ids: tuple[_Name, ...]
    selection_criteria: tuple[_Name, ...]
    selection_exclusions: tuple[str, ...]
    authority_purpose: Literal["local_candidate_rollout_evaluation"] = (
        "local_candidate_rollout_evaluation"
    )


type _RefIdentity = tuple[str, str, str, str | None]


@dataclass(frozen=True)
class _VerifiedBasis:
    trajectory: PolicyTrajectoryRead
    history: TrajectoryHistory
    incumbent_cost: Decimal | None


@dataclass
class _VerifiedReplay:
    receipts: dict[_RefIdentity, _Receipt | _LegacyReceipt] = field(default_factory=dict)
    bases: dict[_RefIdentity, _VerifiedBasis] = field(default_factory=dict)


def _identity(ref: ArtifactRef) -> _RefIdentity:
    return artifact_ref_identity_key(ref)


def _edge(ref: ArtifactRef, role: str) -> InputRef:
    if ref.manifest_profile_sha256 is None:
        raise ValueError(f"rollout_exact_selected_input_required:{role}")
    return input_ref_from_artifact_ref(ref, role=role)


def _inputs(request: RolloutEvaluationRequest) -> list[InputRef]:
    inputs = [_edge(request.trajectory_ref, "trajectory")]
    if request.previous_ref is not None:
        inputs.append(_edge(request.previous_ref, "previous_edition"))
    return inputs


def _history(store: FileSystemCAS, trajectory: PolicyTrajectoryRead) -> TrajectoryHistory:
    ref = trajectory.request.history_ref
    if ref.kind != _HISTORY_KIND:
        raise ValueError("rollout_selected_history_kind_changed")
    return validate_core_model_json_artifact(TrajectoryHistory, store, ref)


def _study(
    profile: RolloutEvaluationProfile,
    history: TrajectoryHistory,
    plan: TrajectoryPlan | None,
) -> RolloutStudyAssessment:
    target = tuple(row for row in history.cohorts if row.group == profile.target_group)
    comparison = tuple(row for row in history.cohorts if row.group == profile.comparison_group)
    target_total = sum(row.people for row in target)
    comparison_total = sum(row.people for row in comparison)
    delivered: dict[str, int] = defaultdict(int)
    if plan is not None:
        for day in plan.calendar:
            if day.on <= profile.observation_on:
                for service in day.delivery:
                    delivered[service.cohort_id] += service.people
    treated_n = sum(delivered[row.id] for row in target)
    comparison_exposed = sum(delivered[row.id] for row in comparison)
    comparison_n = max(0, comparison_total - comparison_exposed)
    eligible_n = target_total + comparison_total
    sigma = profile.outcome_standard_deviation
    target_effect = profile.decision_relevant_effect
    z_sum = Decimal("2.80")  # two-sided alpha .05, 80% power, normal approximation
    required_each = int(
        (Decimal(2) * (z_sum * sigma / target_effect) ** 2).to_integral_value(
            rounding=ROUND_CEILING
        )
    )
    mde = (
        z_sum * sigma * ((Decimal(1) / treated_n) + (Decimal(1) / comparison_n)).sqrt()
        if treated_n and comparison_n
        else None
    )
    first, second = profile.rivals
    pre_matches = (
        first.before_treated == second.before_treated
        and first.before_comparison == second.before_comparison
    )
    first_contrast = (first.after_treated - first.before_treated) - (
        first.after_comparison - first.before_comparison
    )
    second_contrast = (second.after_treated - second.before_treated) - (
        second.after_comparison - second.before_comparison
    )
    rival_difference = abs(first_contrast - second_contrast)
    rival_discriminating = pre_matches and mde is not None and rival_difference >= mde
    reasons = []
    if plan is None:
        reasons.append("no_new_exposure_under_observation")
    elif plan.plan_status != "feasible":
        reasons.append("delivery_plan_not_feasible")
    if not target or not comparison:
        reasons.append("suitable_comparison_group_missing")
    elif {row.territory for row in target} != {row.territory for row in comparison}:
        reasons.append("comparison_territory_mismatch")
    if treated_n != target_total or target_total == 0:
        reasons.append("target_not_exposed_by_observation")
    if comparison_exposed or comparison_total == 0:
        reasons.append("comparison_exposed_or_missing")
    if profile.intergroup_spillover_fraction > 0:
        reasons.append("comparison_contaminated_by_spillover")
    if profile.exchangeability != "declared_local":
        reasons.append("exchangeability_not_established")
    if not pre_matches:
        reasons.append("rivals_not_observationally_equivalent")
    if not rival_discriminating:
        reasons.append("rivals_not_distinguishable_at_planned_sample")
    if mde is not None and mde > target_effect:
        reasons.append("underpowered_for_decision_effect")
    expected_result = profile.observation_on + timedelta(days=profile.report_lag_days)
    if expected_result > profile.decision_by:
        reasons.append("study_result_after_decision_window")
    status: Literal["conditional", "underpowered", "unavailable"]
    if reasons:
        status = (
            "underpowered"
            if set(reasons)
            <= {
                "rivals_not_distinguishable_at_planned_sample",
                "underpowered_for_decision_effect",
            }
            else "unavailable"
        )
    else:
        status = "conditional"
    return RolloutStudyAssessment(
        outcome_id=profile.outcome_id,
        estimand=(
            f"Difference in {profile.outcome_id} for {profile.target_group} under delivered "
            f"versus delayed service in {profile.comparison_group}; candidate only"
        ),
        target_group=profile.target_group,
        comparison_group=profile.comparison_group,
        observation_on=profile.observation_on,
        expected_result_on=expected_result,
        decision_by=profile.decision_by,
        days_until_useful_result=(expected_result - history.start_on).days,
        treated_n=treated_n,
        comparison_n=comparison_n,
        eligible_total_n=eligible_n,
        minimum_detectable_effect=mde,
        required_n_per_arm=required_each,
        rival_difference=rival_difference,
        rivals_match_pre_period=pre_matches,
        rival_discriminating=rival_discriminating,
        identifiability_status=status,
        reasons=tuple(reasons),
        assumptions=(
            "Independent individual outcomes and equal variance are declared local "
            "planning assumptions.",
            "Exchangeability, exposure, measurement, and spillover require external verification.",
            "No returned empirical effect or study authorization is inferred from this plan.",
        ),
        stop_condition=(
            f"Abort causal interpretation if {profile.comparison_group} is exposed by "
            f"{profile.observation_on.isoformat()}, any intergroup spillover is observed, "
            "or planned independent sample falls below the recorded denominator."
        ),
        next_observable_signal=(
            f"Verified group exposure and spillover for {profile.target_group}/"
            f"{profile.comparison_group} on {profile.observation_on.isoformat()}, "
            f"followed by outcome receipt on {expected_result.isoformat()}."
        ),
    )


def _arm(
    profile: RolloutEvaluationProfile,
    history: TrajectoryHistory,
    plan: TrajectoryPlan | None,
    *,
    settled_amounts: dict[str, int],
) -> RolloutArmAssessment:
    delivered: dict[str, int] = defaultdict(int)
    delay = 0
    if plan is not None:
        lookup = {row.id: row for row in history.cohorts}
        for day in plan.calendar:
            for service in day.delivery:
                cohort = lookup[service.cohort_id]
                delivered[service.cohort_id] += service.people
                delay += service.people * (service.served_on - cohort.first_ready_on).days
    delay += sum(
        (row.people - delivered[row.id]) * (history.until_on - row.first_ready_on).days
        for row in history.cohorts
    )
    delay_cost = delay * profile.delay_cost_minor_per_person_day
    if plan is None:
        commitments = sum(
            settled_amounts[row.id]
            for row in history.commitments
            if row.incurred_on is not None
            and row.due_on < history.until_on
            and (not history.has_contingencies or row.due_on >= history.start_on)
        )
        outstanding = (
            sum(
                settled_amounts[row.id]
                for row in history.commitments
                if row.incurred_on is not None and row.incurred_on < history.until_on <= row.due_on
            )
            if history.has_contingencies
            else 0
        )
        study = _study(profile, history, None)
        return RolloutArmAssessment(
            strategy_id=_OBSERVE_ID,
            program_ref=None,
            route_status="conditional" if history.incumbent_ref is not None else "infeasible",
            first_start_on=None,
            first_start_reversible=True,
            delivered_people=0,
            waiting_person_days=delay,
            delay_cost_minor=delay_cost,
            commitment_cost_minor=commitments,
            cost_with_delay_minor=commitments + delay_cost,
            open_commitment_minor=outstanding,
            assumed_incremental_effect=Decimal(0),
            timely_access_by_group={
                group: (0, sum(row.people for row in history.cohorts if row.group == group))
                for group in {row.group for row in history.cohorts}
            },
            peak_used_slots=0,
            peak_operator_minutes=0,
            study=study,
            limitations=(
                "No incremental service is delivered; dynamic incumbent remains in force.",
                "Observation is not an estimate of the new policy's causal effect.",
            ),
        )
    first = next((day.on for day in plan.calendar if day.started_actions), None)
    count = sum(delivered.values())
    commitments = plan.incurred_cost_minor
    study = _study(profile, history, plan)
    return RolloutArmAssessment(
        strategy_id=plan.strategy_id,
        program_ref=plan.program_ref,
        route_status=plan.plan_status,
        first_start_on=first,
        first_start_reversible=plan.first_start_reversible,
        delivered_people=count,
        waiting_person_days=delay,
        delay_cost_minor=delay_cost,
        commitment_cost_minor=commitments,
        cost_with_delay_minor=commitments + delay_cost,
        open_commitment_minor=sum(settled_amounts[row.id] for row in plan.open_commitments),
        assumed_incremental_effect=count * profile.assumed_effect_per_served,
        timely_access_by_group=plan.timely_access_by_group,
        peak_used_slots=plan.peak_used_slots,
        peak_operator_minutes=plan.peak_operator_minutes,
        study=study,
        limitations=plan.limitations,
    )


def _minimum_cost_arms(
    arms: tuple[RolloutArmAssessment, ...],
) -> tuple[RolloutArmAssessment, ...]:
    """Return every qualified minimum without turning an ID into a policy preference."""
    viable = tuple(
        arm
        for arm in arms
        if arm.program_ref is not None
        and arm.route_status == "feasible"
        and arm.study.identifiability_status == "conditional"
    )
    if not viable:
        return ()
    minimum = min(arm.cost_with_delay_minor for arm in viable)
    return tuple(arm for arm in viable if arm.cost_with_delay_minor == minimum)


def _settled_amounts(
    history: TrajectoryHistory, trajectory: PolicyTrajectoryRead
) -> dict[str, int]:
    """Take verified amounts from the replayed trajectory, never from the face limit."""
    amounts = {row.id: row.amount_minor for row in history.commitments if row.contingency is None}
    for plan in (*trajectory.plans, trajectory.selected_path):
        for reading in plan.contingent_readings:
            if reading.status == "not_issued" or (
                reading.status == "issuance_blocked" and plan.plan_status == "infeasible"
            ):
                continue
            if reading.payout_minor is None:
                raise ValueError("rollout_contingent_cost_unestablished")
            if (
                amounts.setdefault(reading.commitment_id, reading.payout_minor)
                != reading.payout_minor
            ):
                raise ValueError("rollout_contingent_cost_inconsistent")
    if any(row.incurred_on is not None and row.id not in amounts for row in history.commitments):
        raise ValueError("rollout_contingent_cost_unestablished")
    return amounts


def _project(
    store: FileSystemCAS,
    request: RolloutEvaluationRequest,
    trust: RolloutEvaluationTrust,
    previous: _Receipt | _LegacyReceipt | None,
    *,
    verified_bases: dict[_RefIdentity, _VerifiedBasis] | None = None,
    preserve_v1_source_selection: bool = False,
) -> _Projection:
    key = _identity(request.trajectory_ref)
    basis = verified_bases.get(key) if verified_bases is not None else None
    if basis is None:
        trajectory = read_policy_trajectory(store, request.trajectory_ref, trust=trust.trajectory)
        history = _history(store, trajectory)
    else:
        trajectory = basis.trajectory
        history = basis.history
    # The comparison adds its own no-change arm. A source name collision
    # makes both selection and later revision attribution ambiguous.
    if any(plan.strategy_id == _OBSERVE_ID for plan in trajectory.plans):
        raise ValueError("rollout_no_change_strategy_identity_conflict")
    if preserve_v1_source_selection and trajectory.rule_version != "policy-trajectory.v1":
        raise ValueError("rollout_v1_trajectory_version_not_admitted")
    if (
        request.as_of < trajectory.request.as_of
        or request.profile.observation_on < history.start_on
        or request.profile.observation_on >= history.until_on
    ):
        raise ValueError("rollout_study_outside_selected_calendar")
    if previous is not None and (
        previous.projection.case_id != history.case_id
        or previous.projection.scope != history.scope
        or previous.request.as_of >= request.as_of
    ):
        raise ValueError("rollout_previous_edition_scope_or_time_changed")
    incumbent_cost = basis.incumbent_cost if basis is not None else None
    if basis is None and history.incumbent_ref is not None:
        baseline = read_temporal_policy_baseline(
            store, history.incumbent_ref, trust=trust.trajectory.incumbent
        )
        incumbent_cost = Decimal(str(baseline.enacted_cost))
    if basis is None and verified_bases is not None:
        verified_bases[key] = _VerifiedBasis(trajectory, history, incumbent_cost)
    settled_amounts = _settled_amounts(history, trajectory)
    arms = (
        *(
            _arm(
                request.profile,
                history,
                trajectory.selected_path if plan.strategy_id == trajectory.selected_id else plan,
                settled_amounts=settled_amounts,
            )
            for plan in trajectory.plans
        ),
        _arm(request.profile, history, None, settled_amounts=settled_amounts),
    )
    best = _minimum_cost_arms(arms)
    if best:
        preferred = next((arm for arm in best if arm.strategy_id == trajectory.selected_id), None)
        if len(best) == 1 or preferred is not None or preserve_v1_source_selection:
            # The old rule used the identifier as a final tie breaker. Retain
            # that choice only for replay of the version that actually used it.
            selected = (
                preferred if preferred is not None else min(best, key=lambda arm: arm.strategy_id)
            )
            decision_reasons = ("feasible_delivery_and_conditional_distinguishing_study",)
        else:
            selected = arms[-1]
            decision_reasons = ("equal_cost_programs_require_selection_basis",)
    elif request.profile.evaluation_required_before_expansion:
        selected = arms[-1]
        decision_reasons = ("evaluation_required_but_no_distinguishing_design",)
    else:
        selected = next(
            (arm for arm in arms if arm.strategy_id == trajectory.selected_id), arms[-1]
        )
        decision_reasons = ("delivery_selection_with_causal_evaluation_unavailable",)
        if (
            not preserve_v1_source_selection
            and selected.program_ref is not None
            and selected.route_status != "feasible"
        ):
            selected = arms[-1]
            decision_reasons = ("no_feasible_delivery_candidate",)
    revision = None
    if previous is not None:
        old = previous.projection
        changed = []
        if _identity(previous.request.trajectory_ref) != _identity(request.trajectory_ref):
            changed.append("trajectory_calendar_or_basis_changed")
        if previous.request.profile.observation_on != request.profile.observation_on:
            changed.append("observation_calendar_changed")
        if (
            previous.request.profile.delay_cost_minor_per_person_day
            != request.profile.delay_cost_minor_per_person_day
        ):
            changed.append("delay_price_changed")
        if (
            previous.request.profile.intergroup_spillover_fraction
            != request.profile.intergroup_spillover_fraction
        ):
            changed.append("spillover_assumption_changed")
        if previous.request.profile != request.profile and not changed:
            changed.append("study_profile_changed")
        revision = RolloutRevision(
            previous_ref=request.previous_ref,
            previous_strategy_id=old.selected_strategy_id,
            previous_cost_with_delay_minor=old.selected_arm.cost_with_delay_minor,
            previous_study_status=old.study.identifiability_status,
            change_reasons=tuple(changed),
        )
    return _Projection(
        contingent_cost_rule="policy-trajectory.v3" if history.has_contingencies else None,
        case_id=history.case_id,
        scope=history.scope,
        trajectory_ref=request.trajectory_ref,
        incumbent_ref=history.incumbent_ref,
        incumbent_periods=trajectory.incumbent_periods,
        incumbent_enacted_cost=incumbent_cost,
        currency=history.currency,
        capacity_ref=history.capacity_ref,
        operating_window_start=history.start_on,
        operating_window_until=history.until_on,
        arms=arms,
        selected_strategy_id=selected.strategy_id,
        selected_program_ref=selected.program_ref,
        selected_arm=selected,
        study=selected.study,
        first_start_on=selected.first_start_on,
        decision_reasons=decision_reasons,
        previous=revision,
    )


def _replay(
    store: FileSystemCAS,
    ref: ArtifactRef,
    trust: RolloutEvaluationTrust,
    checked: frozenset[str],
    *,
    verified: _VerifiedReplay | None = None,
    expected_previous: ArtifactRef | None = None,
) -> _Receipt | _LegacyReceipt:
    identifier = str(ref.artifact_id)
    if identifier in checked or len(checked) >= 8:
        raise ValueError("rollout_previous_edition_chain_invalid")
    _edge(ref, "selected")
    manifest = store.get_manifest(ref)
    if ref.kind != _KIND:
        raise ValueError("rollout_receipt_producer_or_schema_changed")
    legacy = manifest.producer == _LEGACY_PRODUCER and manifest.artifact_schema == _LEGACY_SCHEMA
    if legacy:
        receipt: _Receipt | _LegacyReceipt = validate_core_model_json_artifact(
            _LegacyReceipt, store, ref
        )
    elif (manifest.producer == _PRODUCER and manifest.artifact_schema == _SCHEMA) or (
        manifest.producer == _CONTINGENT_PRODUCER and manifest.artifact_schema == _CONTINGENT_SCHEMA
    ):
        receipt = validate_core_model_json_artifact(_Receipt, store, ref)
        rule = _CONTINGENT_RULE if manifest.producer == _CONTINGENT_PRODUCER else _RULE
        if receipt.rule_version != rule:
            raise ValueError("rollout_receipt_rule_mismatch")
    else:
        raise ValueError("rollout_receipt_producer_or_schema_changed")
    if list(manifest.inputs) != _inputs(receipt.request):
        raise ValueError("rollout_receipt_selected_lineage_mismatch")
    selected_previous = receipt.request.previous_ref
    if expected_previous is not None and (
        selected_previous is None or _identity(selected_previous) != _identity(expected_previous)
    ):
        raise ValueError("rollout_selected_adjacent_edition_changed")
    previous = (
        _replay(store, selected_previous, trust, checked | {identifier}, verified=verified)
        if selected_previous is not None
        else None
    )
    projection = _project(
        store,
        receipt.request,
        trust,
        previous,
        verified_bases=verified.bases if verified is not None else None,
        preserve_v1_source_selection=legacy,
    )
    if (projection.contingent_cost_rule is not None) != (receipt.rule_version == _CONTINGENT_RULE):
        raise ValueError("rollout_receipt_rule_mismatch")
    if projection.model_dump(mode="json") != receipt.projection.model_dump(mode="json"):
        raise ValueError("rollout_projection_semantic_replay_mismatch")
    if verified is not None:
        verified.receipts[_identity(ref)] = receipt
    return receipt


def execute_rollout_evaluation(
    store: FileSystemCAS,
    request: RolloutEvaluationRequest,
    *,
    trust: RolloutEvaluationTrust,
) -> ArtifactRef:
    """Persist one local rollout comparison against a verified trajectory."""
    request = RolloutEvaluationRequest.model_validate(request)
    trust = RolloutEvaluationTrust.model_validate(trust)
    previous = (
        _replay(store, request.previous_ref, trust, frozenset())
        if request.previous_ref is not None
        else None
    )
    projection = _project(store, request, trust, previous)
    contingent = projection.contingent_cost_rule is not None
    return store.put_json(
        _Receipt(
            rule_version=_CONTINGENT_RULE if contingent else _RULE,
            request=request,
            projection=projection,
        ),
        PutOptions(
            kind=_KIND,
            media_type="application/json",
            producer=_CONTINGENT_PRODUCER if contingent else _PRODUCER,
            schema=_CONTINGENT_SCHEMA if contingent else _SCHEMA,
            inputs=_inputs(request),
        ),
        return_selected_profile=True,
    )


def read_rollout_evaluation(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    trust: RolloutEvaluationTrust,
) -> RolloutEvaluationRead:
    """Reopen and recompute every cost, sample, and status from selected inputs."""
    verified = _VerifiedReplay()
    receipt = _replay(
        store,
        ref,
        RolloutEvaluationTrust.model_validate(trust),
        frozenset(),
        verified=verified,
    )
    trajectory = verified.bases[_identity(receipt.request.trajectory_ref)].trajectory
    return _as_read(receipt, ref, trajectory.selected_id)


def read_rollout_revision_pair(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    previous_ref: ArtifactRef,
    trust: RolloutEvaluationTrust,
) -> tuple[RolloutEvaluationRead, RolloutEvaluationRead]:
    """Recompute an exact adjacent pair, returning the earlier result first.

    Reuse a freshly verified basis only within this operation and for the same
    exact trajectory view under its selected trust and cutoff. The rollout
    editions' own times, scopes and projections are checked separately.
    """
    verified = _VerifiedReplay()
    receipt = _replay(
        store,
        ref,
        RolloutEvaluationTrust.model_validate(trust),
        frozenset(),
        verified=verified,
        expected_previous=previous_ref,
    )
    earlier = verified.receipts[_identity(previous_ref)]
    earlier_trajectory = verified.bases[_identity(earlier.request.trajectory_ref)].trajectory
    trajectory = verified.bases[_identity(receipt.request.trajectory_ref)].trajectory
    return (
        _as_read(earlier, previous_ref, earlier_trajectory.selected_id),
        _as_read(receipt, ref, trajectory.selected_id),
    )


def _selection_criteria(
    receipt: _Receipt | _LegacyReceipt, trajectory_selected_id: str
) -> tuple[str, ...]:
    """Describe the existing downstream choice rule without promoting its candidates."""
    projection = receipt.projection
    source = next(
        (arm for arm in projection.arms if arm.strategy_id == trajectory_selected_id), None
    )
    if (
        isinstance(receipt, _LegacyReceipt)
        and not receipt.request.profile.evaluation_required_before_expansion
        and source is not None
        and source.program_ref is not None
        and source.route_status != "feasible"
        and projection.selected_strategy_id == trajectory_selected_id
    ):
        return ("v1_legacy_source_choice_preserved_without_feasibility_gate",)
    best = _minimum_cost_arms(projection.arms)
    if best:
        criteria = (
            "delivery_route_status_is_feasible",
            "study_identifiability_is_conditional",
            "minimum_cost_with_declared_delay_loss",
        )
        if len(best) == 1:
            return criteria
        if any(arm.strategy_id == trajectory_selected_id for arm in best):
            return (*criteria, "trajectory_choice_breaks_equal_cost_ties")
        return (
            *criteria,
            (
                "v1_legacy_identifier_tie_break"
                if isinstance(receipt, _LegacyReceipt)
                else "equal_cost_programs_require_selection_basis"
            ),
        )
    if receipt.request.profile.evaluation_required_before_expansion:
        return (
            "delivery_route_status_is_feasible",
            "study_identifiability_is_conditional",
            "expansion_requires_a_distinguishing_study",
        )
    if source is not None and source.program_ref is not None and source.route_status == "feasible":
        return (
            "delivery_route_status_is_feasible",
            "preserve_source_choice_without_qualifying_study",
        )
    return ("no_program_candidate_has_established_feasible_delivery",)


def _selection_exclusions(receipt: _Receipt | _LegacyReceipt) -> tuple[str, ...]:
    """Expose why every program candidate failed the consumer's selection rule."""
    reasons: list[str] = []
    for arm in receipt.projection.arms:
        if arm.program_ref is None:
            continue
        if arm.route_status != "feasible":
            reasons.extend(
                f"{arm.strategy_id}:delivery:{reason}"
                for reason in arm.limitations or (arm.route_status,)
            )
        if arm.study.identifiability_status != "conditional":
            reasons.extend(
                f"{arm.strategy_id}:study:{reason}"
                for reason in arm.study.reasons or (arm.study.identifiability_status,)
            )
    return tuple(reasons)


def _as_read(
    receipt: _Receipt | _LegacyReceipt, ref: ArtifactRef, trajectory_selected_id: str
) -> RolloutEvaluationRead:
    best = _minimum_cost_arms(receipt.projection.arms)
    return RolloutEvaluationRead(
        **receipt.projection.model_dump(mode="python"),
        result_ref=ref,
        request=receipt.request,
        trajectory_selected_strategy_id=trajectory_selected_id,
        source_rule_version=receipt.rule_version,
        equal_cost_strategy_ids=tuple(sorted(arm.strategy_id for arm in best))
        if len(best) > 1
        else (),
        selection_criteria=_selection_criteria(receipt, trajectory_selected_id),
        selection_exclusions=_selection_exclusions(receipt),
        authority_boundary=AuthorityBoundary(
            authoritative_for=["local_candidate_rollout_comparison"],
            may_not_use_for=[
                "empirical_causal_effect",
                "external_study_authorization",
                "external_policy_execution",
                "protected_action_authorization",
                "publication_authorization",
            ],
            source_authority="deterministic_producer",
            posture="shadow",
            rule_version_refs=[receipt.rule_version],
            evidence_kind="simulation",
            known_limits=[
                "Individual independence, exchangeability, outcome variance, and rivals "
                "are declared local study assumptions.",
                "MDE uses the normal two-sided 5%/80% approximation and is not measured power.",
                "No conducted study, external assignment, or returned causal effect is inferred.",
                "The dynamic incumbent is shared by every option; trajectory costs are "
                "commitments and declared waiting losses.",
                *(
                    ["Every arm includes settled obligations, including observation."]
                    if receipt.projection.contingent_cost_rule
                    else []
                ),
            ],
        ),
    )
