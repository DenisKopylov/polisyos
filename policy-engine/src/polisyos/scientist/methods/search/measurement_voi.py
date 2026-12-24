"""Compare admissible policy decisions and prospective finite measurements."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from math import fsum, isclose
from typing import Annotated, ClassVar, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.core import errors as core_errors
from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactReader,
    ArtifactRef,
    ArtifactStore,
    InputRef,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    read_core_manifest_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.scientist.methods.search.voi_models import (
    VOIDecisionRecord,
    VOIDecisionType,
    VOIRunReport,
    stable_voi_decision_id,
)
from polisyos.scientist.methods.search.voi_scheduler import voi_run_report_inputs

MEASUREMENT_BASIS_REF = "measurement_decision_basis_ref"
MEASUREMENT_EXPERIMENT_REF = "measurement_experiment_ref"
MEASUREMENT_COST_REF = "measurement_cost_basis_ref"
MEASUREMENT_LIMITATION = "metric_residual_granularity_not_supported"

Nonempty = Annotated[str, Field(pattern=r"\S")]
Probability = Annotated[FiniteFloat, Field(ge=0, le=1)]
Nonnegative = Annotated[FiniteFloat, Field(ge=0)]
Positive = Annotated[FiniteFloat, Field(gt=0)]
ActionKind = Literal["act_now", "contingent", "reversible_trial", "wait", "status_quo"]
_STRATEGY_FAMILIES = frozenset({"act_now", "contingent", "reversible_trial", "wait", "status_quo"})
MeasurementNext = Literal["continue_current", "request_measurement"]
_TOLERANCE = 1e-9
_MEDIA_TYPE = "application/json"


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MeasurementScope(_Record):
    """The estimand and exact population denominator for a decision and signal."""

    measure: Nonempty
    unit: Nonempty
    estimand: Nonempty
    population: Nonempty
    horizon_days: Annotated[int, Field(gt=0)]
    denominator: Annotated[dict[Nonempty, Annotated[int, Field(gt=0)]], Field(min_length=1)]


class MeasurementAlternative(_Record):
    """One reachable policy strategy and its loss over state and affected group."""

    kind: ActionKind
    legal_status: Literal["permitted", "denied", "unestablished"]
    loss_by_state_and_group: dict[Nonempty, dict[Nonempty, FiniteFloat]]


class MeasurementObjective(_Record):
    """Named value schedule on a single loss scale."""

    loss_unit: Nonempty
    group_weights: dict[Nonempty, Probability]


class MeasurementDecisionBasis(_Record):
    """Policy-owner decision and constraints revealed to the Scientist reader."""

    ARTIFACT_KIND: ClassVar[str] = "scientist.measurement_decision_basis"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = _MEDIA_TYPE
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.search.MeasurementDecisionBasis"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: Literal["1.0"] = "1.0"
    decision_id: Nonempty
    decision_owner: Nonempty
    as_of: AwareDatetime
    scope: MeasurementScope | None = None
    policy_rule: Nonempty
    state_probabilities: Annotated[dict[Nonempty, Probability], Field(min_length=1)]
    group_loss_ceilings: dict[Nonempty, FiniteFloat]
    alternatives: Annotated[dict[Nonempty, MeasurementAlternative], Field(min_length=1)]
    objectives: Annotated[dict[Nonempty, MeasurementObjective], Field(min_length=1)]
    current_evidence: tuple[ArtifactRef, ...]
    # Existing decision-only comparisons retain their original serialization.
    # Only the owner of a routing decision can select a target before persistence.
    acquisition_target_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$", exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_comparison(self) -> MeasurementDecisionBasis:
        groups = self.group_loss_ceilings.keys()
        states = self.state_probabilities.keys()
        if not groups or not _normalized(self.state_probabilities.values()):
            raise ValueError("measurement comparison requires groups and a normalized state law")
        if {option.kind for option in self.alternatives.values()} != _STRATEGY_FAMILIES:
            raise ValueError("measurement comparison requires all policy strategy families")
        for objective in self.objectives.values():
            if objective.group_weights.keys() != groups or not _normalized(
                objective.group_weights.values()
            ):
                raise ValueError("measurement objective weights must cover the declared groups")
        for option in self.alternatives.values():
            if option.loss_by_state_and_group.keys() != states or any(
                losses.keys() != groups for losses in option.loss_by_state_and_group.values()
            ):
                raise ValueError("measurement comparison requires losses for every state and group")
        return self


class MeasurementExperiment(_Record):
    """A prospective experiment with a scoped signal law and bounded availability."""

    ARTIFACT_KIND: ClassVar[str] = "scientist.measurement_experiment"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = _MEDIA_TYPE
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.search.MeasurementExperiment"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: Literal["1.0"] = "1.0"
    decision_id: Nonempty
    scope: MeasurementScope | None = None
    source: ArtifactRef
    source_addressee: Nonempty
    access: Literal["feasible", "denied", "unestablished"]
    required_precision: Positive
    deliver_by: AwareDatetime
    on_time_probability: Probability | None = None
    # This scalar arrival law assumes independence from the state and signal.
    signal_probabilities: dict[Nonempty, dict[Nonempty, Probability]] | None = None
    signal_probability_intervals: (
        dict[Nonempty, dict[Nonempty, tuple[Probability, Probability]]] | None
    ) = None
    # Component observations are a portfolio; the conditional law above is joint.
    # It is never reconstructed by multiplying marginal source laws.
    component_sources: dict[Nonempty, ArtifactRef] = Field(default_factory=dict)
    component_scopes: dict[Nonempty, MeasurementScope] = Field(default_factory=dict)
    signal_components: dict[Nonempty, dict[Nonempty, Nonempty]] | None = None

    @model_validator(mode="after")
    def _validate_joint_components(self) -> MeasurementExperiment:
        if not self.component_sources:
            if self.component_scopes:
                raise ValueError("measurement_component_scopes_require_source_components")
            if self.signal_components is not None:
                raise ValueError("measurement_signal_components_require_source_components")
            return self
        if len(self.component_sources) < 2:
            raise ValueError("measurement_portfolio_requires_multiple_sources")
        component_ids = [artifact_ref_identity_key(ref) for ref in self.component_sources.values()]
        if len(set(component_ids)) != len(component_ids):
            raise ValueError("measurement_portfolio_duplicate_source")
        if artifact_ref_identity_key(self.source) in set(component_ids):
            raise ValueError("measurement_portfolio_bundle_is_not_a_component")
        if self.signal_components is not None:
            law = self.signal_probabilities or {}
            law_signals = next(iter(law.values()), {}).keys()
            if not law_signals or self.signal_components.keys() != law_signals:
                raise ValueError("measurement_joint_signal_outcomes_mismatch")
            if any(
                outcomes.keys() != self.component_sources.keys()
                for outcomes in self.signal_components.values()
            ):
                raise ValueError("measurement_joint_signal_component_mismatch")
        return self


class MeasurementCostBasis(_Record):
    """Committed input for the estimated expense and ceiling of one experiment."""

    ARTIFACT_KIND: ClassVar[str] = "scientist.measurement_cost_basis"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = _MEDIA_TYPE
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.search.MeasurementCostBasis"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: Literal["1.0"] = "1.0"
    experiment_ref: ArtifactRef
    unit: Nonempty
    access: Nonnegative
    delivery_work: Nonnegative
    delay: Nonnegative
    opportunity: Nonnegative
    mitigation: Nonnegative
    cost_ceiling: Nonnegative

    @property
    def total(self) -> float:
        """Return expenses across timely and late branches in the same unit."""
        return fsum(
            (self.access, self.delivery_work, self.delay, self.opportunity, self.mitigation)
        )


class SignalDecision(_Record):
    """The observable choice and posterior risk under one signal."""

    signal: str
    probability: float
    options: tuple[str, ...]
    risk: float
    component_signals: dict[str, str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class MeasurementRequest(_Record):
    """Advisory handoff for the separately authorized acquisition stage."""

    lane: Literal["L05.04"] = "L05.04"
    acquisition_target_digest: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    reason_code: Literal["positive_net_value_decision_changing_signal"] = (
        "positive_net_value_decision_changing_signal"
    )
    scope: MeasurementScope
    required_precision: float
    deadline: datetime
    cost_ceiling: float
    cost_unit: str
    source: ArtifactRef
    addressee: str
    changes: tuple[SignalDecision, ...]
    component_sources: dict[str, ArtifactRef] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    component_scopes: dict[str, MeasurementScope] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class MeasurementObjectiveResult(_Record):
    """Current and conditional options for one independently named value schedule."""

    objective: str
    loss_unit: str
    current_risks: dict[str, float]
    current_options: tuple[str, ...]
    current_risk: float
    signal_decisions: tuple[SignalDecision, ...] = ()
    evpi: float
    gross_evsi: float | None = None
    net_value: float | None = None
    next_action: MeasurementNext = "continue_current"
    next_addressee: str
    limitation: str | None = None
    request: MeasurementRequest | None = None


class MeasurementProjection(_Record):
    """The candidate comparison recomputed by the fresh decision-packet reader."""

    schema_version: Literal["1.0"] = "1.0"
    authority: Literal["recommendation_only"] = "recommendation_only"
    basis_status: Literal["conditional_on_selected_inputs"] = "conditional_on_selected_inputs"
    decision_id: str | None = None
    decision_owner: str | None = None
    policy_rule: str | None = None
    scope: MeasurementScope | None = None
    alternative_kinds: dict[str, ActionKind] = Field(default_factory=dict)
    exclusions: dict[str, str] = Field(default_factory=dict)
    status: Literal["available", "limited"]
    limitation: Literal["metric_residual_granularity_not_supported"] | None = None
    reasons: tuple[str, ...] = ()
    objectives: tuple[MeasurementObjectiveResult, ...] = ()
    cost_basis: MeasurementCostBasis | None = None
    on_time_probability: float | None = None
    usefulness: str | None = None


_MEASUREMENT_ROLES = {
    MEASUREMENT_BASIS_REF: MeasurementDecisionBasis,
    MEASUREMENT_EXPERIMENT_REF: MeasurementExperiment,
    MEASUREMENT_COST_REF: MeasurementCostBasis,
}


def persist_measurement_input(
    store: ArtifactStore,
    value: MeasurementDecisionBasis | MeasurementExperiment | MeasurementCostBasis,
) -> ArtifactRef:
    """Persist the selected owner-supplied model and its direct input references."""
    return store.put_json(
        value,
        PutOptions(
            kind=value.ARTIFACT_KIND,
            media_type=value.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=value.ARTIFACT_SCHEMA_NAME,
                version=value.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[_input_edge(ref) for ref in _source_inputs(value)],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def append_measurement_decision(
    store: ArtifactReader,
    report: VOIRunReport,
    *,
    basis_ref: ArtifactRef | None,
    experiment_ref: ArtifactRef | None = None,
    cost_ref: ArtifactRef | None = None,
) -> VOIRunReport:
    """Append the measurement recommendation for the run's selected owner inputs."""
    inputs = {
        role: ref
        for role, ref in (
            (MEASUREMENT_BASIS_REF, basis_ref),
            (MEASUREMENT_EXPERIMENT_REF, experiment_ref),
            (MEASUREMENT_COST_REF, cost_ref),
        )
        if ref is not None
    }
    if not inputs:
        return report
    decision = _measurement_record(store, report.run_id, inputs)
    return VOIRunReport.model_validate(
        {
            **report.model_dump(),
            "decisions": [*report.decisions, decision],
            "total_expected_cost": report.total_expected_cost + decision.expected_cost,
        }
    )


