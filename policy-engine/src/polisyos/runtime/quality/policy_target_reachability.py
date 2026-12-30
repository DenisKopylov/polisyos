"""Evaluate and replay one frozen finite policy target through compiled Foundry runs."""

from __future__ import annotations

import operator
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import partial
from itertools import combinations
from math import ceil
from time import monotonic
from typing import TYPE_CHECKING, Annotated, Literal, Self

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import (
    ExecuteRequest,
    ModelStateResourceLimits,
    SimulationResultRef,
    StateSnapshot,
    VariableRepresentationRef,
    WindowedRateDefinition,
)
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry import (
    ModelScalarStateAccessError,
    read_model_agent_boolean_state_slot,
)
from polisyos.foundry.execute import (
    admit_execution_source,
    execute,
    get_state_path,
    load_bound_model_state_snapshot,
    load_state_snapshot,
)
from polisyos.ir.kernel import SlotKind, SlotScope, SlotValueType
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.pdc import PolicySlotBinding
from polisyos.runtime.quality.measured_decision_framing import verify_measured_decision_framing
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.methods.backtesting import read_windowed_cohort_members
from polisyos.scientist.policy_design import (
    MeasuredBoundReading,
    MeasuredDecisionResultRef,
    check_measured_hard_bound,
    read_measured_decision,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore, InputRef
    from polisyos.ir.governance import ConstraintSpec, ProblemFrame
    from polisyos.pdc import WorldModelRecord


_RULE = "policyos.runtime.finite_policy_target.v1"
_SPACE = "runtime.quality.policy_target_space"
_CLOSURE = "runtime.quality.policy_target_closure"
_RESULT = "runtime.quality.policy_target_result"
_WORLD = "runtime.quality.world_model_record"
_PRODUCER = ProducerInfo(component=__name__, version=_RULE)
_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
_Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
_Money = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=6, allow_inf_nan=False)]
_Ratio = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
_Stop = Literal["enumerated", "wall_time", "trial_budget", "native_execution_unavailable"]
_Coordinate = Literal["capacity", "deadline", "channel"]
_OperationalCoordinate = Literal["capacity", "deadline", "channel", "budget"]
_OPERATORS = {
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
    ">=": operator.ge,
    ">": operator.gt,
}


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class PolicyTargetProgram(_Record):
    """One program with fixed delivery requirements and exact native world requests."""

    program_id: _Name
    channel: _Name
    capacity_required: int = Field(ge=0, strict=True)
    delivery_days: int = Field(ge=1, strict=True)
    spend: _Money
    runs: dict[_Name, ExecuteRequest] = Field(min_length=1, max_length=8)


