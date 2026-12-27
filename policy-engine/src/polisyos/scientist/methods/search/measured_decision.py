"""Bounded policy search over selected, replayable measurements."""

from __future__ import annotations

import operator
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    SelectedArtifactRef,
    VariableRepresentationRef,
    VariableSemanticDefinitionRef,
    WindowedRateDefinition,
    load_variable_representation,
)
from polisyos.ir.governance import (
    ConstraintSpec,
    ConstraintType,
    ObjectiveSpec,
    StakeholderSpec,
)
from polisyos.ir.kernel import RateValue, TimeSemantics
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.scientist.methods.backtesting.windowed_measurement import (
    WindowedRateObservationRef,
    read_windowed_cohort_members,
    read_windowed_rate,
)
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    ObjectiveScoreStatus,
    OptimizationDirection,
    RawMetricObjective,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import ArtifactStore, InputRef
    from polisyos.ir.governance import ProblemFrame

_RULE = "scientist.measured_candidate_search.v1"
_RULE_KIND = "scientist.measured_decision_rule"
_RESULT_KIND = "scientist.measured_decision_result"
_REVISION_KIND = "scientist.measured_decision_revision"
_PRODUCER = ProducerInfo(component=__name__, version=_RULE)
_COMPARATORS = {
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
    ">=": operator.ge,
    ">": operator.gt,
}
_Nonempty = Annotated[str, Field(min_length=1)]
type _BoundStatus = Literal["compliant", "violated", "unknown"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MeasuredDecisionRuleRef(SelectedArtifactRef):
    """Exact manifest view of the controlling local rule."""

    kind: Literal["scientist.measured_decision_rule"] = _RULE_KIND
    media_type: Literal["application/json"] = "application/json"


class MeasuredDecisionResultRef(SelectedArtifactRef):
    """Exact manifest view of one measured search result."""

    kind: Literal["scientist.measured_decision_result"] = _RESULT_KIND
    media_type: Literal["application/json"] = "application/json"


class MeasuredDecisionRevisionRef(SelectedArtifactRef):
    """Exact manifest view of a candidate-only observation comparison."""

    kind: Literal["scientist.measured_decision_revision"] = _REVISION_KIND
    media_type: Literal["application/json"] = "application/json"


class MeasuredDecisionRule(_Record):
    """Locally selected rule and its non-compensable group or legal constraints."""

    ARTIFACT_KIND: ClassVar[str] = _RULE_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.MeasuredDecisionRule"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    case_id: _Nonempty
    revision: _Nonempty
    rule_owner: _Nonempty
    source_ref: SelectedArtifactRef
    constraints: tuple[ConstraintSpec, ...] = Field(min_length=1)
    measurement_definitions: dict[_Nonempty, VariableRepresentationRef]
    protected_groups: dict[str, str] = Field(default_factory=dict)
    authority_purpose: Literal["local_scenario_constraint"] = "local_scenario_constraint"

    @model_validator(mode="after")
    def _validate_hard_rule(self) -> Self:
        ids = {item.constraint_id for item in self.constraints}
        if (
            len(ids) != len(self.constraints)
            or not self.protected_groups.keys() <= ids
            or any(
                item.constraint_type != ConstraintType.HARD
                or item.slot_id is None
                or item.operator is None
                or item.slot_id not in self.measurement_definitions
                or _threshold(item) is None
                for item in self.constraints
            )
        ):
            raise ValueError("measured_decision_invalid_hard_rule")
        return self


class MeasuredDecisionFramingSource(_Record):
    """Coordinates for the Runtime owner's authenticated chosen-framing read."""

    selection_ref: SelectedArtifactRef
    tenant_id: _Nonempty
    cell_id: _Nonempty
    job_id: _Nonempty
    run_id: _Nonempty


class MeasuredDecisionSelection(_Record):
    """Bind the native problem frame, candidate alternatives, and measurement horizons."""

    frame_ref: SelectedArtifactRef
    selected_framing: MeasuredDecisionFramingSource | None = None
    planning_time: TimeSemantics | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    rule_ref: MeasuredDecisionRuleRef | None = None
    measurement_definitions: dict[_Nonempty, VariableRepresentationRef] = Field(min_length=1)
    measurement_groups: dict[_Nonempty, _Nonempty] = Field(default_factory=dict)
    cohort_start: date
    cohort_end: date
    as_of: AwareDatetime
    alternatives: dict[_Nonempty, dict[_Nonempty, WindowedRateObservationRef]] = Field(min_length=2)
    conditional_assumptions: dict[_Nonempty, _Nonempty] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_scope(self) -> Self:
        if (
            self.cohort_start >= self.cohort_end
            or not self.measurement_groups.keys() <= self.measurement_definitions.keys()
        ):
            raise ValueError("measured_decision_invalid_scope")
        return self

    def lineage_inputs(self) -> list[InputRef]:
        """Return the complete, exact denominator for replay."""
        inputs = [input_ref_from_artifact_ref(self.frame_ref, role="problem_frame")]
        if self.selected_framing is not None:
            inputs.append(
                input_ref_from_artifact_ref(
                    self.selected_framing.selection_ref,
                    role="runtime_selected_framing",
                )
            )
        if self.rule_ref is not None:
            inputs.append(input_ref_from_artifact_ref(self.rule_ref, role="controlling_rule"))
        inputs.extend(
            input_ref_from_artifact_ref(ref, role=f"metric.{metric}")
            for metric, ref in sorted(self.measurement_definitions.items())
        )
        inputs.extend(
            input_ref_from_artifact_ref(ref, role=f"alternative.{index}.metric.{metric}")
            for index, measurements in enumerate(
                values for _, values in sorted(self.alternatives.items())
            )
            for metric, ref in sorted(measurements.items())
        )
        return inputs


type MeasuredDecisionFramingVerifier = Callable[[MeasuredDecisionSelection, ProblemFrame], None]


class MeasuredDefinitionReading(_Record):
    """Exact measurement definition and evaluated cohort coordinates."""

    representation_ref: VariableRepresentationRef
    definition_revision: str
    population_ref: str
    unit: str
    numerator_ref: VariableSemanticDefinitionRef
    denominator_ref: VariableSemanticDefinitionRef
    window: WindowedRateDefinition
    cohort_start: date
    cohort_end: date
    stakeholder_id: str | None = None


class MeasuredBoundReading(_Record):
    """Outcome of one attached non-compensable constraint."""

    constraint_id: str
    measurement_id: str | None
    operator: str | None
    status: _BoundStatus
    reason: str
    measured: Decimal | None = None
    threshold: Decimal | None = None


class MeasuredAlternativeResult(_Record):
    """Qualified values and feasibility evidence for one alternative."""

    alternative_id: str
    measurements: dict[str, Decimal]
    measurement_limitations: dict[str, str]
    bounds: tuple[MeasuredBoundReading, ...]
    constraint_status: _BoundStatus
    objective_score: Decimal | None = None
    preferred_targets_satisfied: dict[str, bool | None]


class MeasuredDecisionResult(_Record):
    """Recomputed candidate search and the limits of its conditional results."""

    ARTIFACT_KIND: ClassVar[str] = _RESULT_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.MeasuredDecisionResult"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    rule_version: Literal["scientist.measured_candidate_search.v1"] = _RULE
    case_id: str
    frame_ref: SelectedArtifactRef
    selection: MeasuredDecisionSelection
    controlling_rule: MeasuredDecisionRule | None
    objectives: tuple[ObjectiveSpec, ...]
    stakeholders: tuple[StakeholderSpec, ...]
    measurement_definitions: dict[str, MeasuredDefinitionReading]
    alternatives: tuple[MeasuredAlternativeResult, ...]
    admissible_alternative_ids: tuple[str, ...]
    conditional_alternative_ids: tuple[str, ...]
    best_admissible_alternative_ids: tuple[str, ...]
    authority_purpose: Literal["candidate_policy_search"] = "candidate_policy_search"


class MeasuredDecisionReadback(MeasuredDecisionResult):
    """User result with the exact persisted decision address for later consumers."""

    result_ref: MeasuredDecisionResultRef


class MeasuredDecisionRevision(_Record):
    """A fixed-horizon replay that changes one selected measured observation."""

    ARTIFACT_KIND: ClassVar[str] = _REVISION_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.MeasuredDecisionRevision"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    predecessor_ref: MeasuredDecisionResultRef
    previous_observation_ref: WindowedRateObservationRef
    replacement_observation_ref: WindowedRateObservationRef
    revised_result_ref: MeasuredDecisionResultRef
    alternative_id: _Nonempty
    metric_id: _Nonempty
    choice_changed: bool
    comparison_basis: Literal["same_selected_definition_cohort_and_as_of"] = (
        "same_selected_definition_cohort_and_as_of"
    )
    authority_purpose: Literal["candidate_comparison_only"] = "candidate_comparison_only"
    limitations: tuple[
        Literal["source_temporal_order_not_established"],
        Literal["source_independence_not_established"],
        Literal["population_applicability_not_established"],
        Literal["publication_authority_not_established"],
    ]


class MeasuredDecisionRevisionReadback(_Record):
    """Reopened old and revised selections plus their recomputed choice delta."""

    revision: MeasuredDecisionRevision
    previous: MeasuredDecisionReadback
    revised: MeasuredDecisionReadback
    choice_changed: bool


def _threshold(constraint: ConstraintSpec) -> Decimal | None:
    value = constraint.value
    if isinstance(value, RateValue):
        return value.as_ratio()
    if isinstance(value, (Decimal, str)) or type(value) is int:
        try:
            threshold = Decimal(value)
        except InvalidOperation:
            return None
        return threshold if threshold.is_finite() else None
    return None


def _rule_conditions(
    constraints: tuple[ConstraintSpec, ...] | list[ConstraintSpec],
) -> dict[str, dict[str, object]]:
    return {item.constraint_id: item.model_dump(mode="json") for item in constraints}


def _rule_inputs(rule: MeasuredDecisionRule) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(rule.source_ref, role="local_rule_source"),
        *(
            input_ref_from_artifact_ref(ref, role=f"condition_measure.{metric}")
            for metric, ref in sorted(rule.measurement_definitions.items())
        ),
    ]


