"""Define the Trinity intervention/governance artifact and its action vocabulary.

``PolicySpec`` is the policy-side boundary object in the Trinity contract: it
declares interventions, mechanism bindings, tunable parameters, and execution
schedules that should be evaluated against a fixed ``ProblemFrame`` and one or
more ``ModelSpec`` world models. Use this module when authoring the "what
should be changed" layer, not the "how the world evolves" layer.
"""

from __future__ import annotations

import heapq
from datetime import date
from enum import Enum
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import AwareDatetime, Field, model_validator

from polisyos.ir._internal.validation import (
    ensure_non_empty_dotted_path,
    ensure_unique_ids,
    validate_selector_expr,
)
from polisyos.ir.kernel.base import KernelModel
from polisyos.ir.observation.contracts import IdentificationMode, StrategicResponseChannel

if TYPE_CHECKING:
    from collections.abc import Iterator

    from polisyos.ir.governance.game_design import MechanismDesignSpec
    from polisyos.ir.governance.policy_composition import PolicyCompositionPlan
    from polisyos.ir.governance.schedule import ScheduleSpec
    from polisyos.ir.governance.selector_expr import SelectorExpr
    from polisyos.ir.governance.temporal_logic import TemporalPolicyConstraint
    from polisyos.ir.kernel.values import ParamValue
    from polisyos.ir.model_layer.types import TranslatableString
else:
    from polisyos.ir.governance.game_design import MechanismDesignSpec
    from polisyos.ir.governance.policy_composition import PolicyCompositionPlan
    from polisyos.ir.governance.schedule import ScheduleSpec
    from polisyos.ir.governance.selector_expr import SelectorExpr
    from polisyos.ir.governance.temporal_logic import TemporalPolicyConstraint
    from polisyos.ir.kernel.values import ParamValue
    from polisyos.ir.model_layer.types import TranslatableString

# Constants
ID_PATTERN = r"^[a-z][a-z0-9_]*$"
ARTIFACT_ID_PATTERN = r"^sha256:[a-f0-9]{64}$"
SCHEMA_VERSION_PATTERN = r"^\d+\.\d+$"
MAX_INTERVENTIONS = 100
MAX_MECHANISM_BINDINGS = 100
MAX_TEMPORAL_CONSTRAINTS = 64
MAX_SELECTOR_DEPTH = 10
MAX_SELECTOR_NODES = 50
MAX_PARAM_PATH_DEPTH = 16
ORDERED_POLICY_SPEC_SCHEMA_VERSION = "1.1"


class MechanismBinding(KernelModel):
    """Bind one or more interventions to an executable mechanism registry entry.

    This is the handshake between authored interventions and runtime mechanism
    implementations: search, compilation, and execution layers can override
    mechanism configuration without mutating the intervention payload itself.
    """

    binding_id: str = Field(..., pattern=ID_PATTERN)
    mechanism_id: str = Field(
        ..., pattern=ID_PATTERN, description="Reference to mechanism registry"
    )
    intervention_ids: list[str] = Field(
        ..., min_length=1, description="Interventions using this mechanism"
    )
    config_overrides: dict[str, Any] = Field(
        default_factory=dict, description="Mechanism-specific config overrides"
    )


