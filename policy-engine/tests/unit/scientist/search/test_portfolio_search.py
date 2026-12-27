from __future__ import annotations

from typing import Any

import pytest

from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.loading.portfolio import PolicyPortfolio
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    ObjectiveValue,
    OptimizationDirection,
)
from polisyos.scientist.methods.search.portfolio import (
    PortfolioCombination,
    PortfolioEvaluationResult,
    PortfolioSearchMode,
    PortfolioSearchSpace,
    PortfolioSearchUnsupportedError,
    PortfolioSweep,
    PortfolioSweepConfig,
    PortfolioSweepReport,
    _PortfolioEnumerationLimitExceeded,
)
from polisyos.scientist.methods.search.stopping import MaxIterations


class _NoopObjective:
    @property
    def name(self) -> str:
        return "noop"

    @property
    def direction(self) -> OptimizationDirection:
        return OptimizationDirection.MINIMIZE

    def evaluate(self, results: dict[str, Any]) -> ObjectiveValue:
        return ObjectiveValue(
            name="noop",
            raw_value=float(results.get("v", 0.0)),
            direction=self.direction,
        )


class _NoopGenerator:
    def generate(self, history, current_best, context):
        del history, current_best, context
        return {"semantic": {"interventions": []}}


class _FakePortfolioMetrics:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def record_portfolio_search(
        self,
        *,
        portfolio_id: str,
        combinations_evaluated: int,
        best_objective: float | None,
    ) -> None:
        self.calls.append(
            {
                "portfolio_id": portfolio_id,
                "combinations_evaluated": combinations_evaluated,
                "best_objective": best_objective,
            }
        )


def _portfolio() -> PolicyPortfolio:
    return PolicyPortfolio(
        portfolio_id="portfolio_a",
        policies=[
            PolicySpec(policy_id="a"),
            PolicySpec(policy_id="b"),
            PolicySpec(policy_id="c"),
        ],
        required_policies=["a"],
        excluded_pairs=[("b", "c")],
        max_active_policies=2,
    )


def test_portfolio_search_space_filters_constraints() -> None:
    space = PortfolioSearchSpace(_portfolio(), enumeration_limit=20)
    combos = space.enumerate_combinations()
    keys = {combo.combination_key for combo in combos}
    assert "a" in keys
    assert "a|b" in keys
    assert "a|c" in keys
    assert "a|b|c" not in keys


@pytest.mark.parametrize("mutation", ["policy_roster", "required_policies", "excluded_pairs"])
def test_search_space_refuses_in_place_portfolio_changes(mutation: str) -> None:
    portfolio = _portfolio()
    space = PortfolioSearchSpace(portfolio, enumeration_limit=20)
    assert space.unsupported_reasons == ()

    if mutation == "policy_roster":
        portfolio.policies.append(PolicySpec(policy_id="d"))
    elif mutation == "required_policies":
        portfolio.required_policies[:] = ["b"]
    else:
        portfolio.excluded_pairs.append(("a", "b"))

    assert space.unsupported_reasons == ("portfolio_definition_changed",)
    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        space.enumerate_combinations()
    assert exc_info.value.reasons == ("portfolio_definition_changed",)


def test_search_distinguishes_an_unestablished_roster_from_empty_selection() -> None:
    absent_roster = PolicyPortfolio(portfolio_id="absent_roster")
    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        PortfolioSearchSpace(absent_roster).enumerate_combinations()
    assert exc_info.value.reasons == ("portfolio_roster_not_established",)

    resolved_roster = PolicyPortfolio(
        portfolio_id="resolved_roster",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )
    combinations = PortfolioSearchSpace(resolved_roster).enumerate_combinations()
    assert frozenset() in {combo.active_policy_ids for combo in combinations}


def test_portfolio_greedy_search_starts_from_the_empty_mandatory_set() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="greedy_baseline",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )

    assert portfolio.total_benefit({"a": 2.0, "b": 5.0}, active_policy_ids=set()) == 0.0
    combinations = PortfolioSearchSpace(portfolio).greedy_combinations(
        base_benefits={"a": 2.0, "b": 5.0},
        max_combinations=2,
    )

    assert combinations[0].active_policy_ids == frozenset()
    assert combinations[1].active_policy_ids == frozenset({"b"})


