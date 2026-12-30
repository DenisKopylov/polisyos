"""Reconcile model choices against an independently reopened finite evidence table."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.serialization import decode_json_object
from polisyos.core.llm import (
    ContextBudgetAnswer,
    ContextBudgetChoice,
    ContextBudgetLimit,
    ContextBudgetOption,
    ContextDecisionUnit,
)

_CitationID = Annotated[str, Field(pattern=r"^span-[1-9][0-9]?$")]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ContextBudgetComparisonSelection(_Contract):
    """Select a source span and the complete option and budget census for the task."""

    basis_citation_id: _CitationID
    option_ids: tuple[str, ...] = Field(min_length=1)
    budget_ids: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> ContextBudgetComparisonSelection:
        if any(len(set(ids)) != len(ids) for ids in (self.option_ids, self.budget_ids)):
            raise ValueError("context_budget_comparison_duplicate_selection")
        return self


class _Evidence(_Contract):
    schema_version: Literal["policyos.context_budget_evidence.v1"]
    case_id: str
    case_edition: str
    outcome_unit: ContextDecisionUnit
    cost_unit: ContextDecisionUnit
    denominator: int = Field(gt=0)
    target: int = Field(ge=0)
    options: tuple[ContextBudgetOption, ...] = Field(min_length=1)
    budgets: tuple[ContextBudgetLimit, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_counts(self) -> _Evidence:
        if self.target > self.denominator or any(
            option.reach > self.denominator for option in self.options
        ):
            raise ValueError("context_budget_comparison_impossible_count")
        return self


class ContextBudgetComparisonRow(ContextBudgetLimit):
    """One recomputed comparison row with the exact limit used."""

    choice: ContextBudgetChoice | None


class ContextBudgetComparison(_Contract):
    """Recomputed finite choices conditional on one selected table and its units."""

    scope: Literal["selected_finite_menu"] = "selected_finite_menu"
    case_id: str
    case_edition: str
    basis_sha256: str
    basis_citation_id: _CitationID
    outcome_unit: ContextDecisionUnit
    cost_unit: ContextDecisionUnit
    denominator: int = Field(gt=0)
    target: int = Field(ge=0)
    rows: tuple[ContextBudgetComparisonRow, ...]


def _rank(
    option: ContextBudgetOption, target: int
) -> tuple[bool, Decimal | int, int | Decimal, str]:
    cost = Decimal(option.cost)
    negative_reach = -option.reach
    if option.reach >= target:
        return False, cost, negative_reach, option.option_id
    return True, negative_reach, cost, option.option_id


def _affordable_choices(evidence: _Evidence) -> dict[str, ContextBudgetChoice | None]:
    """Sweep spending limits once while retaining the best eligible option."""
    ordered_options = iter(
        sorted(((Decimal(row.cost), row) for row in evidence.options), key=lambda row: row[0])
    )
    selected: dict[str, ContextBudgetChoice | None] = {}
    next_option = next(ordered_options, None)
    best_rank = None
    best = None
    for limit in sorted(evidence.budgets, key=lambda row: Decimal(row.budget)):
        budget = Decimal(limit.budget)
        while next_option is not None and next_option[0] <= budget:
            _, option = next_option
            rank = _rank(option, evidence.target)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best = ContextBudgetChoice(
                    option_id=option.option_id,
                    reach=option.reach,
                    cost=option.cost,
                    shortfall=max(0, evidence.target - option.reach),
                )
            next_option = next(ordered_options, None)
        selected[limit.budget_id] = best
    return selected


def recompute_context_budget_comparison(
    *,
    specification: ContextBudgetComparisonSelection,
    exact_quote: str,
    basis_sha256: str,
    case_id: str,
    case_edition: str,
) -> ContextBudgetComparison:
    """Check the admitted table and derive its conditional finite comparison.

    The scope of the calculation is the named, complete menu for this task.
    The evidence about each option's reach and cost comes from the selected
    input table. The comparison confers no causal or institutional authority.
    """
    try:
        decode_json_object(exact_quote, source=specification.basis_citation_id, kind="budget table")
        evidence = _Evidence.model_validate_json(exact_quote)
    except RecursionError as exc:
        raise ValueError("context_budget_comparison_source_invalid") from exc
    if (evidence.case_id, evidence.case_edition) != (case_id, case_edition):
        raise ValueError("context_budget_comparison_source_version_mismatch")
    options = tuple(row.option_id for row in evidence.options)
    limits = {row.budget_id: row for row in evidence.budgets}
    if (
        len(set(options)) != len(options)
        or set(options) != set(specification.option_ids)
        or len(limits) != len(evidence.budgets)
        or limits.keys() != set(specification.budget_ids)
    ):
        raise ValueError("context_budget_comparison_source_census_mismatch")
    choices = _affordable_choices(evidence)
    return ContextBudgetComparison(
        case_id=case_id,
        case_edition=case_edition,
        basis_sha256=basis_sha256,
        basis_citation_id=specification.basis_citation_id,
        outcome_unit=evidence.outcome_unit,
        cost_unit=evidence.cost_unit,
        denominator=evidence.denominator,
        target=evidence.target,
        rows=tuple(
            ContextBudgetComparisonRow(
                budget_id=budget_id, budget=limits[budget_id].budget, choice=choices[budget_id]
            )
            for budget_id in specification.budget_ids
        ),
    )


def context_budget_answer_matches(
    proposed: ContextBudgetAnswer, expected: ContextBudgetComparison
) -> bool:
    """Match every distinct decision to the recomputed basis, units and choice."""
    if (
        proposed.basis_sha256 != expected.basis_sha256
        or proposed.outcome_unit != expected.outcome_unit
        or proposed.cost_unit != expected.cost_unit
    ):
        return False
    indexed = {row.budget_id: row.choice for row in proposed.rows}
    if len(indexed) != len(proposed.rows) or indexed.keys() != {
        row.budget_id for row in expected.rows
    }:
        return False
    for row in expected.rows:
        choice = indexed[row.budget_id]
        if choice is None or row.choice is None:
            if choice is not row.choice:
                return False
        elif (
            choice.option_id != row.choice.option_id
            or choice.reach != row.choice.reach
            or Decimal(choice.cost) != Decimal(row.choice.cost)
            or choice.shortfall != row.choice.shortfall
        ):
            return False
    return True
