"""Replay an N4 program denominator, native joint trials, and the resulting frontier."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from functools import partial
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, Self

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.compiler import CompileReport
from polisyos.core.contracts import (
    DataTrust,
    ExecPlan,
    ExecPlanRef,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryInputBindingsRef,
    ProgramGraph,
    SimulationResultRef,
    ValueOuterSet,
    VariableRepresentationRef,
)
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry.execute import (
    admit_execution_source,
    get_state_path,
    load_state_snapshot,
)
from polisyos.ir.trinity import ModelSpec, load_trinity_bundle_artifact
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.candidate_mechanism_registry import (
    CandidateMechanism,
    CandidateMechanismExclusion,
    ExploratoryProgramProjection,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_axes.executed_composition import (
    execute_composed_program,
    read_executed_composition,
)
from polisyos.runtime.quality.measured_decision_framing import verify_measured_decision_framing
from polisyos.runtime.quality.problem_framing import ProblemFramingRepository
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import (
    FiniteProgramAxis,
    FiniteProgramBudget,
    FiniteProgramCandidate,
    FiniteProgramOutcome,
    FiniteProgramRun,
    FiniteProgramTrial,
    MeasuredBoundReading,
    MeasuredDecisionResultRef,
    check_measured_hard_bound,
    finite_program_schedule,
    frontier_for_trials,
    read_measured_decision,
    run_finite_program_search,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.core.contracts import StateSnapshotRef
    from polisyos.core.registry import RegistryBundleContent
    from polisyos.ir.governance import ConstraintSpec
    from polisyos.pdc import WorldModelRecord
    from polisyos.scientist.policy_design import CurrentPolicyTrust, MeasuredDecisionResult

_PortfolioVersion = Literal[
    "policyos.runtime.design_search_portfolio.v1",
    "policyos.runtime.design_search_portfolio.v2",
]
_VERSION: _PortfolioVersion = "policyos.runtime.design_search_portfolio.v2"
type _ModelCounts = dict[str, dict[str, tuple[int, int]]]
type _PortfolioCounts = dict[str, _ModelCounts]
_KIND = "runtime.quality.design_search_portfolio"
_TRIAL_KIND = "runtime.quality.design_search_joint_trial"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_EXACT_PRODUCER = ProducerInfo(component=__name__, version="2.0")
_CANON = CanonSpec(forbid_floats=False, exclude_none=False)
_ID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_:-]{1,120}$")]
_Text = Annotated[str, Field(min_length=1)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DesignSearchMetric(_Record):
    """Bind a typed policy measure to a simulated slot and finite cohort selector."""

    metric_id: _ID
    definition_ref: VariableRepresentationRef
    slot_id: _Text
    slot_unit: _Text
    population_ref: _Text
    population_positions: tuple[Annotated[int, Field(ge=0, strict=True)], ...] = ()
    threshold: FiniteFloat | None = None

    @model_validator(mode="after")
    def _unique_positions(self) -> Self:
        if len(set(self.population_positions)) != len(self.population_positions):
            raise ValueError("design_search_population_position_duplicate")
        return self


class DesignSearchProgram(_Record):
    """Select compiled views and retain the provisional approximation explicitly."""

    candidate_id: _ID
    compile_reports: dict[_ID, ArtifactRef]
    approximation: FiniteFloat | None = None


class DesignSearchRequest(_Record):
    """Select a finite N4 registry, measured decision, worlds, and a trial budget."""

    registry_ref: ArtifactRef
    world_ref: ArtifactRef
    decision_ref: MeasuredDecisionResultRef
    model_worlds: dict[_ID, ArtifactRef] = Field(min_length=1, max_length=8)
    axes: tuple[FiniteProgramAxis, ...] = Field(min_length=1, max_length=16)
    metrics: tuple[DesignSearchMetric, ...] = Field(min_length=1, max_length=32)
    programs: tuple[DesignSearchProgram, ...] = Field(min_length=1, max_length=512)
    budget: FiniteProgramBudget
    strategy: Literal["approximation_first", "coverage_reserved"] = "coverage_reserved"
    seed: Annotated[int, Field(ge=0, le=2**31 - 1, strict=True)] = 0
    local_tariff_per_work_unit: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)] | None = None

    @model_validator(mode="after")
    def _check_inputs(self) -> Self:
        if len({row.candidate_id for row in self.programs}) != len(self.programs):
            raise ValueError("design_search_program_repeated")
        if len({row.metric_id for row in self.metrics}) != len(self.metrics):
            raise ValueError("design_search_metric_repeated")
        if len({row.metric_id for row in self.axes}) != len(self.axes):
            raise ValueError("design_search_axis_repeated")
        if any(not row.compile_reports.keys() <= self.model_worlds.keys() for row in self.programs):
            raise ValueError("design_search_model_not_in_selected_denominator")
        refs = [
            self.registry_ref,
            self.world_ref,
            self.decision_ref,
            *self.model_worlds.values(),
            *(ref for row in self.programs for ref in row.compile_reports.values()),
        ]
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("design_search_requires_selected_artifacts")
        identities = {artifact_ref_identity_key(ref) for ref in self.model_worlds.values()}
        if (
            len(identities) != len(self.model_worlds)
            or artifact_ref_identity_key(self.world_ref) not in identities
        ):
            raise ValueError("design_search_world_denominator_mismatch")
        return self


class _ModelAttempt(_Record):
    model_id: _ID
    result_ref: SimulationResultRef | None = None
    composition_ref: ArtifactRef | None = None
    semantic_limitations: tuple[_Text, ...] = ()
    failure: (
        Literal["compile_missing", "native_execution_refused", "temporal_horizon_unsupported"]
        | None
    ) = None

    @model_validator(mode="after")
    def _exclusive_result(self) -> Self:
        if (self.result_ref is None) == (self.failure is None) or (
            self.composition_ref is not None and self.result_ref is None
        ):
            raise ValueError("design_search_model_attempt_terminal_ambiguous")
        if self.semantic_limitations != tuple(sorted(set(self.semantic_limitations))):
            raise ValueError("design_search_semantic_limitations_not_canonical")
        return self


class _JointTrial(_Record):
    ARTIFACT_KIND: ClassVar[str] = _TRIAL_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.DesignSearchJointTrial"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.2"

    registry_ref: ArtifactRef
    decision_ref: MeasuredDecisionResultRef
    candidate_id: _ID
    worlds: dict[str, ArtifactRef]
    compile_reports: dict[str, ArtifactRef]
    attempts: tuple[_ModelAttempt, ...]


class _LegacyModelAttempt(_Record):
    """Read the original trial record shape without changing its meaning."""

    model_id: _ID
    result_ref: SimulationResultRef | None = None
    composition_ref: ArtifactRef | None = None
    failure: Literal["compile_missing", "native_execution_refused"] | None = None

    @model_validator(mode="after")
    def _exclusive_result(self) -> Self:
        if (self.result_ref is None) == (self.failure is None) or (
            self.composition_ref is not None and self.result_ref is None
        ):
            raise ValueError("design_search_model_attempt_terminal_ambiguous")
        return self


class _LegacyJointTrial(_Record):
    """Retain read compatibility for already persisted one-step portfolio trials."""

    ARTIFACT_KIND: ClassVar[str] = _TRIAL_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.DesignSearchJointTrial"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    registry_ref: ArtifactRef
    decision_ref: MeasuredDecisionResultRef
    candidate_id: _ID
    worlds: dict[str, ArtifactRef]
    compile_reports: dict[str, ArtifactRef]
    attempts: tuple[_LegacyModelAttempt, ...]


class _Legacy11ModelAttempt(_Record):
    """Read selected v1.1 native attempts before semantic limitations were retained."""

    model_id: _ID
    result_ref: SimulationResultRef | None = None
    composition_ref: ArtifactRef | None = None
    failure: (
        Literal["compile_missing", "native_execution_refused", "temporal_horizon_unsupported"]
        | None
    ) = None

    @model_validator(mode="after")
    def _exclusive_result(self) -> Self:
        if (self.result_ref is None) == (self.failure is None) or (
            self.composition_ref is not None and self.result_ref is None
        ):
            raise ValueError("design_search_model_attempt_terminal_ambiguous")
        return self


class _Legacy11JointTrial(_Record):
    """Retain read compatibility for persisted v1.1 one-step portfolio trials."""

    ARTIFACT_KIND: ClassVar[str] = _TRIAL_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.DesignSearchJointTrial"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.1"

    registry_ref: ArtifactRef
    decision_ref: MeasuredDecisionResultRef
    candidate_id: _ID
    worlds: dict[str, ArtifactRef]
    compile_reports: dict[str, ArtifactRef]
    attempts: tuple[_Legacy11ModelAttempt, ...]


class _PortfolioRecord(_Record):
    ARTIFACT_KIND: ClassVar[str] = _KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.DesignSearchPortfolio"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "2.0"
    ARTIFACT_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0", "2.0")

    rule_version: _PortfolioVersion = _VERSION
    request: DesignSearchRequest
    run: FiniteProgramRun


class DesignSearchRead(_Record):
    """Fresh candidate comparison on exact selected worlds and ordinary native results."""

    search_ref: ArtifactRef
    rule_version: _PortfolioVersion
    protected_cohort_scope: Literal["not_applicable", "selected_scenario", "historical_unbound"]
    measurement_counts: _PortfolioCounts = Field(
        description="Threshold hits and selected population per candidate, model and metric.",
    )
    request: DesignSearchRequest
    axes: tuple[FiniteProgramAxis, ...]
    model_ids: tuple[str, ...]
    trials: tuple[FiniteProgramTrial, ...]
    candidate_exclusions: tuple[CandidateMechanismExclusion, ...]
    selected_program_refs: dict[str, ArtifactRef] = Field(
        default_factory=dict,
        exclude_if=lambda refs: not refs,
        description="Exact authored choice for each candidate in a multi-option comparison.",
    )
    model_projection: ExploratoryProgramProjection | None = None
    frontier_ids: tuple[str, ...]
    frontier_exactness: Literal["exact_for_requested_programs", "observed_subset_only"] = Field(
        description=(
            "Whether the frontier covers every program in the request or only the completed "
            "trials. Registry-level exclusions remain represented by coverage and reasons."
        )
    )
    unassessed_candidate_ids: tuple[str, ...] = Field(
        description=(
            "Requested programs with an open or limited trial, or an exclusion whose source "
            "has not been verified by this reader."
        )
    )
    semantic_limitations: dict[str, dict[str, tuple[str, ...]]] = Field(
        description=(
            "Exact compiler governance constraint IDs that were not lowered for a selected "
            "candidate and world. Their presence limits the trial without proving infeasibility."
        )
    )
    dominated_by: dict[str, tuple[str, ...]]
    value_sets: dict[str, ValueOuterSet]
    coverage: Literal["complete_selected_finite_space", "open_selected_finite_space"]
    temporal_scope: Literal["single_native_step_only"] = "single_native_step_only"
    actual_work_units: int
    local_compute_charge: Decimal | None
    attempts: int
    completed_model_trials: int
    distinct_mechanisms_available: int
    distinct_mechanisms_executed: int
    first_useful_candidate_id: str | None
    first_useful_ns: int | None
    native_result_refs: dict[str, dict[str, SimulationResultRef]]
    composition_refs: dict[str, dict[str, ArtifactRef]]
    checked_constraints: dict[str, dict[str, tuple[MeasuredBoundReading, ...]]]
    run: FiniteProgramRun
    authority_purpose: Literal["candidate_portfolio_comparison"] = "candidate_portfolio_comparison"
    may_not_use_for: tuple[str, ...] = (
        "population_effect_authority",
        "legal_compliance",
        "authorized_social_ranking",
        "publication_authority",
        "unbounded_optimality",
        "multi_period_effect_or_capacity_feasibility",
    )

    def frontier_without(self, excluded: frozenset[str]) -> tuple[str, ...]:
        """Repeat the same bounded comparison after removing reviewed candidates."""
        if not excluded <= {row.candidate_id for row in self.trials}:
            raise ValueError("design_search_unknown_candidate_exclusion")
        return _portfolio_frontier(
            self.request,
            self.model_ids,
            tuple(trial for trial in self.trials if trial.candidate_id not in excluded),
        )[0]

    def require_current_comparison(self) -> None:
        """Require a reissued comparison before reusing a rounded historical frontier."""
        if self.rule_version != _VERSION or self.protected_cohort_scope == "historical_unbound":
            raise ValueError("design_search_historical_portfolio_requires_reissue")

    @field_validator("value_sets", mode="before")
    @classmethod
    def _replay_value_sets(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        return {
            key: ValueOuterSet.from_persisted_payload(
                payload, expected_numerical_profile="policyos.value_outer_set.numeric.v2"
            )
            if isinstance(payload, Mapping) and "width" in payload
            else payload
            for key, payload in value.items()
        }

    @model_validator(mode="after")
    def _frontier_scope_matches_trials(self) -> Self:
        requested_ids = tuple(sorted(program.candidate_id for program in self.request.programs))
        trial_ids = tuple(sorted(row.candidate_id for row in self.trials))
        if trial_ids != requested_ids:
            raise ValueError("design_search_frontier_trial_denominator_mismatch")
        if self.trials != self.run.trials:
            raise ValueError("design_search_frontier_run_trial_mismatch")
        expected_counts = {
            metric.metric_id
            for metric in self.request.metrics
            if metric.threshold is not None and self.rule_version == _VERSION
        }
        counted_rows = {
            row.candidate_id for row in self.trials if row.model_values and expected_counts
        }
        if self.measurement_counts.keys() != counted_rows:
            raise ValueError("design_search_count_candidate_mismatch")
        for row in self.trials:
            if row.candidate_id not in counted_rows:
                continue
            by_model = self.measurement_counts[row.candidate_id]
            if by_model.keys() != row.model_values.keys():
                raise ValueError("design_search_count_model_mismatch")
            for model, measures in by_model.items():
                if measures.keys() != expected_counts or any(
                    not 0 <= hits <= size
                    or not size
                    or hits / size != row.model_values[model].get(metric)
                    for metric, (hits, size) in measures.items()
                ):
                    raise ValueError("design_search_count_observation_mismatch")
        expected_unassessed = tuple(
            sorted(
                row.candidate_id
                for row in self.trials
                if row.status in {"open", "limited", "excluded"}
            )
        )
        expected_exactness = (
            "observed_subset_only" if expected_unassessed else "exact_for_requested_programs"
        )
        if (
            self.unassessed_candidate_ids != expected_unassessed
            or self.frontier_exactness != expected_exactness
        ):
            raise ValueError("design_search_frontier_scope_mismatch")
        expected_limitations: dict[str, dict[str, tuple[str, ...]]] = {}
        for trial in self.trials:
            by_model: dict[str, tuple[str, ...]] = {}
            for model_id in self.model_ids:
                marker = f"{model_id}:governance_constraint_not_lowered:"
                ids = tuple(
                    sorted(
                        reason[len(marker) :]
                        for reason in trial.reasons
                        if reason.startswith(marker) and len(reason) > len(marker)
                    )
                )
                if ids:
                    by_model[model_id] = ids
            if by_model:
                expected_limitations[trial.candidate_id] = by_model
        if self.semantic_limitations != expected_limitations:
            raise ValueError("design_search_semantic_limitations_scope_mismatch")
        return self


@dataclass(frozen=True, slots=True)
class _PreparedCompile:
    request: ExecuteRequest | None
    semantic_limitations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _PreparedPortfolio:
    worlds: dict[str, WorldModelRecord]
    programs: tuple[FiniteProgramCandidate, ...]
    decision: MeasuredDecisionResult
    registry_exclusions: tuple[CandidateMechanismExclusion, ...]
    selected_program_refs: dict[str, ArtifactRef]
    protected_cohort_scope: Literal["not_applicable", "selected_scenario", "historical_unbound"]
    model_projection: ExploratoryProgramProjection | None
    required_bounds: dict[str, ConstraintSpec]
    attached_bounds: dict[str, ConstraintSpec]
    planned: dict[str, dict[str, _PreparedCompile]]
    single_step_unsupported: frozenset[str]


def _put(
    store: FileSystemCAS, value: _JointTrial | _PortfolioRecord, inputs: list[InputRef]
) -> ArtifactRef:
    portfolio = isinstance(value, _PortfolioRecord)
    exact = isinstance(value, _PortfolioRecord) and value.rule_version == _VERSION
    return store.put_json(
        value.model_dump(mode="json"),
        PutOptions(
            kind=value.ARTIFACT_KIND,
            media_type=value.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=value.ARTIFACT_SCHEMA_NAME,
                version="1.0" if portfolio and not exact else value.ARTIFACT_SCHEMA_VERSION,
            ),
            producer=_EXACT_PRODUCER if exact else _PRODUCER,
            inputs=inputs,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _verify_inputs(
    store: FileSystemCAS,
    ref: ArtifactRef,
    inputs: list[InputRef],
    *,
    portfolio_rule: _PortfolioVersion | None = None,
) -> None:
    manifest = store.get_manifest(ref)
    producer = _EXACT_PRODUCER if portfolio_rule == _VERSION else _PRODUCER
    if portfolio_rule is not None and manifest.artifact_schema != SchemaInfo(
        name=_PortfolioRecord.ARTIFACT_SCHEMA_NAME, version=producer.version
    ):
        raise ValueError("design_search_portfolio_rule_schema_mismatch")
    if manifest.producer != producer or sorted(
        manifest.inputs, key=lambda edge: edge.role
    ) != sorted(inputs, key=lambda edge: edge.role):
        raise ValueError("design_search_selected_producer_or_lineage_mismatch")


def _portfolio_inputs(record: _PortfolioRecord) -> list[InputRef]:
    request = record.request
    return [
        input_ref_from_artifact_ref(request.registry_ref, role="candidate_registry"),
        input_ref_from_artifact_ref(request.decision_ref, role="measured_decision"),
        *(
            input_ref_from_artifact_ref(ref, role=f"model_{index}")
            for index, model in enumerate(sorted(request.model_worlds))
            for ref in (request.model_worlds[model],)
        ),
        *(
            input_ref_from_artifact_ref(ref, role=f"compiled_{i}_{model}")
            for i, program in enumerate(request.programs)
            for model, ref in sorted(program.compile_reports.items())
        ),
        *(
            input_ref_from_artifact_ref(row.joint_result_ref, role=f"joint_trial_{i}")
            for i, row in enumerate(record.run.trials)
            if row.joint_result_ref is not None
        ),
    ]


def _trial_inputs(trial: _JointTrial) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(trial.registry_ref, role="candidate_registry"),
        input_ref_from_artifact_ref(trial.decision_ref, role="measured_decision"),
        *(
            input_ref_from_artifact_ref(ref, role=f"model_{i}")
            for i, model in enumerate(sorted(trial.worlds))
            for ref in (trial.worlds[model],)
        ),
        *(
            input_ref_from_artifact_ref(ref, role=f"compiled_{model}")
            for model, ref in sorted(trial.compile_reports.items())
        ),
        *(
            input_ref_from_artifact_ref(row.result_ref, role=f"executed_{i}")
            for i, row in enumerate(trial.attempts)
            if row.result_ref is not None
        ),
        *(
            input_ref_from_artifact_ref(row.composition_ref, role=f"composition_{i}")
            for i, row in enumerate(trial.attempts)
            if row.composition_ref is not None
        ),
    ]


def _load_joint_trial(store: FileSystemCAS, ref: ArtifactRef) -> _JointTrial:
    """Read current trials and preserve replay of the original one-step schema."""
    manifest = store.get_manifest(ref)
    if not store.verify(ref).ok:
        raise ValueError("design_search_joint_trial_unverified")
    if manifest.artifact_schema == SchemaInfo(
        name=_JointTrial.ARTIFACT_SCHEMA_NAME,
        version=_LegacyJointTrial.ARTIFACT_SCHEMA_VERSION,
    ):
        legacy = _LegacyJointTrial.model_validate(load_core_json_artifact(store, ref))
        return _JointTrial.model_validate(legacy.model_dump(mode="python"))
    if manifest.artifact_schema == SchemaInfo(
        name=_JointTrial.ARTIFACT_SCHEMA_NAME,
        version=_Legacy11JointTrial.ARTIFACT_SCHEMA_VERSION,
    ):
        legacy = _Legacy11JointTrial.model_validate(load_core_json_artifact(store, ref))
        return _JointTrial.model_validate(legacy.model_dump(mode="python"))
    return validate_core_model_json_artifact(_JointTrial, store, ref)


def _supports_single_native_step(schedules: tuple[Mapping[str, object], ...]) -> bool:
    """Return whether every action is explicitly active for exactly Foundry step zero."""
    if not schedules:
        return False
    for schedule in schedules:
        start = schedule.get("start_step")
        end = schedule.get("end_step")
        duration = schedule.get("duration_steps")
        if (
            type(start) is not int
            or start != 0
            or (end is not None and (type(end) is not int or end != 0))
            or (duration is not None and (type(duration) is not int or duration != 1))
            or (end is None and duration is None)
        ):
            return False
    return True


def _scope_keys(world: WorldModelRecord) -> tuple[str, str, str, str]:
    return (
        world.region_or_jurisdiction,
        world.population_scope,
        world.valid_time_scope,
        world.tx_time_scope,
    )


def _verify_candidate_action_world_binding(
    candidate: CandidateMechanism,
    world: WorldModelRecord,
    registry: RegistryBundleContent,
) -> None:
    """Reconcile candidate action claims with the exact world registry before compile use."""
    active_operators = Counter(
        action.kind for action in candidate.policy.interventions if action.enabled
    )
    recorded_operators = Counter(action.operator for action in candidate.actions)
    if active_operators != recorded_operators:
        raise ValueError("design_search_candidate_action_denominator_mismatch")

    registered_slot_ids = set(registry.slot_registry.slots)
    for action in candidate.actions:
        mechanism_id = action.direct_change.get("registered_mechanism")
        mechanism = registry.mechanism_registry.mechanisms.get(action.operator)
        if mechanism_id != action.operator or mechanism is None:
            raise ValueError("design_search_candidate_mechanism_registration_mismatch")
        reads_slots = tuple(sorted(mechanism.reads_slots))
        writes_slots = tuple(sorted(mechanism.writes_slots))
        if action.reads_slots != reads_slots or action.writes_slots != writes_slots:
            raise ValueError("design_search_candidate_mechanism_io_mismatch")
        if not set(reads_slots).union(writes_slots) <= registered_slot_ids:
            raise ValueError("design_search_candidate_registry_slot_unresolved")
        if (
            action.target_slot not in mechanism.writes_slots
            or action.target_slot not in registered_slot_ids
            or world.slot_binding(action.target_slot) is None
        ):
            raise ValueError("design_search_candidate_target_slot_unresolved")


def _compile_input(
    store: FileSystemCAS,
    *,
    candidate: CandidateMechanism,
    case_id: str,
    report_ref: ArtifactRef,
    world: WorldModelRecord,
    seed: int,
) -> _PreparedCompile | None:
    if report_ref.kind != "compiler.compile_report":
        raise ValueError("design_search_wrong_compile_artifact_kind")
    manifest = store.get_manifest(report_ref)
    payload = load_core_json_artifact(store, report_ref)
    report = CompileReport.model_validate(payload)
    if not store.verify(report_ref).ok or manifest.artifact_schema != SchemaInfo(
        name="polisyos.core.CompileReport", version=report.schema_version
    ):
        raise ValueError("design_search_unverified_compile_report")
    views = world_model_artifact_views(world)
    registry = load_registry_bundle_content(store, views.registry_bundle_ref)
    _verify_candidate_action_world_binding(candidate, world, registry)
    report_inputs_match = _compile_report_input_edges_match(manifest.inputs, report)
    if not report.ok:
        semantic_limitations = (
            _compile_semantic_limitations(report.semantic_closure_notes)
            if report_inputs_match
            and _failed_compile_report_matches_selected_scope(
                store,
                report,
                candidate=candidate,
                case_id=case_id,
                expected_registry_ref=views.registry_bundle_ref,
                expected_model_spec_ref=views.model_spec_ref,
            )
            else ()
        )
        return _PreparedCompile(request=None, semantic_limitations=semantic_limitations)
    if not report_inputs_match:
        raise ValueError("design_search_compile_selected_inputs_mismatch")
    policy_ref, registry_ref, graph_ref, plan_ref, lowered_ref = (
        report.policy_ref,
        report.registry_bundle_ref,
        report.program_graph_ref,
        report.exec_plan_ref,
        report.lowered_ir_ref,
    )
    if (
        policy_ref is None
        or registry_ref is None
        or graph_ref is None
        or plan_ref is None
        or lowered_ref is None
    ):
        raise ValueError("design_search_compiler_output_incomplete")
    if any(
        ref.manifest_profile_sha256 is None
        for ref in (policy_ref, registry_ref, graph_ref, plan_ref, lowered_ref)
    ):
        raise ValueError("design_search_compile_selected_inputs_mismatch")
    if artifact_ref_identity_key(registry_ref) != artifact_ref_identity_key(
        views.registry_bundle_ref
    ):
        raise ValueError("design_search_compile_world_registry_mismatch")
    bundle = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), policy_ref)
    plan = validate_core_model_json_artifact(ExecPlan, store, plan_ref)
    program = validate_core_model_json_artifact(ProgramGraph, store, graph_ref)
    model = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))
    if (
        bundle.problem_frame.problem_id != case_id
        or bundle.model_spec != model
        or bundle.policy_spec.model_dump(mode="json") != candidate.policy.model_dump(mode="json")
        or artifact_ref_identity_key(plan.program_ref) != artifact_ref_identity_key(graph_ref)
        or artifact_ref_identity_key(program.ir_ref) != artifact_ref_identity_key(policy_ref)
        or program.lowered_ir_ref is None
        or artifact_ref_identity_key(program.lowered_ir_ref)
        != artifact_ref_identity_key(lowered_ref)
    ):
        raise ValueError("design_search_compilation_does_not_execute_selected_candidate")
    semantic_limitations = _compile_semantic_limitations(report.semantic_closure_notes)
    if not set(semantic_limitations).issubset(
        row.constraint_id for row in bundle.problem_frame.soft_constraints
    ):
        raise ValueError("design_search_compile_unbound_constraint_note")
    return _PreparedCompile(
        request=ExecuteRequest(
            exec_plan_ref=ExecPlanRef.model_validate(plan_ref.model_dump()),
            registry_bundle_ref=views.registry_bundle_ref,
            input_bindings_ref=FoundryInputBindingsRef.model_validate(
                views.input_bindings_ref.model_dump()
            ),
            exec_config=FoundryExecConfig(seed=seed, max_steps=1),
            return_selected_profile=True,
        ),
        semantic_limitations=semantic_limitations,
    )


def _compile_report_input_edges_match(inputs: list[InputRef], report: CompileReport) -> bool:
    """Return whether every available report reference has its exact persisted input edge."""
    for role, ref in (
        ("ir", report.policy_ref),
        ("registry_bundle", report.registry_bundle_ref),
        ("link_report", report.link_report_ref),
        ("lowered_ir", report.lowered_ir_ref),
        ("program_graph", report.program_graph_ref),
        ("exec_plan", report.exec_plan_ref),
        ("slot_layout", report.slot_layout_ref),
        ("treasury_plan", report.treasury_plan_ref),
    ):
        if ref is None:
            continue
        expected = input_ref_from_artifact_ref(ref, role=role)
        if [edge for edge in inputs if edge.role == role] != [expected]:
            return False
    return True


def _failed_compile_report_matches_selected_scope(
    store: FileSystemCAS,
    report: CompileReport,
    *,
    candidate: CandidateMechanism,
    case_id: str,
    expected_registry_ref: ArtifactRef,
    expected_model_spec_ref: ArtifactRef,
) -> bool:
    """Require exact candidate and world bindings before exposing failed-report notes."""
    policy_ref = report.policy_ref
    registry_ref = report.registry_bundle_ref
    if (
        policy_ref is None
        or registry_ref is None
        or policy_ref.manifest_profile_sha256 is None
        or registry_ref.manifest_profile_sha256 is None
    ):
        return False
    if artifact_ref_identity_key(registry_ref) != artifact_ref_identity_key(expected_registry_ref):
        return False
    try:
        bundle = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), policy_ref)
        model = ModelSpec.model_validate(load_core_json_artifact(store, expected_model_spec_ref))
    except (KeyError, TypeError, ValueError):
        return False
    return (
        bundle.problem_frame.problem_id == case_id
        and set(_compile_semantic_limitations(report.semantic_closure_notes)).issubset(
            row.constraint_id for row in bundle.problem_frame.soft_constraints
        )
        and bundle.model_spec == model
        and bundle.policy_spec.model_dump(mode="json") == candidate.policy.model_dump(mode="json")
    )


def _compile_semantic_limitations(notes: list[str]) -> tuple[str, ...]:
    prefix = "governance_constraint_not_lowered:"
    identifiers = set()
    for note in notes:
        if note.startswith(prefix):
            constraint_id = note[len(prefix) :]
            if not constraint_id:
                raise ValueError("design_search_compiler_governance_constraint_id_missing")
            identifiers.add(constraint_id)
    return tuple(sorted(identifiers))


def _strategy_family(candidate: CandidateMechanism, *, rule_version: str) -> str:
    actions = []
    for action in candidate.actions:
        structure = action.model_dump(mode="json", exclude={"direct_change"})
        if rule_version == "n4.bounded_mechanism_identity.v2":
            # Preserve family IDs emitted by the previous candidate identity rule.
            structure["mechanism_bindings"] = action.direct_change.get("mechanism_bindings", [])
        elif rule_version == "n4.bounded_mechanism_identity.v3":
            structure["registered_mechanism"] = action.direct_change.get("registered_mechanism")
            structure["parameters"] = action.direct_change.get("parameters", {})
        else:
            raise ValueError("design_search_candidate_rule_version_unsupported")
        actions.append(structure)
    return gy_content_hash({"actions": actions, "composition": candidate.policy.composition})


def _prepare(
    store: FileSystemCAS, request: DesignSearchRequest, trust: CurrentPolicyTrust
) -> _PreparedPortfolio:
    registry = read_candidate_mechanism_registry(store, request.registry_ref, trust=trust)
    decision = read_measured_decision(
        store, request.decision_ref, verify_framing=partial(verify_measured_decision_framing, store)
    )
    frame = decision.selection.selected_framing
    registry_scope = registry.request
    observed = read_temporal_policy_baseline(store, registry_scope.baseline_ref, trust=trust)
    if (
        frame is None
        or artifact_ref_identity_key(frame.selection_ref)
        != artifact_ref_identity_key(registry_scope.selection_ref)
        or (frame.tenant_id, frame.cell_id, frame.job_id, frame.run_id)
        != (
            registry_scope.tenant_id,
            registry_scope.cell_id,
            registry_scope.job_id,
            registry_scope.run_id,
        )
        or artifact_ref_identity_key(observed.request.world_ref)
        != artifact_ref_identity_key(request.world_ref)
    ):
        raise ValueError("design_search_closed_predecessor_scope_mismatch")
    problem = ProblemFramingRepository(store).read_selected_problem(
        registry_scope.selection_ref,
        tenant_id=frame.tenant_id,
        cell_id=frame.cell_id,
        job_id=frame.job_id,
        run_id=frame.run_id,
    )
    if decision.case_id != problem.design_problem_id:
        raise ValueError("design_search_frame_case_mismatch")
    canonical = {
        obj.metric_id: (decision.measurement_definitions[obj.metric_id].unit, obj.direction.value)
        for obj in decision.objectives
    }
    if {axis.metric_id: (axis.unit, axis.direction) for axis in request.axes} != canonical:
        raise ValueError("design_search_objective_unit_or_direction_mismatch")
    specification = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(store), decision.frame_ref
    ).problem_frame
    attached = {rule.constraint_id: rule for rule in specification.hard_constraints}
    rules = decision.controlling_rule
    required = dict(attached)
    if rules is not None:
        required.update((item.constraint_id, item) for item in rules.constraints)
    required_metrics = set(canonical) | {item.slot_id for item in required.values()}
    if {source.metric_id for source in request.metrics} != required_metrics:
        raise ValueError("design_search_metric_denominator_mismatch")

    worlds = {
        name: load_world_model_record(store, ref)
        for name, ref in sorted(request.model_worlds.items())
    }
    if len({_scope_keys(item) for item in worlds.values()}) != 1:
        raise ValueError("design_search_world_scope_mismatch")
    for source in request.metrics:
        profile = decision.measurement_definitions[source.metric_id]
        if (
            profile.representation_ref != source.definition_ref
            or profile.population_ref != source.population_ref
        ):
            raise ValueError("design_search_metric_population_basis_mismatch")
        if source.threshold is None and source.slot_unit != profile.unit:
            raise ValueError("design_search_metric_slot_unit_mismatch")
        if source.threshold is not None and profile.unit != "ratio":
            raise ValueError("design_search_threshold_requires_ratio_measure")
        for world in worlds.values():
            slot = world.slot_binding(source.slot_id)
            if slot is None or slot.unit != source.slot_unit:
                raise ValueError("design_search_world_metric_slot_unit_mismatch")

    # A numeric row index has no identity outside a selected native world.
    # Only the independently reopened local constraint can fix its cohort.
    cohort_scope: Literal["not_applicable", "selected_scenario", "historical_unbound"] = (
        "not_applicable"
    )
    if rules is not None and rules.protected_groups:
        if not rules.scenario_world_refs:
            cohort_scope = "historical_unbound"
        else:
            if {artifact_ref_identity_key(ref) for ref in request.model_worlds.values()} != {
                artifact_ref_identity_key(ref) for ref in rules.scenario_world_refs
            }:
                raise ValueError("design_search_protected_group_world_mismatch")
            metrics = {item.metric_id: item for item in request.metrics}
            for key, selected in rules.scenario_group_metrics.items():
                metric = metrics[required[key].slot_id or ""]
                if (
                    tuple(sorted(metric.population_positions)) != selected.population_positions
                    or metric.slot_id != selected.slot_id
                    or (Decimal(str(metric.threshold)) if metric.threshold is not None else None)
                    != selected.threshold
                ):
                    raise ValueError("design_search_protected_group_scope_mismatch")
            cohort_scope = "selected_scenario"

    native = {item.candidate_id: item for item in registry.candidates}
    program_by_id = {row.candidate_id: row for row in request.programs}
    if set(program_by_id) != native.keys():
        raise ValueError("design_search_registry_candidate_denominator_mismatch")
    protected = set(rules.protected_groups.values()) if rules is not None else set()
    programs = []
    planned = {}
    single_step_unsupported: set[str] = set()
    for candidate_id in sorted(native):
        program = program_by_id[candidate_id]
        candidate = native[program.candidate_id]
        if not _supports_single_native_step(tuple(action.schedule for action in candidate.actions)):
            single_step_unsupported.add(program.candidate_id)
        plans: dict[str, _PreparedCompile] = {}
        for model_id, report_ref in program.compile_reports.items():
            planned_compile = _compile_input(
                store,
                candidate=candidate,
                case_id=decision.case_id,
                report_ref=report_ref,
                world=worlds[model_id],
                seed=request.seed,
            )
            if planned_compile is not None:
                plans[model_id] = planned_compile
        planned[program.candidate_id] = plans
        affected = {
            action.target_population_type
            for action in candidate.actions
            if len(candidate.actions) > 1 and action.target_population_type in protected
        }
        programs.append(
            FiniteProgramCandidate(
                candidate_id=program.candidate_id,
                mechanism_id=_strategy_family(candidate, rule_version=registry.rule_version),
                cheap_score=program.approximation,
                effort_limit=max(1, sum(plan.request is not None for plan in plans.values())),
                protected_exposures=tuple(sorted(affected)),
            )
        )
    return _PreparedPortfolio(
        worlds=worlds,
        programs=tuple(programs),
        decision=decision,
        registry_exclusions=registry.excluded,
        selected_program_refs={
            key: candidate.program_selection_ref
            for key, candidate in native.items()
            if candidate.program_selection_ref is not None
        },
        protected_cohort_scope=cohort_scope,
        model_projection=registry.model_projection,
        required_bounds=required,
        attached_bounds=attached,
        planned=planned,
        single_step_unsupported=frozenset(single_step_unsupported),
    )


def _measure(
    store: FileSystemCAS,
    world: WorldModelRecord,
    snapshot_ref: StateSnapshotRef,
    metric: DesignSearchMetric,
) -> tuple[float, tuple[int, int] | None]:
    slot = world.slot_binding(metric.slot_id)
    if slot is None:
        raise ValueError("design_search_state_slot_missing")
    state = load_state_snapshot(store, snapshot_ref=snapshot_ref)
    value = np.asarray(get_state_path(state, slot.state_path))
    if value.ndim > 1 or value.dtype.kind not in {"f", "i", "u"} or not np.isfinite(value).all():
        raise ValueError("design_search_population_axis_has_no_finite_native_values")
    vector = value.reshape(-1)
    if not len(vector) or any(position >= len(vector) for position in metric.population_positions):
        raise ValueError("design_search_population_axis_has_no_selected_members")
    chosen = vector[list(metric.population_positions)] if metric.population_positions else vector
    if metric.threshold is not None:
        hits = chosen >= metric.threshold
        return float(np.mean(hits)), (int(np.count_nonzero(hits)), len(chosen))
    return float(np.mean(chosen)), None


def _measure_program(
    store: FileSystemCAS,
    world: WorldModelRecord,
    snapshot: StateSnapshotRef,
    metrics: tuple[DesignSearchMetric, ...],
    *,
    rule_version: _PortfolioVersion,
) -> tuple[dict[str, float], dict[str, tuple[int, int]]]:
    """Compute displayed native means and the exact threshold counts from one selection."""
    measured = {source.metric_id: _measure(store, world, snapshot, source) for source in metrics}
    return (
        {key: value for key, (value, _) in measured.items()},
        {
            key: pair
            for key, (_, pair) in measured.items()
            if pair is not None and rule_version == _VERSION
        },
    )


def _checks(
    prepared: _PreparedPortfolio, metrics: dict[str, float], counts: dict[str, tuple[int, int]]
) -> tuple[MeasuredBoundReading, ...]:
    rule = prepared.decision.controlling_rule
    values: dict[str, Decimal | Fraction] = {
        key: Fraction(*counts[key]) if key in counts else Decimal(str(value))
        for key, value in metrics.items()
    }
    checks = []
    for identity, required in sorted(prepared.required_bounds.items()):
        group = rule.protected_groups.get(identity) if rule is not None else None
        metric = required.slot_id or ""
        definition = prepared.decision.measurement_definitions[metric]
        checks.append(
            check_measured_hard_bound(
                required,
                prepared.attached_bounds.get(identity),
                values,
                group_matches=(group is None or group == definition.stakeholder_id)
                and (
                    rule is None
                    or metric not in rule.measurement_definitions
                    or definition.representation_ref == rule.measurement_definitions[metric]
                ),
            )
        )
    return tuple(checks)


def _joint_trial_matches_selected_scope(
    trial: _JointTrial,
    request: DesignSearchRequest,
    program: DesignSearchProgram,
    model_ids: tuple[str, ...],
) -> bool:
    """Require one persisted trial to match the exact selected world and program views."""
    return (
        trial.registry_ref == request.registry_ref
        and trial.decision_ref == request.decision_ref
        and trial.worlds == request.model_worlds
        and trial.candidate_id == program.candidate_id
        and trial.compile_reports == program.compile_reports
        and tuple(row.model_id for row in trial.attempts) == model_ids
    )


def _read_trial(
    store: FileSystemCAS,
    request: DesignSearchRequest,
    prepared: _PreparedPortfolio,
    program: DesignSearchProgram,
    ref: ArtifactRef,
    *,
    rule_version: _PortfolioVersion,
) -> tuple[FiniteProgramOutcome, _ModelCounts]:
    trial = _load_joint_trial(store, ref)
    _verify_inputs(store, ref, _trial_inputs(trial))
    if not _joint_trial_matches_selected_scope(trial, request, program, tuple(prepared.worlds)):
        raise ValueError("design_search_joint_trial_scope_mismatch")
    values = {}
    model_counts: _ModelCounts = {}
    reasons: list[str] = []
    performed = 0
    violated = False
    rule = prepared.decision.controlling_rule
    model_plans = prepared.planned[program.candidate_id]
    for attempt in trial.attempts:
        model = attempt.model_id
        expected_compile = model_plans.get(model)
        expected = (
            expected_compile.request
            if expected_compile is not None and expected_compile.request is not None
            else None
        )
        semantic_limitations = (
            expected_compile.semantic_limitations if expected_compile is not None else ()
        )
        if attempt.semantic_limitations != semantic_limitations:
            raise ValueError("design_search_joint_trial_semantic_limitations_mismatch")
        reasons.extend(
            f"{model}:governance_constraint_not_lowered:{constraint_id}"
            for constraint_id in semantic_limitations
        )
        if attempt.failure == "compile_missing" and expected is None:
            reasons.append(f"{model}:compile_missing_or_refused")
            continue
        if program.candidate_id in prepared.single_step_unsupported and expected is not None:
            if attempt.failure != "temporal_horizon_unsupported":
                raise ValueError("design_search_temporal_execution_scope_mismatch")
            reasons.append(f"{model}:temporal_horizon_unsupported")
            continue
        if attempt.failure == "native_execution_refused" and expected is not None:
            reasons.append(f"{model}:native_execution_refused")
            performed += 1
            continue
        if attempt.result_ref is None or expected is None:
            raise ValueError("design_search_joint_trial_does_not_match_model_plan")
        performed += 1
        admitted = admit_execution_source(store, attempt.result_ref)
        basis = admitted.basis
        snapshot = admitted.simulation_result.state_snapshot_ref
        world = prepared.worlds[model]
        views = world_model_artifact_views(world)
        if (
            basis is None
            or basis.request != expected
            or basis.effective_step != 0
            or snapshot is None
            or artifact_ref_identity_key(basis.bound_state_snapshot_ref)
            != artifact_ref_identity_key(views.bound_state_snapshot_ref)
            or artifact_ref_identity_key(basis.data_snapshot_ref)
            != artifact_ref_identity_key(views.data_snapshot_ref)
        ):
            raise ValueError("design_search_native_joint_trial_input_mismatch")
        if attempt.composition_ref is None:
            reasons.append(f"{model}:selected_native_composition_not_established")
            continue
        composition = read_executed_composition(store, attempt.composition_ref)
        if (
            artifact_ref_identity_key(composition.result_ref)
            != artifact_ref_identity_key(attempt.result_ref)
            or composition.candidate_ref != program.candidate_id
        ):
            raise ValueError("design_search_native_composition_scope_mismatch")
        certificate = composition.certificate
        if certificate is not None and certificate.coupling_gate.verdict != "valid":
            reasons.append(f"{model}:composition_gate:{certificate.coupling_gate.verdict}")
            continue
        try:
            results, counts = _measure_program(
                store, world, snapshot, request.metrics, rule_version=rule_version
            )
        except (KeyError, ValueError):
            reasons.append(f"{model}:native_measurement_unavailable")
            continue
        if counts:
            model_counts[model] = counts
        values[model] = results
        for verdict in _checks(prepared, results, counts):
            if verdict.status != "compliant":
                reasons.append(f"{model}:{verdict.constraint_id}:{verdict.reason}")
                violated = violated or verdict.status == "violated"
    if rule is None:
        reasons.append("protected_rule_not_established")
    return FiniteProgramOutcome(
        status="infeasible" if violated else "limited" if reasons else "feasible",
        joint_result_ref=ref,
        model_values=values,
        work_units=performed,
        reasons=tuple(reasons),
    ), model_counts


def execute_design_search_portfolio(
    store: FileSystemCAS, request: DesignSearchRequest, *, trust: CurrentPolicyTrust
) -> ArtifactRef:
    """Run a budgeted search through the selected candidate's native Foundry program."""
    prepared = _prepare(store, request, trust)
    if prepared.protected_cohort_scope == "historical_unbound":
        raise ValueError("design_search_protected_group_unbound")
    by_id = {program.candidate_id: program for program in request.programs}

    def evaluate(candidate: FiniteProgramCandidate) -> FiniteProgramOutcome:
        program = by_id[candidate.candidate_id]
        plans = prepared.planned[candidate.candidate_id]
        attempts = []
        for model in prepared.worlds:
            prepared_compile = plans.get(model)
            if prepared_compile is None or prepared_compile.request is None:
                attempts.append(
                    _ModelAttempt(
                        model_id=model,
                        failure="compile_missing",
                        semantic_limitations=(
                            prepared_compile.semantic_limitations if prepared_compile else ()
                        ),
                    )
                )
                continue
            if candidate.candidate_id in prepared.single_step_unsupported:
                attempts.append(
                    _ModelAttempt(
                        model_id=model,
                        failure="temporal_horizon_unsupported",
                        semantic_limitations=prepared_compile.semantic_limitations,
                    )
                )
                continue
            try:
                native, composition_ref = execute_composed_program(
                    store, prepared_compile.request, candidate_ref=candidate.candidate_id
                )
            except ValueError:
                attempts.append(
                    _ModelAttempt(
                        model_id=model,
                        failure="native_execution_refused",
                        semantic_limitations=prepared_compile.semantic_limitations,
                    )
                )
                continue
            if not native.ok or native.simulation_result_ref is None:
                attempts.append(
                    _ModelAttempt(
                        model_id=model,
                        failure="native_execution_refused",
                        semantic_limitations=prepared_compile.semantic_limitations,
                    )
                )
                continue
            attempts.append(
                _ModelAttempt(
                    model_id=model,
                    result_ref=native.simulation_result_ref,
                    composition_ref=composition_ref,
                    semantic_limitations=prepared_compile.semantic_limitations,
                )
            )
        trial = _JointTrial(
            registry_ref=request.registry_ref,
            decision_ref=request.decision_ref,
            candidate_id=candidate.candidate_id,
            worlds=request.model_worlds,
            compile_reports=program.compile_reports,
            attempts=tuple(attempts),
        )
        ref = _put(store, trial, _trial_inputs(trial))
        outcome, _ = _read_trial(store, request, prepared, program, ref, rule_version=_VERSION)
        return outcome

    native_run = run_finite_program_search(
        prepared.programs, request.budget, request.strategy, evaluate
    )
    record = _PortfolioRecord(request=request, run=native_run)
    return _put(store, record, _portfolio_inputs(record))


