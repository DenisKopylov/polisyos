"""Read finite value tradeoffs against replayed search limits and signed preferences."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from fractions import Fraction
from itertools import combinations
from math import isfinite
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    DataTrust,
    ValueOuterSet,
    VariableRepresentationRef,
    VariableSemanticDefinitionRef,
)
from polisyos.foundry import (
    SOCIAL_WEIGHT_PROVENANCE_SCHEMA_VERSION,
    SocialWeightProvenance,
    assert_social_weight_provenance_usable_for_value_choice,
)
from polisyos.ir.kernel import TimeSemantics
from polisyos.pdc import AuthorityBoundary
from polisyos.runtime.quality.design_axes.value_choice_provenance import (
    LAYER2_S8_VALUE_CHOICE_RULE_VERSION,
    NormativeAuthorizationRecord,
    NormativeValueScheduleOwner,
    P20NormativeChoiceError,
    ParetoArchive,
    build_pareto_archive,
)
from polisyos.runtime.quality.world_model_record import load_world_model_record
from polisyos.scientist.policy_design import (
    MeasuredBoundReading,
    MeasuredDecisionResultRef,
    read_measured_decision,
)

if TYPE_CHECKING:
    from datetime import datetime

    from polisyos.core.artifacts import ArtifactStore, InputRef
    from polisyos.pdc import WorldModelRecord
    from polisyos.scientist.policy_design import (
        MeasuredDecisionFramingVerifier,
        MeasuredDecisionResult,
    )

VALUE_COMPARISON_VERSION = "policyos.normative_value_comparison.v1"
VALUE_COMPARISON_BASIS_KIND = "runtime_quality.normative_value_comparison_basis"

_Name = Annotated[str, Field(min_length=1)]
_Weight = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
_Availability = Literal["evaluated", "sample_only", "timeout", "unknown"]
_Direction = Literal["maximize", "minimize"]
_Interval = tuple[Fraction, Fraction]
_NumericBounds = tuple[_Interval, _Interval]
_AuthorityStatus = Literal["candidate_only", "authorized", "blocked"]
_OrderingStatus = Literal["unweighted", "conditional_selection", "incomparable", "limited"]


class _ValueComparisonModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ValueComparisonScenario(_ValueComparisonModel):
    """Declare one finite scenario and the exact compatible search result, if available."""

    scenario_id: _Name
    availability: _Availability
    decision_ref: MeasuredDecisionResultRef | None = None

    @model_validator(mode="after")
    def _require_evaluated_result(self) -> ValueComparisonScenario:
        if self.availability == "evaluated" and self.decision_ref is None:
            raise ValueError("value_comparison_evaluated_scenario_missing_result")
        if self.availability in {"timeout", "unknown"} and self.decision_ref is not None:
            raise ValueError("value_comparison_unavailable_scenario_cannot_supply_result")
        return self


class ValueComparisonBasis(_ValueComparisonModel):
    """Exact selected worlds, criteria and search decisions for one finite comparison."""

    ARTIFACT_KIND: ClassVar[str] = VALUE_COMPARISON_BASIS_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = VALUE_COMPARISON_BASIS_KIND
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = VALUE_COMPARISON_VERSION

    schema_version: Literal["policyos.normative_value_comparison.v1"] = VALUE_COMPARISON_VERSION
    case_id: _Name
    scope_ref: _Name
    world_model_ref: ArtifactRef
    measured_decision_ref: MeasuredDecisionResultRef
    criterion_ids: tuple[_Name, _Name]
    directions: tuple[_Direction, _Direction]
    scenarios: tuple[ValueComparisonScenario, ...] = ()

    @model_validator(mode="after")
    def _validate_domain(self) -> ValueComparisonBasis:
        if self.criterion_ids[0] == self.criterion_ids[1]:
            raise ValueError("value_comparison_distinct_criteria_required")
        ids = {row.scenario_id for row in self.scenarios}
        if "primary" in ids or len(ids) != len(self.scenarios):
            raise ValueError("value_comparison_scenario_identity_repeated")
        refs = [self.world_model_ref, self.measured_decision_ref]
        refs.extend(row.decision_ref for row in self.scenarios if row.decision_ref is not None)
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("value_comparison_exact_input_selector_required")
        decisions = [self.measured_decision_ref, *refs[2:]]
        if len({artifact_ref_identity_key(ref) for ref in decisions}) != len(decisions):
            raise ValueError("value_comparison_decision_repeated")
        return self


class ValueComparisonCriterion(_ValueComparisonModel):
    """Native measured coordinate with its definition, unit, population and window."""

    metric_id: _Name
    representation_ref: VariableRepresentationRef
    definition_revision: _Name
    population_ref: _Name
    denominator_ref: VariableSemanticDefinitionRef
    unit: _Name
    cohort_start: date
    cohort_end: date
    direction: _Direction


class AlternativeValueReading(_ValueComparisonModel):
    """One candidate's set bounds and independent mandatory-limit result."""

    alternative_id: _Name
    limit_status: Literal["compliant", "violated", "unknown"]
    blocking_scenarios: tuple[str, ...]
    limits: dict[str, tuple[MeasuredBoundReading, ...]]
    value_set: ValueOuterSet | None

    @field_validator("value_set", mode="before")
    @classmethod
    def _reopen_value_set(cls, value: object) -> object:
        if isinstance(value, Mapping):
            return ValueOuterSet.from_persisted_payload(value)
        return value


