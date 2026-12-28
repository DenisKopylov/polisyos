"""Exercise large recursive trees through execution and persisted validation."""

from __future__ import annotations

from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core import canon
from polisyos.core.artifacts import FileSystemCAS, PutOptions, load_core_json_artifact
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.design_axes.coupling_composition import (
    RECURSIVE_DESIGN_GRAPH_SCALE_SCHEMA_VERSION,
    RecursiveDesignGraph,
    derive_recursive_design_graph,
)
from polisyos.runtime.quality.generation_cycle import validate_generation_cycle_run_history
from polisyos.runtime.quality.recursive_generation_cycle import (
    RecursiveCycleBudget,
    RecursiveCyclePendingNode,
    RecursiveGenerationCycleController,
    RecursiveGenerationCycleError,
    RecursiveGenerationCyclePartialRunV2,
    RecursiveGenerationCycleRun,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from tests.integration.runtime_quality.test_e02_recursive_budget_frontier import (
    REPO_ROOT,
    _CycleControllerFactory,
    _recursive_problem,
    _run_recursive_fixture,
)

pytestmark = pytest.mark.integration


def _chain(count: int) -> tuple[list[str], RecursiveDesignGraph]:
    refs = [f"design://recursive-scale/{index}" for index in range(count)]
    graph = derive_recursive_design_graph(
        design_ref=refs[0],
        module_refs=refs[1:],
        parent_child_edges=list(pairwise(refs)),
        rule_version_ref="repo://rules/recursive-scale-test",
        scale_profile="expanded",
    )
    return refs, graph


def _budget(count: int) -> RecursiveCycleBudget:
    return RecursiveCycleBudget(
        max_nodes=count,
        max_depth=count - 1,
        min_cycles_per_leaf=1,
        max_cycles_per_leaf=1,
    )


def test_expanded_graph_is_explicit_and_legacy_limit_is_replayed() -> None:
    refs, graph = _chain(101)
    assert graph.schema_version == RECURSIVE_DESIGN_GRAPH_SCALE_SCHEMA_VERSION
    restored = RecursiveDesignGraph.model_validate_json(graph.model_dump_json())
    assert restored == graph
    legacy = graph.model_dump(mode="json")
    legacy["schema_version"] = "policyos.policy_design_case.layer2_s5_coupling_composition.v1"
    with pytest.raises(ValidationError, match="recursive_design_graph_legacy_capacity_exceeded"):
        RecursiveDesignGraph.model_validate(legacy)
    with pytest.raises(ValueError, match="recursive_design_graph_scale_profile_unknown"):
        derive_recursive_design_graph(
            design_ref=refs[0],
            module_refs=refs[1:],
            parent_child_edges=graph.parent_child_edges,
            rule_version_ref=graph.rule_version_ref,
            scale_profile="unknown",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [101, 1001])
async def test_deep_chain_executes_and_reopens_without_python_recursion(
    count: int, tmp_path: Path
) -> None:
    refs, graph = _chain(count)
    problem = _recursive_problem(refs[-1])
    factory = _CycleControllerFactory()
    controller = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=factory, repo_root=REPO_ROOT
    )
    result = await controller.run(
        graph,
        problems_by_node=dict.fromkeys(refs, problem),
        budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5"))}),
        recursive_budget=_budget(count),
        execution_intents_by_node={refs[-1]: "candidate_only"},
    )
    assert isinstance(result, RecursiveGenerationCycleRun)
    assert factory.visited_node_refs == [refs[-1]]
    assert [node.node_ref for node in result.nodes] == refs
    assert result.observed_max_depth == count - 1
    assert result.terminal == result.nodes[0].terminal

    store = FileSystemCAS(tmp_path / "recursive-output")
    ref = store.put_json(
        result.model_dump(mode="json"),
        PutOptions(kind="runtime.quality.recursive_cycle_test", media_type="application/json"),
        canon_spec=canon.CanonSpec(forbid_floats=False),
    )
    assert store.verify(ref).ok
    # Runtime reopens the CAS JSON into a mapping before model validation.
    raw = load_core_json_artifact(store, ref)
    assert validate_generation_cycle_run_history(raw["nodes"][-1]["cycle_run"]) == ()
    reopened = RecursiveGenerationCycleRun.model_validate(raw)
    assert reopened.content_hash == result.content_hash
    assert [node.node_ref for node in reopened.nodes] == refs

    missing = reopened.model_dump(mode="json")
    missing["nodes"].pop()
    missing.pop("content_hash")
    missing["content_hash"] = gy_content_hash(missing)
    with pytest.raises(ValidationError, match="recursive_run_graph_topology_mismatch"):
        RecursiveGenerationCycleRun.model_validate(missing)

    duplicate = reopened.model_dump(mode="json")
    duplicate["recursive_graph"]["node_refs"].append(refs[-1])
    duplicate["recursive_graph_content_hash"] = gy_content_hash(duplicate["recursive_graph"])
    duplicate.pop("content_hash")
    duplicate["content_hash"] = gy_content_hash(duplicate)
    with pytest.raises(ValidationError, match="recursive_run_graph_topology_mismatch"):
        RecursiveGenerationCycleRun.model_validate(duplicate)