def _verify_rule_source(store: ArtifactStore, rule: MeasuredDecisionRule) -> None:
    source = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        rule.source_ref,
    ).problem_frame
    if (
        source.problem_id != rule.case_id
        or _rule_conditions(source.hard_constraints) != _rule_conditions(rule.constraints)
        or not set(rule.protected_groups.values())
        <= {item.stakeholder_id for item in source.stakeholders}
    ):
        raise ValueError("measured_decision_rule_source_condition_mismatch")


def _verify_owner(store: ArtifactStore, ref: SelectedArtifactRef, inputs: list[InputRef]) -> None:
    manifest = store.get_manifest(ref)
    if manifest.producer != _PRODUCER or manifest.inputs != inputs:
        raise ValueError("measured_decision_exact_owner_or_lineage_mismatch")


def persist_measured_decision_rule(
    store: ArtifactStore, rule: MeasuredDecisionRule
) -> MeasuredDecisionRuleRef:
    """Preserve the controlling local rule separately from the user's objective choices."""
    _verify_rule_source(store, rule)
    return MeasuredDecisionRuleRef.model_validate(
        store.put_json(
            rule,
            PutOptions(
                kind=rule.ARTIFACT_KIND,
                media_type=rule.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=rule.ARTIFACT_SCHEMA_NAME, version="1.0"),
                producer=_PRODUCER,
                inputs=_rule_inputs(rule),
            ),
            return_selected_profile=True,
        ).model_dump()
    )


