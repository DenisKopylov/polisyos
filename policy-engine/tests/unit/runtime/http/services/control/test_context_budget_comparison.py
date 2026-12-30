"""Check finite decisions against the whole admitted table and budget census."""

from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from typing import Any

import pytest

from polisyos.core.llm.context_schema import read_context_budget_answer
from polisyos.runtime.http.services.control.context_budget_comparison import (
    ContextBudgetComparison,
    ContextBudgetComparisonSelection,
    context_budget_answer_matches,
    recompute_context_budget_comparison,
)

_BASIS = "sha256:" + "1" * 64
_TABLE: dict[str, Any] = {
    "schema_version": "policyos.context_budget_evidence.v1",
    "case_id": "study",
    "case_edition": "u",
    "outcome_unit": "completions",
    "cost_unit": "funding-units",
    "denominator": 90,
    "target": 60,
    "options": [
        {"option_id": "larger", "reach": 87, "cost": "8.25"},
        {"option_id": "early", "reach": 61, "cost": "6.125"},
        {"option_id": "same", "reach": 61, "cost": "6.125"},
        {"option_id": "smaller", "reach": 32, "cost": "3"},
        {"option_id": "cheaper", "reach": 32, "cost": "2.5"},
    ],
    "budgets": [
        {"budget_id": "full", "budget": "9"},
        {"budget_id": "reduced", "budget": "6"},
        {"budget_id": "zero", "budget": "0"},
    ],
}
_SELECTION = ContextBudgetComparisonSelection(
    basis_citation_id="span-1",
    option_ids=("larger", "early", "same", "smaller", "cheaper"),
    budget_ids=("full", "reduced", "zero"),
)


def _derive(payload: object) -> ContextBudgetComparison:
    return recompute_context_budget_comparison(
        specification=_SELECTION,
        exact_quote=json.dumps(payload),
        basis_sha256=_BASIS,
        case_id="study",
        case_edition="u",
    )


def _answer() -> dict[str, Any]:
    return {
        "basis_sha256": _BASIS,
        "citation_ids": ["span-1"],
        "outcome_unit": "completions",
        "cost_unit": "funding-units",
        "rows": [
            {"budget_id": "zero", "choice": None},
            {
                "budget_id": "full",
                "choice": {"option_id": "early", "reach": 61, "cost": "6.1250", "shortfall": 0},
            },
            {
                "budget_id": "reduced",
                "choice": {"option_id": "cheaper", "reach": 32, "cost": "2.5", "shortfall": 28},
            },
        ],
    }


def test_budget_comparison_exercises_ties_full_target_shortfall_and_refusal() -> None:
    comparison = _derive(_TABLE)
    assert [row.budget_id for row in comparison.rows] == ["full", "reduced", "zero"]
    assert [row.choice.option_id if row.choice else None for row in comparison.rows] == [
        "early",
        "cheaper",
        None,
    ]
    assert context_budget_answer_matches(
        read_context_budget_answer(json.dumps(_answer())), comparison
    )


def test_budget_sweep_matches_independent_enumeration_for_unordered_limits() -> None:
    options = [
        {"option_id": f"opt-{index}", "reach": (index * 13) % 91, "cost": str(index * 5 % 31)}
        for index in range(49)
    ]
    budgets = [{"budget_id": f"case-{index}", "budget": str(index * 7 % 31)} for index in range(19)]
    table = {**_TABLE, "options": options[::-1], "budgets": budgets[::-1]}
    comparison = recompute_context_budget_comparison(
        specification=ContextBudgetComparisonSelection(
            basis_citation_id="span-1",
            option_ids=tuple(row["option_id"] for row in options),
            budget_ids=tuple(row["budget_id"] for row in budgets),
        ),
        exact_quote=json.dumps(table),
        basis_sha256=_BASIS,
        case_id="study",
        case_edition="u",
    )
    for actual, budget in zip(comparison.rows, budgets, strict=True):
        feasible = [row for row in options if Decimal(row["cost"]) <= Decimal(budget["budget"])]
        reaching = [row for row in feasible if row["reach"] >= table["target"]]
        if reaching:
            expected = min(
                reaching, key=lambda row: (Decimal(row["cost"]), -row["reach"], row["option_id"])
            )
        else:
            expected = min(
                feasible, key=lambda row: (-row["reach"], Decimal(row["cost"]), row["option_id"])
            )
        assert actual.choice is not None
        assert actual.choice.option_id == expected["option_id"]
        assert actual.choice.shortfall == max(0, table["target"] - expected["reach"])


@pytest.mark.parametrize(
    "change",
    [
        "other-case",
        "other-edition",
        "missing-option",
        "duplicate-option",
        "duplicate-budget",
        "impossible-count",
        "blank-unit",
    ],
)
def test_budget_comparison_refuses_incomplete_or_mismatched_evidence(change: str) -> None:
    table = deepcopy(_TABLE)
    if change == "other-case":
        table["case_id"] = "foreign"
    elif change == "other-edition":
        table["case_edition"] = "old"
    elif change == "missing-option":
        table["options"].pop()
    elif change == "duplicate-option":
        table["options"].append(table["options"][0])
    elif change == "duplicate-budget":
        table["budgets"].append(table["budgets"][0])
    elif change == "blank-unit":
        table["cost_unit"] = " "
    else:
        table["options"][0]["reach"] = table["denominator"] + 1
    with pytest.raises(ValueError):
        _derive(table)


@pytest.mark.parametrize(
    "change",
    [
        "bad-basis",
        "bad-unit",
        "missing",
        "duplicate",
        "too-expensive",
        "off-by-one",
        "bad-gap",
        "wrong-cost",
        "wrong-tie",
    ],
)
def test_budget_comparison_refuses_wrong_model_rows(change: str) -> None:
    answer = _answer()
    if change == "bad-basis":
        answer["basis_sha256"] = "sha256:" + "2" * 64
    elif change == "bad-unit":
        answer["cost_unit"] = "another-currency"
    elif change == "missing":
        answer["rows"].pop()
    elif change == "duplicate":
        answer["rows"].append(answer["rows"][0])
    elif change == "too-expensive":
        answer["rows"][2]["choice"] = {
            "option_id": "early",
            "reach": 61,
            "cost": "6.125",
            "shortfall": 0,
        }
    elif change == "off-by-one":
        answer["rows"][2]["choice"]["reach"] += 1
    elif change == "wrong-cost":
        answer["rows"][2]["choice"]["cost"] = "2.4"
    elif change == "wrong-tie":
        answer["rows"][1]["choice"]["option_id"] = "same"
    else:
        answer["rows"][2]["choice"]["shortfall"] = 0
    assert not context_budget_answer_matches(
        read_context_budget_answer(json.dumps(answer)), _derive(_TABLE)
    )


def test_budget_response_rejects_conflicting_duplicate_json_and_prose() -> None:
    raw = json.dumps(_answer(), separators=(",", ":"))
    assert read_context_budget_answer(raw)
    with pytest.raises(ValueError, match="Malformed"):
        read_context_budget_answer(raw.replace('"reach":61', '"reach":18,"reach":61'))
    with pytest.raises(ValueError, match="extra_forbidden"):
        read_context_budget_answer(raw[:-1] + ',"explanation":"Every option should be enacted."}')