def test_portfolio_greedy_search_refuses_an_infeasible_initial_required_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = PortfolioSearchSpace(_portfolio())
    monkeypatch.setattr(space, "_is_valid", lambda _active: False)

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        space.greedy_combinations(base_benefits={"a": 1.0, "b": 2.0, "c": 3.0}, max_combinations=3)
    assert exc_info.value.reasons == ("portfolio_required_set_not_feasible",)


@pytest.mark.parametrize(
    ("base_benefits", "reason"),
    [
        ({"a": 1.0, "b": 2.0}, "portfolio_benefit_basis_incomplete"),
        (
            {"a": 1.0, "b": 2.0, "c": 3.0, "foreign": 4.0},
            "portfolio_benefit_basis_foreign",
        ),
    ],
)
def test_portfolio_greedy_search_requires_a_complete_local_benefit_basis(
    base_benefits: dict[str, float], reason: str
) -> None:
    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        PortfolioSearchSpace(_portfolio()).greedy_combinations(
            base_benefits=base_benefits,
            max_combinations=3,
        )

    assert exc_info.value.reasons == (reason,)


@pytest.mark.parametrize(
    "benefit",
    [
        pytest.param(True, id="boolean"),
        pytest.param("1.0", id="numeric-string"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="infinity"),
        pytest.param(10**1000, id="unrepresentable-integer"),
    ],
)
def test_portfolio_greedy_search_refuses_invalid_benefit_values(benefit: object) -> None:
    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        PortfolioSearchSpace(_portfolio()).greedy_combinations(
            base_benefits={"a": benefit, "b": 2.0, "c": 3.0},
            max_combinations=3,
        )

    assert exc_info.value.reasons == ("portfolio_benefit_values_invalid",)


def test_removing_a_foreign_benefit_restores_greedy_search() -> None:
    base_benefits = {"a": 1.0, "b": 2.0, "c": 3.0, "foreign": 4.0}
    search_space = PortfolioSearchSpace(_portfolio())

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        search_space.greedy_combinations(base_benefits=base_benefits, max_combinations=2)
    assert exc_info.value.reasons == ("portfolio_benefit_basis_foreign",)

    del base_benefits["foreign"]
    assert search_space.greedy_combinations(base_benefits=base_benefits, max_combinations=2)


def test_combination_key_binds_parameter_overrides_without_becoming_an_evaluation_key() -> None:
    first = PortfolioCombination(
        active_policy_ids=frozenset({"a", "b"}),
        parameter_overrides={"b": {"rate": "0.2"}, "a": {"amount": 3}},
    )
    same = PortfolioCombination(
        active_policy_ids=frozenset({"b", "a"}),
        parameter_overrides={"a": {"amount": 3}, "b": {"rate": "0.2"}},
    )
    changed = PortfolioCombination(
        active_policy_ids=frozenset({"a", "b"}),
        parameter_overrides={"a": {"amount": 3}, "b": {"rate": "0.3"}},
    )

    assert first.combination_key == same.combination_key
    assert first.combination_key != changed.combination_key
    assert first.combination_key.startswith("a|b#sha256:")


def test_portfolio_search_space_enumeration_limit() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="large",
        policies=[PolicySpec(policy_id=f"p{i}") for i in range(5)],
    )
    space = PortfolioSearchSpace(portfolio, enumeration_limit=10)
    with pytest.raises(_PortfolioEnumerationLimitExceeded, match="exceeded enumeration limit"):
        _ = space.enumerate_combinations()


def test_sampling_propagates_unrelated_enumeration_worded_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space = PortfolioSearchSpace(_portfolio(), enumeration_limit=20)

    def fail(_active: set[str]) -> bool:
        raise ValueError("unrelated input exceeded enumeration limit wording")

    monkeypatch.setattr(space, "_is_valid", fail)
    with pytest.raises(ValueError, match="unrelated input"):
        space.sample_combinations(1)