class PolicyTargetSpace(_Record):
    """A declared finite scope whose membership is frozen before any evaluation."""

    decision_ref: MeasuredDecisionResultRef
    cohort_alternative_id: _Name
    target_metric: _Name
    outcome_slots: dict[_Name, _Name] = Field(min_length=1)
    resource_id: _Name
    resource_unit: _Name
    currency: _Name
    base_world: _Name
    world_refs: dict[_Name, ArtifactRef] = Field(min_length=1, max_length=8)
    programs: tuple[PolicyTargetProgram, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def _validate_family(self) -> Self:
        ids = tuple(row.program_id for row in self.programs)
        if (
            len(tuple(dict.fromkeys(ids))) != len(ids)
            or self.base_world not in self.world_refs
            or self.target_metric not in self.outcome_slots
            or any(row.runs.keys() != self.world_refs.keys() for row in self.programs)
            or len({artifact_ref_identity_key(ref) for ref in self.world_refs.values()})
            != len(self.world_refs)
        ):
            raise ValueError("policy_target_universe_coordinates_invalid")
        fingerprints = {
            tuple(
                (
                    world,
                    artifact_ref_identity_key(run.exec_plan_ref),
                    artifact_ref_identity_key(run.actuation_selection_ref)
                    if run.actuation_selection_ref is not None
                    else None,
                )
                for world, run in sorted(row.runs.items())
            )
            for row in self.programs
        }
        if len(fingerprints) != len(self.programs):
            raise ValueError("policy_target_duplicate_native_program")
        return self


class PolicyTargetLimits(_Record):
    """Independent budget, deadline, resource and channel coordinates."""

    capacity: int = Field(ge=0, strict=True)
    deadline_days: int = Field(ge=1, strict=True)
    budget: _Money
    channels: tuple[_Name, ...] = Field(min_length=1)
    extra_capacity_limit: int = Field(default=0, ge=0, strict=True)
    capacity_unit_price: _Money | None = None
    extension_days_limit: int = Field(default=0, ge=0, strict=True)
    day_price: _Money | None = None
    channel_prices: dict[_Name, _Money] = Field(default_factory=dict)


class PolicyTargetRequest(_Record):
    """Set a comparative target and a finite search allowance on a selected study."""

    space: PolicyTargetSpace
    target: _Ratio
    limits: PolicyTargetLimits
    max_programs: int = Field(default=32, ge=1, le=32, strict=True)
    wall_seconds: FiniteFloat | None = Field(default=None, gt=0, le=3600)


class _PairRefusal(_Record):
    world_id: str
    notes: tuple[str, ...]


class _Trial(_Record):
    program_id: str
    results: dict[str, SimulationResultRef]
    refusal: _PairRefusal | None = Field(default=None, exclude_if=lambda value: value is None)


class _ClosureReceipt(_Record):
    space_ref: ArtifactRef
    trials: tuple[_Trial, ...]


class _RunReceipt(_Record):
    request: PolicyTargetRequest
    space_ref: ArtifactRef
    trials: tuple[_Trial, ...]
    stop_reason: _Stop
    elapsed_seconds: FiniteFloat = Field(ge=0)
    closure_ref: ArtifactRef | None = None


class PolicyTargetLevel(_Record):
    """Exact success count and cohort denominator with a display ratio."""

    successes: int = Field(ge=0)
    denominator: int = Field(gt=0)
    ratio: Decimal

    def exact(self) -> Fraction:
        """Return the exact level for target and bound comparisons."""
        return Fraction(self.successes, self.denominator)


class PolicyTargetOutcomeBasis(_Record):
    """Keep a measured event window distinct from a simulated terminal flag.

    Reopening the same cohort and world establishes which positions were counted.
    The supplied slot selection alone cannot show that the flag measures an
    event within the specified window, even when the two rates are equal.
    """

    representation_ref: VariableRepresentationRef
    population_ref: str
    window: WindowedRateDefinition
    denominator: int = Field(gt=0)
    world_slots: dict[str, PolicySlotBinding] = Field(min_length=1)
    modeled_quantity: Literal["terminal_true_fraction"] = "terminal_true_fraction"
    slot_selection: Literal["consumer_asserted"] = "consumer_asserted"
    event_equivalence: Literal["not_established"] = "not_established"


class PolicyTargetWorldReading(_Record):
    """Selected poststate, cohort rates and separately evaluated hard conditions."""

    world_id: str
    result_ref: SimulationResultRef
    outcomes: dict[str, PolicyTargetLevel]
    hard_bounds: tuple[MeasuredBoundReading, ...]


class PolicyTargetModelWorldRange(_Record):
    """Exact target-outcome range over the named model worlds for one program.

    This is a finite scenario range. It carries no sampling or confidence
    interpretation and is distinct from the complete-menu model ceiling.
    """

    program_id: _Name
    metric_id: _Name
    denominator: int = Field(gt=0)
    lower: PolicyTargetLevel
    upper: PolicyTargetLevel
    lower_world_id: _Name
    upper_world_id: _Name
    lower_result_ref: SimulationResultRef
    upper_result_ref: SimulationResultRef
    included_world_ids: tuple[_Name, ...] = Field(min_length=1, max_length=8)
    semantics: Literal["exact_min_max_over_declared_model_worlds"] = (
        "exact_min_max_over_declared_model_worlds"
    )

    @model_validator(mode="after")
    def _validate_exact_world_range(self) -> Self:
        if (
            len(set(self.included_world_ids)) != len(self.included_world_ids)
            or self.lower.denominator != self.denominator
            or self.upper.denominator != self.denominator
            or self.lower.successes > self.denominator
            or self.upper.successes > self.denominator
            or self.lower.exact() > self.upper.exact()
            or self.lower_world_id not in self.included_world_ids
            or self.upper_world_id not in self.included_world_ids
        ):
            raise ValueError("policy_target_model_world_range_invalid")
        return self


class PolicyTargetModelCeilingWitness(_Record):
    """One selected model-world result that attains the finite-menu ceiling."""

    program_id: _Name
    world_id: _Name
    result_ref: SimulationResultRef


class PolicyTargetOutcomeOverlap(_Record):
    """Compare target outcomes at identical cohort positions within one simulated world.

    Neither a union nor an intersection of separate runs predicts joint execution.
    All replayed alternatives participate, including infeasible ones.
    """

    world_id: str
    left_program_id: str
    right_program_id: str
    denominator: int = Field(gt=0)
    both: int = Field(ge=0)
    left_only: int = Field(ge=0)
    right_only: int = Field(ge=0)
    neither: int = Field(ge=0)
    basis: Literal["same_world_simulated_target_positions"] = (
        "same_world_simulated_target_positions"
    )

    @model_validator(mode="after")
    def _check_partition(self) -> Self:
        if (
            self.left_program_id >= self.right_program_id
            or self.both + self.left_only + self.right_only + self.neither != self.denominator
        ):
            raise ValueError("policy_target_invalid_outcome_partition")
        return self


class PolicyTargetProgramReading(_Record):
    """One fully executed world family and its deciding feasibility signals."""

    program_id: str
    channel: str
    capacity_required: int
    delivery_days: int
    spend: Decimal
    world_results: tuple[PolicyTargetWorldReading, ...]
    conservative_level: PolicyTargetLevel
    model_world_range: PolicyTargetModelWorldRange
    hard_limits_pass: bool
    operational_limits: tuple[_OperationalCoordinate, ...]

    @model_validator(mode="after")
    def _validate_model_world_range_sources(self) -> Self:
        envelope = self.model_world_range
        by_world = {row.world_id: row for row in self.world_results}
        if (
            len(by_world) != len(self.world_results)
            or envelope.program_id != self.program_id
            or envelope.included_world_ids != tuple(sorted(by_world))
            or any(envelope.metric_id not in row.outcomes for row in self.world_results)
        ):
            raise ValueError("policy_target_model_world_range_scope_mismatch")

        lower = min(
            self.world_results,
            key=lambda row: (row.outcomes[envelope.metric_id].exact(), row.world_id),
        )
        upper = min(
            self.world_results,
            key=lambda row: (-row.outcomes[envelope.metric_id].exact(), row.world_id),
        )
        if (
            envelope.denominator != lower.outcomes[envelope.metric_id].denominator
            or envelope.lower != lower.outcomes[envelope.metric_id]
            or envelope.lower_world_id != lower.world_id
            or envelope.lower_result_ref != lower.result_ref
            or self.conservative_level != envelope.lower
        ):
            raise ValueError("policy_target_model_world_range_lower_binding_mismatch")
        if (
            envelope.denominator != upper.outcomes[envelope.metric_id].denominator
            or envelope.upper != upper.outcomes[envelope.metric_id]
            or envelope.upper_world_id != upper.world_id
            or envelope.upper_result_ref != upper.result_ref
        ):
            raise ValueError("policy_target_model_world_range_upper_binding_mismatch")
        return self


class PolicyTargetRepair(_Record):
    """One feasible priced change in the frozen resource menu."""

    program_id: str
    coordinate: _Coordinate
    capacity: int
    deadline_days: int
    channel: str
    price: Decimal
    total_spend: Decimal
    reached_level: PolicyTargetLevel


class PolicyTargetLegalCeiling(_Record):
    """An exact local rule ceiling independently of the enumerated optimum."""

    constraint_id: str
    rule_owner: str
    rule_revision: str
    operator: Literal["<", "<=", "=="]
    limit: Decimal


class PolicyTargetRead(_Record):
    """Fresh replay output with selected-world ranges and finite-menu proof scope."""

    result_ref: ArtifactRef
    space_ref: ArtifactRef
    decision_ref: MeasuredDecisionResultRef
    cohort_alternative_id: str
    world_refs: dict[str, ArtifactRef]
    base_world: str
    target_metric: str
    outcome_slots: dict[str, str]
    outcome_basis: dict[str, PolicyTargetOutcomeBasis]
    target: Decimal
    unit: Literal["ratio"] = "ratio"
    resource_id: str
    resource_unit: str
    currency: str
    current_limits: PolicyTargetLimits
    frontier_status: Literal["proved_on_frozen_space", "open"]
    stop_reason: _Stop
    elapsed_seconds: float
    max_programs: int
    wall_seconds: float | None
    closure_ref: ArtifactRef | None
    proof_limitations: tuple[str, ...]
    total_program_ids: tuple[str, ...]
    remaining_program_ids: tuple[str, ...]
    readings: tuple[PolicyTargetProgramReading, ...]
    best_program_id: str | None
    best_level: PolicyTargetLevel | None
    confirmed_ceiling: PolicyTargetLevel | None
    confirmed_ceiling_witness: PolicyTargetModelCeilingWitness | None
    confirmed_ceiling_scope: (
        Literal["complete_feasible_frozen_program_menu_across_declared_model_worlds"] | None
    )
    required_successes: int = Field(ge=0)
    remaining_gap_count: int | None = Field(ge=0)
    remaining_gap: Decimal | None
    least_spend_program_ids: tuple[str, ...]
    least_spend: Decimal | None
    least_spend_scope: (
        Literal["minimum_over_frozen_menu", "best_found_over_observed_programs"] | None
    )
    spend_basis: Literal["declared_program_spend"] = "declared_program_spend"
    outcome_overlaps: tuple[PolicyTargetOutcomeOverlap, ...]
    reaches_target: bool
    target_status: Literal[
        "witnessed_reachable",
        "model_world_sensitive",
        "unreachable_on_frozen_space",
        "blocked_by_hard_legal_limit",
        "unresolved",
    ]
    hard_legal_ceiling: tuple[PolicyTargetLegalCeiling, ...]
    binding_resources: tuple[_OperationalCoordinate, ...]
    repairs: tuple[PolicyTargetRepair, ...]
    minimum_repair: PolicyTargetRepair | None
    minimum_repair_scope: (
        Literal["minimum_over_frozen_menu", "best_found_over_observed_programs"] | None
    )
    next_action: Literal[
        "use_reached_candidate",
        "continue_remaining_programs",
        "review_model_world_sensitivity",
        "try_minimum_repair",
        "confirm_legal_limit",
        "revise_declared_program_space",
    ]
    authority: Literal["finite_candidate_comparison_only"] = "finite_candidate_comparison_only"

    @model_validator(mode="after")
    def _validate_ceiling_scope(self) -> Self:
        has_ceiling = self.confirmed_ceiling is not None
        if has_ceiling != (self.confirmed_ceiling_scope is not None) or has_ceiling != (
            self.confirmed_ceiling_witness is not None
        ):
            raise ValueError("policy_target_confirmed_ceiling_scope_mismatch")
        if not has_ceiling:
            return self
        if self.frontier_status != "proved_on_frozen_space":
            raise ValueError("policy_target_confirmed_ceiling_requires_complete_frozen_space")
        feasible = tuple(
            row for row in self.readings if row.hard_limits_pass and not row.operational_limits
        )
        if not feasible:
            raise ValueError("policy_target_confirmed_ceiling_requires_feasible_program")
        ceiling_reading = min(
            feasible,
            key=lambda row: (
                -row.model_world_range.upper.exact(),
                row.program_id,
                row.model_world_range.upper_world_id,
            ),
        )
        witness = self.confirmed_ceiling_witness
        if (
            self.confirmed_ceiling != ceiling_reading.model_world_range.upper
            or witness is None
            or witness.program_id != ceiling_reading.program_id
            or witness.world_id != ceiling_reading.model_world_range.upper_world_id
            or witness.result_ref != ceiling_reading.model_world_range.upper_result_ref
        ):
            raise ValueError("policy_target_confirmed_ceiling_witness_mismatch")
        return self


@dataclass(frozen=True)
class _Basis:
    worlds: dict[str, WorldModelRecord]
    cohorts: dict[str, tuple[int, ...]]
    outcome_basis: dict[str, PolicyTargetOutcomeBasis]
    problem_frame: ProblemFrame
    required: dict[str, ConstraintSpec]
    attached: dict[str, ConstraintSpec]
    controlled_ids: frozenset[str]
    rule_owner: str
    rule_revision: str


def _schema(kind: str) -> SchemaInfo:
    return SchemaInfo(name=kind, version="1.0")


def _persist(
    store: ArtifactStore, value: _Record, kind: str, inputs: list[InputRef]
) -> ArtifactRef:
    return store.put_json(
        value,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=_schema(kind),
            producer=_PRODUCER,
            inputs=inputs,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _read[T: _Record](store: ArtifactStore, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    if ref.kind != kind or ref.media_type != "application/json" or not ref.manifest_profile_sha256:
        raise ValueError("policy_target_selected_artifact_required")
    manifest = store.get_manifest(ref)
    if manifest.artifact_schema != _schema(kind) or manifest.producer != _PRODUCER:
        raise ValueError("policy_target_artifact_owner_mismatch")
    return model.model_validate(load_core_json_artifact(store, ref))


def _space_inputs(space: PolicyTargetSpace) -> list[InputRef]:
    refs = [input_ref_from_artifact_ref(space.decision_ref, role="l06_measured_decision")]
    for index, (_, ref) in enumerate(sorted(space.world_refs.items())):
        refs.append(input_ref_from_artifact_ref(ref, role=f"world:{index}"))
    for i, program in enumerate(space.programs):
        for j, native in enumerate(row for _, row in sorted(program.runs.items())):
            for role, selected in (
                ("plan", native.exec_plan_ref),
                ("inputs", native.input_bindings_ref),
                ("registry", native.registry_bundle_ref),
                ("actuation", native.actuation_selection_ref),
            ):
                if selected is not None:
                    refs.append(input_ref_from_artifact_ref(selected, role=f"{i}:{j}:{role}"))
    return refs


def _trial_inputs(space_ref: ArtifactRef, trials: tuple[_Trial, ...]) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(space_ref, role="frozen_denominator"),
        *(
            input_ref_from_artifact_ref(ref, role=f"trial:{i}:{j}")
            for i, trial in enumerate(trials)
            for j, (_, ref) in enumerate(sorted(trial.results.items()))
        ),
    ]


def _receipt_inputs(receipt: _RunReceipt) -> list[InputRef]:
    refs = _trial_inputs(receipt.space_ref, receipt.trials)
    if receipt.closure_ref is not None:
        refs.append(input_ref_from_artifact_ref(receipt.closure_ref, role="closure"))
    return refs


def _cohort_indices(subjects: tuple[str, ...]) -> tuple[int, ...]:
    if not subjects or any(not s.isascii() or not s.isdecimal() for s in subjects):
        raise ValueError("policy_target_world_agent_identity_unbound")
    indices = tuple(sorted(int(subject) for subject in subjects))
    if {str(index) for index in indices} != set(subjects):
        raise ValueError("policy_target_world_agent_identity_unbound")
    return indices


def _basis(store: ArtifactStore, space: PolicyTargetSpace) -> _Basis:
    decision = read_measured_decision(
        store, space.decision_ref, verify_framing=partial(verify_measured_decision_framing, store)
    )
    rule = decision.controlling_rule
    frame = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(store), decision.frame_ref
    ).problem_frame
    if rule is None or not any(
        item.metric_id == space.target_metric and item.direction.value == "maximize"
        for item in decision.objectives
    ):
        raise ValueError("policy_target_goal_or_controlling_rule_unverified")
    required = {item.constraint_id: item for item in frame.hard_constraints}
    required.update({item.constraint_id: item for item in rule.constraints})
    attached = {item.constraint_id: item for item in frame.hard_constraints}
    wanted = {space.target_metric, *(item.slot_id for item in required.values())}
    if (
        wanted != set(space.outcome_slots)
        or not space.outcome_slots.keys() <= decision.measurement_definitions.keys()
        or any(
            definition.unit != "ratio" for definition in decision.measurement_definitions.values()
        )
        or any(
            decision.measurement_definitions[metric].stakeholder_id
            != rule.protected_groups[item.constraint_id]
            for item in rule.constraints
            if item.constraint_id in rule.protected_groups and (metric := item.slot_id) is not None
        )
        or any(
            decision.selection.measurement_definitions[metric]
            != rule.measurement_definitions[metric]
            for item in rule.constraints
            if (metric := item.slot_id) is not None
        )
    ):
        raise ValueError("policy_target_measurement_role_unverified")
    candidate = decision.selection.alternatives.get(space.cohort_alternative_id)
    if candidate is None or not space.outcome_slots.keys() <= candidate.keys():
        raise ValueError("policy_target_selected_cohort_unavailable")
    cohorts = {
        metric: _cohort_indices(read_windowed_cohort_members(store, candidate[metric]))
        for metric in space.outcome_slots
    }
    selected_population = decision.measurement_definitions[space.target_metric].population_ref
    if any(not set(cohort) <= set(cohorts[space.target_metric]) for cohort in cohorts.values()):
        raise ValueError("policy_target_cohort_outside_population")

    worlds = {}
    slots: dict[str, dict[str, PolicySlotBinding]] = {key: {} for key in space.outcome_slots}
    for identifier, ref in space.world_refs.items():
        if ref.kind != _WORLD or not ref.manifest_profile_sha256:
            raise ValueError("policy_target_world_unselected")
        world = load_world_model_record(store, ref)
        if (world.population_scope, world.policy_domain) != (selected_population, decision.case_id):
            raise ValueError("policy_target_world_scope_mismatch")
        for metric, slot in space.outcome_slots.items():
            binding = world.slot_binding(slot)
            if binding is None or binding.entity_scope != "per_agent":
                raise ValueError("policy_target_world_outcome_slot_unbound")
            slots[metric][identifier] = binding
        worlds[identifier] = world

    base = worlds[space.base_world]
    seeds_by_world: dict[str, int] = {}
    for identifier, world in worlds.items():
        if (
            world.region_or_jurisdiction != base.region_or_jurisdiction
            or world.valid_time_scope != base.valid_time_scope
            or world.tx_time_scope != base.tx_time_scope
            or world.resolution != base.resolution
        ):
            raise ValueError("policy_target_worlds_not_comparable")
        views = world_model_artifact_views(world)
        seeds = set()
        for program in space.programs:
            run = program.runs[identifier]
            if (
                artifact_ref_identity_key(run.input_bindings_ref)
                != artifact_ref_identity_key(views.input_bindings_ref)
                or run.registry_bundle_ref is None
                or artifact_ref_identity_key(run.registry_bundle_ref)
                != artifact_ref_identity_key(views.registry_bundle_ref)
                or not run.exec_plan_ref.manifest_profile_sha256
                or not run.return_selected_profile
                or not run.exec_config.deterministic
                or run.feedback_config_ref is not None
                or run.parameter_override_bundle_ref is not None
                or run.observed_range_bundle_ref is not None
            ):
                raise ValueError("policy_target_foundry_world_input_mismatch")
            seeds.add(run.exec_config.seed)
        if len(seeds) != 1:
            raise ValueError("policy_target_world_seed_mismatch")
        seeds_by_world[identifier] = next(iter(seeds))
    if len(set(seeds_by_world.values())) != 1:
        raise ValueError("policy_target_cross_world_seed_mismatch")
    return _Basis(
        worlds=worlds,
        cohorts=cohorts,
        outcome_basis={
            metric: PolicyTargetOutcomeBasis(
                representation_ref=decision.measurement_definitions[metric].representation_ref,
                population_ref=decision.measurement_definitions[metric].population_ref,
                window=decision.measurement_definitions[metric].window,
                denominator=len(members),
                world_slots=slots[metric],
            )
            for metric, members in cohorts.items()
        },
        problem_frame=frame,
        required=required,
        attached=attached,
        controlled_ids=frozenset(item.constraint_id for item in rule.constraints),
        rule_owner=rule.rule_owner,
        rule_revision=rule.revision,
    )


def _level(count: int, denominator: int) -> PolicyTargetLevel:
    with localcontext() as context:
        context.prec = 36
        return PolicyTargetLevel(
            successes=count, denominator=denominator, ratio=Decimal(count) / denominator
        )


def _measure(
    store: ArtifactStore,
    space: PolicyTargetSpace,
    basis: _Basis,
    native: ExecuteRequest,
    world_id: str,
    ref: SimulationResultRef,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> tuple[PolicyTargetWorldReading, int]:
    world = basis.worlds[world_id]
    views = world_model_artifact_views(world)
    execution = admit_execution_source(store, ref)
    observed = execution.basis
    snapshot = execution.simulation_result.state_snapshot_ref
    if (
        observed is None
        or observed.request != native
        or observed.effective_step != 0
        or snapshot is None
        or artifact_ref_identity_key(observed.bound_state_snapshot_ref)
        != artifact_ref_identity_key(views.bound_state_snapshot_ref)
        or artifact_ref_identity_key(observed.data_snapshot_ref)
        != artifact_ref_identity_key(views.data_snapshot_ref)
        or artifact_ref_identity_key(observed.candidate_data_snapshot_ref)
        != artifact_ref_identity_key(views.data_snapshot_ref)
        or artifact_ref_identity_key(observed.program_graph_ref)
        not in {artifact_ref_identity_key(ref) for ref in views.program_graph_refs}
    ):
        raise ValueError("policy_target_reopened_execution_basis_mismatch")
    programmed_frame = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        observed.trinity_bundle_ref,
    ).problem_frame
    if programmed_frame != basis.problem_frame:
        # The physical projection delegates selected cohort aggregates to this reader.
        physical_frame = basis.problem_frame.model_copy(update={"hard_constraints": []})
        lineage = store.get_manifest(observed.trinity_bundle_ref).inputs
        measured_frame = input_ref_from_artifact_ref(
            space.decision_ref, role="policy_target_measured_decision"
        )
        if programmed_frame != physical_frame or [
            item for item in lineage if item.role == measured_frame.role
        ] != [measured_frame]:
            raise ValueError("policy_target_compiled_goal_scope_mismatch")
    snapshot_contract = StateSnapshot.model_validate(load_core_json_artifact(store, snapshot))
    bound_state = None
    if snapshot_contract.schema_version in {
        StateSnapshot.MODEL_SCALAR_STATE_SCHEMA_VERSION,
        StateSnapshot.MODEL_STATE_SCHEMA_VERSION,
    }:
        bound_state = load_bound_model_state_snapshot(
            store,
            snapshot_ref=snapshot,
            limits=limits,
        )
        state = bound_state.state
    else:
        state = load_state_snapshot(store, snapshot_ref=snapshot, limits=limits)
    active = np.asarray(get_state_path(state, "agents.active"))
    outcomes = {}
    target_mask = None
    selected_registry = None
    for metric, outcome_basis in basis.outcome_basis.items():
        binding = outcome_basis.world_slots[world_id]
        members = basis.cohorts[metric]
        if binding.state_path is None:
            if bound_state is None or bound_state.agent_boolean_layout is None:
                raise ValueError("policy_target_outcome_registered_state_layout_missing")
            if selected_registry is None:
                selected_registry = load_registry_bundle_content(
                    ensure_ir_artifact_store(store),
                    views.registry_bundle_ref,
                )
            slot = selected_registry.slot_registry.slots.get(binding.slot_id)
            if slot is None or (
                slot.state_path is not None
                or slot.scope is not SlotScope.PER_AGENT
                or slot.kind is not SlotKind.STOCK
                or slot.value_type is not SlotValueType.BOOL
                or slot.dtype != "bool"
                or slot.shape not in (None, [])
            ):
                raise ValueError("policy_target_outcome_registered_state_slot_mismatch")
            layout = bound_state.agent_boolean_layout
            if artifact_ref_identity_key(layout.registry_bundle_ref) != artifact_ref_identity_key(
                views.registry_bundle_ref
            ):
                raise ValueError("policy_target_outcome_registered_state_registry_mismatch")
            try:
                values, present = read_model_agent_boolean_state_slot(
                    bound_state,
                    slot_id=binding.slot_id,
                    selected_registry_bundle_ref=views.registry_bundle_ref,
                    selected_layout_sha256=layout.layout_sha256,
                )
            except ModelScalarStateAccessError as exc:
                raise ValueError("policy_target_outcome_registered_state_read_refused") from exc
            if values.shape != active.shape or present.shape != active.shape:
                raise ValueError("policy_target_outcome_cohort_state_mismatch")
            if not bool(np.asarray(present[list(members)]).all()):
                raise ValueError("policy_target_outcome_slot_unknown")
            values = np.asarray(values)
        else:
            values = np.asarray(get_state_path(state, binding.state_path))
        if (
            active.ndim != 1
            or active.dtype.kind != "b"
            or values.shape != active.shape
            or values.dtype.kind != "b"
            or members[-1] >= values.size
            or not active[list(members)].all()
        ):
            raise ValueError("policy_target_outcome_cohort_state_mismatch")
        selected = values[list(members)]
        outcomes[metric] = _level(int(selected.sum()), len(members))
        if metric == space.target_metric:
            # Cohort indices are sorted once from the selected observation.
            # Only this replay needs the packed positions, never the public output.
            target_mask = int.from_bytes(np.packbits(selected).tobytes(), "big")
    if target_mask is None:
        raise ValueError("policy_target_outcome_slot_missing")
    thresholds = []
    for key, rule in sorted(basis.required.items()):
        measured = outcomes.get(rule.slot_id or "")
        bound = check_measured_hard_bound(
            rule,
            basis.attached.get(key),
            {k: v.ratio for k, v in outcomes.items()},
            group_matches=True,
        )
        if (
            measured is not None
            and bound.threshold is not None
            and bound.status != "unknown"
            and rule.operator is not None
        ):
            satisfies = _OPERATORS[rule.operator](measured.exact(), Fraction(bound.threshold))
            bound = bound.model_copy(
                update={
                    "status": "compliant" if satisfies else "violated",
                    "reason": "bound_satisfied" if satisfies else "bound_violated",
                }
            )
        thresholds.append(bound)
    return (
        PolicyTargetWorldReading(
            world_id=world_id, result_ref=ref, outcomes=outcomes, hard_bounds=tuple(thresholds)
        ),
        target_mask,
    )


def _is_pair_local_refusal(notes: tuple[str, ...]) -> bool:
    # Foundry's single-step result exposes these refusals through terminal notes.
    # A generic abort cannot establish that another pair can safely proceed.
    if not notes:
        return False
    if len(notes) == 2 and notes[0].startswith("missing_runtime_mechanism_support:"):
        return True
    terminal = notes[-1]
    if terminal.startswith("max_steps_reached:") or terminal in {
        "hard_constraint_violation",
        "missing_required_welfare_bound_reports",
    }:
        return True
    welfare_failures = tuple(
        note for note in notes if note.startswith("required_welfare_bound_failed:")
    )
    return (
        bool(welfare_failures)
        and notes[-len(welfare_failures) :] == welfare_failures
        and all(
            note.rsplit(":", 1)[-1] in {"warning", "insufficient_observables"}
            for note in welfare_failures
        )
    )


def execute_policy_target(
    store: ArtifactStore,
    request: PolicyTargetRequest,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> ArtifactRef:
    """Freeze the denominator, then execute real program families within the search allowance."""
    from polisyos.core.contracts import resolve_model_state_resource_limits

    limits = resolve_model_state_resource_limits(limits)
    request = PolicyTargetRequest.model_validate(request)
    space = request.space
    basis = _basis(store, space)
    space_ref = _persist(store, space, _SPACE, _space_inputs(space))
    start = monotonic()
    trials: list[_Trial] = []
    stop: _Stop = "enumerated"
    for program in space.programs:
        if len(trials) >= request.max_programs:
            stop = "trial_budget"
            break
        results: dict[str, SimulationResultRef] = {}
        refusal = None
        for world_id, native in sorted(program.runs.items()):
            if request.wall_seconds is not None and monotonic() - start >= request.wall_seconds:
                stop = "wall_time"
                break
            result = execute(store, native, limits=limits)
            ref = result.simulation_result_ref
            if not result.ok:
                notes = tuple(result.notes)
                if ref is not None or not _is_pair_local_refusal(notes):
                    raise ValueError(
                        f"policy_target_native_execution_refused:{program.program_id}:{world_id}:{notes}"
                    )
                refusal = _PairRefusal(world_id=world_id, notes=notes)
                break
            if ref is None:
                raise ValueError("policy_target_native_execution_result_missing")
            _measure(store, space, basis, native, world_id, ref, limits=limits)
            results[world_id] = ref
        if stop == "wall_time":
            break
        trials.append(_Trial(program_id=program.program_id, results=results, refusal=refusal))
    executed = tuple(trials)
    elapsed_seconds = monotonic() - start
    if (
        stop == "enumerated"
        and request.wall_seconds is not None
        and elapsed_seconds >= request.wall_seconds
    ):
        stop = "wall_time"
    if stop == "enumerated" and any(trial.refusal is not None for trial in executed):
        stop = "native_execution_unavailable"
    closure = (
        _persist(
            store,
            _ClosureReceipt(space_ref=space_ref, trials=executed),
            _CLOSURE,
            _trial_inputs(space_ref, executed),
        )
        if stop == "enumerated"
        else None
    )
    receipt = _RunReceipt(
        request=request,
        space_ref=space_ref,
        trials=executed,
        stop_reason=stop,
        elapsed_seconds=elapsed_seconds,
        closure_ref=closure,
    )
    return _persist(store, receipt, _RESULT, _receipt_inputs(receipt))


def _closure_limitations(
    store: ArtifactStore, receipt: _RunReceipt, remaining: tuple[str, ...]
) -> tuple[str, ...]:
    limits = []
    if remaining:
        limits.append("program_denominator_incomplete")
    if receipt.stop_reason != "enumerated":
        limits.append(receipt.stop_reason)
    if receipt.stop_reason != "native_execution_unavailable" and any(
        trial.refusal is not None for trial in receipt.trials
    ):
        limits.append("native_execution_unavailable")
    if len(receipt.trials) > receipt.request.max_programs:
        limits.append("trial_budget_inconsistent")
    if (
        receipt.stop_reason == "enumerated"
        and receipt.request.wall_seconds is not None
        and receipt.elapsed_seconds >= receipt.request.wall_seconds
    ):
        limits.append("wall_time_inconsistent")
    ref = receipt.closure_ref
    if ref is None:
        limits.append("closure_missing")
    else:
        try:
            closing = _read(store, ref, _CLOSURE, _ClosureReceipt)
            valid = (
                closing.space_ref == receipt.space_ref
                and closing.trials == receipt.trials
                and store.get_manifest(ref).inputs
                == _trial_inputs(receipt.space_ref, receipt.trials)
            )
        except (ValueError, OSError, KeyError):
            valid = False
        if not valid:
            limits.append("closure_mismatch")
    return tuple(limits)


def _operational(
    option: PolicyTargetProgram, limits: PolicyTargetLimits
) -> tuple[_OperationalCoordinate, ...]:
    failed: list[_OperationalCoordinate] = []
    if option.capacity_required > limits.capacity:
        failed.append("capacity")
    if option.delivery_days > limits.deadline_days:
        failed.append("deadline")
    if option.channel not in limits.channels:
        failed.append("channel")
    if option.spend > limits.budget:
        failed.append("budget")
    return tuple(failed)


def _repairs(
    options: dict[str, PolicyTargetProgram],
    readings: tuple[PolicyTargetProgramReading, ...],
    request: PolicyTargetRequest,
) -> tuple[PolicyTargetRepair, ...]:
    alternatives = []
    limits = request.limits
    for reading in readings:
        if (
            not reading.hard_limits_pass
            or reading.conservative_level.exact() < Fraction(request.target)
            or len(reading.operational_limits) != 1
        ):
            continue
        option = options[reading.program_id]
        (issue,) = reading.operational_limits
        capacity, deadline, channel = limits.capacity, limits.deadline_days, option.channel
        price = None
        coordinate: _Coordinate
        if issue == "capacity" and limits.capacity_unit_price is not None:
            coordinate = "capacity"
            delta = option.capacity_required - capacity
            if delta <= limits.extra_capacity_limit:
                price = limits.capacity_unit_price * delta
                capacity = option.capacity_required
        elif issue == "deadline" and limits.day_price is not None:
            coordinate = "deadline"
            delta = option.delivery_days - deadline
            if delta <= limits.extension_days_limit:
                price = limits.day_price * delta
                deadline = option.delivery_days
        elif issue == "channel":
            coordinate = "channel"
            price = limits.channel_prices.get(channel)
        else:
            continue
        if price is not None and option.spend + price <= limits.budget:
            alternatives.append(
                PolicyTargetRepair(
                    program_id=option.program_id,
                    coordinate=coordinate,
                    capacity=capacity,
                    deadline_days=deadline,
                    channel=channel,
                    price=price,
                    total_spend=option.spend + price,
                    reached_level=reading.conservative_level,
                )
            )
    return tuple(sorted(alternatives, key=lambda row: (row.price, row.total_spend, row.program_id)))


def _outcome_overlaps(
    masks: dict[str, dict[str, int]], denominator: int
) -> tuple[PolicyTargetOutcomeOverlap, ...]:
    """Partition the common cohort without exposing or pooling subject identities."""
    pairs = []
    for world, programs in sorted(masks.items()):
        for (left, a), (right, b) in combinations(sorted(programs.items()), 2):
            both = (a & b).bit_count()
            pairs.append(
                PolicyTargetOutcomeOverlap(
                    world_id=world,
                    left_program_id=left,
                    right_program_id=right,
                    denominator=denominator,
                    both=both,
                    left_only=a.bit_count() - both,
                    right_only=b.bit_count() - both,
                    neither=denominator - (a | b).bit_count(),
                )
            )
    return tuple(pairs)


def _target_gap(target: Fraction, observed: PolicyTargetLevel | None) -> Decimal | None:
    if observed is None:
        return None
    # Subtract exact fractions before rounding the display value, especially
    # when the threshold sits just above a repeating decimal.
    gap = max(Fraction(0), target - observed.exact())
    with localcontext() as context:
        context.prec = 36
        return Decimal(gap.numerator) / gap.denominator


def read_policy_target(
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> PolicyTargetRead:
    """Reopen every terminal Foundry witness and independently determine coverage and bounds."""
    from polisyos.core.contracts import resolve_model_state_resource_limits

    limits = resolve_model_state_resource_limits(limits)
    receipt = _read(store, ref, _RESULT, _RunReceipt)
    request = receipt.request
    space = _read(store, receipt.space_ref, _SPACE, PolicyTargetSpace)
    if (
        space != request.space
        or store.get_manifest(receipt.space_ref).inputs != _space_inputs(space)
        or store.get_manifest(ref).inputs != _receipt_inputs(receipt)
    ):
        raise ValueError("policy_target_selected_scope_or_manifest_mismatch")
    basis = _basis(store, space)
    options = {program.program_id: program for program in space.programs}
    readings = {}
    seen = set()
    denominator = len(basis.cohorts[space.target_metric])
    masks: dict[str, dict[str, int]] = {world: {} for world in basis.worlds}
    for trial in receipt.trials:
        option = options.get(trial.program_id)
        if option is None or trial.program_id in seen:
            raise ValueError("policy_target_trial_denominator_invalid")
        seen.add(trial.program_id)
        expected_worlds = set(option.runs)
        if (refusal := trial.refusal) is not None:
            if refusal.world_id not in expected_worlds or not _is_pair_local_refusal(refusal.notes):
                raise ValueError("policy_target_trial_refusal_invalid")
            expected_worlds = {world for world in expected_worlds if world < refusal.world_id}
        if trial.results.keys() != expected_worlds:
            raise ValueError("policy_target_trial_denominator_invalid")
        measured = []
        for world, result_ref in sorted(trial.results.items()):
            model, mask = _measure(
                store,
                space,
                basis,
                option.runs[world],
                world,
                result_ref,
                limits=limits,
            )
            measured.append((model, mask))
        if refusal is not None:
            continue
        for model, mask in measured:
            masks[model.world_id][trial.program_id] = mask
        models = tuple(model for model, _ in measured)
        range_lower = min(
            models,
            key=lambda row: (row.outcomes[space.target_metric].exact(), row.world_id),
        )
        range_upper = min(
            models,
            key=lambda row: (-row.outcomes[space.target_metric].exact(), row.world_id),
        )
        readings[trial.program_id] = PolicyTargetProgramReading(
            program_id=trial.program_id,
            channel=option.channel,
            capacity_required=option.capacity_required,
            delivery_days=option.delivery_days,
            spend=option.spend,
            world_results=models,
            conservative_level=min(
                (item.outcomes[space.target_metric] for item in models), key=PolicyTargetLevel.exact
            ),
            model_world_range=PolicyTargetModelWorldRange(
                program_id=trial.program_id,
                metric_id=space.target_metric,
                denominator=basis.outcome_basis[space.target_metric].denominator,
                lower=range_lower.outcomes[space.target_metric],
                upper=range_upper.outcomes[space.target_metric],
                lower_world_id=range_lower.world_id,
                upper_world_id=range_upper.world_id,
                lower_result_ref=range_lower.result_ref,
                upper_result_ref=range_upper.result_ref,
                included_world_ids=tuple(row.world_id for row in models),
            ),
            hard_limits_pass=all(
                bound.status == "compliant" for model in models for bound in model.hard_bounds
            ),
            operational_limits=_operational(option, request.limits),
        )
    remaining = tuple(program_id for program_id in options if program_id not in readings)
    limitations = _closure_limitations(store, receipt, remaining)
    if any(
        bound.status == "unknown"
        for row in readings.values()
        for model in row.world_results
        for bound in model.hard_bounds
    ):
        limitations += ("mandatory_constraint_unestablished",)
    complete = not limitations
    feasible = tuple(
        row for row in readings.values() if row.hard_limits_pass and not row.operational_limits
    )
    # The frozen menu may arrive in a different order after serialization or a
    # regenerated search. Break exact outcome-and-cost ties by stable identity
    # so the same evidence cannot silently name a different incumbent.
    best = min(
        feasible,
        key=lambda row: (-row.conservative_level.exact(), row.spend, row.program_id),
        default=None,
    )
    level = best.conservative_level if best is not None else None
    ceiling_reading = min(
        feasible,
        key=lambda row: (
            -row.model_world_range.upper.exact(),
            row.program_id,
            row.model_world_range.upper_world_id,
        ),
        default=None,
    )
    model_ceiling = ceiling_reading.model_world_range.upper if ceiling_reading else None
    target = Fraction(request.target)
    required = ceil(target * denominator)
    reaching = tuple(row for row in feasible if row.conservative_level.exact() >= target)
    reached = bool(reaching)
    least_spend = min((row.spend for row in reaching), default=None)
    minimizers = tuple(sorted(row.program_id for row in reaching if row.spend == least_spend))
    scope = "minimum_over_frozen_menu" if complete else "best_found_over_observed_programs"
    pair_repairs = () if reached else _repairs(options, tuple(readings.values()), request)
    binding_resources = tuple(
        dict.fromkeys(
            row.operational_limits[0]
            for row in readings.values()
            if not reached
            and row.hard_limits_pass
            and row.conservative_level.exact() >= target
            and len(row.operational_limits) == 1
        )
    )
    hard_caps = []
    for key in sorted(basis.controlled_ids):
        rule = basis.required[key]
        if rule.slot_id != space.target_metric or rule.operator not in ("<", "<=", "=="):
            continue
        bound = check_measured_hard_bound(rule, basis.attached.get(key), {}, group_matches=True)
        if (
            bound.threshold is not None
            and bound.reason != "obligatory_condition_unattached_or_scope_mismatched"
        ):
            hard_caps.append(
                PolicyTargetLegalCeiling(
                    constraint_id=key,
                    rule_owner=basis.rule_owner,
                    rule_revision=basis.rule_revision,
                    operator=rule.operator,
                    limit=bound.threshold,
                )
            )
    legal_blocks_goal = any(
        cap.limit < request.target or (cap.operator == "<" and cap.limit == request.target)
        for cap in hard_caps
    )
    if reached:
        next_action = "use_reached_candidate"
        target_status = "witnessed_reachable"
    elif legal_blocks_goal:
        next_action = "confirm_legal_limit"
        target_status = "blocked_by_hard_legal_limit"
    elif not complete:
        next_action = "continue_remaining_programs"
        target_status = "unresolved"
    elif model_ceiling is not None and model_ceiling.exact() >= target:
        next_action = "review_model_world_sensitivity"
        target_status = "model_world_sensitive"
    else:
        next_action = "try_minimum_repair" if pair_repairs else "revise_declared_program_space"
        target_status = "unreachable_on_frozen_space"
    return PolicyTargetRead(
        result_ref=ref,
        space_ref=receipt.space_ref,
        decision_ref=space.decision_ref,
        cohort_alternative_id=space.cohort_alternative_id,
        world_refs=space.world_refs,
        base_world=space.base_world,
        target_metric=space.target_metric,
        outcome_slots=space.outcome_slots,
        outcome_basis=basis.outcome_basis,
        target=request.target,
        resource_id=space.resource_id,
        resource_unit=space.resource_unit,
        currency=space.currency,
        current_limits=request.limits,
        frontier_status="proved_on_frozen_space" if complete else "open",
        stop_reason=receipt.stop_reason,
        elapsed_seconds=receipt.elapsed_seconds,
        max_programs=request.max_programs,
        wall_seconds=request.wall_seconds,
        closure_ref=receipt.closure_ref,
        proof_limitations=limitations,
        total_program_ids=tuple(options),
        remaining_program_ids=remaining,
        readings=tuple(readings.values()),
        best_program_id=best.program_id if best else None,
        best_level=level,
        confirmed_ceiling=model_ceiling if complete else None,
        confirmed_ceiling_witness=(
            PolicyTargetModelCeilingWitness(
                program_id=ceiling_reading.program_id,
                world_id=ceiling_reading.model_world_range.upper_world_id,
                result_ref=ceiling_reading.model_world_range.upper_result_ref,
            )
            if complete and ceiling_reading is not None
            else None
        ),
        confirmed_ceiling_scope=(
            "complete_feasible_frozen_program_menu_across_declared_model_worlds"
            if complete and model_ceiling is not None
            else None
        ),
        required_successes=required,
        remaining_gap_count=max(0, required - level.successes) if level is not None else None,
        remaining_gap=_target_gap(target, level),
        least_spend_program_ids=minimizers,
        least_spend=least_spend,
        least_spend_scope=scope if reached else None,
        outcome_overlaps=_outcome_overlaps(masks, denominator),
        reaches_target=reached,
        target_status=target_status,
        hard_legal_ceiling=tuple(hard_caps),
        binding_resources=binding_resources,
        repairs=pair_repairs,
        minimum_repair=pair_repairs[0] if pair_repairs else None,
        minimum_repair_scope=scope if pair_repairs else None,
        next_action=next_action,
    )
