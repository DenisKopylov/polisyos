"""Source-owned child budgets select the recursive graph representation."""

from __future__ import annotations

import pytest

from polisyos.runtime.http.services.control.generation_cycle import (
    _derive_budgeted_recursive_graph,
    _resolve_http_recursive_budget,
)
from polisyos.runtime.quality.design_axes.coupling_composition import (
    LAYER2_S5_COUPLING_COMPOSITION_SCHEMA_VERSION,
    RECURSIVE_DESIGN_GRAPH_SCALE_SCHEMA_VERSION,
)
from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleBudget


def test_admitted_child_set_selects_profile_and_preserves_all_children() -> None:
    small = ("child-0", "child-1")
    _, old = _resolve_http_recursive_budget(1, generic_child_count=len(small))
    small_budget = RecursiveCycleBudget.model_validate(old.recursive_budget.model_dump())
    small_graph = _derive_budgeted_recursive_graph(
        root_ref="root", child_refs=small, recursive_budget=small_budget, resolution=old
    )
    assert small_graph.schema_version == LAYER2_S5_COUPLING_COMPOSITION_SCHEMA_VERSION
    assert small_graph.parent_child_edges == [("root", child) for child in small]

    children = tuple(f"child-{index}" for index in range(101))
    _, admitted = _resolve_http_recursive_budget(1, generic_child_count=len(children))
    budget = RecursiveCycleBudget.model_validate(admitted.recursive_budget.model_dump())
    graph = _derive_budgeted_recursive_graph(
        root_ref="root", child_refs=children, recursive_budget=budget, resolution=admitted
    )
    assert graph.schema_version == RECURSIVE_DESIGN_GRAPH_SCALE_SCHEMA_VERSION
    assert graph.node_refs == ["root", *children]
    assert graph.parent_child_edges == [("root", child) for child in children]

    # The source count and actual execution budget are independently checked.
    with pytest.raises(
        DesignProblemAuthorityError, match="recursive_expanded_graph_source_budget_not_established"
    ):
        _derive_budgeted_recursive_graph(
            root_ref="root",
            child_refs=children,
            recursive_budget=budget.model_copy(update={"max_nodes": len(children)}),
            resolution=admitted,
        )
    with pytest.raises(
        DesignProblemAuthorityError, match="recursive_expanded_graph_source_budget_not_established"
    ):
        _derive_budgeted_recursive_graph(
            root_ref="root",
            child_refs=children,
            recursive_budget=budget,
            resolution=admitted.model_copy(
                update={"effective_candidate_children": len(children) - 1}
            ),
        )
    with pytest.raises(
        DesignProblemAuthorityError, match="recursive_expanded_graph_source_budget_not_established"
    ):
        _derive_budgeted_recursive_graph(
            root_ref="root", child_refs=children, recursive_budget=budget, resolution=None
        )