def test_search_controller_portfolio_mode() -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
    )

    portfolio = _portfolio()

    def evaluator(combination: PortfolioCombination, context: dict[str, Any]) -> dict[str, Any]:
        del context
        # Prefer larger valid combinations for this synthetic test.
        return {
            "objective_value": float(len(combination.active_policy_ids)),
            "n_active": len(combination.active_policy_ids),
        }

    results = controller.run_portfolio_search(
        portfolio=portfolio,
        evaluator=evaluator,
        mode=PortfolioSearchMode.ENUMERATE.value,
        max_evaluations=10,
    )

    assert results
    assert results[0].objective_value >= results[-1].objective_value
    assert len(results[0].combination.active_policy_ids) == 2


@pytest.mark.parametrize(
    ("portfolio_kwargs", "reason"),
    [
        ({"total_budget_constraint": 0.0}, "portfolio_cost_evidence_missing"),
        (
            {"policy_refs": ["sha256:" + "a" * 64]},
            "portfolio_policy_references_unresolved",
        ),
    ],
)
def test_legacy_controller_refuses_unsupported_portfolios(
    portfolio_kwargs: dict[str, object], reason: str
) -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
    )
    portfolio = PolicyPortfolio(
        portfolio_id="legacy_unsupported_portfolio",
        policies=[PolicySpec(policy_id="a")],
        **portfolio_kwargs,
    )
    calls: list[PortfolioCombination] = []

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        controller.run_portfolio_search(
            portfolio=portfolio,
            evaluator=lambda combination, context: calls.append(combination),
            mode=PortfolioSearchMode.ENUMERATE.value,
        )

    assert exc_info.value.reasons == (reason,)
    assert calls == []


def test_search_controller_portfolio_falls_back_to_sampling_on_cap() -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
    )
    large_portfolio = PolicyPortfolio(
        portfolio_id="large_portfolio",
        policies=[PolicySpec(policy_id=f"p{i}") for i in range(16)],
    )

    results = controller.run_portfolio_search(
        portfolio=large_portfolio,
        evaluator=lambda combo, context: float(len(combo.active_policy_ids)),
        mode=PortfolioSearchMode.ENUMERATE.value,
        max_evaluations=25,
    )

    assert results
    assert len(results) <= 25


def test_search_controller_portfolio_search_accepts_injected_metrics(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "polisyos.scientist.methods.search.controller._default_metrics",
        lambda: (_ for _ in ()).throw(AssertionError("global metrics should not be used")),
    )
    metrics = _FakePortfolioMetrics()
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
        metrics=metrics,
    )

    controller.run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=lambda combo, context: float(len(combo.active_policy_ids)),
        mode=PortfolioSearchMode.ENUMERATE.value,
        max_evaluations=10,
    )

    assert metrics.calls == [
        {
            "portfolio_id": "portfolio_a",
            "combinations_evaluated": 3,
            "best_objective": 2.0,
        }
    ]


def test_portfolio_search_does_not_infer_missing_or_malformed_score_as_zero() -> None:
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_NoopObjective()]),
        ),
        candidate_generator=_NoopGenerator(),
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"v": 0.0},
            "feedback": {"verdict": "APPROVE"},
        },
    )

    zero_results = controller.run_portfolio_search(
        portfolio=_portfolio(),
        evaluator=lambda combination, context: {"objective_value": 0.0},
        mode=PortfolioSearchMode.ENUMERATE.value,
    )
    assert zero_results
    assert all(result.objective_value == 0.0 for result in zero_results)

    with pytest.raises(ValueError, match="omitted objective_value"):
        controller.run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=lambda combination, context: {"metrics_only": 1.0},
            mode=PortfolioSearchMode.ENUMERATE.value,
        )

    for malformed in (True, None, "not-a-number", float("inf")):
        with pytest.raises(ValueError, match="finite number"):
            controller.run_portfolio_search(
                portfolio=_portfolio(),
                evaluator=lambda combination, context, value=malformed: {"objective_value": value},
                mode=PortfolioSearchMode.ENUMERATE.value,
            )

    for malformed in (True, None, float("nan")):
        with pytest.raises(ValueError, match="finite number"):
            controller.run_portfolio_search(
                portfolio=_portfolio(),
                evaluator=lambda combination, context, value=malformed: value,
            )

    with pytest.raises(ValueError, match="combination mismatch"):
        controller.run_portfolio_search(
            portfolio=_portfolio(),
            evaluator=lambda combination, context: PortfolioEvaluationResult(
                combination=PortfolioCombination(frozenset({"outside"})), objective_value=99.0
            ),
        )

    with pytest.raises(ValueError, match="positive integer"):
        controller.run_portfolio_search(
            portfolio=_portfolio(), evaluator=lambda combination, context: 1.0, max_evaluations=0
        )