def _read_rule(
    store: ArtifactStore, selection: MeasuredDecisionSelection
) -> MeasuredDecisionRule | None:
    ref = selection.rule_ref
    if ref is None:
        return None
    rule = validate_core_model_json_artifact(MeasuredDecisionRule, store, ref)
    _verify_owner(store, ref, _rule_inputs(rule))
    _verify_rule_source(store, rule)
    return rule


def _read_definitions(
    store: ArtifactStore,
    selection: MeasuredDecisionSelection,
    frame: ProblemFrame,
) -> dict[str, MeasuredDefinitionReading]:
    definitions = {}
    stakeholder_ids = {item.stakeholder_id for item in frame.stakeholders}
    for metric, ref in selection.measurement_definitions.items():
        representation = load_variable_representation(store, ref)
        group = selection.measurement_groups.get(metric)
        if (
            representation.windowed_rate is None
            or representation.unit_id is None
            or representation.population_ref is None
            or representation.numerator_ref is None
            or representation.denominator_ref is None
            or (group is not None and group not in stakeholder_ids)
        ):
            raise ValueError("measured_decision_definition_scope_unavailable")
        definitions[metric] = MeasuredDefinitionReading(
            representation_ref=ref,
            definition_revision=representation.revision,
            population_ref=representation.population_ref,
            unit=representation.unit_id,
            numerator_ref=representation.numerator_ref,
            denominator_ref=representation.denominator_ref,
            window=representation.windowed_rate,
            stakeholder_id=group,
            cohort_start=selection.cohort_start,
            cohort_end=selection.cohort_end,
        )
    return definitions