class InterventionSpec(KernelModel):
    """Declare one policy action, its target selector, timing, and mechanism inputs.

    In Trinity terms this is an intervention/governance object, not a causal
    query intervention. It is used by policy compilation and schedule execution,
    while observation routing reads ``identification_mode`` and
    ``transmission_channels`` to decide which readiness checks and governance
    passes must run before evaluation.
    """

    intervention_id: str = Field(..., pattern=ID_PATTERN)
    kind: str = Field(..., pattern=ID_PATTERN, description="Mechanism type")
    target: SelectorExpr = Field(..., description="Agent/entity selector expression")
    schedule: ScheduleSpec = Field(..., description="Timing of intervention")
    params: dict[str, ParamValue] = Field(default_factory=dict, description="Mechanism parameters")
    priority: Annotated[int, Field(ge=0)] | None = Field(
        default=None, description="Execution priority (lower = earlier)"
    )
    execution_prerequisites: list[Annotated[str, Field(pattern=ID_PATTERN)]] = Field(
        default_factory=list,
        max_length=MAX_INTERVENTIONS - 1,
        exclude_if=lambda value: not value,
        description="Interventions that must complete in the same execution step.",
    )
    enabled: bool = Field(default=True, description="Whether intervention is active")
    lex_provision_ref: str | None = Field(
        default=None,
        max_length=200,
        description="Reference to the legal provision or lex artifact driving the intervention.",
    )
    target_population_type: str | None = Field(
        default=None,
        max_length=120,
        description="Population semantics used for policy targeting and evaluation.",
    )
    target_sector_ids: list[str] = Field(default_factory=list)
    target_region_ids: list[str] = Field(default_factory=list)
    measurement_expectations: dict[str, Any] = Field(default_factory=dict)
    identification_mode: IdentificationMode | None = None
    strategic_response_expected: bool = False
    transmission_channels: list[StrategicResponseChannel] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list, max_length=10)


class SyntheticDTRAction(KernelModel):
    """Choose the binary assignment used by a synthetic temporal DTR scaffold."""

    action_id: str = Field(..., pattern=ID_PATTERN)
    treatment_assignment: Literal[0, 1]


class SyntheticTemporalAdaptationRule(KernelModel):
    """Apply one predeclared signal rule at an explicit knowledge cutoff.

    This rule is available only for sequence-generated synthetic DTR scaffolds.
    It cannot alter supplied observed treatment assignments.
    """

    rule_id: str = Field(..., pattern=ID_PATTERN)
    rule_version: str = Field(..., min_length=1)
    observed_metric: str = Field(..., min_length=1)
    unit: str = Field(..., min_length=1)
    comparison: Literal["gt", "gte", "lt", "lte"]
    threshold: float = Field(allow_inf_nan=False)
    decision_at: AwareDatetime
    decision_deadline: AwareDatetime
    max_signal_age_seconds: int = Field(gt=0)
    on_trigger: SyntheticDTRAction
    on_no_trigger: SyntheticDTRAction
    on_missing: SyntheticDTRAction
    # Legacy binary assignments apply to the entire sequence. Per-member
    # changes must be explicit so that old histories keep their meaning.
    assignment_scope: Literal["sequence", "intervention"] = Field(
        default="sequence", exclude_if=lambda value: value == "sequence"
    )

    @model_validator(mode="after")
    def validate_decision_window(self) -> SyntheticTemporalAdaptationRule:
        if self.decision_deadline < self.decision_at:
            raise ValueError("adaptation_decision_deadline_precedes_decision")
        return self


class TemporalInterventionStep(KernelModel):
    """Declare one activation point in a sequential intervention program.

    Steps are sorted by ``effective_date`` inside
    ``TemporalInterventionSequence`` and may override mechanism parameters for a
    dynamic treatment regime run.
    """

    step_id: str = Field(..., pattern=ID_PATTERN)
    effective_date: str = Field(
        ...,
        pattern=r"^\d{4}-\d{2}(-\d{2})?$",
        description="ISO-like YYYY-MM or YYYY-MM-DD activation marker for the step.",
    )
    intervention_id: str = Field(..., pattern=ID_PATTERN)
    parameter_overrides: dict[str, ParamValue] = Field(default_factory=dict)
    adaptation_rule: SyntheticTemporalAdaptationRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    notes: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_effective_date(self) -> TemporalInterventionStep:
        try:
            _temporal_date_key(self.effective_date)
        except ValueError as exc:
            raise ValueError("effective_date must be a valid calendar month or date") from exc
        return self