def test_sweep_cannot_rank_another_policy_or_relabel_a_grid_cell() -> None:
    grid = {"a.rate": [1, 2]}
    sweep = PortfolioSweep(PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid=grid))

    def mutate(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        params = combination.parameter_overrides["a"]
        assert isinstance(params, dict)
        params["rate"] = True  # Compares equal to 1 under ordinary mapping equality.
        return _sweep_evaluator(combination)

    with pytest.raises(ValueError, match="combination mismatch"):
        sweep.run(mutate)
    with pytest.raises(ValueError, match="combination mismatch"):
        sweep.run(lambda _: _sweep_evaluator(PortfolioCombination(frozenset({"foreign"}))))
    assert grid == {"a.rate": [1, 2]}
    report = sweep.run(_sweep_evaluator)
    assert report.coverage == "complete_selected_space"
    assert len({row.combination.combination_key for row in report.all_results}) == 6


@pytest.mark.parametrize("name", ["a", "a.", ".rate", "z.rate"])
def test_sweep_does_not_count_dropped_parameter_axes_as_complete(name: str) -> None:
    config = PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid={name: [0, 1]})
    with pytest.raises(ValueError, match="parameter grid"):
        PortfolioSweep(config).run(_sweep_evaluator)


def _sweep_evaluator(combination: PortfolioCombination) -> PortfolioEvaluationResult:
    return PortfolioEvaluationResult(
        combination=combination,
        objective_value=float(len(combination.active_policy_ids)),
    )


def test_sweep_retains_independent_grid_cells_after_caller_mutation() -> None:
    parameter = {"level": [1]}
    config = PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid={"a.rate": [parameter]})
    report = PortfolioSweep(config).run(_sweep_evaluator)
    first, second, _ = report.all_results
    original_key = first.combination.combination_key
    parameter["level"][0] = 3
    assert first.combination.combination_key == original_key
    assert first.combination.parameter_overrides["a"]["rate"] == {"level": [1]}
    second.combination.parameter_overrides["a"]["rate"]["level"][0] = 7
    assert first.combination.combination_key == original_key


def test_sweep_rejects_repeated_cells_and_scopes_optional_parameters() -> None:
    with pytest.raises(ValueError, match="repeats a selected cell"):
        PortfolioSweep(
            PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid={"a.rate": [1, 1]})
        ).run(_sweep_evaluator)

    observed = []

    def observe(cell: PortfolioCombination) -> PortfolioEvaluationResult:
        assert set(cell.parameter_overrides) <= cell.active_policy_ids
        observed.append(cell)
        return _sweep_evaluator(cell)

    report = PortfolioSweep(
        PortfolioSweepConfig(portfolio=_portfolio(), parameter_grid={"b.rate": [1, 2]})
    ).run(observe)
    assert report.coverage == "complete_selected_space"
    assert report.parameter_variants_per_combination is None
    assert dict(report.parameter_variant_counts) == {"a": 1, "a|b": 2, "a|c": 1}
    assert report.total_evaluations == len(observed) == 4


def test_portfolio_sweep_reports_complete_selected_space() -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=20,
            enumeration_limit=20,
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "complete_selected_space"
    assert report.coverage_reasons == ()
    assert report.searched_combinations == 3
    assert report.parameter_variants_per_combination == 1
    assert report.total_evaluations == 3


def test_portfolio_sweep_marks_combination_cap_as_open() -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=2,
            enumeration_limit=20,
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("combination_limit_exceeded",)
    assert report.searched_combinations == 2
    assert report.total_evaluations == 2


