"""Run a shared, compiled policy question on exact candidate SCMs."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.common.numeric_reductions import finite_binary64_mean
from polisyos.core.artifacts import (
    ArtifactRef,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.compiler import CompileReport
from polisyos.core.contracts import (
    ExecPlanRef,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryInputBindingsRef,
    ModelStateResourceLimits,
    ProgramGraphActuationSelectionRef,
    ProgramGraphRef,
    SimulationResultRef,
    StateSnapshot,
    StateSnapshotRef,
)
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry import (
    BoundModelState,
    ModelScalarStateAccessError,
    read_model_scalar_state_slot,
)
from polisyos.foundry.execute import (
    admit_execution_source,
    create_program_graph_actuation_selection,
    execute,
    get_state_path,
    load_bound_model_state_snapshot,
    load_state_snapshot,
    resolve_program_graph_actuation,
)
from polisyos.ir import (
    InterventionContext,
    LinkedIntervention,
    NCMSpecRef,
    NodeIntervention,
    load_ncm_spec_default_view,
)
from polisyos.ir.analytics.intervention_query import (
    QueryTarget,
    VariableAssignment,
    identification_plan_for_intervention,
)
from polisyos.ir.kernel import SlotKind, SlotScope, SlotValueType
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.pdc import WorldModelRecord, gy_content_hash
from polisyos.runtime.quality.generation_cycle import (
    load_joint_simulation_result,
    persist_joint_simulation_result,
)
from polisyos.runtime.quality.intervention_atom_binding import (
    InterventionAtomBinding,
    build_intervention_atom_binding,
    intervention_atom_target_selector_ref,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    EnginePlan,
    HorizonSpec,
    JointSimulationHorizonController,
    JointSimulationRequest,
    JointSimulationResult,
    NCMConditionalComparatorProfile,
)
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore, InputRef
    from polisyos.ir import NCMSpec, TrinityBundle

_KIND = "runtime.quality.n5_modelwise_program_comparison"
_SCHEMA = SchemaInfo(name="polisyos.runtime.N5ModelwiseProgramComparison", version="1.0")
_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
_Arm = Literal["enacted", "alternative"]
_ARMS: tuple[_Arm, _Arm] = ("enacted", "alternative")


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class ModelwiseProgramRequest(_Selection):
    """Select compiled arms, exact SCMs, and one declared finite population."""

    world_ref: ArtifactRef
    compile_report_ref: ArtifactRef
    model_refs: tuple[ArtifactRef, ...] = Field(min_length=2, max_length=8)
    enacted_ids: tuple[str, ...] = Field(max_length=1)
    alternative_ids: tuple[str, ...] = Field(max_length=1)
    population_scope: str = Field(min_length=1)
    outcome: str = Field(min_length=1)
    outcome_unit: str = Field(min_length=1)
    variable_map: dict[str, str]
    evidence_rows: tuple[dict[str, FiniteFloat], ...] = Field(min_length=1, max_length=32)
    seed: int = Field(default=0, strict=True, ge=0, le=2**31 - 1)
    replications: int = Field(default=1, strict=True, ge=1, le=32)

    @model_validator(mode="after")
    def _check_query(self) -> ModelwiseProgramRequest:
        if not (self.enacted_ids or self.alternative_ids):
            raise ValueError("modelwise_program_empty_action_denominator")
        if len({str(ref.artifact_id) for ref in self.model_refs}) != len(self.model_refs):
            raise ValueError("modelwise_program_scm_duplicate")
        if (
            not self.variable_map
            or len(set(self.variable_map.values())) != len(self.variable_map)
            or any(not slot.strip() or not var.strip() for slot, var in self.variable_map.items())
            or any(not row or self.outcome not in row for row in self.evidence_rows)
            or not self.population_scope.strip()
            or not self.outcome_unit.strip()
        ):
            raise ValueError("modelwise_program_measurement_basis_invalid")
        return self


class CompiledArmWitness(_Selection):
    """Exact produced native Foundry result and actuation selection."""

    arm: _Arm
    actuation_ref: ProgramGraphActuationSelectionRef
    result_ref: SimulationResultRef


class ModelwiseRunWitness(_Selection):
    """One ordinary N5 run in the finite model, arm, and row denominator."""

    model_index: int = Field(ge=0)
    row_index: int = Field(ge=0)
    arm: _Arm
    result_ref: ArtifactRef


class ModelwiseProgramComparison(_Selection):
    """Ordinary producer references for one replayable candidate comparison."""

    authority: Literal["candidate_k_sim_only"]
    request: ModelwiseProgramRequest
    compiled_arms: tuple[CompiledArmWitness, ...]
    n5_runs: tuple[ModelwiseRunWitness, ...]


class ModelwiseStratum(_Selection):
    """Conditional arm outcomes in one row of the declared evidence population."""

    row_index: int = Field(ge=0)
    enacted: FiniteFloat
    alternative: FiniteFloat


class ModelwiseContrast(_Selection):
    """Readback of the conditional and average outcomes for one model."""

    model_ref: ArtifactRef
    strata: tuple[ModelwiseStratum, ...]
    enacted: FiniteFloat
    alternative: FiniteFloat
    effect: FiniteFloat


class ModelwiseComparisonRead(_Selection):
    """Conditional range and provenance exposed to the local Runtime consumer."""

    comparison_ref: ArtifactRef
    authority: Literal["candidate_k_sim_only"]
    world_ref: ArtifactRef
    compile_report_ref: ArtifactRef
    population_scope: str
    region: str
    valid_time_scope: str
    tx_time_scope: str
    outcome: str
    outcome_unit: str
    horizon: Literal["one_static_step"] = "one_static_step"
    seed: int
    replications: int
    variable_map: dict[str, str]
    enacted_ids: tuple[str, ...]
    alternative_ids: tuple[str, ...]
    enacted_writes: dict[str, float]
    alternative_writes: dict[str, float]
    contrast_basis: Literal["alternative_minus_enacted_equal_weight_strata"] = (
        "alternative_minus_enacted_equal_weight_strata"
    )
    contrasts: tuple[ModelwiseContrast, ...]
    structural_range: tuple[float, float]


@dataclass(frozen=True)
class _Sources:
    world: WorldModelRecord
    graph_ref: ProgramGraphRef
    plan_ref: ExecPlanRef
    trinity: TrinityBundle
    models: tuple[NCMSpec, ...]


@dataclass(frozen=True)
class _ArmValue:
    arm: _Arm
    atom: InterventionAtomBinding | None
    writes: dict[str, float]


def _selected(ref: ArtifactRef | None, kind: str) -> ArtifactRef:
    if (
        ref is None
        or ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError(f"modelwise_program_selected_source_required:{kind}")
    return ArtifactRef.model_validate(ref.model_dump(mode="python"))


def _open_sources(store: ArtifactStore, request: ModelwiseProgramRequest) -> _Sources:
    world = load_world_model_record(
        store, _selected(request.world_ref, "runtime.quality.world_model_record")
    )
    views = world_model_artifact_views(world)
    if request.population_scope != world.population_scope:
        raise ValueError("modelwise_program_population_mismatch")
    report_ref = _selected(request.compile_report_ref, "compiler.compile_report")
    manifest = store.get_manifest(report_ref)
    report = CompileReport.model_validate(load_core_json_artifact(store, report_ref))
    if (
        not store.verify(report_ref).ok
        or not report.ok
        or manifest.artifact_schema != SchemaInfo(name="polisyos.core.CompileReport", version="1.0")
    ):
        raise ValueError("modelwise_program_compile_report_not_admitted")
    graph_ref = ProgramGraphRef.model_validate(
        _selected(report.program_graph_ref, "foundry.program_graph").model_dump(mode="python")
    )
    registry_ref = _selected(report.registry_bundle_ref, "core.registry_bundle")
    trinity_ref = _selected(report.policy_ref, "ir.trinity_bundle")
    plan_ref = ExecPlanRef.model_validate(
        _selected(report.exec_plan_ref, "foundry.exec_plan").model_dump(mode="python")
    )
    lowered_ref = _selected(report.lowered_ir_ref, "foundry.lowered_ir")
    for role, ref in (
        ("ir", trinity_ref),
        ("registry_bundle", registry_ref),
        ("program_graph", graph_ref),
        ("exec_plan", plan_ref),
        ("lowered_ir", lowered_ref),
    ):
        edges = [edge for edge in manifest.inputs if edge.role == role]
        if edges != [input_ref_from_artifact_ref(ref, role=role)]:
            raise ValueError("modelwise_program_compile_manifest_mismatch")
    if artifact_ref_identity_key(graph_ref) not in {
        artifact_ref_identity_key(ref) for ref in views.program_graph_refs
    } or artifact_ref_identity_key(registry_ref) != artifact_ref_identity_key(
        views.registry_bundle_ref
    ):
        raise ValueError("modelwise_program_compilation_world_mismatch")
    ir_store = ensure_ir_artifact_store(store)
    trinity = load_trinity_bundle_artifact(ir_store, trinity_ref)
    models_requested = tuple(_selected(ref, "ir.ncm_spec") for ref in request.model_refs)
    if {artifact_ref_identity_key(ref) for ref in models_requested} != {
        artifact_ref_identity_key(ref) for ref in views.ncm_refs
    }:
        raise ValueError("modelwise_program_scm_denominator_mismatch")
    models = []
    for exact in models_requested:
        spec = load_ncm_spec_default_view(
            ir_store, NCMSpecRef.model_validate(exact.model_dump(mode="python"))
        )
        for row in request.evidence_rows:
            if set(row) != set(spec.endogenous_vars):
                raise ValueError("modelwise_program_stratum_denominator_mismatch")
        if not set(request.variable_map.values()) <= set(spec.endogenous_vars):
            raise ValueError("modelwise_program_model_slot_mismatch")
        models.append(spec)
    return _Sources(
        world=world, graph_ref=graph_ref, plan_ref=plan_ref, trinity=trinity, models=tuple(models)
    )


def _arm_ids(request: ModelwiseProgramRequest, arm: _Arm) -> tuple[str, ...]:
    return request.enacted_ids if arm == "enacted" else request.alternative_ids


def _arm_request(
    request: ModelwiseProgramRequest,
    sources: _Sources,
    actuation_ref: ProgramGraphActuationSelectionRef,
) -> ExecuteRequest:
    views = world_model_artifact_views(sources.world)
    return ExecuteRequest(
        schema_version="1.1",
        exec_plan_ref=sources.plan_ref,
        registry_bundle_ref=views.registry_bundle_ref,
        input_bindings_ref=FoundryInputBindingsRef.model_validate(
            _selected(views.input_bindings_ref, "foundry.input_bindings").model_dump(mode="python")
        ),
        actuation_selection_ref=actuation_ref,
        exec_config=FoundryExecConfig(seed=request.seed),
        return_selected_profile=True,
    )


def _read_compiled_arm(
    store: ArtifactStore,
    request: ModelwiseProgramRequest,
    sources: _Sources,
    witness: CompiledArmWitness,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> _ArmValue:
    admitted = admit_execution_source(store, witness.result_ref)
    expected = _arm_request(request, sources, witness.actuation_ref)
    if (
        admitted.basis is None
        or admitted.basis.request != expected
        or admitted.basis.effective_step != 0
    ):
        raise ValueError("modelwise_program_foundry_execution_basis_mismatch")
    views = world_model_artifact_views(sources.world)
    data_identity = artifact_ref_identity_key(views.data_snapshot_ref)
    if (
        artifact_ref_identity_key(admitted.basis.bound_state_snapshot_ref)
        != artifact_ref_identity_key(views.bound_state_snapshot_ref)
        or artifact_ref_identity_key(admitted.basis.data_snapshot_ref) != data_identity
        or artifact_ref_identity_key(admitted.basis.candidate_data_snapshot_ref) != data_identity
    ):
        raise ValueError("modelwise_program_foundry_world_state_mismatch")
    resolved = resolve_program_graph_actuation(
        store,
        program_ref=admitted.basis.program_graph_ref,
        exec_plan_ref=admitted.basis.exec_plan_ref,
        actuation_selection_ref=witness.actuation_ref,
    )
    ids = _arm_ids(request, witness.arm)
    if resolved.selected_intervention_ids != ids:
        raise ValueError("modelwise_program_actuation_selection_mismatch")
    snapshot_ref = admitted.simulation_result.state_snapshot_ref
    if snapshot_ref is None:
        raise ValueError("modelwise_program_foundry_result_state_missing")
    if not ids:
        slots = tuple(request.variable_map)
        initial = _read_slots(
            store, sources.world, admitted.basis.base_state_snapshot_ref, slots, limits=limits
        )
        if _read_slots(store, sources.world, snapshot_ref, slots, limits=limits) != initial:
            raise ValueError("modelwise_program_noop_changed_actuation_slots")
        return _ArmValue(arm=witness.arm, atom=None, writes={})
    (active,) = resolved.active_apply_node_ids
    (group,) = (
        candidate for candidate in resolved.binding_groups if candidate.apply_node_id == active
    )
    (intervention,) = (
        item for item in sources.trinity.policy_spec.interventions if item.intervention_id in ids
    )
    if (
        not intervention.enabled
        or intervention.schedule.start_step != 0
        or intervention.schedule.duration_steps != 1
        or set(group.output_slot_ids) != set(request.variable_map)
    ):
        raise ValueError("modelwise_program_operating_profile_unsupported")
    writes = _read_slots(store, sources.world, snapshot_ref, group.output_slot_ids, limits=limits)
    do = NodeIntervention(
        assignments=tuple(
            VariableAssignment(variable=slot_id, value=value) for slot_id, value in writes.items()
        )
    )
    atom = build_intervention_atom_binding(
        problem_frame_ref=gy_content_hash(sources.trinity.problem_frame.model_dump(mode="json")),
        policy_spec_ref=gy_content_hash(sources.trinity.policy_spec.model_dump(mode="json")),
        intervention=intervention,
        linked_intervention=LinkedIntervention(
            intervention_id=intervention.intervention_id,
            mechanism_id=group.mechanism_id,
            reads_slots=list(group.input_slot_ids),
            writes_slots=list(group.output_slot_ids),
            schedule_start=0,
            schedule_end=1,
        ),
        causal_intervention=do,
        query_target=QueryTarget(outcome_variables=(request.outcome,)),
        identification_plan=identification_plan_for_intervention(do),
        causal_context=InterventionContext(
            source_domain=request.population_scope,
            target_domain=request.population_scope,
            selection_diagram_ref=intervention_atom_target_selector_ref(intervention),
            assumptions=("conditional_candidate_compiled_actuation",),
        ),
        world_model_record_ref=sources.world.world_model_record_id,
        producer_ref=_KIND,
        provenance_refs=(str(witness.result_ref.artifact_id),),
        operator_proof_type_map={intervention.kind: "node"},
        estimand_unit_id=request.outcome_unit,
    )
    return _ArmValue(arm=witness.arm, atom=atom, writes=writes)


def _read_slots(
    store: ArtifactStore,
    world: WorldModelRecord,
    snapshot_ref: StateSnapshotRef,
    slot_ids: tuple[str, ...],
    *,
    limits: ModelStateResourceLimits | None = None,
) -> dict[str, float]:
    snapshot_contract = StateSnapshot.model_validate(load_core_json_artifact(store, snapshot_ref))
    bound_state: BoundModelState | None = None
    if snapshot_contract.schema_version in {
        StateSnapshot.MODEL_SCALAR_STATE_SCHEMA_VERSION,
        StateSnapshot.MODEL_STATE_SCHEMA_VERSION,
    }:
        bound_state = load_bound_model_state_snapshot(
            store,
            snapshot_ref=snapshot_ref,
            limits=limits,
        )
        state = bound_state.state
    else:
        state = load_state_snapshot(store, snapshot_ref=snapshot_ref, limits=limits)
    views = world_model_artifact_views(world)
    selected_registry = load_registry_bundle_content(store, views.registry_bundle_ref)
    values = {}
    for slot_id in slot_ids:
        binding = world.slot_binding(slot_id)
        if binding is None or binding.unit is None:
            raise ValueError("modelwise_program_world_slot_unbound")
        if binding.state_path is not None:
            tensor = np.asarray(get_state_path(state, binding.state_path))
        else:
            if bound_state is not None and bound_state.agent_boolean_layout is not None:
                boolean_layout = bound_state.agent_boolean_layout
                if artifact_ref_identity_key(
                    boolean_layout.registry_bundle_ref
                ) != artifact_ref_identity_key(views.registry_bundle_ref):
                    raise ValueError("modelwise_program_registered_state_registry_mismatch")
                try:
                    boolean_layout.slot(slot_id)
                except KeyError:
                    pass
                else:
                    raise ValueError("modelwise_program_registered_boolean_not_scalar_actuation")
            if (
                bound_state is None
                or bound_state.layout is None
                or artifact_ref_identity_key(bound_state.layout.registry_bundle_ref)
                != artifact_ref_identity_key(views.registry_bundle_ref)
            ):
                raise ValueError("modelwise_program_registered_scalar_layout_unresolved")
            slot_spec = selected_registry.slot_registry.slots.get(slot_id)
            if (
                slot_spec is None
                or slot_spec.state_path is not None
                or slot_spec.scope is not SlotScope.GLOBAL
                or slot_spec.kind is not SlotKind.STOCK
                or slot_spec.value_type is not SlotValueType.DECIMAL
                or slot_spec.dtype != "float32"
                or slot_spec.shape != []
                or slot_spec.unit is None
                or slot_spec.unit.unit_id != binding.unit
            ):
                raise ValueError("modelwise_program_registered_slot_not_scalar_actuation")
            try:
                tensor = np.asarray(
                    read_model_scalar_state_slot(
                        bound_state,
                        slot_id=slot_id,
                        selected_registry_bundle_ref=views.registry_bundle_ref,
                        selected_layout_sha256=bound_state.layout.layout_sha256,
                    )
                )
            except (KeyError, ModelScalarStateAccessError) as exc:
                raise ValueError("modelwise_program_registered_scalar_slot_unresolved") from exc
        if tensor.shape not in {(), (1,)} or tensor.dtype.kind not in {"f", "i", "u"}:
            raise ValueError("modelwise_program_non_scalar_actuation")
        value = float(tensor.item())
        if not math.isfinite(value):
            raise ValueError("modelwise_program_non_finite_actuation")
        values[slot_id] = value
    return values


def _n5_request(
    request: ModelwiseProgramRequest,
    sources: _Sources,
    model_index: int,
    row_index: int,
    atom: InterventionAtomBinding,
) -> JointSimulationRequest:
    return JointSimulationRequest(
        world_model_record_ref=sources.world.world_model_record_id,
        world_model_record=sources.world,
        intervention_atoms=(atom,),
        selected_outcomes=(request.outcome,),
        horizon=HorizonSpec(start=0, end=0),
        engine_plan=(
            EnginePlan(
                engine_kind="ncm_parallel_worlds",
                objective_ref=f"objective://{request.outcome}",
                ncm_spec=sources.models[model_index],
                variable_map=request.variable_map,
            ),
        ),
        baseline_state=request.evidence_rows[row_index],
        evidence_state=request.evidence_rows[row_index],
        comparator_profile=NCMConditionalComparatorProfile(
            outcome_units={request.outcome: request.outcome_unit}
        ),
        replications=request.replications,
        seed=request.seed,
    )


def _inputs(value: ModelwiseProgramComparison) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(value.request.world_ref, role="world"),
        input_ref_from_artifact_ref(value.request.compile_report_ref, role="compilation"),
        *(
            input_ref_from_artifact_ref(ref, role=f"scm:{index}")
            for index, ref in enumerate(value.request.model_refs)
        ),
        *(
            input_ref_from_artifact_ref(ref, role=f"foundry:{arm.arm}:{role}")
            for arm in value.compiled_arms
            for role, ref in (("actuation", arm.actuation_ref), ("result", arm.result_ref))
        ),
        *(
            input_ref_from_artifact_ref(
                run.result_ref, role=f"n5:{run.model_index}:{run.row_index}:{run.arm}"
            )
            for run in value.n5_runs
        ),
    ]


def _selected_trajectory(result: JointSimulationResult, atom: InterventionAtomBinding) -> float:
    if (
        result.uncertainty_kind != "K_sim"
        or result.world_credal_state_before != result.world_credal_state_after
        or result.receipt.engine_kind != "ncm_parallel_worlds"
    ):
        raise ValueError("modelwise_program_n5_result_outside_candidate_profile")
    trajectory = result.trajectory_for("joint", (atom.intervention_id,))
    (point,) = trajectory.points
    (outcome,) = point.outcomes.values()
    return outcome


def execute_modelwise_program(
    store: ArtifactStore,
    request: ModelwiseProgramRequest,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> ArtifactRef:
    """Execute both compiled arms, then each admitted SCM on the same question."""
    from polisyos.core.contracts import resolve_model_state_resource_limits

    limits = resolve_model_state_resource_limits(limits)
    request = ModelwiseProgramRequest.model_validate(request)
    sources = _open_sources(store, request)
    arms = []
    values = []
    for arm in _ARMS:
        actuation_ref = create_program_graph_actuation_selection(
            store,
            program_ref=sources.graph_ref,
            exec_plan_ref=sources.plan_ref,
            selected_intervention_ids=_arm_ids(request, arm),
        )
        executed = execute(store, _arm_request(request, sources, actuation_ref), limits=limits)
        if not executed.ok or executed.simulation_result_ref is None:
            raise ValueError("modelwise_program_compiled_execution_failed")
        witness = CompiledArmWitness(
            arm=arm, actuation_ref=actuation_ref, result_ref=executed.simulation_result_ref
        )
        arms.append(witness)
        values.append(_read_compiled_arm(store, request, sources, witness, limits=limits))

    runs = []
    for model_index, row_index, arm, atom in _denominator(request, tuple(values)):
        n5_request = _n5_request(request, sources, model_index, row_index, atom)
        result = JointSimulationHorizonController(model_state_limits=limits).run(n5_request)
        _selected_trajectory(result, atom)
        runs.append(
            ModelwiseRunWitness(
                model_index=model_index,
                row_index=row_index,
                arm=arm,
                result_ref=persist_joint_simulation_result(result, store=store),
            )
        )
    comparison = ModelwiseProgramComparison(
        authority="candidate_k_sim_only",
        request=request,
        compiled_arms=tuple(arms),
        n5_runs=tuple(runs),
    )
    return store.put_json(
        comparison,
        PutOptions(
            kind=_KIND, media_type="application/json", schema=_SCHEMA, inputs=_inputs(comparison)
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _denominator(
    request: ModelwiseProgramRequest,
    values: tuple[_ArmValue, ...],
) -> tuple[tuple[int, int, _Arm, InterventionAtomBinding], ...]:
    # Empty arms use the other arm's native conditional N5 no-op.
    return tuple(
        (model_index, row_index, arm.arm, arm.atom)
        for model_index in range(len(request.model_refs))
        for row_index in range(len(request.evidence_rows))
        for arm in values
        if arm.atom is not None
    )


def read_modelwise_program(
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> ModelwiseComparisonRead:
    """Reopen the executed arms and derive the range from the complete N5 family."""
    from polisyos.core.contracts import resolve_model_state_resource_limits

    limits = resolve_model_state_resource_limits(limits)
    ref = _selected(ref, _KIND)
    value = ModelwiseProgramComparison.model_validate(load_core_json_artifact(store, ref))
    manifest = store.get_manifest(ref)
    if (
        not store.verify(ref).ok
        or manifest.artifact_schema != _SCHEMA
        or manifest.inputs != _inputs(value)
    ):
        raise ValueError("modelwise_program_comparison_manifest_mismatch")
    request = value.request
    sources = _open_sources(store, request)
    if tuple(arm.arm for arm in value.compiled_arms) != _ARMS:
        raise ValueError("modelwise_program_arm_denominator_mismatch")
    arms = tuple(
        _read_compiled_arm(store, request, sources, arm, limits=limits)
        for arm in value.compiled_arms
    )
    denominator = _denominator(request, arms)
    if tuple((run.model_index, run.row_index, run.arm) for run in value.n5_runs) != tuple(
        (model, row, arm) for model, row, arm, _ in denominator
    ):
        raise ValueError("modelwise_program_n5_denominator_mismatch")
    scores: dict[tuple[int, int, _Arm], float] = {}
    for (model, row, arm, atom), run in zip(denominator, value.n5_runs, strict=True):
        expected = _n5_request(request, sources, model, row, atom)
        result = load_joint_simulation_result(
            run.result_ref, store=store, expected_request=expected
        )
        scores[(model, row, arm)] = _selected_trajectory(result, atom)
        empty_arm: _Arm = "alternative" if arm == "enacted" else "enacted"
        if not _arm_ids(request, empty_arm):
            comparator = result.diagnostics["ncm_conditional_comparator"]["result"]["samples"]
            scores[(model, row, empty_arm)] = finite_binary64_mean(
                tuple(item["outcomes"][request.outcome] for item in comparator)
            )
    contrasts = []
    for index, model_ref in enumerate(request.model_refs):
        strata = tuple(
            ModelwiseStratum(
                row_index=row,
                enacted=scores[(index, row, "enacted")],
                alternative=scores[(index, row, "alternative")],
            )
            for row in range(len(request.evidence_rows))
        )
        enacted = finite_binary64_mean(stratum.enacted for stratum in strata)
        alternative = finite_binary64_mean(stratum.alternative for stratum in strata)
        contrasts.append(
            ModelwiseContrast(
                model_ref=model_ref,
                strata=strata,
                enacted=enacted,
                alternative=alternative,
                effect=alternative - enacted,
            )
        )
    effects = tuple(item.effect for item in contrasts)
    return ModelwiseComparisonRead(
        comparison_ref=ref,
        authority=value.authority,
        world_ref=request.world_ref,
        compile_report_ref=request.compile_report_ref,
        population_scope=request.population_scope,
        region=sources.world.region_or_jurisdiction,
        valid_time_scope=sources.world.valid_time_scope,
        tx_time_scope=sources.world.tx_time_scope,
        outcome=request.outcome,
        outcome_unit=request.outcome_unit,
        seed=request.seed,
        replications=request.replications,
        variable_map=request.variable_map,
        enacted_ids=request.enacted_ids,
        alternative_ids=request.alternative_ids,
        enacted_writes=arms[0].writes,
        alternative_writes=arms[1].writes,
        contrasts=tuple(contrasts),
        structural_range=(min(effects), max(effects)),
    )