class TemporalInterventionSequence(KernelModel):
    """Group ordered intervention steps for sequential or DTR-style execution.

    The sequence is consumed by observation compilers and causal runners that
    require ``IdentificationMode.SEQUENTIAL`` semantics. Validators enforce
    unique ``step_id`` values and monotone ``effective_date`` ordering so the
    runtime can replay the intervention path deterministically.
    """

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    sequence_id: str = Field(..., pattern=ID_PATTERN)
    dynamic_intervention_id: str = Field(..., pattern=ID_PATTERN)
    identification_mode: IdentificationMode = IdentificationMode.SEQUENTIAL
    strategic_response_expected: bool = False
    transmission_channels: list[StrategicResponseChannel] = Field(default_factory=list)
    steps: list[TemporalInterventionStep] = Field(..., min_length=1, max_length=128)
    notes: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_temporal_sequence(self) -> TemporalInterventionSequence:
        ensure_unique_ids(
            self.steps,
            key_fn=lambda step: step.step_id,
            label="temporal intervention step_id",
        )
        rules = [step.adaptation_rule for step in self.steps if step.adaptation_rule is not None]
        if any(rule.assignment_scope == "intervention" for rule in rules):
            if any(rule.assignment_scope != "intervention" for rule in rules):
                raise ValueError("temporal_program_assignment_scopes_mixed")
            if self.schema_version != "1.1":
                if "schema_version" in self.model_fields_set:
                    raise ValueError("temporal_program_requires_sequence_1_1")
                object.__setattr__(self, "schema_version", "1.1")
            if any(
                "synthetic_treatment_assignment" in step.parameter_overrides for step in self.steps
            ):
                raise ValueError("temporal_program_assignment_must_come_from_rule")
            if any(left.decision_at > right.decision_at for left, right in pairwise(rules)):
                raise ValueError("temporal_program_decisions_out_of_order")
        elif self.schema_version == "1.1":
            raise ValueError("temporal_program_requires_intervention_scope")
        effective_dates = [_temporal_date_key(step.effective_date) for step in self.steps]
        if effective_dates != sorted(effective_dates):
            raise ValueError("temporal intervention steps must be ordered by effective_date")
        for step, effective_date in zip(self.steps, effective_dates, strict=True):
            rule = step.adaptation_rule
            if rule is not None and (
                effective_date < rule.decision_at.date()
                or effective_date > rule.decision_deadline.date()
            ):
                raise ValueError("adaptive_step_effective_date_outside_decision_window")
        return self


def _temporal_date_key(value: str) -> date:
    """Parse supported month or day precision dates for temporal ordering."""
    if len(value) == 7:
        year, month = (int(part) for part in value.split("-"))
        return date(year, month, 1)
    return date.fromisoformat(value)


class ParameterSpec(KernelModel):
    """Expose one tunable intervention parameter to calibration and search.

    ``param_path`` points into ``InterventionSpec.params`` and optional bounds
    constrain feasible updates. Scientist calibration and sensitivity tooling
    should only mutate parameters marked ``tunable=True``.
    """

    param_id: str = Field(..., pattern=ID_PATTERN)
    intervention_id: str = Field(..., pattern=ID_PATTERN)
    param_path: str = Field(
        ..., description="Dot-separated path to parameter within intervention.params"
    )
    default_value: ParamValue = Field(..., description="Default/initial value")
    min_value: ParamValue | None = Field(None, description="Minimum allowed value")
    max_value: ParamValue | None = Field(None, description="Maximum allowed value")
    tunable: bool = Field(True, description="Whether parameter can be optimized")
    sensitivity_priority: Annotated[int, Field(ge=1, le=10)] = Field(
        default=5, description="Priority for sensitivity analysis (1=highest)"
    )

    @model_validator(mode="after")
    def validate_param_spec(self) -> ParameterSpec:
        ensure_non_empty_dotted_path(
            self.param_path,
            field_name="param_path",
            max_depth=MAX_PARAM_PATH_DEPTH,
        )
        return self


class CompiledLexIntervention(KernelModel):
    """Neutral compiled intervention contract shared across runtime owners."""

    intervention: InterventionSpec
    parameters: list[ParameterSpec] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PolicySearchLevel(str, Enum):
    """Neutral structure-to-narrative search-level contract."""

    STRUCTURE = "structure"
    PARAMETER = "parameter"
    NARRATIVE = "narrative"