def read_measurement_decision(
    store: ArtifactReader,
    report: VOIRunReport,
    *,
    report_ref: ArtifactRef,
    run_id: str,
    selected_inputs: dict[str, ArtifactRef],
    evaluated_at: datetime | None = None,
) -> MeasurementProjection | None:
    """Recompute the selected measurement advice and expire requests past their deadline.

    ``evaluated_at`` is the owning run's recorded start time. Callers that do not
    own a decision-packet projection may omit it and retain the source-time view.
    """
    records = [row for row in report.decisions if row.decision_type is VOIDecisionType.MEASUREMENT]
    if not records and not selected_inputs:
        return None
    expected = _measurement_record(store, run_id, selected_inputs)
    recalculated = MeasurementProjection.model_validate(expected.metadata["measurement_voi"])
    if records != [expected] or not _report_lineage_matches(store, report_ref, report):
        return _limit(
            recalculated.model_copy(
                update={
                    "objectives": tuple(
                        row.model_copy(
                            update={
                                "next_action": "continue_current",
                                "next_addressee": recalculated.decision_owner,
                                "request": None,
                            }
                        )
                        for row in recalculated.objectives
                    )
                }
            ),
            "measurement_voi_record_or_inputs_changed",
        )
    if evaluated_at is not None:
        expired = any(
            objective.request is not None and objective.request.deadline <= evaluated_at
            for objective in recalculated.objectives
        )
        if expired:
            return _limit(
                recalculated.model_copy(
                    update={
                        "objectives": tuple(
                            objective.model_copy(
                                update={
                                    "next_action": "continue_current",
                                    "next_addressee": recalculated.decision_owner
                                    or objective.next_addressee,
                                    "limitation": "measurement_deadline_expired",
                                    "request": None,
                                }
                            )
                            for objective in recalculated.objectives
                        )
                    }
                ),
                "measurement_deadline_expired",
            )
    return recalculated


