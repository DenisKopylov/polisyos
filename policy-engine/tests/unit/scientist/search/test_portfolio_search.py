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
        )
    ).run(_sweep_evaluator)

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == (reason,)
    assert report.searched_combinations == 2
    assert report.total_evaluations == 2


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


def test_legacy_portfolio_report_construction_has_unknown_open_coverage() -> None:
    report = PortfolioSweepReport(total_evaluations=0, best_result=None, all_results=())

    assert report.coverage == "open_selected_space"
    assert report.coverage_reasons == ("coverage_not_recorded",)
