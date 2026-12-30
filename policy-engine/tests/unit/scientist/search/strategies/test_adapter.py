from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from polisyos.scientist.methods.search.adapters import LegacySearchServiceAdapter
from polisyos.scientist.methods.search.contracts import (
    EvaluationBundle,
    GenerationNotice,
    GenerationTransition,
)
from polisyos.scientist.methods.search.controller import (
    SearchConfig,
    SearchController,
    SearchIteration,
)
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    ObjectiveValue,
    OptimizationDirection,
    RawMetricObjective,
)
from polisyos.scientist.methods.search.stopping import MaxIterations
from polisyos.scientist.methods.search.strategies import bayesian
from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter
from polisyos.scientist.methods.search.strategies.bayesian import BayesianConfig, BayesianOptimizer
from polisyos.scientist.methods.search.strategies.errors import (
    BayesianProposalExhaustedError,
    OptionalDependencyUnavailableError,
)
from polisyos.scientist.methods.search.strategies.random import RandomSearchStrategy
from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.types import (
    EvaluationStatus,
    ParameterBounds,
    ParameterType,
)


def _candidate_cost_objective() -> RawMetricObjective:
    """Return the synthetic objective used by strategy adapter tests."""
    return RawMetricObjective(
        "candidate_cost",
        direction=OptimizationDirection.MINIMIZE,
        expected_unit="candidate-cost-unit",
    )


def _integer_optimizer_without_gp(monkeypatch, upper):
    def optional_gp_absent() -> None:
        raise OptionalDependencyUnavailableError("controlled optional BoTorch absence")

    monkeypatch.setattr(bayesian, "require_botorch", optional_gp_absent)
    space = SearchSpace(bounds=[ParameterBounds("n", 0, upper, ParameterType.INTEGER)])
    return space, BayesianOptimizer(space, BayesianConfig(n_initial=0, seed=23))


def test_adapter_generates_controller_payload(simple_space: SearchSpace) -> None:
    strategy = RandomSearchStrategy(space=simple_space, seed=11)
    adapter = StrategyAdapter(strategy=strategy, space=simple_space)
    payload = adapter.generate(history=[], current_best=None, context={})
    assert "x" in payload
    assert "semantic" in payload
    assert "_strategy_metadata" in payload
    assert payload["_strategy_metadata"]["source"] == "random"


def test_adapter_syncs_history_and_status(simple_space: SearchSpace) -> None:
    strategy = RandomSearchStrategy(space=simple_space, seed=11)
    adapter = StrategyAdapter(strategy=strategy, space=simple_space)
    measurement = {
        "candidate_cost": 1.0,
        "metric_units": {"candidate_cost": "candidate-cost-unit"},
    }
    selected = _candidate_cost_objective().evaluate(measurement)
    iteration_ok = SearchIteration(
        iteration=0,
        candidate={"x": 1.0, "semantic": {"interventions": []}},
        objective_value=selected.raw_value,
        objective_details=[selected],
        is_promising=True,
        stage_a_passed=True,
        stage_b_result={"simulation_results": measurement},
        duration_seconds=0.1,
        timestamp=datetime.now(UTC),
        score_status=selected.score_status,
        score_assessment=selected.score_assessment,
    )
    iteration_rejected = SearchIteration(
        iteration=1,
        candidate={"x": 2.0, "semantic": {"interventions": []}},
        objective_value=None,
        objective_details=[],
        is_promising=False,
        stage_a_passed=False,
        stage_b_result=None,
        duration_seconds=0.1,
        timestamp=datetime.now(UTC),
    )
    invalid = replace(iteration_ok, iteration=2, policy_evaluation_status="invalid")
    unverified = replace(iteration_ok, iteration=3, policy_evaluation_status="source_unverified")
    retained = replace(iteration_ok, iteration=-1)
    _ = adapter.generate(
        history=[iteration_ok, iteration_rejected, invalid, unverified, retained],
        current_best=None,
        context={},
    )
    assert adapter._evaluations[0].is_valid
    assert not adapter._evaluations[1].is_valid
    for evaluation, row in zip(adapter._evaluations[2:4], (invalid, unverified), strict=True):
        assert evaluation.status is EvaluationStatus.STAGE_B_ERROR
        assert evaluation.scalar_score == row.objective_value
        assert evaluation.stage_b_result == row.stage_b_result
        assert evaluation.metadata["policy_evaluation_status"] == row.policy_evaluation_status
    assert adapter._evaluations[-1].timestamp is None


def test_adapter_batch_generation(simple_space: SearchSpace) -> None:
    strategy = RandomSearchStrategy(space=simple_space, seed=17)
    adapter = StrategyAdapter(strategy=strategy, space=simple_space)
    batch = adapter.generate_batch(
        history=[],
        current_best=None,
        context={},
        batch_size=4,
    )
    assert len(batch) == 4
    ids = [item["_strategy_metadata"]["candidate_id"] for item in batch]
    assert len(set(ids)) == 4


