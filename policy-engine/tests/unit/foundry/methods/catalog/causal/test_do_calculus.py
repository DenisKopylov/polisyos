"""Semantics of observation deletion on a point-conditioned law."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.artifacts.ir_adapter import ensure_ir_artifact_store
from polisyos.foundry.methods.catalog.causal.do_calculus import apply_rule1, rewrite_estimand
from polisyos.foundry.methods.catalog.causal.estimand_compiler import compile_estimand
from polisyos.foundry.methods.catalog.causal.nuisance_resolver import (
    EmpiricalConditionalLawEstimator,
)
from polisyos.foundry.methods.catalog.causal.sigma_calculus import (
    apply_sigma_rule1,
    rewrite_estimand_with_selection,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.ir.analytics.estimand import (
    DistributionDomain,
    DistributionRef,
    EstimandAST,
    load_estimand_ast,
    persist_estimand_ast,
)
from polisyos.ir.analytics.knowledge_base import DataKnowledgeBase

if TYPE_CHECKING:
    from pathlib import Path


def _test_graph() -> CausalGraphModel:
    return CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y", "Z"],
        edges=[CausalEdge(src="X", dst="Y")],
    )


def _point_conditioned_law() -> EstimandAST:
    return EstimandAST(
        schema_version="1.1",
        query_str="P(Y | X=1,Z=1)",
        root=DistributionRef(
            domain=DistributionDomain.SOURCE,
            variables=("Y",),
            conditioning=("X", "Z"),
            conditioning_values=(("X", 1.0), ("Z", 1.0)),
        ),
        treatment="X",
        outcome="Y",
        all_variables=("X", "Y", "Z"),
        object_kind="distribution",
        identification_method="idc_star_consistency_v1|observed_consistency",
    )


def test_rule1_keeps_support_coordinates_for_classic_and_selection_rewrites() -> None:
    graph = _test_graph()
    ast = _point_conditioned_law()
    assert isinstance(ast.root, DistributionRef)
    free_condition = ast.root.model_copy(update={"conditioning_values": (("X", 1.0),)})
    # For a point-conditioned law even a free profile selects a support claim.
    # Deleting the isolated Z would silently remove that per-profile check.
    for leaf in (ast.root, free_condition):
        assert apply_rule1(leaf, graph, frozenset({"Z"})) is None
        assert apply_sigma_rule1(leaf, graph, frozenset({"Z"}), frozenset({"Y"})) is None
    rewritten, steps = rewrite_estimand(ast, graph)
    selection_rewritten, selection_steps = rewrite_estimand_with_selection(
        ast, graph, frozenset({"Y"})
    )
    assert rewritten.root == selection_rewritten.root == ast.root
    assert not steps and not selection_steps

    unassigned = ast.root.model_copy(update={"conditioning_values": ()})
    reduced = apply_rule1(unassigned, graph, frozenset({"Z"}))
    selected = apply_sigma_rule1(unassigned, graph, frozenset({"Z"}), frozenset({"Y"}))
    assert reduced is not None and selected is not None
    assert reduced[0].conditioning == selected[0].conditioning == ("X",)


def test_compiled_point_conditioned_law_replays_and_requires_joint_support(tmp_path: Path) -> None:
    graph = _test_graph()
    original = _point_conditioned_law()
    rewritten, _ = rewrite_estimand(original, graph)
    root = tmp_path / "cas"
    ref = persist_estimand_ast(ensure_ir_artifact_store(FileSystemCAS(root)), rewritten)
    loaded = load_estimand_ast(ensure_ir_artifact_store(FileSystemCAS(root)), ref)
    assert loaded.schema_version == "1.1"
    assert loaded.object_kind == "distribution"
    assert loaded.root == original.root

    base = DataKnowledgeBase.from_dataset_refs(source_ref="study", source_vars=("Z", "Y", "X"))
    recommendation, compiled = compile_estimand(
        loaded, run_id="joint-support", knowledge_base=base, causal_graph=graph
    )
    assert recommendation.shape.value == "observed_conditional"
    law = next(
        node
        for node in compiled.nodes
        if node.method_fqn == "causal.nuisance.empirical_conditional_law"
    )
    assert law.dataset_ref == "study"
    assert law.params["conditioning_column_order"] == ["Z", "X"]
    assert law.params["conditioning_values"] == [["X", 1.0], ["Z", 1.0]]
    inputs = {
        "X": [[0.0, 1.0], [1.0, 0.0]],
        "X_column_names": ["Z", "X"],
        "outcome": [2.0, 4.0],
    }
    with pytest.raises(ValueError, match="no support for conditioning event"):
        EmpiricalConditionalLawEstimator.pure_step(inputs, law.params)

    supported = dict(inputs, X=[[0.0, 1.0], [1.0, 0.0], [1.0, 1.0]], outcome=[2.0, 4.0, 6.0])
    result = EmpiricalConditionalLawEstimator.pure_step(supported, law.params)
    assert result["conditional_law_columns"] == ("outcome:Y", "mass")
    assert result["conditional_law_atoms"].tolist() == [[2.0, 0.0], [4.0, 0.0], [6.0, 1.0]]
