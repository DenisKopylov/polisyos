"""Public search portfolio module API."""

from __future__ import annotations

import itertools
import math
import random
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from polisyos.core import canon
from polisyos.ir.loading.portfolio import PolicyPortfolio, PortfolioBenefitValidationError


class PortfolioSearchMode(str, Enum):
    """Portfolio search mode public type."""

    ENUMERATE = "enumerate"
    SAMPLE = "sample"
    GREEDY = "greedy"


PortfolioCoverageReason = Literal[
    "sampling_requested",
    "greedy_requested",
    "enumeration_limit_exceeded",
    "combination_limit_exceeded",
    "parameter_grid_empty",
    "parameter_grid_limit_exceeded",
    "portfolio_cost_evidence_missing",
    "portfolio_policy_references_unresolved",
    "portfolio_roster_not_established",
    "portfolio_required_set_not_feasible",
    "portfolio_definition_changed",
    "portfolio_benefit_basis_incomplete",
    "portfolio_benefit_basis_foreign",
    "portfolio_benefit_values_invalid",
    "portfolio_benefit_total_nonfinite",
    "coverage_not_recorded",
]


class PortfolioSearchUnsupportedError(ValueError):
    """Refuse a portfolio search whose inputs cannot support its result."""

    def __init__(self, reasons: tuple[PortfolioCoverageReason, ...]) -> None:
        if not reasons:
            raise ValueError("portfolio search refusal requires a reason")
        self.reasons = reasons
        super().__init__("portfolio search unsupported: " + ", ".join(reasons))


class _PortfolioEnumerationLimitExceeded(ValueError):
    """The number of combinations inspected exceeded the configured limit."""


@dataclass(frozen=True)
class PortfolioCombination:
    """Portfolio combination public type."""

    active_policy_ids: frozenset[str]
    parameter_overrides: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def combination_key(self) -> str:
        """Return a stable descriptor key; evaluations need a separate basis key."""
        policy_key = "|".join(sorted(self.active_policy_ids))
        if not self.parameter_overrides:
            return policy_key
        overrides = {
            policy_id: {parameter_id: value for parameter_id, value in sorted(parameters.items())}
            for policy_id, parameters in sorted(self.parameter_overrides.items())
        }
        payload = {
            "active_policy_ids": sorted(self.active_policy_ids),
            "parameter_overrides": overrides,
        }
        digest = canon.content_hash(
            canon.to_canonical_bytes(payload, canon.CanonSpec(forbid_floats=False)),
            prefix=True,
        )
        return f"{policy_key}#{digest}"


@dataclass(frozen=True)
class PortfolioEvaluationResult:
    """Portfolio evaluation result data model."""

    combination: PortfolioCombination
    objective_value: float
    metrics: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.objective_value, bool):
            raise ValueError("portfolio objective_value must be a finite number")
        try:
            value = float(self.objective_value)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError("portfolio objective_value must be a finite number") from exc
        if not math.isfinite(value):
            raise ValueError("portfolio objective_value must be a finite number")
        object.__setattr__(self, "objective_value", value)


def _evaluate_combination(
    selected: PortfolioCombination,
    evaluator: Callable[[PortfolioCombination], PortfolioEvaluationResult],
) -> PortfolioEvaluationResult:
    """Keep an evaluator's mutable grid view separate from the selected candidate."""
    result = evaluator(deepcopy(selected))
    if (
        not isinstance(result, PortfolioEvaluationResult)
        or not isinstance(result.combination, PortfolioCombination)
        or result.combination.active_policy_ids != selected.active_policy_ids
        or result.combination.combination_key != selected.combination_key
    ):
        raise ValueError("portfolio evaluator combination mismatch")
    return PortfolioEvaluationResult(
        combination=selected,
        objective_value=result.objective_value,
        metrics=result.metrics,
    )


@dataclass(frozen=True)
class PortfolioSweepConfig:
    """Portfolio sweep config data model."""

    portfolio: PolicyPortfolio
    combination_mode: PortfolioSearchMode = PortfolioSearchMode.ENUMERATE
    max_combinations: int = 100
    enumeration_limit: int = 10_000
    parameter_grid: Mapping[str, list[Any]] | None = None
    base_benefits: Mapping[str, float] | None = None

    def __post_init__(self) -> None:
        if type(self.max_combinations) is not int or self.max_combinations < 1:
            raise ValueError("portfolio max_combinations must be a positive integer")
        if type(self.enumeration_limit) is not int or self.enumeration_limit < 1:
            raise ValueError("portfolio enumeration_limit must be a positive integer")