class PairwiseValueSensitivity(_ValueComparisonModel):
    """The roots of lower and upper signed score differences over the weight simplex."""

    left_alternative_id: _Name
    right_alternative_id: _Name
    lower_difference_switch_weight: _Weight | None
    upper_difference_switch_weight: _Weight | None
    difference_bounds_at_zero: tuple[float, float]
    difference_bounds_at_one: tuple[float, float]


class ValueComparisonNextObservation(_ValueComparisonModel):
    """Measure the unresolved group contrast and reapply the same decision rule."""

    left_alternative_id: _Name
    right_alternative_id: _Name
    criterion: ValueComparisonCriterion
    weighted_difference_bounds: tuple[float, float]
    left_wins_if_benefit_difference_above: float | None
    right_wins_if_benefit_difference_below: float | None


class ReadValuePreference(_ValueComparisonModel):
    """Independently verified scoped preference record with its exact signed source."""

    authorization_ref: _Name
    authorization: NormativeAuthorizationRecord
    schedule_ref: _Name
    preference_ref: ArtifactRef
    first_weight: _Weight
    second_weight: _Weight
    provenance: SocialWeightProvenance


class ValueComparison(_ValueComparisonModel):
    """A fresh conditional comparison with a separate authority disposition."""

    schema_version: Literal["policyos.normative_value_comparison.v1"] = VALUE_COMPARISON_VERSION
    authority_purpose: Literal["finite_selected_value_comparison"] = (
        "finite_selected_value_comparison"
    )
    may_not_use_for: tuple[str, ...] = (
        "legal_competence",
        "democratic_legitimacy",
        "claim_evidence",
        "empirical_effect_authority",
        "policy_optimality",
        "publication_authority",
    )
    basis_ref: ArtifactRef
    case_id: _Name
    scope_ref: _Name
    evaluated_at: AwareDatetime
    planning_time: TimeSemantics | None
    evidence_cutoff: AwareDatetime
    world_model_ref: ArtifactRef
    world_valid_time_scope: _Name
    world_transaction_time_scope: _Name
    criteria: tuple[ValueComparisonCriterion, ValueComparisonCriterion]
    alternatives: tuple[AlternativeValueReading, ...]
    admissible_alternative_ids: tuple[str, ...]
    frontier_alternative_ids: tuple[str, ...]
    scenario_weight: _Weight | None
    conditional_order_status: _OrderingStatus
    possible_preferred_alternative_ids: tuple[str, ...]
    sensitivity: tuple[PairwiseValueSensitivity, ...]
    next_observation: ValueComparisonNextObservation | None
    preference: ReadValuePreference | None
    authorization_status: _AuthorityStatus
    authorized_alternative_id: str | None
    limitations: tuple[str, ...]


def _comparison_inputs(basis: ValueComparisonBasis) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(basis.world_model_ref, role="world_model"),
        input_ref_from_artifact_ref(basis.measured_decision_ref, role="measured_decision"),
        *(
            input_ref_from_artifact_ref(row.decision_ref, role=f"scenario:{row.scenario_id}")
            for row in basis.scenarios
            if row.decision_ref is not None
        ),
    ]