@pytest.mark.asyncio
async def test_depth_budget_and_cycle_refuse_before_leaf_runs() -> None:
    refs, graph = _chain(101)
    problem = _recursive_problem(refs[-1])
    factory = _CycleControllerFactory()
    controller = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=factory, repo_root=REPO_ROOT
    )
    kwargs = {
        "problems_by_node": dict.fromkeys(refs, problem),
        "budget_state": BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5"))}),
    }
    with pytest.raises(RecursiveGenerationCycleError, match="recursive_depth_budget_exhausted"):
        await controller.run(
            graph, recursive_budget=_budget(100).model_copy(update={"max_nodes": 101}), **kwargs
        )
    cyclic = graph.model_copy(
        update={"parent_child_edges": [*graph.parent_child_edges, (refs[-1], refs[0])]}
    )
    with pytest.raises(RecursiveGenerationCycleError, match="recursive_graph_root_has_parent"):
        await controller.run(cyclic, recursive_budget=_budget(101), **kwargs)
    assert factory.visited_node_refs == []


@pytest.mark.asyncio
async def test_rehashed_reordered_children_are_rejected() -> None:
    result, _refs, _request, _factory = await _run_recursive_fixture(
        budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("5"))})
    )
    assert isinstance(result, RecursiveGenerationCycleRun)
    forged = result.model_dump(mode="json")
    root = next(node for node in forged["nodes"] if node["node_ref"] == result.root_node_ref)
    root["child_refs"].reverse()
    forged.pop("content_hash")
    forged["content_hash"] = gy_content_hash(forged)
    # Legacy verification admitted this order, so its historical bytes remain readable.
    RecursiveGenerationCycleRun.model_validate(forged)
    root["child_refs"].reverse()
    forged["recursive_graph"]["schema_version"] = RECURSIVE_DESIGN_GRAPH_SCALE_SCHEMA_VERSION
    forged["recursive_graph_content_hash"] = gy_content_hash(forged["recursive_graph"])
    forged.pop("content_hash")
    forged["content_hash"] = gy_content_hash(forged)
    RecursiveGenerationCycleRun.model_validate(forged)
    root["child_refs"].reverse()
    forged.pop("content_hash")
    forged["content_hash"] = gy_content_hash(forged)
    with pytest.raises(ValidationError, match="recursive_run_child_order_mismatch"):
        RecursiveGenerationCycleRun.model_validate(forged)


@pytest.mark.asyncio
async def test_budget_stop_reopens_with_a_deep_pending_frontier() -> None:
    stopped, (stop_ref, pending_ref), _request, _factory = await _run_recursive_fixture(
        budget_state=BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("0"))})
    )
    assert isinstance(stopped, RecursiveGenerationCyclePartialRunV2)
    extra = [f"design://recursive-scale/pending-{index}" for index in range(1000)]
    refs = [stopped.root_node_ref, stop_ref, pending_ref, *extra]
    edges = [
        (refs[0], stop_ref),
        *zip([refs[0], pending_ref, *extra], [pending_ref, *extra], strict=False),
    ]
    graph = derive_recursive_design_graph(
        design_ref=refs[0],
        module_refs=refs[1:],
        parent_child_edges=edges,
        rule_version_ref=stopped.recursive_graph.rule_version_ref,
        scale_profile="expanded",
    )
    nodes = [node.model_dump(mode="json") for node in stopped.nodes]
    nodes[2]["child_refs"] = [extra[0]]
    for index, ref in enumerate(extra):
        nodes.append(
            RecursiveCyclePendingNode(
                node_ref=ref,
                parent_ref=pending_ref if index == 0 else extra[index - 1],
                depth=index + 2,
                child_refs=(extra[index + 1],) if index + 1 < len(extra) else (),
                design_problem_ref=nodes[2]["design_problem_ref"],
            ).model_dump(mode="json")
        )
    payload = stopped.model_dump(mode="json")
    payload.update(
        recursive_graph=graph.model_dump(mode="json"),
        recursive_graph_ref=graph.graph_ref,
        recursive_graph_content_hash=gy_content_hash(graph.model_dump(mode="json")),
        recursive_budget=_budget(len(refs)).model_dump(mode="json"),
        observed_max_depth=1001,
        nodes=nodes,
    )
    payload.pop("content_hash")
    payload["content_hash"] = gy_content_hash(payload)
    reopened = RecursiveGenerationCyclePartialRunV2.model_validate(payload)
    assert reopened.frontier_node_refs == (pending_ref,)
    assert len(reopened.pending_node_refs) == 1002
    payload["nodes"].pop()
    payload.pop("content_hash")
    payload["content_hash"] = gy_content_hash(payload)
    with pytest.raises(ValidationError, match="recursive_partial_graph_denominator_mismatch"):
        RecursiveGenerationCyclePartialRunV2.model_validate(payload)
