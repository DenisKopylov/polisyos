"""Recompute one selected native intervention's target rows from its admitted prestate."""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest

from polisyos.core.artifacts import validate_core_model_json_artifact
from polisyos.core.contracts.foundry import (
    ExecPlan,
    ExecuteRequest,
    FoundryExecConfig,
    ProgramGraph,
)
from polisyos.foundry.execute import recompute_single_actuation_rows
from polisyos.foundry.execute.actuation import (
    _require_single_actuation_mask_lifecycle,
    create_program_graph_actuation_selection,
    resolve_program_graph_actuation,
)
from polisyos.foundry.execute.api import admit_execution_source
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.methods.catalog.policy.accounting import PeriodFlowToStock
from tests._helpers.derived_selected_method_input import materialize_selected_method_input_case
from tests._helpers.selected_method_input import (
    prepare_selected_method_input_case,
    selected_method_tax_subsidy_policy,
)


def _request(case, materialized, selection_ref):
    return ExecuteRequest(
        schema_version="1.1",
        exec_plan_ref=case.exec_plan_ref,
        input_bindings_ref=materialized.input_bindings_ref,
        registry_bundle_ref=case.registry_bundle_ref,
        actuation_selection_ref=selection_ref,
        exec_config=FoundryExecConfig(seed=23),
        return_selected_profile=True,
    )


def test_recompute_single_rows_rejects_post_apply_state_mutation(tmp_path):
    """Do not attribute the whole result when a method also changes poststate."""
    case, metadata = prepare_selected_method_input_case(
        tmp_path,
        method_class=PeriodFlowToStock,
        policy_spec=selected_method_tax_subsidy_policy(),
        income_values=(2**26, 2**27),
    )
    materialized = materialize_selected_method_input_case(
        case,
        metadata,
        ratio_value=Decimal("-0.03"),
        denominator_value=Decimal("200000000000"),
    )
    selection_ref = create_program_graph_actuation_selection(
        case.store,
        program_ref=case.program_graph_ref,
        exec_plan_ref=case.exec_plan_ref,
        selected_intervention_ids=("fixture_subsidy",),
    )

    class Observer:
        def __init__(self):
            self.mechanism_calls = []

        def graph_started(self, **values):
            del values

        def graph_finished(self, **values):
            del values

        def node_finished(self, **values):
            del values

        def mechanism_started(self, **values):
            self.mechanism_calls.append(values)

        def mechanism_finished(self, **values):
            del values

    observer = Observer()
    executed = execute_foundry(
        case.store, _request(case, materialized, selection_ref), observer=observer
    )

    assert executed.ok and executed.simulation_result_ref is not None
    assert len(observer.mechanism_calls) == 1
    admitted = admit_execution_source(case.store, executed.simulation_result_ref)
    assert admitted.basis is not None
    assert admitted.basis.actuation_selection_ref == selection_ref
    assert admitted.basis.base_state_snapshot_ref == admitted.basis.bound_state_snapshot_ref

    actual = observer.mechanism_calls[0]
    expected_rows = tuple(np.flatnonzero(np.asarray(actual["target_mask"], dtype=bool)).tolist())
    assert expected_rows == (0, 1)
    with pytest.raises(
        ValueError, match="program_graph_actuation_rows_mutating_between_mask_and_apply"
    ):
        recompute_single_actuation_rows(
            case.store,
            admitted.basis,
            node_id=actual["node_id"],
            plan_index=actual["plan_index"],
        )

    plan = validate_core_model_json_artifact(ExecPlan, case.store, admitted.basis.exec_plan_ref)
    graph = validate_core_model_json_artifact(
        ProgramGraph, case.store, admitted.basis.program_graph_ref
    )
    resolution = resolve_program_graph_actuation(
        case.store,
        program_ref=admitted.basis.program_graph_ref,
        exec_plan_ref=admitted.basis.exec_plan_ref,
        actuation_selection_ref=selection_ref,
    )
    (group,) = tuple(
        row for row in resolution.binding_groups if row.apply_node_id == actual["node_id"]
    )
    method_node_id = next(
        node_id
        for node_id in plan.order
        if next(node for node in graph.nodes if node.node_id == node_id).node_kind == "method"
    )
    post_apply_order = [node_id for node_id in plan.order if node_id != method_node_id]
    post_apply_order.insert(post_apply_order.index(actual["node_id"]) + 1, method_node_id)
    with pytest.raises(
        ValueError, match="program_graph_actuation_rows_mutating_suffix_not_established"
    ):
        _require_single_actuation_mask_lifecycle(
            graph,
            tuple(post_apply_order),
            apply_node_id=actual["node_id"],
            mask_node_id=group.mask_node_id,
            inactive_apply_node_ids=resolution.inactive_apply_node_ids,
        )


def test_recompute_single_selected_rows_rejects_another_node_or_plan_index(tmp_path):
    """A real selected basis cannot be relabeled to a different invocation."""
    case, metadata = prepare_selected_method_input_case(
        tmp_path,
        method_class=PeriodFlowToStock,
        policy_spec=selected_method_tax_subsidy_policy(),
        income_values=(2**26, 2**27),
    )
    materialized = materialize_selected_method_input_case(
        case,
        metadata,
        ratio_value=Decimal("-0.03"),
        denominator_value=Decimal("200000000000"),
    )
    selection_ref = create_program_graph_actuation_selection(
        case.store,
        program_ref=case.program_graph_ref,
        exec_plan_ref=case.exec_plan_ref,
        selected_intervention_ids=("fixture_subsidy",),
    )
    executed = execute_foundry(case.store, _request(case, materialized, selection_ref))
    assert executed.ok and executed.simulation_result_ref is not None
    admitted = admit_execution_source(case.store, executed.simulation_result_ref)
    assert admitted.basis is not None
    plan = validate_core_model_json_artifact(ExecPlan, case.store, admitted.basis.exec_plan_ref)
    resolved = resolve_program_graph_actuation(
        case.store,
        program_ref=admitted.basis.program_graph_ref,
        exec_plan_ref=admitted.basis.exec_plan_ref,
        actuation_selection_ref=admitted.basis.actuation_selection_ref,
    )
    (node_id,) = resolved.active_apply_node_ids
    wrong_plan_index = next(index for index, value in enumerate(plan.order) if value != node_id)

    with pytest.raises(ValueError):
        recompute_single_actuation_rows(
            case.store,
            admitted.basis,
            node_id="unselected-node",
            plan_index=plan.order.index(node_id),
        )
    with pytest.raises(ValueError):
        recompute_single_actuation_rows(
            case.store,
            admitted.basis,
            node_id=node_id,
            plan_index=wrong_plan_index,
        )