def _read_measurements(
    store: ArtifactStore,
    selection: MeasuredDecisionSelection,
    refs: dict[str, WindowedRateObservationRef],
) -> tuple[dict[str, Decimal], dict[str, str]]:
    measurements: dict[str, Decimal] = {}
    limitations: dict[str, str] = {}
    for metric, expected in selection.measurement_definitions.items():
        if metric not in refs:
            limitations[metric] = "measurement_missing"
            continue
        observation = read_windowed_rate(store, refs[metric])
        source = observation.selection
        if (
            source.representation_ref != expected
            or source.cohort_start != selection.cohort_start
            or source.cohort_end != selection.cohort_end
            or source.as_of != selection.as_of
        ):
            limitations[metric] = "measurement_definition_or_horizon_changed"
        elif observation.rate is None:
            limitations[metric] = f"measurement_{observation.status}"
        else:
            measurements[metric] = observation.rate
    return measurements, limitations


def check_measured_hard_bound(
    required: ConstraintSpec,
    attached: ConstraintSpec | None,
    measurements: dict[str, Decimal],
    *,
    group_matches: bool,
) -> MeasuredBoundReading:
    """Evaluate an attached hard bound against a same-scope exact measurement."""
    value = measurements.get(required.slot_id or "")
    threshold = _threshold(required)
    status: _BoundStatus = "unknown"
    if (
        attached is None
        or attached.model_dump(mode="json") != required.model_dump(mode="json")
        or not group_matches
    ):
        reason = "obligatory_condition_unattached_or_scope_mismatched"
    elif value is None or not value.is_finite() or threshold is None or required.operator is None:
        reason = "constraint_measurement_unavailable"
    elif _COMPARATORS[required.operator](value, threshold):
        status, reason = "compliant", "bound_satisfied"
    else:
        status, reason = "violated", "bound_violated"
    return MeasuredBoundReading(
        constraint_id=required.constraint_id,
        measurement_id=required.slot_id,
        operator=required.operator,
        status=status,
        reason=reason,
        measured=value,
        threshold=threshold,
    )