def _load_comparison_decisions(
    store: ArtifactStore,
    basis: ValueComparisonBasis,
    verify_framing: MeasuredDecisionFramingVerifier | None,
) -> tuple[MeasuredDecisionResult, dict[str, MeasuredDecisionResult]]:
    primary = read_measured_decision(
        store, basis.measured_decision_ref, verify_framing=verify_framing
    )
    if primary.case_id != basis.case_id:
        raise ValueError("value_comparison_case_mismatch")
    selected = {row.alternative_id for row in primary.alternatives}
    worlds = {}
    for scenario in basis.scenarios:
        if scenario.decision_ref is None:
            continue
        alternate = read_measured_decision(
            store, scenario.decision_ref, verify_framing=verify_framing
        )
        if (
            alternate.case_id != primary.case_id
            or alternate.frame_ref != primary.frame_ref
            or alternate.selection.selected_framing != primary.selection.selected_framing
            or alternate.selection.planning_time != primary.selection.planning_time
            or alternate.selection.as_of != primary.selection.as_of
            or alternate.selection.rule_ref != primary.selection.rule_ref
            or alternate.measurement_definitions != primary.measurement_definitions
            or {row.alternative_id for row in alternate.alternatives} != selected
        ):
            raise ValueError("value_comparison_scenario_scope_mismatch")
        worlds[scenario.scenario_id] = alternate
    return primary, worlds


def _selected_criteria(
    decision: MeasuredDecisionResult, basis: ValueComparisonBasis
) -> tuple[ValueComparisonCriterion, ValueComparisonCriterion]:
    rows = []
    for metric_id, direction in zip(basis.criterion_ids, basis.directions, strict=True):
        definition = decision.measurement_definitions.get(metric_id)
        if definition is None:
            raise ValueError("value_comparison_criterion_missing_definition")
        rows.append(
            ValueComparisonCriterion(
                metric_id=metric_id,
                representation_ref=definition.representation_ref,
                definition_revision=definition.definition_revision,
                population_ref=definition.population_ref,
                denominator_ref=definition.denominator_ref,
                unit=definition.unit,
                cohort_start=definition.cohort_start,
                cohort_end=definition.cohort_end,
                direction=direction,
            )
        )
    left, right = rows
    if (
        left.unit != right.unit
        or left.cohort_start != right.cohort_start
        or left.cohort_end != right.cohort_end
        or left.population_ref == right.population_ref
    ):
        raise ValueError("value_comparison_incompatible_criteria")
    return left, right


def produce_value_comparison_basis(
    store: ArtifactStore,
    *,
    basis: ValueComparisonBasis,
    verify_framing: MeasuredDecisionFramingVerifier | None = None,
) -> ArtifactRef:
    """Validate and persist the full denominators used by the fresh comparison read."""

    primary, _ = _load_comparison_decisions(store, basis, verify_framing)
    _selected_criteria(primary, basis)
    load_world_model_record(store, basis.world_model_ref)
    return store.put_json(
        basis.model_dump(mode="json"),
        PutOptions(
            kind=VALUE_COMPARISON_BASIS_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=VALUE_COMPARISON_BASIS_KIND, version=VALUE_COMPARISON_VERSION),
            inputs=_comparison_inputs(basis),
        ),
        return_selected_profile=True,
    )


def _value_set(
    basis: ValueComparisonBasis,
    world: WorldModelRecord,
    values: _NumericBounds,
    *,
    complete: bool,
) -> ValueOuterSet:
    trust_cap = 1.0 if complete else 0.0
    return ValueOuterSet.interval_box(
        coordinates=basis.criterion_ids,
        lower=(float(values[0][0]), float(values[1][0])),
        upper=(float(values[0][1]), float(values[1][1])),
        identification_mode=(
            "point" if complete and all(lower == upper for lower, upper in values) else "partial"
        ),
        assumptions=("bounds_cover_evaluated_selected_scenarios",),
        assumption_status="declared",
        calibration_scope={
            "comparison_scope": basis.scope_ref,
            "world_population": world.population_scope,
            "coverage": "complete_finite_selection" if complete else "partial_selection",
        },
        data_trust=DataTrust(
            tier="selected_measured_decision_replay",
            trust_cap=trust_cap,
            trust_multiplier=trust_cap,
            authority_ref=str(basis.measured_decision_ref.artifact_id),
        ),
        world_model_record_ref=str(basis.world_model_ref.artifact_id),
        epoch=world.content_hash,
        representation_status="certified" if complete else "search_only",
    )


