"""API-shape regressions for the legacy search controller."""

from __future__ import annotations

from typing import Any

import pytest

from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.loading.portfolio import PolicyPortfolio
from polisyos.scientist.methods.search.controller import (
    SearchConfig,
    SearchController,
    SearchEvaluatorPorts,
)
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    OptimizationDirection,
    RawMetricObjective,
)
from polisyos.scientist.methods.search.portfolio import PortfolioSearchUnsupportedError
from polisyos.scientist.methods.search.stopping import MaxIterations


def _candidate_cost_objective() -> RawMetricObjective:
    """Return the synthetic objective used by controller API tests."""
    return RawMetricObjective(
        "candidate_cost",
        direction=OptimizationDirection.MINIMIZE,
        expected_unit="candidate-cost-unit",
    )


class _NoopGenerator:
    def generate(self, history, current_best, context):
        del history, current_best, context
        return {"candidate_id": "generated"}


def _candidate_cost_result(_candidate: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    return {
        "simulation_results": {
            "candidate_cost": 3.0,
            "metric_units": {"candidate_cost": "candidate-cost-unit"},
        },
        "feedback": {"verdict": "APPROVE"},
    }


def test_search_controller_accepts_evaluator_ports_value_object() -> None:
    controller = SearchController(
        SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_candidate_cost_objective()]),
        ),
        candidate_generator=_NoopGenerator(),
        evaluators=SearchEvaluatorPorts(
            stage_a=lambda candidate, context: (0.0, bool(candidate) and context["ok"]),
            stage_b=_candidate_cost_result,
        ),
    )

    result = controller.run({"ok": True}, {"candidate_id": "seed"})

    assert result.best_candidate == {"candidate_id": "seed"}
    assert result.best_objective == 3.0
    assert result.stage_a_evaluations == 1
    assert result.stage_b_evaluations == 1


def test_search_controller_uses_facade_default_metrics_binding(monkeypatch) -> None:
    """Keep the historical facade global as the lifecycle metrics factory seam."""
    import polisyos.scientist.methods.search.controller as controller_module

    metrics = object()
    monkeypatch.setattr(controller_module, "_default_metrics", lambda: metrics)

    controller = SearchController(
        SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_candidate_cost_objective()]),
        ),
        candidate_generator=_NoopGenerator(),
        evaluators=SearchEvaluatorPorts(
            stage_a=lambda _candidate, _context: (0.0, True),
            stage_b=_candidate_cost_result,
        ),
    )

    assert controller._metrics is metrics


def test_portfolio_search_refusal_is_typed_recorded_and_does_not_evaluate() -> None:
    class RecordingMetrics:
        portfolio_calls: list[dict[str, Any]]
        degraded_calls: list[dict[str, Any]]

        def __init__(self) -> None:
            self.portfolio_calls = []
            self.degraded_calls = []

        def record_portfolio_search(self, **kwargs: Any) -> None:
            self.portfolio_calls.append(kwargs)

        def record_degraded_path(self, **kwargs: Any) -> None:
            self.degraded_calls.append(kwargs)

    metrics = RecordingMetrics()
    controller = SearchController(
        SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_candidate_cost_objective()]),
        ),
        candidate_generator=_NoopGenerator(),
        evaluators=SearchEvaluatorPorts(
            stage_a=lambda _candidate, _context: (0.0, True),
            stage_b=_candidate_cost_result,
        ),
        metrics=metrics,
    )
    portfolio = PolicyPortfolio(
        portfolio_id="unresolved_refs",
        policy_refs=["sha256:" + "a" * 64],
    )
    evaluator_calls = 0

    def evaluator(_combination: Any, _context: dict[str, Any]) -> float:
        nonlocal evaluator_calls
        evaluator_calls += 1
        return 1.0

    with pytest.raises(PortfolioSearchUnsupportedError) as raised:
        controller.run_portfolio_search(portfolio=portfolio, evaluator=evaluator)

    assert raised.value.reasons == ("portfolio_policy_references_unresolved",)
    assert evaluator_calls == 0
    assert metrics.portfolio_calls == [
        {
            "portfolio_id": "unresolved_refs",
            "combinations_evaluated": 0,
            "best_objective": None,
        }
    ]
    assert metrics.degraded_calls == [
        {
            "component": "scientist_search",
            "operation": "portfolio_search",
            "reason": "portfolio_policy_references_unresolved",
            "error_type": "PortfolioSearchUnsupportedError",
        }
    ]


def test_portfolio_search_discards_results_when_evaluator_changes_definition() -> None:
    class RecordingMetrics:
        def __init__(self) -> None:
            self.portfolio_calls: list[dict[str, Any]] = []
            self.degraded_calls: list[dict[str, Any]] = []

        def record_portfolio_search(self, **kwargs: Any) -> None:
            self.portfolio_calls.append(kwargs)

        def record_degraded_path(self, **kwargs: Any) -> None:
            self.degraded_calls.append(kwargs)

    metrics = RecordingMetrics()
    controller = SearchController(
        SearchConfig(
            stopping=MaxIterations(1),
            objective=CompositeObjective([_candidate_cost_objective()]),
        ),
        candidate_generator=_NoopGenerator(),
        evaluators=SearchEvaluatorPorts(
            stage_a=lambda _candidate, _context: (0.0, True),
            stage_b=_candidate_cost_result,
        ),
        metrics=metrics,
    )
    portfolio = PolicyPortfolio(
        portfolio_id="mutable_roster",
        policies=[PolicySpec(policy_id="a"), PolicySpec(policy_id="b")],
    )
    evaluator_calls = 0

    def mutate_definition(_combination: Any, _context: dict[str, Any]) -> float:
        nonlocal evaluator_calls
        evaluator_calls += 1
        portfolio.policies.append(PolicySpec(policy_id="c"))
        return 100.0

    with pytest.raises(PortfolioSearchUnsupportedError) as raised:
        controller.run_portfolio_search(portfolio=portfolio, evaluator=mutate_definition)

    assert raised.value.reasons == ("portfolio_definition_changed",)
    assert evaluator_calls == 1
    assert metrics.portfolio_calls == [
        {
            "portfolio_id": "mutable_roster",
            "combinations_evaluated": 1,
            "best_objective": None,
        }
    ]
    assert metrics.degraded_calls == [
        {
            "component": "scientist_search",
            "operation": "portfolio_search",
            "reason": "portfolio_definition_changed",
            "error_type": "PortfolioSearchUnsupportedError",
        }
    ]