def _check_trial_replay(
    store: FileSystemCAS, prepared: _PreparedPortfolio, record: _PortfolioRecord
) -> _PortfolioCounts:
    counts: _PortfolioCounts = {}
    request, run = record.request, record.run
    expected_order, expected_schedule = finite_program_schedule(
        prepared.programs, request.budget, request.strategy
    )
    programs = {program.candidate_id: program for program in request.programs}
    if (
        run.cheap_order != expected_order
        or run.scheduled != expected_schedule
        or run.strategy != request.strategy
        or run.budget != request.budget
        or tuple(row.candidate_id for row in run.trials)
        != tuple(program.candidate_id for program in prepared.programs)
    ):
        raise ValueError("design_search_replay_candidate_denominator_mismatch")
    evaluated = []
    for row, candidate in zip(run.trials, prepared.programs, strict=True):
        if (
            row.mechanism_id != candidate.mechanism_id
            or row.cheap_score != candidate.cheap_score
            or row.protected_exposures != candidate.protected_exposures
            or row.cache_hit
        ):
            raise ValueError("design_search_replay_candidate_scope_mismatch")
        if row.joint_result_ref is None:
            if (
                row.status != "open"
                or row.work_units
                or row.model_values
                or row.completed_ns is not None
            ):
                raise ValueError("design_search_replay_missing_required_trial")
            continue
        actual, model_counts = _read_trial(
            store,
            request,
            prepared,
            programs[row.candidate_id],
            row.joint_result_ref,
            rule_version=record.rule_version,
        )
        if model_counts:
            counts[row.candidate_id] = model_counts
        if (
            row.status != actual.status
            or row.model_values != actual.model_values
            or row.work_units != actual.work_units
            or row.reasons != actual.reasons
            or row.work_units > candidate.effort_limit
            or row.completed_ns is None
            or row.completed_ns > run.elapsed_ns
            or row.duration_ns > row.completed_ns
        ):
            raise ValueError("design_search_replay_joint_result_changed")
        evaluated.append(row)
    seen_in_order = tuple(
        row.candidate_id for row in sorted(evaluated, key=lambda row: row.completed_ns or 0)
    )
    if (
        seen_in_order != expected_schedule[: len(evaluated)]
        or len(evaluated) != run.native_stage_b
        or run.native_stage_a != run.native_stage_b
        or sum(row.work_units for row in evaluated) > request.budget.work_units
        or (
            len(evaluated) < len(expected_schedule)
            and (
                request.budget.wall_seconds is None
                or run.stopping_reason != "wall_time_limit"
                or run.elapsed_ns < int(request.budget.wall_seconds * 1e9)
            )
        )
    ):
        raise ValueError("design_search_replay_dispatch_or_budget_mismatch")
    return counts