def _alternatives(
    basis: ValueComparisonBasis,
    world: WorldModelRecord,
    primary: MeasuredDecisionResult,
    scenarios: dict[str, MeasuredDecisionResult],
) -> tuple[tuple[AlternativeValueReading, ...], dict[str, _NumericBounds]]:
    scenario_values = {
        key: {row.alternative_id: row for row in result.alternatives}
        for key, result in scenarios.items()
    }
    output = []
    eligible = {}
    for row in primary.alternatives:
        alternative = row.alternative_id
        inputs = [("primary", row)]
        inputs.extend(
            (scenario_id, rows[alternative]) for scenario_id, rows in scenario_values.items()
        )
        blockers = [key for key, result in inputs if result.constraint_status == "violated"]
        unavailable = [
            item.scenario_id for item in basis.scenarios if item.availability != "evaluated"
        ]
        unknown = [key for key, result in inputs if result.constraint_status == "unknown"]
        samples = [
            tuple(Fraction(result.measurements[metric]) for metric in basis.criterion_ids)
            for _, result in inputs
            if all(metric in result.measurements for metric in basis.criterion_ids)
        ]
        status: Literal["compliant", "violated", "unknown"]
        if blockers:
            status = "violated"
        elif unavailable or unknown:
            status = "unknown"
        else:
            status = "compliant"
        complete = not unavailable and len(samples) == len(inputs)
        outer_set = None
        if samples:
            first, second = zip(*samples, strict=True)
            bounds = ((min(first), max(first)), (min(second), max(second)))
            outer_set = _value_set(basis, world, bounds, complete=complete)
            if status == "compliant" and complete:
                eligible[alternative] = bounds
        output.append(
            AlternativeValueReading(
                alternative_id=alternative,
                limit_status=status,
                blocking_scenarios=tuple(dict.fromkeys((*blockers, *unknown, *unavailable))),
                limits={key: result.bounds for key, result in inputs},
                value_set=outer_set,
            )
        )
    return tuple(output), eligible


def _benefit(bounds: _NumericBounds, directions: tuple[_Direction, _Direction]) -> _NumericBounds:
    first, second = (
        (lower, upper) if direction == "maximize" else (-upper, -lower)
        for (lower, upper), direction in zip(bounds, directions, strict=True)
    )
    return first, second


def _dominates(left: _NumericBounds, right: _NumericBounds) -> bool:
    left_lower = [bound[0] for bound in left]
    right_upper = [bound[1] for bound in right]
    return all(lo >= hi for lo, hi in zip(left_lower, right_upper, strict=True)) and any(
        lo > hi for lo, hi in zip(left_lower, right_upper, strict=True)
    )


def _pairwise_sensitivity(
    frontier: dict[str, _NumericBounds],
) -> tuple[PairwiseValueSensitivity, ...]:
    def crossing(at_zero: Fraction, at_one: Fraction) -> float | None:
        if at_zero == at_one or at_zero * at_one > 0:
            return None
        return float(at_zero / (at_zero - at_one))

    results = []
    for (left_id, left), (right_id, right) in combinations(frontier.items(), 2):
        first_lower, first_upper = left[0][0] - right[0][1], left[0][1] - right[0][0]
        second_lower, second_upper = left[1][0] - right[1][1], left[1][1] - right[1][0]
        results.append(
            PairwiseValueSensitivity(
                left_alternative_id=left_id,
                right_alternative_id=right_id,
                lower_difference_switch_weight=crossing(second_lower, first_lower),
                upper_difference_switch_weight=crossing(second_upper, first_upper),
                difference_bounds_at_zero=(float(second_lower), float(second_upper)),
                difference_bounds_at_one=(float(first_lower), float(first_upper)),
            )
        )
    return tuple(results)


def _weighted_scores(frontier: dict[str, _NumericBounds], weight: Fraction) -> dict[str, _Interval]:
    return {
        alternative: (
            weight * first[0] + (1 - weight) * second[0],
            weight * first[1] + (1 - weight) * second[1],
        )
        for alternative, (first, second) in frontier.items()
    }


def _conditional_selection(scores: dict[str, _Interval]) -> tuple[str, ...]:
    if not scores:
        return ()
    best_lower = max(lower for lower, _ in scores.values())
    return tuple(candidate for candidate, (_, upper) in scores.items() if upper >= best_lower)


