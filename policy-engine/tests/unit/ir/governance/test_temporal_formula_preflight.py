"""The temporal owner refuses oversized input without truncation or recursion overflow."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.ir.governance.temporal_logic import (
    TemporalAtom,
    TemporalNot,
    TemporalPolicyConstraint,
    _temporal_formula_stats,
)


def _constraint(formula: object) -> dict[str, object]:
    return {
        "constraint_id": "depth_test",
        "logic_family": "ltl",
        "execution_semantics": "finite_trace",
        "evaluation_scope": "compliance_trace",
        "formula": formula,
    }


def _formula(depth: int) -> dict[str, object]:
    value: dict[str, object] = {"kind": "atom", "proposition_id": "included"}
    for _ in range(depth - 1):
        value = {"kind": "not", "clause": value}
    return value


def test_formula_limit_and_deep_input_are_explicit() -> None:
    at_limit = TemporalPolicyConstraint.model_validate(_constraint(_formula(24)))
    assert _temporal_formula_stats(at_limit.formula) == (24, 24, 0)
    with pytest.raises(ValidationError, match="temporal formula depth 25 exceeds limit 24"):
        TemporalPolicyConstraint.model_validate(_constraint(_formula(25)))
    with pytest.raises(ValidationError, match="temporal formula depth 25 exceeds limit 24"):
        TemporalPolicyConstraint.model_validate(_constraint(_formula(1001)))

    # Preconstructed nodes must encounter the same budget without using the Python stack.
    node: Any = TemporalAtom(proposition_id="included")
    for _ in range(1000):
        node = TemporalNot.model_construct(kind="not", clause=node)
    assert _temporal_formula_stats(node) == (1001, 1001, 0)
    with pytest.raises(ValidationError, match="temporal formula depth 25 exceeds limit 24"):
        TemporalPolicyConstraint.model_validate(_constraint(node))


def test_cycles_refuse_and_shared_subexpressions_count_as_occurrences() -> None:
    cyclic: dict[str, Any] = {"kind": "not"}
    cyclic["clause"] = cyclic
    with pytest.raises(ValidationError, match="temporal formula contains a cycle"):
        TemporalPolicyConstraint.model_validate(_constraint(cyclic))
    common = {"kind": "atom", "proposition_id": "included"}
    result = TemporalPolicyConstraint.model_validate(
        _constraint({"kind": "all_of", "clauses": [common, common]})
    )
    assert _temporal_formula_stats(result.formula) == (2, 3, 0)


def test_selector_limit_is_checked_before_nested_construction() -> None:
    selector: dict[str, object] = {
        "kind": "predicate",
        "field": "age",
        "operator": "==",
        "value": 18,
    }
    for _ in range(15):
        selector = {"kind": "not", "clause": selector}
    atom = TemporalAtom.model_validate({"selector": selector})
    assert atom.selector is not None
    selector = {"kind": "not", "clause": selector}
    with pytest.raises(ValidationError, match="Selector depth 17.*exceeds limit 16"):
        TemporalAtom.model_validate({"selector": selector})
    for _ in range(1000):
        selector = {"kind": "not", "clause": selector}
    with pytest.raises(ValidationError, match="Selector depth 17.*exceeds limit 16"):
        TemporalAtom.model_validate({"selector": selector})
    preconstructed = TemporalAtom.model_construct(kind="atom", selector=selector)
    with pytest.raises(ValidationError, match="Selector depth 17.*exceeds limit 16"):
        TemporalPolicyConstraint.model_validate(_constraint(preconstructed))


def test_selector_node_budget_counts_all_branches() -> None:
    predicate = {"kind": "predicate", "field": "age", "operator": "==", "value": 18}
    groups = [
        {"kind": "all_of", "clauses": [predicate] * (30 if index == 3 else 31)}
        for index in range(4)
    ]
    # One root, four groups and 123 predicates total 128 occurrences.
    selector = {"kind": "all_of", "clauses": groups}
    assert TemporalAtom.model_validate({"selector": selector}).selector is not None
    extra = {"kind": "all_of", "clauses": [*groups, predicate]}
    with pytest.raises(ValidationError, match="Selector nodes 129.*exceeds limit 128"):
        TemporalAtom.model_validate({"selector": extra})


def test_very_wide_raw_branch_refuses_before_copying_its_children() -> None:
    class UnreadableWideList(list[object]):
        def __iter__(self) -> Any:
            raise AssertionError("oversized children must not be materialized")

        def __reversed__(self) -> Any:
            raise AssertionError("oversized children must not be materialized")

    clauses = UnreadableWideList([{"kind": "atom", "proposition_id": "included"}] * 129)
    with pytest.raises(ValidationError, match="temporal formula nodes 129 exceeds limit 128"):
        TemporalPolicyConstraint.model_validate(_constraint({"kind": "all_of", "clauses": clauses}))