@dataclass(frozen=True)
class PortfolioSweepReport:
    """Portfolio sweep result with explicit coverage of its selected finite space."""

    total_evaluations: int
    best_result: PortfolioEvaluationResult | None
    all_results: tuple[PortfolioEvaluationResult, ...]
    coverage: Literal["complete_selected_space", "open_selected_space"] = "open_selected_space"
    coverage_reasons: tuple[PortfolioCoverageReason, ...] = ("coverage_not_recorded",)
    searched_combinations: int = 0
    # An optional policy can introduce extra axes only when it is active.
    # A single factor is undefined if selected combinations differ in size.
    parameter_variants_per_combination: int | None = 0
    parameter_variant_counts: tuple[tuple[str, int], ...] = ()


class PortfolioSearchSpace:
    """Combinatorial search space over policy activation choices."""

    def __init__(
        self,
        portfolio: PolicyPortfolio,
        *,
        enumeration_limit: int = 10_000,
    ) -> None:
        self.portfolio = portfolio
        self.enumeration_limit = max(1, int(enumeration_limit))
        self._portfolio_state = deepcopy(portfolio.model_dump(mode="python"))
        self._all_ids = list(portfolio.policy_ids)
        self._required = set(portfolio.required_policies)
        self._excluded = {frozenset(pair) for pair in portfolio.excluded_pairs}
        self._optional = [
            policy_id for policy_id in self._all_ids if policy_id not in self._required
        ]

    @property
    def unsupported_reasons(self) -> tuple[PortfolioCoverageReason, ...]:
        """Return limitations that prevent an evidence-backed portfolio search."""
        if self._definition_changed():
            return ("portfolio_definition_changed",)
        reasons: list[PortfolioCoverageReason] = []
        if not self._all_ids and not self.portfolio.policy_refs:
            reasons.append("portfolio_roster_not_established")
        if self.portfolio.total_budget_constraint is not None:
            reasons.append("portfolio_cost_evidence_missing")
        if self.portfolio.policy_refs:
            reasons.append("portfolio_policy_references_unresolved")
        required_is_valid = (
            self._required <= set(self._all_ids)
            and (
                self.portfolio.max_active_policies is None
                or len(self._required) <= self.portfolio.max_active_policies
            )
            and not any(pair <= self._required for pair in self._excluded)
        )
        if not self.portfolio.policy_refs and not required_is_valid:
            reasons.append("portfolio_required_set_not_feasible")
        return tuple(reasons)

    def _definition_changed(self) -> bool:
        return self.portfolio.model_dump(mode="python") != self._portfolio_state

    def _benefit_basis_reasons(
        self, base_benefits: Mapping[str, float]
    ) -> tuple[PortfolioCoverageReason, ...]:
        policy_ids = set(self._all_ids)
        reasons: list[PortfolioCoverageReason] = []
        if set(base_benefits) - policy_ids:
            reasons.append("portfolio_benefit_basis_foreign")
        if policy_ids - set(base_benefits):
            reasons.append("portfolio_benefit_basis_incomplete")
        if not reasons:
            try:
                self.portfolio.normalize_benefit_basis(base_benefits)
            except PortfolioBenefitValidationError as exc:
                reasons.append(exc.reason)
        return tuple(reasons)

    def _require_searchable(self) -> None:
        reasons = self.unsupported_reasons
        if reasons:
            raise PortfolioSearchUnsupportedError(reasons)

    def enumerate_combinations(self) -> list[PortfolioCombination]:
        self._require_searchable()
        max_optional = len(self._optional)
        if self.portfolio.max_active_policies is not None:
            max_optional = min(
                max_optional,
                self.portfolio.max_active_policies - len(self._required),
            )

        combinations: list[PortfolioCombination] = []
        inspected = 0
        for cardinality in range(max_optional + 1):
            for subset in itertools.combinations(self._optional, cardinality):
                if inspected >= self.enumeration_limit:
                    raise _PortfolioEnumerationLimitExceeded(
                        "portfolio combination count exceeded enumeration limit; "
                        "switch to sample mode or increase limit"
                    )
                inspected += 1
                active = self._required | set(subset)
                if not self._is_valid(active):
                    continue
                combinations.append(PortfolioCombination(active_policy_ids=frozenset(active)))
        self._require_searchable()
        return combinations

    def sample_combinations(
        self,
        n: int,
        *,
        rng_seed: int = 42,
    ) -> list[PortfolioCombination]:
        self._require_searchable()
        n = max(1, int(n))
        rng = random.Random(rng_seed)

        if len(self._optional) <= 15:
            try:
                all_combinations = self.enumerate_combinations()
            except _PortfolioEnumerationLimitExceeded:
                pass
            else:
                if len(all_combinations) <= n:
                    self._require_searchable()
                    return all_combinations
                rng.shuffle(all_combinations)
                self._require_searchable()
                return all_combinations[:n]

        sampled: dict[str, PortfolioCombination] = {}
        attempts = 0
        max_attempts = max(n * 50, 100)

        while len(sampled) < n and attempts < max_attempts:
            attempts += 1
            active = set(self._required)
            for policy_id in self._optional:
                if rng.random() < 0.5:
                    active.add(policy_id)
            if not self._is_valid(active):
                continue
            combination = PortfolioCombination(active_policy_ids=frozenset(active))
            sampled[combination.combination_key] = combination

        self._require_searchable()
        return list(sampled.values())

    def greedy_combinations(
        self,
        *,
        base_benefits: Mapping[str, float],
        max_combinations: int,
    ) -> list[PortfolioCombination]:
        self._require_searchable()
        benefit_basis = dict(base_benefits)
        benefit_reasons = self._benefit_basis_reasons(benefit_basis)
        if benefit_reasons:
            raise PortfolioSearchUnsupportedError(benefit_reasons)
        max_combinations = max(1, int(max_combinations))
        active = set(self._required)
        if not self._is_valid(active):
            raise PortfolioSearchUnsupportedError(("portfolio_required_set_not_feasible",))

        def score(active_ids: set[str]) -> float:
            try:
                return self.portfolio.total_benefit(benefit_basis, active_policy_ids=active_ids)
            except PortfolioBenefitValidationError as exc:
                self._require_searchable()
                raise PortfolioSearchUnsupportedError((exc.reason,)) from exc

        # Even a required-only portfolio or a one-cell budget must pass scoring.
        score(active)
        yielded: list[PortfolioCombination] = [
            PortfolioCombination(active_policy_ids=frozenset(active))
        ]

        remaining = [policy_id for policy_id in self._optional if policy_id not in active]
        while remaining and len(yielded) < max_combinations:
            best_policy: str | None = None
            best_score = float("-inf")

            for candidate in remaining:
                candidate_active = set(active)
                candidate_active.add(candidate)
                if not self._is_valid(candidate_active):
                    continue
                # The baseline is common to every extension. Comparing proposed
                # totals directly avoids overflow in subtraction.
                proposed = score(candidate_active)
                if proposed > best_score:
                    best_score = proposed
                    best_policy = candidate

            if best_policy is None:
                break
            active.add(best_policy)
            remaining.remove(best_policy)
            yielded.append(PortfolioCombination(active_policy_ids=frozenset(active)))

        self._require_searchable()
        return yielded[:max_combinations]

    def _is_valid(self, active: set[str]) -> bool:
        if not self.portfolio.is_valid_combination(active):
            return False
        for pair in self._excluded:
            if pair.issubset(active):
                return False
        return True