def _next_observation(
    criteria: tuple[ValueComparisonCriterion, ValueComparisonCriterion],
    frontier: dict[str, _NumericBounds],
    possible: tuple[str, ...],
    scores: dict[str, _Interval],
    weight: Fraction | None,
) -> ValueComparisonNextObservation | None:
    if weight is None or len(possible) < 2:
        return None
    left, right = possible[:2]
    differences = [
        (left_lo - right_hi, left_hi - right_lo)
        for (left_lo, left_hi), (right_lo, right_hi) in zip(
            frontier[left], frontier[right], strict=True
        )
    ]
    weights = (weight, 1 - weight)
    indices = sorted(
        range(2),
        key=lambda index: weights[index] * (differences[index][1] - differences[index][0]),
        reverse=True,
    )
    for index in indices:
        share = weights[index]
        lower, upper = differences[index]
        if share == 0 or lower == upper:
            continue
        other_lower, other_upper = differences[1 - index]
        left_threshold = -(1 - share) * other_lower / share
        right_threshold = -(1 - share) * other_upper / share
        left_separates = lower <= left_threshold < upper
        right_separates = lower < right_threshold <= upper
        if left_separates or right_separates:
            return ValueComparisonNextObservation(
                left_alternative_id=left,
                right_alternative_id=right,
                criterion=criteria[index],
                weighted_difference_bounds=(
                    float(scores[left][0] - scores[right][1]),
                    float(scores[left][1] - scores[right][0]),
                ),
                left_wins_if_benefit_difference_above=(
                    float(left_threshold) if left_separates else None
                ),
                right_wins_if_benefit_difference_below=(
                    float(right_threshold) if right_separates else None
                ),
            )
    return None


def _read_preference(
    store: ArtifactStore,
    owner: NormativeValueScheduleOwner,
    *,
    basis: ValueComparisonBasis,
    basis_ref: ArtifactRef,
    authorization_ref: str,
    evaluated_at: datetime,
    criteria: tuple[ValueComparisonCriterion, ValueComparisonCriterion],
    frontier: tuple[str, ...],
    world: WorldModelRecord,
) -> ReadValuePreference:
    authorization, schedule, archive = owner.read_signed_comparison_preference(
        authorization_ref,
        expected_store=store,
        case_id=basis.case_id,
        scope_ref=basis.scope_ref,
        evaluated_at=evaluated_at,
    )
    if (
        archive.frontier_refs != [comparison_artifact_selector(basis_ref)]
        or tuple(archive.nondominated_alternative_ids) != frontier
        or tuple(archive.objective_refs) != basis.criterion_ids
        or len(schedule.social_weight_provenance_refs) != 1
    ):
        raise ValueError("value_comparison_signed_basis_mismatch")
    source_id, separator, source_profile = schedule.social_weight_provenance_refs[0].partition("@")
    if not separator:
        raise ValueError("value_comparison_exact_weight_selector_required")
    ref = ArtifactRef(
        artifact_id=ArtifactID(source_id),
        kind="foundry.social_weight_provenance",
        media_type="application/json",
        manifest_profile_sha256=source_profile,
    )
    source_manifest = store.get_manifest(ref)
    if (
        source_manifest.kind != "foundry.social_weight_provenance"
        or source_manifest.artifact_schema is None
        or source_manifest.artifact_schema.name != "polisyos.foundry.welfare.SocialWeightProvenance"
        or source_manifest.artifact_schema.version != SOCIAL_WEIGHT_PROVENANCE_SCHEMA_VERSION
        or not store.verify(ref).ok
    ):
        raise ValueError("value_comparison_weight_artifact_invalid")
    payload = load_core_json_artifact(store, ref)
    provenance = assert_social_weight_provenance_usable_for_value_choice(payload)
    if any(type(group["weight"]) not in (int, float) for group in payload["affected_groups"]):
        raise ValueError("value_comparison_weight_not_numeric")
    if (
        provenance.source_class not in {"governance_decision", "participatory_process"}
        or provenance.review_status not in {"approved", "reviewed", "contested"}
        or not provenance.review_refs
        or "social_weight_provenance" not in provenance.authoritative_for
        or provenance.mandate.mandate_ref != authorization.mandate_ref
        or provenance.mandate.authority_scope != basis.scope_ref
        or provenance.mandate.jurisdiction != world.region_or_jurisdiction
        or authorization.authorizer_identity
        not in {actor.actor_id for actor in provenance.chosen_by}
        or provenance.valid_from is None
        or provenance.valid_until is None
        or provenance.mandate.expires_at is None
        or not (
            provenance.chosen_at
            <= provenance.valid_from
            <= evaluated_at
            < min(provenance.valid_until, provenance.mandate.expires_at)
        )
    ):
        raise ValueError("value_comparison_weight_provenance_out_of_scope")
    weights = {group.group_id: group.weight for group in provenance.affected_groups}
    expected_groups = tuple(criterion.population_ref for criterion in criteria)
    if len(provenance.affected_groups) != len(expected_groups) or set(weights) != set(
        expected_groups
    ):
        raise ValueError("value_comparison_weight_groups_mismatch")
    first, second = (weights[group] for group in expected_groups)
    if (
        first is None
        or second is None
        or not all(isfinite(weight) and 0 <= weight <= 1 for weight in (first, second))
        or Fraction(str(first)) + Fraction(str(second)) != 1
    ):
        raise ValueError("value_comparison_weight_out_of_domain")
    return ReadValuePreference(
        authorization_ref=authorization_ref,
        authorization=authorization,
        schedule_ref=authorization.source_schedule_ref,
        preference_ref=ref,
        first_weight=first,
        second_weight=second,
        provenance=provenance,
    )