def test_served_bayesian_batch_evaluates_exact_partial_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert bayesian.BayesianProposalExhaustedError is BayesianProposalExhaustedError

    space, strategy = _integer_optimizer_without_gp(monkeypatch, upper=1)
    draws = iter([0.0, 1.0] + [0.0] * 20)
    monkeypatch.setattr(strategy._rng, "random", lambda: next(draws))
    adapter = StrategyAdapter(strategy=strategy, space=space)
    measured: list[dict[str, Any]] = []

    def stage_b(candidate, _context):
        measured.append(candidate)
        return {
            "simulation_results": {
                "candidate_cost": candidate["n"],
                "metric_units": {"candidate_cost": "candidate-cost-unit"},
            },
            "feedback": {"verdict": "APPROVE"},
        }

    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(5),
            objective=CompositeObjective([_candidate_cost_objective()]),
            batch_size=3,
        ),
        candidate_generator=adapter,
        stage_a_evaluator=lambda _candidate, _context: (0.0, True),
        stage_b_evaluator=stage_b,
    )

    result = controller.run({"request": "binary batch"})

    assert [candidate["n"] for candidate in measured] == [0, 1]
    assert result.stage_b_evaluations == result.iterations_completed == 2
    assert result.stopping_reason == "generation_source_exhausted"
    transition = result.telemetry["generation_transition"]
    assert transition["kind"] == "exhausted"
    assert transition["source_reason"] == "finite_domain_exhausted"
    assert "reuse" not in transition
    assert [iteration.candidate for iteration in result.history] == measured
    for iteration in result.history:
        proposal = iteration.candidate_proposal
        assert proposal is not None and proposal.strategy_context is not None
        assert proposal.strategy_context.subject["n"] == iteration.candidate["n"]
        assert proposal.strategy_context.strategy_fields["source"] == "random_no_botorch"


def test_service_ask_keeps_same_generation_pending_and_completed_actions_occupied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space, strategy = _integer_optimizer_without_gp(monkeypatch, upper=2)
    # The second ask encounters both prior actions before reaching the remaining action.
    draws = iter([0.0, 0.5, 0.0, 0.5, 1.0] + [0.0] * 20)
    monkeypatch.setattr(strategy._rng, "random", lambda: next(draws))
    service = LegacySearchServiceAdapter(
        SearchController(
            config=SearchConfig(
                stopping=MaxIterations(5),
                objective=CompositeObjective([_candidate_cost_objective()]),
                batch_size=2,
            ),
            candidate_generator=StrategyAdapter(strategy, space),
            stage_a_evaluator=lambda _candidate, _context: (0.0, True),
            stage_b_evaluator=lambda _candidate, _context: pytest.fail("tell supplied the result"),
        )
    )
    context = {"request": "three integer actions", "pending": [{"n": 2}]}

    def tell(proposal):
        return service.tell(
            proposal.candidate_id,
            EvaluationBundle(
                objective_value=None,
                is_promising=True,
                stage_b_result={
                    "simulation_results": {
                        "candidate_cost": proposal.payload["n"],
                        "metric_units": {"candidate_cost": "candidate-cost-unit"},
                    },
                },
            ),
        )

    initial = service.ask(None, None, context)
    assert [proposal.payload["n"] for proposal in initial] == [0, 1]
    assert tell(initial[0]).history_length == 1

    remainder = service.ask(None, None, context)
    assert [proposal.payload["n"] for proposal in remainder] == [2]
    pending = service.snapshot()
    assert pending.telemetry["pending_evaluations"] == 2
    assert pending.telemetry["generation_transition"]["source_reason"] == "finite_domain_exhausted"
    assert tell(remainder[0]).history_length == 2
    assert tell(initial[1]).history_length == 3
    completed = service.snapshot()
    assert completed.telemetry["pending_evaluations"] == 0
    assert completed.best_objective == 0.0
    assert completed.stopping_reason == "generation_source_exhausted"

    with pytest.raises(GenerationNotice) as raised:
        service.ask(None, None, context)
    assert raised.value.transition is GenerationTransition.EXHAUSTED
    assert raised.value.reason == "finite_domain_exhausted"
    assert raised.value.candidates == ()


def test_same_length_history_from_new_search_does_not_occupy_prior_actions(monkeypatch) -> None:
    space, strategy = _integer_optimizer_without_gp(monkeypatch, upper=3)
    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(2),
            objective=CompositeObjective([_candidate_cost_objective()]),
        ),
        candidate_generator=StrategyAdapter(strategy, space),
        stage_a_evaluator=lambda _candidate, _context: (0.0, True),
        stage_b_evaluator=lambda candidate, _context: {
            "simulation_results": {
                "candidate_cost": candidate["n"],
                "metric_units": {"candidate_cost": "candidate-cost-unit"},
            },
            "feedback": {"verdict": "APPROVE"},
        },
    )
    first_draws = iter([1 / 3, 2 / 3])
    monkeypatch.setattr(strategy._rng, "random", lambda: next(first_draws))
    first = controller.run({"measurement_basis": "A"}, initial_candidate={"n": 0})
    assert [record.candidate["n"] for record in first.history] == [0, 1]

    second_draws = iter([1 / 3, 0.0, 2 / 3])
    monkeypatch.setattr(strategy._rng, "random", lambda: next(second_draws))
    second = controller.run({"measurement_basis": "B"}, initial_candidate={"n": 1})

    assert second.search_id != first.search_id
    assert [record.candidate["n"] for record in second.history] == [1, 0]
    assert [record.candidate["n"] for record in first.history] == [0, 1]


def test_adapter_exposes_raw_directional_score_not_negated_search_score(
    simple_space: SearchSpace,
) -> None:
    strategy = RandomSearchStrategy(space=simple_space, seed=23)
    adapter = StrategyAdapter(strategy=strategy, space=simple_space)
    iteration = SearchIteration(
        iteration=0,
        candidate={"x": 0.5, "semantic": {"interventions": []}},
        objective_value=-5.0,
        objective_details=[
            ObjectiveValue(
                name="utility",
                raw_value=-5.0,
                direction=OptimizationDirection.MAXIMIZE,
            )
        ],
        is_promising=True,
        stage_a_passed=True,
        stage_b_result={"simulation_results": {"utility": -5.0}},
        duration_seconds=0.1,
        timestamp=datetime.now(UTC),
    )

    adapter.generate(history=[iteration], current_best=None, context={})

    assert adapter._evaluations[0].scalar_score == -5.0