def _search(
    store: ArtifactStore,
    selection: MeasuredDecisionSelection,
    verify_framing: MeasuredDecisionFramingVerifier | None,
) -> MeasuredDecisionResult:
    frame = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        selection.frame_ref,
    ).problem_frame
    if selection.selected_framing is not None:
        if verify_framing is None:
            raise ValueError("measured_decision_framing_authority_unavailable")
        verify_framing(selection, frame)
    rule = _read_rule(store, selection)
    if rule is not None and rule.case_id != frame.problem_id:
        raise ValueError("measured_decision_rule_case_mismatch")
    definitions = _read_definitions(store, selection, frame)
    if not frame.objectives or any(
        item.metric_id not in definitions or item.direction.value == "maintain_range"
        for item in frame.objectives
    ):
        raise ValueError("measured_decision_objective_definition_unavailable")
    objective = CompositeObjective(
        [
            RawMetricObjective(
                item.metric_id,
                direction=OptimizationDirection(item.direction.value),
                expected_unit=definitions[item.metric_id].unit,
                weight=float(item.weight),
                threshold=float(item.target) if item.target is not None else None,
            )
            for item in frame.objectives
        ]
    )
    attached = {item.constraint_id: item for item in frame.hard_constraints}
    required = dict(attached)
    if rule is not None:
        required.update({item.constraint_id: item for item in rule.constraints})
    group_bindings = rule.protected_groups if rule is not None else {}
    rule_definitions = rule.measurement_definitions if rule is not None else {}
    rows = []
    for alternative, refs in sorted(selection.alternatives.items()):
        measurements, limitations = _read_measurements(store, selection, refs)
        bounds = tuple(
            check_measured_hard_bound(
                required[key],
                attached.get(key),
                measurements,
                group_matches=(
                    key not in group_bindings
                    or selection.measurement_groups.get(required[key].slot_id or "")
                    == group_bindings[key]
                )
                and (
                    (metric := required[key].slot_id or "") not in rule_definitions
                    or selection.measurement_definitions.get(metric) == rule_definitions[metric]
                ),
            )
            for key in sorted(required)
        )
        statuses = {bound.status for bound in bounds}
        if "violated" in statuses:
            status: _BoundStatus = "violated"
        elif rule is None or "unknown" in statuses:
            status = "unknown"
        else:
            status = "compliant"
        assessment = objective.evaluate(
            {
                **{key: float(value) for key, value in measurements.items()},
                "metric_units": {key: definitions[key].unit for key in measurements},
            }
        )
        rows.append(
            MeasuredAlternativeResult(
                alternative_id=alternative,
                measurements=measurements,
                bounds=bounds,
                measurement_limitations=limitations,
                constraint_status=status,
                objective_score=Decimal(str(assessment.raw_value))
                if (assessment.score_status == ObjectiveScoreStatus.AVAILABLE)
                else None,
                preferred_targets_satisfied={
                    item.objective_id: (
                        None
                        if item.metric_id not in measurements
                        else _COMPARATORS[">=" if item.direction.value == "maximize" else "<="](
                            measurements[item.metric_id],
                            item.target,
                        )
                    )
                    for item in frame.objectives
                    if item.target is not None
                },
            )
        )
    admissible = [row for row in rows if row.constraint_status == "compliant"]
    scores = [row.objective_score for row in admissible if row.objective_score is not None]
    best = min(scores) if scores else None
    return MeasuredDecisionResult(
        case_id=frame.problem_id,
        frame_ref=selection.frame_ref,
        selection=selection,
        controlling_rule=rule,
        objectives=tuple(frame.objectives),
        stakeholders=tuple(frame.stakeholders),
        measurement_definitions=definitions,
        alternatives=tuple(rows),
        admissible_alternative_ids=tuple(row.alternative_id for row in admissible),
        conditional_alternative_ids=tuple(
            row.alternative_id
            for row in rows
            if row.constraint_status == "unknown" and row.measurements
        ),
        best_admissible_alternative_ids=tuple(
            row.alternative_id
            for row in admissible
            if best is not None and row.objective_score == best
        ),
    )


def materialize_measured_decision(
    store: ArtifactStore,
    selection: MeasuredDecisionSelection,
    *,
    verify_framing: MeasuredDecisionFramingVerifier | None = None,
) -> MeasuredDecisionResultRef:
    """Run the measured comparison and persist it under its exact source lineage."""
    result = _search(store, selection, verify_framing)
    return MeasuredDecisionResultRef.model_validate(
        store.put_json(
            result,
            PutOptions(
                kind=result.ARTIFACT_KIND,
                media_type=result.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=result.ARTIFACT_SCHEMA_NAME, version="1.0"),
                producer=_PRODUCER,
                inputs=selection.lineage_inputs(),
            ),
            return_selected_profile=True,
        ).model_dump()
    )