def comparison_artifact_selector(ref: ArtifactRef) -> str:
    """Encode a selected manifest view for the native signed S8 string-reference ABI."""

    if ref.manifest_profile_sha256 is None:
        raise ValueError("value_comparison_exact_selector_required")
    return f"{ref.artifact_id}@{ref.manifest_profile_sha256}"


def build_value_comparison_archive(
    store: ArtifactStore,
    *,
    owner: NormativeValueScheduleOwner,
    basis_ref: ArtifactRef,
    case_id: str,
    scope_ref: str,
    evaluated_at: datetime,
    verify_framing: MeasuredDecisionFramingVerifier | None = None,
) -> ParetoArchive:
    """Build an unranked S8 archive ready for independent scoped approval."""

    comparison = read_value_comparison(
        store,
        owner=owner,
        basis_ref=basis_ref,
        case_id=case_id,
        scope_ref=scope_ref,
        evaluated_at=evaluated_at,
        verify_framing=verify_framing,
    )
    return build_pareto_archive(
        archive_id=f"value-comparison:{str(basis_ref.artifact_id)[7:29]}",
        archive_ref=comparison_artifact_selector(basis_ref),
        case_id=case_id,
        ranking_mode="unranked_frontier_only",
        archive_status=comparison.conditional_order_status,
        frontier_refs=(comparison_artifact_selector(basis_ref),),
        nondominated_alternative_ids=comparison.frontier_alternative_ids,
        objective_refs=tuple(item.metric_id for item in comparison.criteria),
        authority_boundary=AuthorityBoundary(
            authoritative_for=["finite_selected_value_comparison"],
            may_not_use_for=list(comparison.may_not_use_for),
            source_authority="deterministic_producer",
            posture="advisory",
            rule_version_refs=[LAYER2_S8_VALUE_CHOICE_RULE_VERSION],
        ),
        rule_version_ref=LAYER2_S8_VALUE_CHOICE_RULE_VERSION,
    )