def _value_set(row: FiniteProgramTrial, request: DesignSearchRequest) -> ValueOuterSet:
    if row.joint_result_ref is None:
        raise ValueError("design_search_value_basis_missing")
    coordinates = tuple(axis.metric_id for axis in request.axes)
    values = zip(
        *(tuple(outcome[key] for key in coordinates) for outcome in row.model_values.values()),
        strict=True,
    )
    bounds = [(min(group), max(group)) for group in values]
    return ValueOuterSet.interval_box(
        coordinates=coordinates,
        lower=tuple(pair[0] for pair in bounds),
        upper=tuple(pair[1] for pair in bounds),
        identification_mode="partial",
        assumptions=("fixed_one_native_step", "selected_model_set_only"),
        assumption_status="declared",
        calibration_scope={"time_role": "candidate_one_step", "coverage": "selected_native_models"},
        data_trust=DataTrust(
            tier="finite_native_simulation",
            trust_cap=0.0,
            trust_multiplier=0.0,
            authority_ref=str(row.joint_result_ref.artifact_id),
        ),
        world_model_record_ref=str(request.world_ref.artifact_id),
        epoch=str(request.registry_ref.artifact_id),
        representation_status="search_only",
    )


def _portfolio_frontier(
    request: DesignSearchRequest,
    models: tuple[str, ...],
    trials: tuple[FiniteProgramTrial, ...],
) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
    """Require complete trial evidence before projecting just the comparison axes."""
    all_metrics = {source.metric_id for source in request.metrics}
    if any(
        set(observed) != all_metrics
        for trial in trials
        if trial.status == "feasible"
        for observed in trial.model_values.values()
    ):
        raise ValueError("design_search_portfolio_measurement_denominator_mismatch")
    # Constraint-only measurements stay on the trial for bound checks; Pareto vectors
    # contain exactly the declared objective axes.
    frontier_trials = tuple(
        row.model_copy(
            update={
                "model_values": {
                    model_id: {axis.metric_id: measured[axis.metric_id] for axis in request.axes}
                    for model_id, measured in row.model_values.items()
                }
            }
        )
        if row.status == "feasible"
        else row
        for row in trials
    )
    return frontier_for_trials(request.axes, models, frontier_trials)


