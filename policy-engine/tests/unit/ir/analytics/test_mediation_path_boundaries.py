"""The path consumer keeps the requested path whole or reports its limit."""

from __future__ import annotations

from itertools import pairwise

import pytest
from pydantic import ValidationError

from polisyos.foundry.methods.catalog.causal.path_specific_identify import identify_path_specific
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType
from polisyos.ir.analytics.interventions import PathIntervention
from polisyos.ir.analytics.mediation_effects import PathSpecificQuery
from polisyos.ir.analytics.path_specific_identification import PathSpecificDecisionMode


def _chain(count: int) -> tuple[tuple[str, ...], CausalGraphModel]:
    nodes = tuple(f"v{index}" for index in range(count))
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=list(nodes),
        edges=[
            CausalEdge(src=source, dst=target, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)
            for source, target in pairwise(nodes)
        ],
        discovery_method="test_fixture",
    )
    return nodes, graph


def test_path_at_limit_reaches_identification_without_losing_segments() -> None:
    nodes, graph = _chain(16)
    report = identify_path_specific(
        graph=graph,
        intervention=PathIntervention(active_paths=(nodes,)),
        outcome=nodes[-1],
        query_str=f"distribution:{nodes[-1]} <- path(active={'->'.join(nodes)})",
        width_budget=2,
    )
    assert report.semantic_query.active_paths == (nodes,)
    assert report.semantic_query.treatment == nodes[0]
    assert report.semantic_query.outcome == nodes[-1]
    assert report.mode is PathSpecificDecisionMode.EXACT_IDENTIFIED
    assert report.compilation_plan is not None
    assert set(report.compilation_plan.relevant_nodes) == set(nodes)


def test_path_over_limit_cannot_be_trimmed_or_expanded_by_metadata() -> None:
    nodes, graph = _chain(17)
    with pytest.raises(ValidationError, match=r"active_paths\[0\] depth 17 exceeds limit 16"):
        PathSpecificQuery(
            treatment=nodes[0],
            outcome=nodes[-1],
            active_paths=(nodes,),
            metadata={"max_path_depth": 1000},
        )
    with pytest.raises(ValidationError, match=r"active_paths\[0\] depth 17 exceeds limit 16"):
        identify_path_specific(
            graph=graph,
            intervention=PathIntervention(active_paths=(nodes,)),
            outcome=nodes[-1],
            query_str=f"distribution:{nodes[-1]} <- path(active={'->'.join(nodes)})",
            width_budget=2,
        )