def read_value_comparison(
    store: ArtifactStore,
    *,
    owner: NormativeValueScheduleOwner,
    basis_ref: ArtifactRef,
    case_id: str,
    scope_ref: str,
    evaluated_at: datetime,
    scenario_weight: float | None = None,
    authorization_ref: str | None = None,
    verify_framing: MeasuredDecisionFramingVerifier | None = None,
) -> ValueComparison:
    """Reopen the finite comparison and only rank within the current signed permission."""

    if evaluated_at.utcoffset() is None:
        raise ValueError("value_comparison_aware_reader_time_required")
    if scenario_weight is not None and (
        type(scenario_weight) not in (int, float) or not 0 <= scenario_weight <= 1
    ):
        raise ValueError("value_comparison_weight_out_of_domain")
    if basis_ref.manifest_profile_sha256 is None:
        raise ValueError("value_comparison_exact_basis_selector_required")
    basis = validate_core_model_json_artifact(ValueComparisonBasis, store, basis_ref)
    if basis.case_id != case_id or basis.scope_ref != scope_ref:
        raise ValueError("value_comparison_reader_scope_mismatch")
    if store.get_manifest(basis_ref).inputs != _comparison_inputs(basis):
        raise ValueError("value_comparison_basis_lineage_mismatch")
    world = load_world_model_record(store, basis.world_model_ref)
    primary, scenarios = _load_comparison_decisions(store, basis, verify_framing)
    criteria = _selected_criteria(primary, basis)
    readings, bounds = _alternatives(basis, world, primary, scenarios)
    admissible = tuple(row.alternative_id for row in readings if row.limit_status == "compliant")
    benefits = {
        alternative: _benefit(bounds[alternative], basis.directions)
        for alternative in sorted(bounds)
    }
    frontier = {
        alternative: value
        for alternative, value in benefits.items()
        if not any(
            challenger != alternative and _dominates(other, value)
            for challenger, other in benefits.items()
        )
    }
    limitations = [
        f"scenario:{scenario.scenario_id}:{scenario.availability}"
        for scenario in basis.scenarios
        if scenario.availability != "evaluated"
    ]
    for row in readings:
        if row.limit_status == "unknown" or (
            row.limit_status == "compliant" and row.alternative_id not in benefits
        ):
            limitations.append(f"alternative:{row.alternative_id}:missing_comparable_basis")
    limited = bool(limitations) or not frontier
    preference = None
    authority_status: _AuthorityStatus = "candidate_only"
    if authorization_ref is not None:
        authority_status = "blocked"
        try:
            preference = _read_preference(
                store,
                owner,
                basis=basis,
                basis_ref=basis_ref,
                authorization_ref=authorization_ref,
                evaluated_at=evaluated_at,
                criteria=criteria,
                frontier=tuple(frontier),
                world=world,
            )
        except P20NormativeChoiceError as exc:
            limitations.append(str(exc))
        except (ValueError, TypeError, KeyError, FileNotFoundError):
            limitations.append("value_comparison_weight_provenance_unverified")
    weight = None if scenario_weight is None else Fraction(str(scenario_weight))
    selected_weight = None if preference is None else Fraction(str(preference.first_weight))
    if weight is None:
        weight = selected_weight
    scores = {} if weight is None else _weighted_scores(frontier, weight)
    possible = tuple(frontier) if weight is None else _conditional_selection(scores)
    status: _OrderingStatus
    if limited:
        status = "limited"
    elif weight is None:
        status = "unweighted"
    elif len(possible) == 1:
        status = "conditional_selection"
    else:
        status = "incomparable"
    authorized_alternative = None
    if preference is not None:
        if (
            preference.authorization.status == "contested"
            or preference.provenance.review_status == "contested"
        ):
            limitations.append("value_comparison_preference_contested")
        elif weight != selected_weight:
            limitations.append("value_comparison_candidate_weight_differs_from_authorization")
        elif status != "conditional_selection":
            limitations.append("value_comparison_robust_order_unestablished")
        elif possible != (preference.authorization.selected_alternative_id,):
            limitations.append("value_comparison_signed_selection_disagrees_with_calculation")
        else:
            authority_status = "authorized"
            authorized_alternative = possible[0]
    return ValueComparison(
        basis_ref=basis_ref,
        case_id=case_id,
        scope_ref=scope_ref,
        evaluated_at=evaluated_at,
        planning_time=primary.selection.planning_time,
        evidence_cutoff=primary.selection.as_of,
        world_model_ref=basis.world_model_ref,
        world_valid_time_scope=world.valid_time_scope,
        world_transaction_time_scope=world.tx_time_scope,
        criteria=criteria,
        alternatives=readings,
        admissible_alternative_ids=admissible,
        frontier_alternative_ids=tuple(frontier),
        scenario_weight=float(weight) if weight is not None else None,
        conditional_order_status=status,
        possible_preferred_alternative_ids=possible,
        sensitivity=_pairwise_sensitivity(frontier),
        next_observation=_next_observation(criteria, frontier, possible, scores, weight),
        preference=preference,
        authorization_status=authority_status,
        authorized_alternative_id=authorized_alternative,
        limitations=tuple(limitations),
    )