def read_design_search_portfolio(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: CurrentPolicyTrust
) -> DesignSearchRead:
    """Reopen actual joined Foundry outputs, and recompute the bounded frontier and counts."""
    record = validate_core_model_json_artifact(_PortfolioRecord, store, ref)
    _verify_inputs(store, ref, _portfolio_inputs(record), portfolio_rule=record.rule_version)
    request = record.request
    prepared = _prepare(store, request, trust)
    counts = _check_trial_replay(store, prepared, record)
    trials = record.run.trials
    models = tuple(prepared.worlds)
    frontier, dominated = _portfolio_frontier(request, models, trials)
    feasible = [row for row in trials if row.status == "feasible"]
    first = min(feasible, key=lambda row: row.completed_ns or 0) if feasible else None
    attempted = {
        row.candidate_id: _load_joint_trial(store, row.joint_result_ref).attempts
        for row in trials
        if row.joint_result_ref is not None
    }
    actual_work_units = sum(row.work_units for row in trials)
    unassessed_candidate_ids = tuple(
        sorted(row.candidate_id for row in trials if row.status in {"open", "limited", "excluded"})
    )
    tariff = request.local_tariff_per_work_unit
    return DesignSearchRead(
        search_ref=ref,
        rule_version=record.rule_version,
        protected_cohort_scope=prepared.protected_cohort_scope,
        measurement_counts=counts,
        request=request,
        axes=request.axes,
        model_ids=models,
        trials=trials,
        candidate_exclusions=prepared.registry_exclusions,
        selected_program_refs=prepared.selected_program_refs,
        model_projection=prepared.model_projection,
        frontier_ids=frontier,
        frontier_exactness=(
            "observed_subset_only" if unassessed_candidate_ids else "exact_for_requested_programs"
        ),
        unassessed_candidate_ids=unassessed_candidate_ids,
        semantic_limitations={
            candidate_id: {
                attempt.model_id: attempt.semantic_limitations
                for attempt in attempts
                if attempt.semantic_limitations
            }
            for candidate_id, attempts in attempted.items()
            if any(attempt.semantic_limitations for attempt in attempts)
        },
        dominated_by=dominated,
        value_sets={row.candidate_id: _value_set(row, request) for row in feasible},
        coverage="open_selected_finite_space"
        if prepared.registry_exclusions
        or prepared.protected_cohort_scope == "historical_unbound"
        or prepared.model_projection is not None
        or any(row.status in {"open", "limited", "excluded"} for row in trials)
        else "complete_selected_finite_space",
        temporal_scope="single_native_step_only",
        actual_work_units=actual_work_units,
        local_compute_charge=None if tariff is None else actual_work_units * tariff,
        attempts=record.run.native_stage_b,
        completed_model_trials=sum(len(row.model_values) for row in trials),
        distinct_mechanisms_available=len({row.mechanism_id for row in trials}),
        distinct_mechanisms_executed=len({row.mechanism_id for row in trials if row.work_units}),
        first_useful_candidate_id=first.candidate_id if first is not None else None,
        first_useful_ns=first.completed_ns if first is not None else None,
        native_result_refs={
            key: {
                attempt.model_id: attempt.result_ref
                for attempt in rows
                if attempt.result_ref is not None
            }
            for key, rows in attempted.items()
        },
        composition_refs={
            key: {
                attempt.model_id: attempt.composition_ref
                for attempt in rows
                if attempt.composition_ref is not None
            }
            for key, rows in attempted.items()
        },
        checked_constraints={
            row.candidate_id: {
                name: _checks(prepared, vals, counts.get(row.candidate_id, {}).get(name, {}))
                for name, vals in row.model_values.items()
            }
            for row in trials
            if row.model_values
        },
        run=record.run,
    )
