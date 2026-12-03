"""Pass the exact N4 registry policy through the native ordered compiler."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.common.async_tools import run_coro_sync
from polisyos.core.artifacts import (
    ArtifactRef,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import (
    CompileRequest,
    ExecuteRequest,
    FoundryInputBindingsRef,
    ProgramGraph,
)
from polisyos.foundry.compile import compile as compile_foundry
from polisyos.foundry.execute import admit_execution_source
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.execute.executor import load_state_snapshot
from polisyos.ir.governance import ORDERED_POLICY_SPEC_SCHEMA_VERSION, InterventionSpec, PolicySpec
from polisyos.ir.governance.problem_frame import ObjectiveSpec
from polisyos.ir.model_layer.types import OptimizationDirection
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.runtime.quality.candidate_mechanism_registry import (
    CandidateMechanismRegistryRequest,
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.integration
def test_registry_policy_runs_as_exact_ordered_interventions(tmp_path: Path) -> None:
    """Carry exact action semantics, world, and lineage into a fiscal simulation trial."""
    case = build_candidate_mechanism_case(tmp_path, incomes=(3.0, 5.0))
    policy = PolicySpec(
        policy_id="staged_district_funding",
        schema_version=ORDERED_POLICY_SPEC_SCHEMA_VERSION,
        interventions=[
            InterventionSpec.model_validate(
                {
                    "intervention_id": action,
                    "kind": "tax_subsidy",
                    "target": selector,
                    "target_population_type": "resident",
                    "target_region_ids": ["north"],
                    "schedule": {"start_step": 0, "duration_steps": 1},
                    "priority": index,
                    "execution_prerequisites": ["first"] if index else [],
                    "params": {"rate": Decimal(rate)},
                }
            )
            for index, (action, selector, rate) in enumerate(
                (
                    (
                        "first",
                        {"kind": "predicate", "field": "id", "operator": "==", "value": 0},
                        "0.5",
                    ),
                    (
                        "second",
                        {"kind": "predicate", "field": "income", "operator": ">=", "value": 4},
                        "0.25",
                    ),
                )
            )
        ],
    )
    source_ref = case.persist_grammar(policy)
    request = CandidateMechanismRegistryRequest.model_validate(
        {**case.request.model_dump(mode="python"), "grammar_refs": (source_ref,)}
    )
    registry_ref = run_coro_sync(
        execute_candidate_mechanism_registry(case.store, request, trust=case.trust)
    )
    reader = FileSystemCAS(case.store.root)
    selection = read_candidate_mechanism_registry(reader, registry_ref, trust=case.trust)
    (candidate,) = selection.candidates
    assert selection.excluded == ()
    assert candidate.source_ref == source_ref
    assert candidate.goal_metrics == ("eligible_reach_share",)
    selected_policy = candidate.policy.model_dump(mode="json")
    assert selected_policy == policy.model_dump(mode="json")
    assert candidate.actions[1].execution_prerequisites == (0,)

    basis = read_temporal_policy_baseline(reader, selection.request.baseline_ref, trust=case.trust)
    views = world_model_artifact_views(load_world_model_record(reader, basis.request.world_ref))
    selected_trinity = validate_core_model_json_artifact(TrinityBundle, reader, source_ref)
    # The selected district outcome and the simulation's registered numeric objective
    # carry different meanings. Retain both in the test receipt and change only the
    # compile-time objective to ask Foundry for the fiscal model state.
    trial = selected_trinity.model_copy(
        update={
            "problem_frame": selected_trinity.problem_frame.model_copy(
                update={
                    "objectives": [
                        ObjectiveSpec(
                            objective_id="fiscal_trial",
                            metric_id="government_balance",
                            direction=OptimizationDirection.MAXIMIZE,
                        )
                    ]
                }
            )
        }
    )
    assert trial.policy_spec.model_dump(mode="json") == selected_policy
    assert trial.model_spec == selected_trinity.model_spec
    schema_ref = persist_policy_candidate_schema(
        reader,
        PolicyCandidateSchema(
            candidate_id=candidate.candidate_id,
            trinity_bundle=trial,
            target_population=TargetPopulationSpec(
                population_id="resident",
                description="Northern district residents in the selected local model.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(views.data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(views.registry_bundle_ref, role="world_model_registry"),
            input_ref_from_artifact_ref(registry_ref, role="candidate_mechanism_registry"),
            input_ref_from_artifact_ref(source_ref, role="selected_grammar_candidate"),
        ],
        return_selected_profile=True,
    )
    trial_ref = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(reader),
            trial,
            inputs=[input_ref_from_artifact_ref(schema_ref, role="policy_candidate")],
        ).model_dump(mode="python")
    )
    compiled = compile_foundry(
        reader,
        CompileRequest(
            input_kind="trinity",
            policy_ref=trial_ref,
            registry_bundle_ref=views.registry_bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
    result = execute_foundry(
        reader,
        ExecuteRequest(
            exec_plan_ref=compiled.exec_plan_ref,
            input_bindings_ref=FoundryInputBindingsRef.model_validate(
                views.input_bindings_ref.model_dump(mode="python")
            ),
            registry_bundle_ref=views.registry_bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert result.ok and result.simulation_result_ref is not None, result.notes
    fresh = FileSystemCAS(case.store.root)
    admitted = admit_execution_source(fresh, result.simulation_result_ref)
    assert admitted.basis is not None and admitted.basis.candidate_ref == schema_ref
    assert admitted.basis.trinity_bundle_ref == trial_ref
    graph = validate_core_model_json_artifact(ProgramGraph, fresh, admitted.basis.program_graph_ref)
    assert any(edge.relation == "execution_precondition" for edge in graph.edges)
    (registry_edge,) = [
        edge
        for edge in fresh.get_manifest(schema_ref).inputs
        if edge.role == "candidate_mechanism_registry"
    ]
    assert registry_edge == input_ref_from_artifact_ref(
        registry_ref, role="candidate_mechanism_registry"
    )
    assert admitted.simulation_result.state_snapshot_ref is not None
    state = load_state_snapshot(fresh, snapshot_ref=admitted.simulation_result.state_snapshot_ref)
    assert state.agents.income.tolist() == [5.625, 6.25]
    assert float(state.government_balance) == 4.125
    (tmp_path / "selected-registry-foundry.json").write_text(
        json.dumps(
            {
                "registry_ref": registry_ref.model_dump(mode="json"),
                "candidate_id": candidate.candidate_id,
                "candidate_source_ref": source_ref.model_dump(mode="json"),
                "candidate_schema_ref": schema_ref.model_dump(mode="json"),
                "candidate_goal_metrics": candidate.goal_metrics,
                "compile_objective": "government_balance",
                "compiled_trinity_ref": trial_ref.model_dump(mode="json"),
                "exec_plan_ref": compiled.exec_plan_ref.model_dump(mode="json"),
                "simulation_result_ref": result.simulation_result_ref.model_dump(mode="json"),
                "income": state.agents.income.tolist(),
                "treasury_balance": float(state.government_balance),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