def read_measured_decision(
    store: ArtifactStore,
    ref: MeasuredDecisionResultRef,
    *,
    verify_framing: MeasuredDecisionFramingVerifier | None = None,
) -> MeasuredDecisionReadback:
    """Verify and recompute the persisted search before returning its decision scope."""
    selected = MeasuredDecisionResultRef.model_validate(ref.model_dump())
    result = validate_core_model_json_artifact(MeasuredDecisionResult, store, selected)
    _verify_owner(store, selected, result.selection.lineage_inputs())
    if _search(store, result.selection, verify_framing) != result:
        raise ValueError("measured_decision_replay_mismatch")
    return MeasuredDecisionReadback(**result.model_dump(), result_ref=selected)


def _revision_inputs(revision: MeasuredDecisionRevision) -> list[InputRef]:
    """Bind both measured inputs, the predecessor and the replayed result."""
    return [
        input_ref_from_artifact_ref(revision.predecessor_ref, role="predecessor_result"),
        input_ref_from_artifact_ref(revision.previous_observation_ref, role="previous_observation"),
        input_ref_from_artifact_ref(
            revision.replacement_observation_ref, role="replacement_observation"
        ),
        input_ref_from_artifact_ref(revision.revised_result_ref, role="revised_result"),
    ]


def _replacement_selection(
    store: ArtifactStore,
    previous: MeasuredDecisionReadback,
    *,
    alternative_id: str,
    metric_id: str,
    previous_observation_ref: WindowedRateObservationRef,
    replacement_observation_ref: WindowedRateObservationRef,
) -> MeasuredDecisionSelection:
    """Validate one selected observation replacement and retain every other input."""
    selection = previous.selection
    if (
        not isinstance(alternative_id, str)
        or not alternative_id
        or not isinstance(metric_id, str)
        or not metric_id
        or alternative_id not in selection.alternatives
        or metric_id not in selection.measurement_definitions
    ):
        raise ValueError("measured_decision_observation_target_unavailable")

    occurrences = [
        (selected_alternative, selected_metric)
        for selected_alternative, measurements in selection.alternatives.items()
        for selected_metric, selected_ref in measurements.items()
        if selected_ref == previous_observation_ref
    ]
    if not occurrences:
        raise ValueError("measured_decision_previous_observation_not_selected")
    if len(occurrences) != 1:
        raise ValueError("measured_decision_previous_observation_ambiguous")
    if occurrences[0] != (alternative_id, metric_id):
        raise ValueError("measured_decision_observation_target_mismatch")
    if replacement_observation_ref == previous_observation_ref:
        raise ValueError("measured_decision_observation_input_unchanged")
    if any(
        selected_ref == replacement_observation_ref
        for measurements in selection.alternatives.values()
        for selected_ref in measurements.values()
    ):
        raise ValueError("measured_decision_replacement_observation_already_selected")

    old = read_windowed_rate(store, previous_observation_ref)
    replacement = read_windowed_rate(store, replacement_observation_ref)
    expected_definition = selection.measurement_definitions[metric_id]
    for observation in (old, replacement):
        if (
            observation.selection.representation_ref != expected_definition
            or observation.selection.cohort_start != selection.cohort_start
            or observation.selection.cohort_end != selection.cohort_end
            or observation.selection.as_of != selection.as_of
        ):
            raise ValueError("measured_decision_observation_scope_changed")
        if observation.status != "complete" or observation.rate is None:
            raise ValueError("measured_decision_observation_incomplete")

    observation_scope_fields = (
        "numerator_ref",
        "denominator_ref",
        "population_ref",
        "cohort_event",
        "window_start_event",
        "window_end_event",
        "window_days",
        "time_zone",
        "coverage_ref",
        "channels",
        "definition_revision",
    )
    if any(
        getattr(old, field) != getattr(replacement, field) for field in observation_scope_fields
    ):
        raise ValueError("measured_decision_observation_definition_changed")
    measurement_count_fields = (
        "denominator",
        "mature_denominator",
        "right_censored",
        "missing_start",
    )
    if any(
        getattr(old, field) != getattr(replacement, field) for field in measurement_count_fields
    ):
        raise ValueError("measured_decision_observation_coverage_changed")
    if read_windowed_cohort_members(
        store, previous_observation_ref
    ) != read_windowed_cohort_members(store, replacement_observation_ref):
        raise ValueError("measured_decision_observation_cohort_members_changed")

    alternatives = {
        selected_alternative: dict(measurements)
        for selected_alternative, measurements in selection.alternatives.items()
    }
    alternatives[alternative_id][metric_id] = replacement_observation_ref
    return MeasuredDecisionSelection.model_validate(
        selection.model_dump(mode="python") | {"alternatives": alternatives}
    )