def _report_lineage_matches(
    store: ArtifactReader, report_ref: ArtifactRef, report: VOIRunReport
) -> bool:
    if report_ref.manifest_profile_sha256 is None:
        return False
    try:
        manifest, _ = read_core_manifest_profile(store, report_ref)
    except (KeyError, ValueError, FileNotFoundError, core_errors.PolicyOSError):
        return False
    return manifest.inputs == voi_run_report_inputs(report)


def _measurement_record(
    store: ArtifactReader, run_id: str, inputs: dict[str, ArtifactRef]
) -> VOIDecisionRecord:
    projection = _project(store, inputs)
    request = any(row.next_action == "request_measurement" for row in projection.objectives)
    return VOIDecisionRecord(
        run_id=run_id,
        decision_id=stable_voi_decision_id(
            run_id=run_id,
            decision_type=VOIDecisionType.MEASUREMENT,
            subject_id=projection.decision_id or MEASUREMENT_BASIS_REF,
        ),
        decision_type=VOIDecisionType.MEASUREMENT,
        recommended_action="request_measurement" if request else "defer",
        # Cost and value are profile-specific. Keep this recommendation out of
        # the compute scheduler's cross-record dollar sum and generic ranking.
        expected_value=0,
        expected_cost=0,
        expected_risk_reduction=0,
        explanation="See the case-specific measurement comparison for losses, value and availability.",
        input_refs=[inputs[role] for role in _MEASUREMENT_ROLES if role in inputs],
        metadata={"measurement_voi": projection.model_dump(mode="json")},
    )