class PolicySpec(KernelModel):
    """Define the Trinity intervention/governance contract for policy proposals.

    ``PolicySpec`` answers "which intervention is being proposed and under what
    execution semantics?" It should reference a stable ``ProblemFrame`` and can
    be iterated by search, optimization, or human authoring while ``ModelSpec``
    supplies alternative world-model assumptions. Use ``interventions`` for the
    authored action set, ``mechanism_bindings`` for runtime mechanism mapping,
    and ``parameters`` for calibration/search knobs.

    Attributes:
        policy_id: Stable identifier for the proposal candidate.
        problem_frame_ref: Optional content-addressed link to the ``ProblemFrame``
            this proposal is meant to satisfy.
        interventions: Concrete actions with selector, schedule, and mechanism
            parameters.
        mechanism_bindings: Explicit runtime mechanism bindings for one or more
            interventions.
        parameters: Tunable knobs exposed to calibration and sensitivity passes.
        global_schedule: Optional schedule override shared by all interventions.
    """

    schema_version: str = Field(default="1.0", pattern=SCHEMA_VERSION_PATTERN)

    # Identity
    policy_id: str = Field(..., pattern=ID_PATTERN, description="Unique policy identifier")

    # Reference to ProblemFrame (links "What" to "Why")
    problem_frame_ref: str | None = Field(
        default=None,
        pattern=ARTIFACT_ID_PATTERN,
        description="Reference to ProblemFrame artifact this policy addresses",
    )

    # Interventions
    interventions: list[InterventionSpec] = Field(
        default_factory=list,
        max_length=MAX_INTERVENTIONS,
        description="Policy interventions/actions",
    )

    # Mechanism Bindings
    mechanism_bindings: list[MechanismBinding] = Field(
        default_factory=list,
        max_length=MAX_MECHANISM_BINDINGS,
        description="Explicit mechanism bindings",
    )

    # Parameters (for calibration/sensitivity)
    parameters: list[ParameterSpec] = Field(
        default_factory=list,
        description="Tunable parameter specifications",
    )
    temporal_constraints: list[TemporalPolicyConstraint] = Field(
        default_factory=list,
        max_length=MAX_TEMPORAL_CONSTRAINTS,
        description="Temporal compliance/consistency constraints for the policy",
    )
    composition: PolicyCompositionPlan | None = Field(
        default=None,
        description="Optional multi-level override/composition metadata",
    )
    mechanism_design: MechanismDesignSpec | None = Field(
        default=None,
        description="Optional strategic/mechanism-design contract for the policy",
    )

    # Global Schedule (optional, for policy-level timing)
    global_schedule: ScheduleSpec | None = Field(
        default=None, description="Global policy schedule (overrides individual if set)"
    )

    # Metadata
    name: TranslatableString | None = Field(default=None, description="Human-readable policy name")
    description: str | None = Field(default=None, max_length=2000)
    labels: list[str] = Field(default_factory=list, max_length=20)
    version_tag: str | None = Field(default=None, max_length=50, description="Semantic version tag")
    notes: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def validate_policy_spec(self) -> PolicySpec:
        """Validate internal consistency of the policy spec."""

        ensure_unique_ids(
            self.interventions,
            key_fn=lambda item: item.intervention_id,
            label="intervention_id",
        )
        ensure_unique_ids(
            self.mechanism_bindings,
            key_fn=lambda item: item.binding_id,
            label="binding_id",
        )
        ensure_unique_ids(self.parameters, key_fn=lambda item: item.param_id, label="param_id")
        ensure_unique_ids(
            self.temporal_constraints,
            key_fn=lambda item: item.constraint_id,
            label="temporal constraint_id",
        )

        intervention_ids = {intervention.intervention_id for intervention in self.interventions}
        enabled_ids = {
            intervention.intervention_id
            for intervention in self.interventions
            if intervention.enabled
        }
        mechanism_ids = {binding.mechanism_id for binding in self.mechanism_bindings}
        for intervention in self.interventions:
            validate_selector_expr(
                intervention.target,
                label=f"intervention '{intervention.intervention_id}'",
                max_depth=MAX_SELECTOR_DEPTH,
                max_nodes=MAX_SELECTOR_NODES,
            )
            needs = intervention.execution_prerequisites
            if needs and self.schema_version != ORDERED_POLICY_SPEC_SCHEMA_VERSION:
                raise ValueError("execution_prerequisites_require_ordered_policy_schema")
            if len(needs) != len(set(needs)) or intervention.intervention_id in needs:
                raise ValueError("execution_prerequisites_are_not_distinct_predecessors")
            if not set(needs) <= intervention_ids or (
                intervention.enabled and not set(needs) <= enabled_ids
            ):
                raise ValueError("execution_prerequisite_intervention_unavailable")
        for binding in self.mechanism_bindings:
            for intervention_id in binding.intervention_ids:
                if intervention_id not in intervention_ids:
                    raise ValueError(
                        f"MechanismBinding '{binding.binding_id}' references "
                        f"unknown intervention '{intervention_id}'"
                    )

        for param in self.parameters:
            if param.intervention_id not in intervention_ids:
                raise ValueError(
                    f"ParameterSpec '{param.param_id}' references "
                    f"unknown intervention '{param.intervention_id}'"
                )

        if self.composition is not None:
            participating_policy_ids = {layer.policy_id for layer in self.composition.layers}
            if (
                self.policy_id not in participating_policy_ids
                and self.composition.base_policy_id != self.policy_id
            ):
                raise ValueError(
                    "composition must reference the current policy_id as base_policy_id "
                    "or as one of the composed layers"
                )

        if self.mechanism_design is not None:
            unknown_mechanisms = set(self.mechanism_design.mechanism_ids) - mechanism_ids
            if unknown_mechanisms:
                raise ValueError(
                    "mechanism_design references unknown mechanism_ids "
                    f"{sorted(unknown_mechanisms)}"
                )

        return self