class PortfolioSweep:
    """Two-level sweep over portfolio combinations and optional parameter grid."""

    def __init__(self, config: PortfolioSweepConfig) -> None:
        self.config = config

    @staticmethod
    def _open_report(
        reasons: tuple[PortfolioCoverageReason, ...],
    ) -> PortfolioSweepReport:
        return PortfolioSweepReport(
            total_evaluations=0,
            best_result=None,
            all_results=(),
            coverage="open_selected_space",
            coverage_reasons=reasons,
            searched_combinations=0,
            parameter_variants_per_combination=None,
            parameter_variant_counts=(),
        )

    def run(
        self,
        evaluator: Callable[[PortfolioCombination], PortfolioEvaluationResult],
    ) -> PortfolioSweepReport:
        search_space = PortfolioSearchSpace(
            self.config.portfolio, enumeration_limit=self.config.enumeration_limit
        )
        unsupported = search_space.unsupported_reasons
        benefit_basis = (
            None if self.config.base_benefits is None else deepcopy(dict(self.config.base_benefits))
        )
        if self.config.combination_mode is PortfolioSearchMode.GREEDY:
            benefit_reasons = (
                ("portfolio_benefit_basis_incomplete",)
                if benefit_basis is None and search_space._all_ids
                else search_space._benefit_basis_reasons(benefit_basis or {})
            )
            unsupported = (*unsupported, *benefit_reasons)
        if unsupported:
            return self._open_report(unsupported)
        reasons: list[PortfolioCoverageReason] = []

        if self.config.combination_mode is PortfolioSearchMode.ENUMERATE:
            try:
                combinations = search_space.enumerate_combinations()
            except _PortfolioEnumerationLimitExceeded:
                reasons.append("enumeration_limit_exceeded")
                combinations = search_space.sample_combinations(self.config.max_combinations)
        elif self.config.combination_mode is PortfolioSearchMode.SAMPLE:
            reasons.append("sampling_requested")
            combinations = search_space.sample_combinations(self.config.max_combinations)
        else:
            reasons.append("greedy_requested")
            try:
                combinations = search_space.greedy_combinations(
                    base_benefits=benefit_basis or {},
                    max_combinations=self.config.max_combinations,
                )
            except PortfolioSearchUnsupportedError as exc:
                return self._open_report(exc.reasons)

        if len(combinations) > self.config.max_combinations:
            reasons.append("combination_limit_exceeded")
            combinations = combinations[: self.config.max_combinations]

        results: list[PortfolioEvaluationResult] = []
        grid = deepcopy(dict(self.config.parameter_grid or {}))
        for key in grid:
            policy_id, _, param_id = key.partition(".")
            if policy_id not in self.config.portfolio.policy_ids or not param_id.strip():
                raise ValueError("portfolio parameter grid requires a known policy and parameter")
        counts = []
        for combination in combinations:
            active = {
                key: domain
                for key, domain in grid.items()
                if key.partition(".")[0] in combination.active_policy_ids
            }
            expanded, complete = self._expand_grid(active, limit=self.config.enumeration_limit)
            if not complete and "parameter_grid_limit_exceeded" not in reasons:
                reasons.append("parameter_grid_limit_exceeded")
            if not expanded and "parameter_grid_empty" not in reasons:
                reasons.append("parameter_grid_empty")
            counts.append((combination.combination_key, len(expanded)))
            cells = set()
            for overrides in expanded:
                search_space._require_searchable()
                combo = PortfolioCombination(
                    active_policy_ids=combination.active_policy_ids,
                    parameter_overrides=overrides,
                )
                if combo.combination_key in cells:
                    raise ValueError("portfolio parameter grid repeats a selected cell")
                cells.add(combo.combination_key)
                results.append(_evaluate_combination(combo, evaluator))
                search_space._require_searchable()

        search_space._require_searchable()
        factors = {count for _, count in counts}
        results.sort(key=lambda item: item.objective_value, reverse=True)
        best = results[0] if results else None
        return PortfolioSweepReport(
            total_evaluations=len(results),
            best_result=best,
            all_results=tuple(results),
            coverage="open_selected_space" if reasons else "complete_selected_space",
            coverage_reasons=tuple(reasons),
            searched_combinations=len(combinations),
            parameter_variants_per_combination=(next(iter(factors)) if len(factors) == 1 else None),
            parameter_variant_counts=tuple(counts),
        )

    def _expand_grid(
        self,
        grid: Mapping[str, list[Any]],
        *,
        limit: int,
    ) -> tuple[list[dict[str, dict[str, Any]]], bool]:
        if not grid:
            return [{}], True

        keys = sorted(grid.keys())
        values = [grid[key] for key in keys]
        combination_count = math.prod(len(domain) for domain in values)
        variants: list[dict[str, dict[str, Any]]] = []
        indices = [0] * len(values)
        for _ in range(min(combination_count, limit)):
            tuple_values = tuple(
                domain[index] for domain, index in zip(values, indices, strict=True)
            )
            payload: dict[str, dict[str, Any]] = {}
            for key, value in zip(keys, tuple_values, strict=True):
                policy_id, _, param_id = key.partition(".")
                payload.setdefault(policy_id, {})[param_id] = deepcopy(value)
            variants.append(payload)
            for position in range(len(indices) - 1, -1, -1):
                indices[position] += 1
                if indices[position] < len(values[position]):
                    break
                indices[position] = 0
        return variants, combination_count <= limit


__all__ = [
    "PortfolioCombination",
    "PortfolioCoverageReason",
    "PortfolioEvaluationResult",
    "PortfolioSearchUnsupportedError",
    "PortfolioSearchMode",
    "PortfolioSearchSpace",
    "PortfolioSweep",
    "PortfolioSweepConfig",
    "PortfolioSweepReport",
]