def test_portfolio_sweep_marks_enumeration_fallback_as_open() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="bounded_large",
        policies=[PolicySpec(policy_id=f"p{index}") for index in range(5)],
    )
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=portfolio,
            max_combinations=4,
            enumeration_limit=4,
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("enumeration_limit_exceeded",)
    assert report.searched_combinations == 4
    assert report.total_evaluations == 4


def test_portfolio_sweep_caps_parameter_grid_and_marks_coverage_open() -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=20,
            enumeration_limit=4,
            parameter_grid={
                "a.rate": ["0.1", "0.2", "0.3"],
                "b.rate": ["0.1", "0.2"],
            },
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("parameter_grid_limit_exceeded",)
    assert report.searched_combinations == 3
    # The capped b axis only belongs to a|b. Repeating a and a|c with
    # inactive b settings would hide the third value of a.rate.
    assert report.parameter_variants_per_combination is None
    assert dict(report.parameter_variant_counts) == {"a": 3, "a|b": 4, "a|c": 3}
    assert report.total_evaluations == 10
    assert len({row.combination.combination_key for row in report.all_results}) == 10
    for row in report.all_results:
        cell = row.combination
        assert set(cell.parameter_overrides) <= cell.active_policy_ids
    assert {
        row.combination.parameter_overrides["a"]["rate"]
        for row in report.all_results
        if row.combination.active_policy_ids == {"a"}
    } == {"0.1", "0.2", "0.3"}


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        (PortfolioSearchMode.SAMPLE, "sampling_requested"),
        (PortfolioSearchMode.GREEDY, "greedy_requested"),
    ],
)
def test_non_exhaustive_modes_keep_open_coverage(mode: PortfolioSearchMode, reason: str) -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            combination_mode=mode,
            max_combinations=2,
            enumeration_limit=20,
            base_benefits=(
                {"a": 1.0, "b": 2.0, "c": 3.0} if mode is PortfolioSearchMode.GREEDY else None
            ),
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == (reason,)
    assert report.searched_combinations == 2
    assert report.total_evaluations == 2


def test_greedy_sweep_without_a_benefit_basis_stays_open_without_evaluation() -> None:
    calls: list[PortfolioCombination] = []

    def evaluator(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        calls.append(combination)
        return _sweep_evaluator(combination)

    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            combination_mode=PortfolioSearchMode.GREEDY,
        )
    ).run(evaluator)

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_benefit_basis_incomplete",)
    assert report.searched_combinations == 0
    assert report.total_evaluations == 0
    assert report.best_result is None


def test_sweep_marks_absent_policy_roster_open_without_evaluation() -> None:
    calls: list[PortfolioCombination] = []
    report = PortfolioSweep(
        PortfolioSweepConfig(portfolio=PolicyPortfolio(portfolio_id="absent_roster"))
    ).run(lambda combination: calls.append(combination))

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_roster_not_established",)
    assert report.searched_combinations == 0
    assert report.total_evaluations == 0
    assert report.best_result is None


def test_greedy_sweep_invalid_basis_stays_open_without_evaluation() -> None:
    calls: list[PortfolioCombination] = []
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            combination_mode=PortfolioSearchMode.GREEDY,
            base_benefits={"a": True, "b": 2.0, "c": 3.0},
        )
    ).run(lambda combination: calls.append(combination))

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_benefit_values_invalid",)
    assert report.total_evaluations == 0
    assert report.best_result is None


def test_greedy_refuses_overflow_even_if_only_the_required_set_fits() -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="all_required",
        policies=[PolicySpec(policy_id=name) for name in ("a", "b")],
        required_policies=["a", "b"],
    )
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=portfolio,
            combination_mode=PortfolioSearchMode.GREEDY,
            max_combinations=1,
            base_benefits={"a": 1e308, "b": 1e308},
        )
    ).run(lambda _: pytest.fail("nonfinite required baseline was evaluated"))
    assert report.coverage_reasons == ("portfolio_benefit_total_nonfinite",)
    assert report.best_result is None and report.total_evaluations == 0