class PolicyProgramPart(KernelModel):
    """One bounded policy fragment inside a versioned policy program."""

    part_id: str = Field(pattern=ID_PATTERN)
    policy: PolicySpec


class PolicyProgramLink(KernelModel):
    """A declared relation between two actions, with its source and condition."""

    link_id: str = Field(pattern=ID_PATTERN)
    source_intervention_id: str = Field(pattern=ID_PATTERN)
    target_intervention_id: str = Field(pattern=ID_PATTERN)
    relation: Literal["execution", "causal", "shared_resource", "constraint"]
    source_ref: str = Field(min_length=1)
    condition_ref: str | None = Field(default=None, min_length=1)


class PolicyProgram(KernelModel):
    """A complete declared set of bounded fragments and relations.

    Execution dependencies form a DAG. Causal and shared-resource relations
    remain distinct and require their own joint verification before a program
    can be relied on. The part list is a declared inventory, not proof that the
    original user request was completely interpreted.
    """

    schema_version: Literal["1.0"] = "1.0"
    program_id: str = Field(pattern=ID_PATTERN)
    version_tag: str = Field(min_length=1)
    source_ref: str = Field(min_length=1)
    problem_frame_ref: str | None = Field(default=None, pattern=ARTIFACT_ID_PATTERN)
    expected_part_ids: tuple[str, ...] = Field(min_length=1)
    parts: tuple[PolicyProgramPart, ...] = Field(min_length=1)
    links: tuple[PolicyProgramLink, ...] = ()

    @model_validator(mode="after")
    def validate_program(self) -> PolicyProgram:
        """Validate inventory, identities, references and execution topology."""
        expected = self.expected_part_ids
        actual = [part.part_id for part in self.parts]
        if len(set(expected)) != len(expected) or len(set(actual)) != len(actual):
            raise ValueError("policy_program_part_ids_not_unique")
        if set(expected) != set(actual):
            raise ValueError("policy_program_part_inventory_incomplete")

        actions: dict[str, InterventionSpec] = {}
        layers: dict[str, Any] = {}
        precedences: dict[int, str] = {}
        for part in self.parts:
            # Revalidate the supplied value, including a caller's model_copy or
            # a mutation of an otherwise frozen model's nested lists.
            policy = PolicySpec.model_validate(part.policy.model_dump(mode="python"))
            if policy.problem_frame_ref != self.problem_frame_ref:
                raise ValueError("policy_program_problem_frame_mismatch")
            for intervention in policy.interventions:
                if intervention.intervention_id in actions:
                    raise ValueError("policy_program_intervention_id_not_unique")
                actions[intervention.intervention_id] = intervention
            if policy.composition is not None:
                for layer in policy.composition.layers:
                    previous = layers.get(layer.layer_id)
                    if previous is not None and previous != layer:
                        raise ValueError("policy_program_layer_definition_conflict")
                    other = precedences.get(layer.precedence)
                    if other is not None and other != layer.layer_id:
                        raise ValueError("policy_program_layer_precedence_conflict")
                    layers[layer.layer_id] = layer
                    precedences[layer.precedence] = layer.layer_id

        if not actions:
            raise ValueError("policy_program_has_no_interventions")
        link_ids: set[str] = set()
        relations: set[tuple[str, str, str, str, str | None]] = set()
        for link in self.links:
            if link.link_id in link_ids:
                raise ValueError("policy_program_link_id_not_unique")
            link_ids.add(link.link_id)
            source = actions.get(link.source_intervention_id)
            target = actions.get(link.target_intervention_id)
            if source is None or target is None:
                raise ValueError("policy_program_link_intervention_missing")
            relation = (
                link.source_intervention_id,
                link.target_intervention_id,
                link.relation,
                link.source_ref,
                link.condition_ref,
            )
            if relation in relations:
                raise ValueError("policy_program_relation_not_unique")
            relations.add(relation)
            if link.relation == "execution" and target.enabled and not source.enabled:
                raise ValueError("policy_program_prerequisite_disabled")
        self._execution_order(actions)
        return self

    def iter_interventions(self) -> Iterator[tuple[str, InterventionSpec]]:
        """Yield every declared intervention alongside its source part."""
        for part in self.parts:
            for intervention in part.policy.interventions:
                yield part.part_id, intervention

    def execution_order(self) -> tuple[str, ...]:
        """Return a deterministic dependency order for active interventions."""
        checked = PolicyProgram.model_validate(self.model_dump(mode="python"))
        actions = {item.intervention_id: item for _, item in checked.iter_interventions()}
        return tuple(name for name in checked._execution_order(actions) if actions[name].enabled)

    def _execution_order(self, actions: dict[str, InterventionSpec]) -> tuple[str, ...]:
        outgoing: dict[str, set[str]] = {name: set() for name in actions}
        for action in actions.values():
            for predecessor in action.execution_prerequisites:
                outgoing[predecessor].add(action.intervention_id)
        for link in self.links:
            if link.relation == "execution":
                outgoing[link.source_intervention_id].add(link.target_intervention_id)

        indegree = dict.fromkeys(actions, 0)
        for successors in outgoing.values():
            for target in successors:
                indegree[target] += 1
        ready = [name for name, degree in indegree.items() if degree == 0]
        heapq.heapify(ready)
        order: list[str] = []
        while ready:
            source = heapq.heappop(ready)
            order.append(source)
            for target in sorted(outgoing[source]):
                indegree[target] -= 1
                if indegree[target] == 0:
                    heapq.heappush(ready, target)
        if len(order) != len(actions):
            raise ValueError("policy_program_execution_cycle:" + "->".join(_cycle_path(outgoing)))
        return tuple(order)


def _cycle_path(outgoing: dict[str, set[str]]) -> tuple[str, ...]:
    """Find a directed cycle without depending on Python's recursion depth."""
    completed: set[str] = set()
    for start in sorted(outgoing):
        if start in completed:
            continue
        path = [start]
        positions = {start: 0}
        stack = [iter(sorted(outgoing[start]))]
        while stack:
            target = next(stack[-1], None)
            if target is None:
                finished = path.pop()
                completed.add(finished)
                positions.pop(finished)
                stack.pop()
                continue
            if target in positions:
                return (*path[positions[target] :], target)
            if target not in completed:
                positions[target] = len(path)
                path.append(target)
                stack.append(iter(sorted(outgoing[target])))
    return ()