def _project(store: ArtifactReader, inputs: dict[str, ArtifactRef]) -> MeasurementProjection:
    selected = {}
    reasons = []
    for role, model in _MEASUREMENT_ROLES.items():
        ref = inputs.get(role)
        if ref is None or ref.kind != model.ARTIFACT_KIND or ref.manifest_profile_sha256 is None:
            reasons.append(f"{role}_missing_or_wrong_kind")
            continue
        try:
            item = validate_core_model_json_artifact(model, store, ref)
            manifest, _ = read_core_manifest_profile(store, ref)
            if manifest.inputs != [_input_edge(source) for source in _source_inputs(item)]:
                reasons.append(f"{role}_source_binding_mismatch")
                continue
            selected[role] = item
        except (KeyError, ValueError, FileNotFoundError, core_errors.PolicyOSError):
            reasons.append(f"{role}_unresolved")
    basis = selected.get(MEASUREMENT_BASIS_REF)
    if not isinstance(basis, MeasurementDecisionBasis):
        return _limit(MeasurementProjection(status="limited"), *reasons)
    experiment = selected.get(MEASUREMENT_EXPERIMENT_REF)
    cost = selected.get(MEASUREMENT_COST_REF)
    projection = _compare(
        basis,
        experiment if isinstance(experiment, MeasurementExperiment) else None,
        cost if isinstance(cost, MeasurementCostBasis) else None,
        experiment_ref=inputs.get(MEASUREMENT_EXPERIMENT_REF),
        store=store,
    )
    if reasons:
        return _limit(projection, *reasons)
    return projection


def _source_inputs(
    value: MeasurementDecisionBasis | MeasurementExperiment | MeasurementCostBasis,
) -> tuple[ArtifactRef, ...]:
    match value:
        case MeasurementDecisionBasis():
            return value.current_evidence
        case MeasurementExperiment():
            return (
                value.source,
                *(value.component_sources[key] for key in sorted(value.component_sources)),
            )
        case MeasurementCostBasis():
            return (value.experiment_ref,)


def _input_edge(ref: ArtifactRef) -> InputRef:
    return input_ref_from_artifact_ref(ref, role="measurement_input")