def test_greedy_sweep_nonfinite_total_stays_open_without_evaluation() -> None:
    calls: list[PortfolioCombination] = []
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            combination_mode=PortfolioSearchMode.GREEDY,
            base_benefits={"a": 1e308, "b": 1e308, "c": 3.0},
        )
    ).run(lambda combination: calls.append(combination))

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("portfolio_benefit_total_nonfinite",)
    assert report.total_evaluations == 0
    assert report.best_result is None


def test_sweep_refuses_portfolio_definition_mutated_by_evaluator() -> None:
    portfolio = _portfolio()
    sweep = PortfolioSweep(PortfolioSweepConfig(portfolio=portfolio))
    changed = False

    def mutate(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        nonlocal changed
        if not changed:
            portfolio.excluded_pairs.append(("a", "b"))
            changed = True
        return _sweep_evaluator(combination)

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        sweep.run(mutate)
    assert exc_info.value.reasons == ("portfolio_definition_changed",)


def test_empty_parameter_grid_has_no_complete_coverage_claim() -> None:
    report = PortfolioSweep(
        PortfolioSweepConfig(
            portfolio=_portfolio(),
            max_combinations=20,
            enumeration_limit=20,
            parameter_grid={"a.rate": []},
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("parameter_grid_empty",)
    assert report.searched_combinations == 3
    assert report.parameter_variants_per_combination == 0
    assert report.total_evaluations == 0


@pytest.mark.parametrize(
    ("portfolio_kwargs", "reason"),
    [
        ({"total_budget_constraint": 0.0}, "portfolio_cost_evidence_missing"),
        (
            {"policy_refs": ["sha256:" + "a" * 64]},
            "portfolio_policy_references_unresolved",
        ),
    ],
)
def test_portfolio_sweep_keeps_unverifiable_constraints_open_without_evaluation(
    portfolio_kwargs: dict[str, object], reason: str
) -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="unsupported_portfolio",
        policies=[PolicySpec(policy_id="a")],
        **portfolio_kwargs,
    )
    calls: list[PortfolioCombination] = []

    def evaluator(combination: PortfolioCombination) -> PortfolioEvaluationResult:
        calls.append(combination)
        return PortfolioEvaluationResult(combination=combination, objective_value=1.0)

    report = PortfolioSweep(PortfolioSweepConfig(portfolio=portfolio)).run(evaluator)

    assert calls == []
    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == (reason,)
    assert report.searched_combinations == 0
    assert report.total_evaluations == 0
    assert report.best_result is None
    assert report.all_results == ()


@pytest.mark.parametrize(
    ("portfolio_kwargs", "reason"),
    [
        ({"total_budget_constraint": 0.0}, "portfolio_cost_evidence_missing"),
        (
            {"policy_refs": ["sha256:" + "a" * 64]},
            "portfolio_policy_references_unresolved",
        ),
    ],
)
@pytest.mark.parametrize(
    "method_name", ["enumerate_combinations", "sample_combinations", "greedy_combinations"]
)
def test_direct_portfolio_search_refuses_unresolved_budget_or_policy_references(
    portfolio_kwargs: dict[str, object], reason: str, method_name: str
) -> None:
    portfolio = PolicyPortfolio(
        portfolio_id="unsupported_portfolio",
        policies=[PolicySpec(policy_id="a")],
        **portfolio_kwargs,
    )
    method = getattr(PortfolioSearchSpace(portfolio), method_name)
    args: tuple[object, ...] = ()
    kwargs: dict[str, object] = {}
    if method_name == "sample_combinations":
        args = (1,)
    elif method_name == "greedy_combinations":
        kwargs = {"base_benefits": {}, "max_combinations": 1}

    with pytest.raises(PortfolioSearchUnsupportedError) as exc_info:
        method(*args, **kwargs)
    assert exc_info.value.reasons == (reason,)


def test_legacy_portfolio_report_construction_has_unknown_open_coverage() -> None:
    report = PortfolioSweepReport(total_evaluations=0, best_result=None, all_results=())

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("coverage_not_recorded",)
