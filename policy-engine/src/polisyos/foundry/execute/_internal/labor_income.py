"""Replay the bounded labor-income law from a selected execution."""

from __future__ import annotations

import math
from dataclasses import dataclass

import jax
import numpy as np
from pydantic import TypeAdapter

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJSONArtifactStore,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import ExecPlan, ProgramGraph, SimulationResultRef, StateSnapshotRef
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry.compile.randomization import TreasuryPlan, build_treasury_plan
from polisyos.foundry.execute._internal.graph import (
    _execution_treasury,
    _load_node_payload,
    _treasury_node_key,
    prepare_program_graph_mechanism_calls,
)
from polisyos.foundry.execute._internal.ops import evaluate_selector
from polisyos.foundry.execute._internal.patching import apply_patch_map
from polisyos.foundry.execute._internal.snapshots import load_state_snapshot
from polisyos.foundry.execute.api import _selected_ref_from_edge, admit_execution_source
from polisyos.foundry.execute.mechanisms.labor import LaborMarketMechanism
from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
    get_mechanism_descriptor,
    read_mechanism_executable_binding,
)
from polisyos.ir.governance import SelectorExpr
from polisyos.ir.kernel import SlotScope


@dataclass(frozen=True, slots=True)
class SelectedLaborIncomeReplay:
    """The selected opening state, replayed income, and upper support."""

    baseline_ref: StateSnapshotRef
    point: float
    upper: float
    mechanism_method_fqn: str


def _load_exact_labor_income_treasury(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef,
    exec_plan_ref: ArtifactRef,
    graph: ProgramGraph,
) -> TreasuryPlan:
    plan = validate_core_model_json_artifact(ExecPlan, store, exec_plan_ref)
    _selected_ref_from_edge(
        store, exec_plan_ref, "treasury_plan", expected_kind="foundry.treasury_plan"
    )
    treasury = _execution_treasury(store, program_ref, exec_plan_ref, graph, plan)
    if treasury is None or treasury != build_treasury_plan(graph, root_seed=plan.random_seed or 0):
        raise ValueError("native outcome interval randomization source differs from its plan")
    return treasury


def replay_selected_labor_income(
    store: CoreJSONArtifactStore,
    simulation_ref: SimulationResultRef,
    *,
    target_slot_id: str,
) -> SelectedLaborIncomeReplay:
    """Replay one selected labor-income step under the compiled half-threshold law.

    Args:
        store: Artifact store that can resolve the exact execution source and state.
        simulation_ref: Selected result with a single-step execution basis.
        target_slot_id: Registered state slot targeted by the forecast.

    Returns:
        The opening snapshot, realized income, upper support, and mechanism identity.

    Raises:
        ValueError: If the source or exact one-agent, one-firm law does not qualify.
    """
    admission = admit_execution_source(store, simulation_ref)
    basis = admission.basis
    if basis is None or admission.mode != "single_step_basis":
        raise ValueError("native outcome interval requires the selected single-step basis")
    registry = load_registry_bundle_content(store, basis.runtime_registry_ref)
    slot = registry.slot_registry.slots[target_slot_id]
    if slot.state_path != "agents.income":
        raise ValueError("native outcome interval state path differs from its law")
    baseline = load_state_snapshot(store, snapshot_ref=basis.base_state_snapshot_ref)
    if (
        baseline.agents.income.shape != (1,)
        or baseline.firms.wage_offer.shape != (1,)
        or not bool(np.asarray(baseline.agents.active)[0])
        or not bool(np.asarray(baseline.firms.active)[0])
    ):
        raise ValueError("native outcome interval requires one active agent and one active firm")

    graph = validate_core_model_json_artifact(ProgramGraph, store, basis.program_graph_ref)
    nodes = {node.node_id: node for node in graph.nodes}
    expected_ops = {"make_mask", "apply_mechanism", "merge_state", "check_constraints"}
    if (
        len(nodes) != 4
        or {node.op.op_kind for node in nodes.values() if node.op is not None} != expected_ops
        or any(node.node_kind != "op" or node.op is None for node in nodes.values())
    ):
        raise ValueError("native outcome interval graph exceeds the supported single law")
    registered_calls = prepare_program_graph_mechanism_calls(
        store,
        program_ref=basis.program_graph_ref,
        exec_plan_ref=basis.exec_plan_ref,
        base_state=baseline,
        mechanism_registry=registry.mechanism_registry,
        steps=(basis.effective_step,),
        actuation_selection_ref=basis.actuation_selection_ref,
    )
    if len(registered_calls) != 1:
        raise ValueError("native outcome interval expects one scheduled mechanism call")
    _, node_id, _, bound_call = registered_calls[0]
    mechanism = getattr(bound_call, "__self__", None)
    node = nodes[node_id]
    if (
        type(mechanism) is not LaborMarketMechanism
        or node.mechanism_type != "labor_market"
        or float(mechanism.employment_threshold) != 0.5
        or node.op is None
        or node.op.op_kind != "apply_mechanism"
    ):
        raise ValueError("native outcome interval requires the registered half-threshold law")
    mask_node = nodes[node.op.params["mask_id"]]
    if mask_node.op is None or mask_node.op.op_kind != "make_mask":
        raise ValueError("native outcome interval target selector is unavailable")
    selector = TypeAdapter(SelectorExpr).validate_python(mask_node.op.params["selector"])
    target_mask, scope = evaluate_selector(
        selector, baseline, selector_field_registry=registry.selector_field_registry
    )
    if scope is not SlotScope.PER_AGENT or tuple(np.asarray(target_mask)) != (True,):
        raise ValueError("native outcome interval target does not select the active agent")

    treasury = _load_exact_labor_income_treasury(
        store, program_ref=basis.program_graph_ref, exec_plan_ref=basis.exec_plan_ref, graph=graph
    )
    node_key = _treasury_node_key(jax.random.PRNGKey(basis.effective_seed), treasury, node_id)
    patches, _ = mechanism.emit_patches(
        baseline, jax.random.split(node_key)[1], target_mask=target_mask
    )
    actual = apply_patch_map(
        baseline,
        patches,
        slot_registry=registry.slot_registry,
        merge_registry=registry.merge_registry,
        default_node_id=node_id,
    )
    point = float(np.asarray(actual.agents.income)[0])
    upper = float(np.asarray(baseline.firms.wage_offer * baseline.agents.skill_level)[0])
    if not math.isfinite(upper) or upper <= 0.0 or point not in (0.0, upper):
        raise ValueError("native outcome interval has unsupported realized support")
    executable = read_mechanism_executable_binding(
        _load_node_payload(store, node=node, parameter_overrides=None)
    )
    return SelectedLaborIncomeReplay(
        baseline_ref=basis.base_state_snapshot_ref,
        point=point,
        upper=upper,
        mechanism_method_fqn=(
            executable.method_fqn
            if executable is not None
            else get_mechanism_descriptor("labor_market").method_fqn
        ),
    )