def _compare(
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment | None,
    cost: MeasurementCostBasis | None,
    *,
    experiment_ref: ArtifactRef | None,
    store: ArtifactReader,
) -> MeasurementProjection:
    exclusions = {
        key: cause
        for key, option in basis.alternatives.items()
        if (cause := _exclusion(option, basis.group_loss_ceilings)) is not None
    }
    baseline = MeasurementProjection(
        decision_id=basis.decision_id,
        decision_owner=basis.decision_owner,
        policy_rule=basis.policy_rule,
        scope=basis.scope,
        alternative_kinds={key: option.kind for key, option in basis.alternatives.items()},
        exclusions=exclusions,
        status="available",
        usefulness="Compare the permissible current options under each value schedule.",
    )
    admissible = {
        key: option for key, option in basis.alternatives.items() if key not in exclusions
    }
    if not admissible:
        return _limit(baseline, "no_current_option_within_legal_and_group_limits")

    reasons = _experiment_limits(basis, experiment, store)
    usable_experiment = experiment if not reasons else None
    cost_matches = cost is not None and cost.experiment_ref == experiment_ref
    if cost is not None and not cost_matches:
        reasons.append("cost_basis_experiment_mismatch")
    matched_cost = cost if cost_matches else None
    on_time = _on_time(basis, usable_experiment)
    results: list[MeasurementObjectiveResult] = []
    for name, objective in sorted(basis.objectives.items()):
        result = _objective_result(basis, name, objective, admissible, usable_experiment)
        if usable_experiment is not None:
            result = _rank_request(basis, result, usable_experiment, matched_cost, on_time)
        results.append(result)

    projection = baseline.model_copy(
        update={
            "objectives": tuple(results),
            "cost_basis": matched_cost,
            "on_time_probability": on_time,
        }
    )
    reasons.extend(row.limitation for row in results if row.limitation is not None)
    return _limit(projection, *reasons) if reasons else projection


def _experiment_limits(
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment | None,
    store: ArtifactReader,
) -> list[str]:
    if experiment is None:
        return ["measurement_signal_unestablished"]
    reasons: list[str] = []
    if basis.scope is None or experiment.scope is None:
        reasons.append("measure_population_or_horizon_missing")
    elif basis.scope != experiment.scope or basis.scope.denominator.keys() != (
        basis.group_loss_ceilings.keys()
    ):
        reasons.append("measure_estimand_horizon_or_denominator_changed")
    if experiment.decision_id != basis.decision_id:
        reasons.append("measurement_decision_basis_mismatch")
    if experiment.component_sources and not _valid_joint_component_mapping(experiment):
        reasons.append("measurement_joint_signal_mapping_unestablished")
    if experiment.component_sources and (
        basis.scope is None
        or experiment.component_scopes.keys() != experiment.component_sources.keys()
        or any(scope != experiment.scope for scope in experiment.component_scopes.values())
        or experiment.component_scopes
        != dict.fromkeys(experiment.component_sources, experiment.scope)
    ):
        reasons.append("measurement_component_scope_unestablished")
    if experiment.signal_probability_intervals is not None:
        reasons.append("interval_signal_law_requires_a_supported_decision_rule")
    elif not _valid_signal_law(basis, experiment):
        reasons.append("expected_signal_effect_unestablished")

    source_refs = (experiment.source, *experiment.component_sources.values())
    component_ancestries = [
        resolve_measurement_source_ancestry(store, (ref,))
        for ref in experiment.component_sources.values()
    ]
    if any(ancestry is None for ancestry in component_ancestries) or any(
        left & right
        for index, left in enumerate(component_ancestries)
        for right in component_ancestries[index + 1 :]
        if left is not None and right is not None
    ):
        reasons.append("measurement_source_independence_unestablished")

    source_ancestry = resolve_measurement_source_ancestry(store, source_refs)
    if basis.current_evidence:
        admitted_ancestry = resolve_measurement_source_ancestry(store, basis.current_evidence)
        if source_ancestry is None or admitted_ancestry is None:
            reasons.append("measurement_source_independence_unestablished")
        elif source_ancestry & admitted_ancestry:
            reasons.append("measurement_source_already_counted")
    elif source_ancestry is None:
        reasons.append("measurement_source_unresolved")
    return reasons