def replay_measured_decision_observation(
    store: ArtifactStore,
    *,
    predecessor_ref: MeasuredDecisionResultRef,
    alternative_id: str,
    metric_id: str,
    previous_observation_ref: WindowedRateObservationRef,
    replacement_observation_ref: WindowedRateObservationRef,
    verify_framing: MeasuredDecisionFramingVerifier | None = None,
) -> MeasuredDecisionRevisionRef:
    """Persist a fixed-horizon, candidate-only replay for one measured observation."""
    previous = read_measured_decision(store, predecessor_ref, verify_framing=verify_framing)
    revised_selection = _replacement_selection(
        store,
        previous,
        alternative_id=alternative_id,
        metric_id=metric_id,
        previous_observation_ref=previous_observation_ref,
        replacement_observation_ref=replacement_observation_ref,
    )
    revised_result_ref = materialize_measured_decision(
        store, revised_selection, verify_framing=verify_framing
    )
    revised = read_measured_decision(store, revised_result_ref, verify_framing=verify_framing)
    revision = MeasuredDecisionRevision(
        predecessor_ref=predecessor_ref,
        previous_observation_ref=previous_observation_ref,
        replacement_observation_ref=replacement_observation_ref,
        revised_result_ref=revised_result_ref,
        alternative_id=alternative_id,
        metric_id=metric_id,
        choice_changed=(
            previous.best_admissible_alternative_ids != revised.best_admissible_alternative_ids
        ),
        limitations=(
            "source_temporal_order_not_established",
            "source_independence_not_established",
            "population_applicability_not_established",
            "publication_authority_not_established",
        ),
    )
    revision_ref = MeasuredDecisionRevisionRef.model_validate(
        store.put_json(
            revision,
            PutOptions(
                kind=revision.ARTIFACT_KIND,
                media_type=revision.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=revision.ARTIFACT_SCHEMA_NAME, version="1.0"),
                producer=_PRODUCER,
                inputs=_revision_inputs(revision),
            ),
            return_selected_profile=True,
        ).model_dump()
    )
    read_measured_decision_revision(
        store, revision_ref, predecessor_ref=predecessor_ref, verify_framing=verify_framing
    )
    return revision_ref


def read_measured_decision_revision(
    store: ArtifactStore,
    ref: MeasuredDecisionRevisionRef,
    *,
    predecessor_ref: MeasuredDecisionResultRef,
    verify_framing: MeasuredDecisionFramingVerifier | None = None,
) -> MeasuredDecisionRevisionReadback:
    """Reopen both result versions and recompute the exact one-observation change."""
    selected = MeasuredDecisionRevisionRef.model_validate(ref.model_dump())
    revision = validate_core_model_json_artifact(MeasuredDecisionRevision, store, selected)
    _verify_owner(store, selected, _revision_inputs(revision))
    if revision.predecessor_ref != predecessor_ref:
        raise ValueError("measured_decision_revision_predecessor_mismatch")

    previous = read_measured_decision(store, predecessor_ref, verify_framing=verify_framing)
    expected_selection = _replacement_selection(
        store,
        previous,
        alternative_id=revision.alternative_id,
        metric_id=revision.metric_id,
        previous_observation_ref=revision.previous_observation_ref,
        replacement_observation_ref=revision.replacement_observation_ref,
    )
    revised = read_measured_decision(
        store, revision.revised_result_ref, verify_framing=verify_framing
    )
    choice_changed = (
        previous.best_admissible_alternative_ids != revised.best_admissible_alternative_ids
    )
    if revised.selection != expected_selection or choice_changed != revision.choice_changed:
        raise ValueError("measured_decision_revision_replay_mismatch")
    return MeasuredDecisionRevisionReadback(
        revision=revision,
        previous=previous,
        revised=revised,
        choice_changed=choice_changed,
    )
