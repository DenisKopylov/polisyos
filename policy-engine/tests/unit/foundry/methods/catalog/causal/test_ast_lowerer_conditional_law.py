"""Check that a bound conditioning event never selects another dataset."""

from __future__ import annotations

import pytest

from polisyos.foundry.methods.catalog.causal.ast_lowerer import (
    LoweringContext,
    lower_distribution_ref,
)
from polisyos.ir.analytics.estimand import DistributionDomain, DistributionRef
from polisyos.ir.analytics.knowledge_base import (
    DataKnowledgeBase,
    DatasetEntry,
    DistributionAvailability,
)


def test_point_conditioning_preserves_selected_source_and_column_order() -> None:
    leaf = DistributionRef(
        domain=DistributionDomain.SOURCE,
        variables=("Y",),
        conditioning=("X", "Z"),
        conditioning_values=(("X", 1.0),),
        dataset_ref="selected",
    )
    selected = DatasetEntry(
        dataset_ref="selected", variables=("Z", "Y", "X"), domain=leaf.domain, quality_score=0.5
    )
    other = DatasetEntry(dataset_ref="other", variables=("X", "Y", "Z"), domain=leaf.domain)
    for rows, expected in (
        ((selected,), ["Z", "X"]),
        ((), []),
        ((selected, selected), []),
        ((selected.model_copy(update={"variables": ("X", "Z")}),), []),
        ((selected.model_copy(update={"availability": DistributionAvailability.UNAVAILABLE}),), []),
    ):
        context = LoweringContext("scope", DataKnowledgeBase(datasets=(other, *rows)), None, None)
        lower_distribution_ref(leaf, context)
        (node,) = context.nodes
        assert node.dataset_ref == "selected"
        assert node.params["conditioning_column_order"] == expected
        assert node.params["conditioning_values"] == [["X", 1.0]]


def test_precision_loss_must_not_change_a_requested_point() -> None:
    with pytest.raises(ValueError, match="lossless"):
        DistributionRef(
            domain=DistributionDomain.SOURCE,
            variables=("Y",),
            conditioning=("X",),
            conditioning_values=(("X", 2**53 + 1),),
        )


def test_observed_distribution_has_no_scalar_diagnostic_consumers() -> None:
    from polisyos.foundry.methods.catalog.causal.ast_lowerer import recursive_compile
    from polisyos.ir.analytics.estimand import EstimandAST

    ast = EstimandAST(
        schema_version="1.1",
        query_str="P(Y|X=1)",
        root=DistributionRef(
            domain=DistributionDomain.SOURCE,
            variables=("Y",),
            conditioning=("X",),
            conditioning_values=(("X", 1.0),),
        ),
        treatment="X",
        outcome="Y",
        all_variables=("X", "Y"),
        object_kind="distribution",
    )
    graph = recursive_compile(ast, run_id="observed")
    (node,) = graph.nodes
    assert node.method_fqn == "causal.nuisance.empirical_conditional_law"
    assert graph.nuisance_schedule == (node.node_id,)
    assert not graph.edges