def _valid_signal_law(basis: MeasurementDecisionBasis, experiment: MeasurementExperiment) -> bool:
    law = experiment.signal_probabilities or {}
    if not law or law.keys() != basis.state_probabilities.keys():
        return False
    signals = next(iter(law.values())).keys()
    return bool(signals) and all(
        probabilities.keys() == signals and _normalized(probabilities.values())
        for probabilities in law.values()
    )


def _valid_joint_component_mapping(experiment: MeasurementExperiment) -> bool:
    mapping = experiment.signal_components
    law = experiment.signal_probabilities or {}
    signals = next(iter(law.values()), {}).keys()
    return (
        bool(mapping)
        and bool(signals)
        and mapping.keys() == signals
        and all(
            outcomes.keys() == experiment.component_sources.keys() for outcomes in mapping.values()
        )
    )


def resolve_measurement_source_ancestry(
    store: ArtifactReader,
    refs: Iterable[ArtifactRef],
    *,
    non_evidentiary_inputs: Iterable[InputRef] = (),
) -> set[str] | None:
    """Resolve and verify a complete acyclic selection of measurement source bytes.

    Callers may exclude exact context edges they have already verified through
    their owner. Such edges scope observations without sourcing their data.
    """
    context_edges = tuple(non_evidentiary_inputs)
    completed: set[tuple[str, str | None]] = set()
    active: set[str] = set()
    stack: list[tuple[ArtifactID | ArtifactRef, str | None, bool]] = [
        (ref, ref.manifest_profile_sha256, False) for ref in refs
    ]
    while stack:
        ref, profile, leaving = stack.pop()
        artifact_id = str(ref.artifact_id if isinstance(ref, ArtifactRef) else ref)
        key = (artifact_id, profile)
        if leaving:
            active.remove(artifact_id)
            completed.add(key)
        elif artifact_id in active:
            return None
        elif key in completed:
            continue
        else:
            try:
                manifest, _ = read_core_manifest_profile(
                    store, ref, manifest_profile_sha256=profile
                )
                if not store.verify(artifact_ref_for_manifest(manifest)).ok:
                    return None
            except (KeyError, ValueError, FileNotFoundError, core_errors.PolicyOSError):
                return None
            active.add(artifact_id)
            stack.append((ref, profile, True))
            stack.extend(
                (edge.artifact_id, edge.manifest_profile_sha256, False)
                for edge in manifest.inputs
                if edge not in context_edges
            )
    return {artifact_id for artifact_id, _ in completed}


def _exclusion(option: MeasurementAlternative, ceilings: dict[str, float]) -> str | None:
    if option.legal_status != "permitted":
        return f"legal_{option.legal_status}"
    if any(
        losses[group] > ceiling
        for losses in option.loss_by_state_and_group.values()
        for group, ceiling in ceilings.items()
    ):
        return "affected_group_loss_ceiling"
    return None


def _objective_result(
    basis: MeasurementDecisionBasis,
    name: str,
    objective: MeasurementObjective,
    alternatives: dict[str, MeasurementAlternative],
    experiment: MeasurementExperiment | None,
) -> MeasurementObjectiveResult:
    losses = {
        key: {
            state: fsum(weight * groups[group] for group, weight in objective.group_weights.items())
            for state, groups in option.loss_by_state_and_group.items()
        }
        for key, option in alternatives.items()
    }
    current_risks = _risks(losses, basis.state_probabilities)
    current_risk, current_options = _best(current_risks)
    perfect_risk = fsum(
        probability * min(row[state] for row in losses.values())
        for state, probability in basis.state_probabilities.items()
    )
    decisions = _signal_options(losses, basis.state_probabilities, experiment)
    gross = (
        max(0.0, current_risk - fsum(row.probability * row.risk for row in decisions))
        if decisions
        else None
    )
    return MeasurementObjectiveResult(
        objective=name,
        loss_unit=objective.loss_unit,
        current_risks=current_risks,
        current_options=current_options,
        current_risk=current_risk,
        next_addressee=basis.decision_owner,
        signal_decisions=decisions,
        evpi=max(0.0, current_risk - perfect_risk),
        gross_evsi=gross,
    )


def _signal_options(
    losses: dict[str, dict[str, float]],
    state_law: dict[str, float],
    experiment: MeasurementExperiment | None,
) -> tuple[SignalDecision, ...]:
    law = experiment.signal_probabilities if experiment is not None else None
    if not law:
        return ()
    choices: list[SignalDecision] = []
    for signal in sorted(next(iter(law.values()))):
        joint = {state: prior * law[state][signal] for state, prior in state_law.items()}
        probability = fsum(joint.values())
        if probability > 0:
            posterior = {state: weight / probability for state, weight in joint.items()}
            risk, options = _best(_risks(losses, posterior))
            choices.append(
                SignalDecision(
                    signal=signal,
                    probability=probability,
                    options=options,
                    risk=risk,
                    component_signals=(
                        experiment.signal_components.get(signal)
                        if experiment is not None and experiment.signal_components is not None
                        else None
                    ),
                )
            )
    return tuple(choices)


def _rank_request(
    basis: MeasurementDecisionBasis,
    result: MeasurementObjectiveResult,
    experiment: MeasurementExperiment,
    cost: MeasurementCostBasis | None,
    on_time: float | None,
) -> MeasurementObjectiveResult:
    if experiment.access != "feasible":
        return result.model_copy(update={"limitation": f"measurement_access_{experiment.access}"})
    if cost is None or on_time is None:
        reason = "measurement_cost_unestablished" if cost is None else "arrival_law_unestablished"
        return result.model_copy(update={"limitation": reason})
    if cost.unit != result.loss_unit:
        return result.model_copy(update={"limitation": "cost_and_objective_incomparable"})
    assert result.gross_evsi is not None
    assert experiment.scope is not None
    net = on_time * result.gross_evsi - cost.total
    if cost.total > cost.cost_ceiling:
        return result.model_copy(
            update={"net_value": net, "limitation": "measurement_over_ceiling"}
        )
    horizon = basis.as_of + timedelta(days=experiment.scope.horizon_days)
    if not basis.as_of < experiment.deliver_by < horizon:
        return result.model_copy(
            update={
                "net_value": net,
                "limitation": "measurement_deadline_outside_decision_horizon",
            }
        )
    changes = tuple(
        row for row in result.signal_decisions if set(row.options) != set(result.current_options)
    )
    if not changes:
        return result.model_copy(
            update={
                "net_value": net,
                "limitation": "measurement_signal_does_not_change_current_options",
            }
        )
    if net <= _TOLERANCE:
        return result.model_copy(
            update={"net_value": net, "limitation": "measurement_net_value_not_positive"}
        )
    return result.model_copy(
        update={
            "net_value": net,
            "next_action": "request_measurement",
            "next_addressee": experiment.source_addressee,
            "request": MeasurementRequest(
                acquisition_target_digest=basis.acquisition_target_digest,
                scope=experiment.scope,
                required_precision=experiment.required_precision,
                deadline=experiment.deliver_by,
                cost_ceiling=cost.cost_ceiling,
                cost_unit=cost.unit,
                source=experiment.source,
                addressee=experiment.source_addressee,
                changes=changes,
                component_sources=(experiment.component_sources or None),
                component_scopes=(experiment.component_scopes or None),
            ),
        }
    )


def _on_time(
    basis: MeasurementDecisionBasis, experiment: MeasurementExperiment | None
) -> float | None:
    if experiment is None or basis.scope is None:
        return None
    horizon = basis.as_of + timedelta(days=basis.scope.horizon_days)
    if not basis.as_of < experiment.deliver_by < horizon:
        return 0.0
    return experiment.on_time_probability


def _risks(losses: dict[str, dict[str, float]], state_law: dict[str, float]) -> dict[str, float]:
    return {
        key: fsum(weight * row[state] for state, weight in state_law.items())
        for key, row in sorted(losses.items())
    }


def _best(risks: dict[str, float]) -> tuple[float, tuple[str, ...]]:
    risk = min(risks.values())
    return risk, tuple(
        key for key, value in risks.items() if isclose(value, risk, rel_tol=0, abs_tol=_TOLERANCE)
    )


def _normalized(values: Iterable[float]) -> bool:
    return isclose(fsum(values), 1.0, abs_tol=_TOLERANCE)


def _limit(projection: MeasurementProjection, *reasons: str) -> MeasurementProjection:
    return projection.model_copy(
        update={
            "status": "limited",
            "limitation": MEASUREMENT_LIMITATION,
            "reasons": tuple(dict.fromkeys((*projection.reasons, *reasons))),
        }
    )
