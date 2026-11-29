from __future__ import annotations

from typing import Any

import pytest

from polisyos.scientist.methods.search.adapters import LegacySearchServiceAdapter
from polisyos.scientist.methods.search.contracts import EvaluationBundle
from polisyos.scientist.methods.search.controller import SearchConfig, SearchController
from polisyos.scientist.methods.search.frontier import materialize_candidate_proposal
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
from polisyos.scientist.methods.search.objective import (
    BudgetDeficitObjective,
    CompositeObjective,
    GDPGrowthObjective,
)
from polisyos.scientist.methods.search.sentinels import (
    SENTINEL_METADATA_KEY,
    SentinelCandidate,
    SentinelInjector,
    SentinelKind,
    SentinelSet,
)
from polisyos.scientist.methods.search.stopping import MaxIterations


def test_sentinel_injector_batch_cadence_is_deterministic() -> None:
    sentinel_set = SentinelSet(
        set_id="s1",
        suite_id="bench",
        sentinels=[
            SentinelCandidate(
                sentinel_id="sentinel-a",
                kind=SentinelKind.CALIBRATION,
                candidate={"semantic": {"interventions": [], "objectives": []}},
            ),
            SentinelCandidate(
                sentinel_id="sentinel-b",
                kind=SentinelKind.REGRESSION,
                candidate={"semantic": {"interventions": [], "objectives": []}},
            ),
        ],
        injection_rate=2,
    )
    injector = SentinelInjector(sentinel_set)
    batch = injector.inject_batch(
        [{"candidate": 1}, {"candidate": 2}, {"candidate": 3}, {"candidate": 4}, {"candidate": 5}]
    )

    sentinel_ids = [
        item[SENTINEL_METADATA_KEY]["sentinel_id"]
        for item in batch
        if SENTINEL_METADATA_KEY in item
    ]
    assert sentinel_ids == ["sentinel-a", "sentinel-b"]


def test_orchestrator_submit_extracts_sentinel_metadata() -> None:
    sentinel_set = SentinelSet(
        set_id="s1",
        suite_id="bench",
        sentinels=[
            SentinelCandidate(
                sentinel_id="sentinel-a",
                kind=SentinelKind.CALIBRATION,
                candidate={"semantic": {"interventions": [], "objectives": []}},
            )
        ],
        injection_rate=1,
    )
    injector = SentinelInjector(sentinel_set)
    injected = injector.inject_batch([{"candidate": 1}])
    sentinel_candidate = injected[-1]

    ticket = FunnelOrchestrator([]).submit(sentinel_candidate, {})
    assert ticket.context["is_sentinel"] is True
    assert ticket.context["sentinel_id"] == "sentinel-a"


def test_search_controller_excludes_sentinels_from_history() -> None:
    sentinel_set = SentinelSet(
        set_id="s1",
        suite_id="bench",
        sentinels=[
            SentinelCandidate(
                sentinel_id="sentinel-a",
                kind=SentinelKind.CALIBRATION,
                candidate={
                    "x": 99,
                    "semantic": {
                        "interventions": [{"type": "sentinel"}],
                        "objectives": [{"name": "gdp"}],
                    },
                },
            )
        ],
        injection_rate=1,
    )

    class Generator:
        def __init__(self):
            self._value = 0

        def generate(self, history, current_best, context):
            self._value += 1
            return {
                "x": float(self._value),
                "semantic": {
                    "interventions": [{"type": "tax_reform"}],
                    "objectives": [{"name": "gdp"}],
                },
            }

    wrapped = SentinelInjector(sentinel_set).wrap_candidate_generator(Generator())

    controller = SearchController(
        config=SearchConfig(
            stopping=MaxIterations(3),
            objective=CompositeObjective([GDPGrowthObjective()]),
        ),
        candidate_generator=wrapped,
        stage_a_evaluator=lambda candidate, context: (0.0, True),
        stage_b_evaluator=lambda candidate, context: {
            "simulation_results": {"gdp_change": candidate.get("x", 0.0)},
            "feedback": {"verdict": "APPROVE"},
        },
    )

    result = controller.run({"user_request": "sentinel exclusion"})
    assert len(result.history) == 3
    assert result.telemetry["sentinel_evaluations"] == 1
    assert result.telemetry["training_evaluations"] == 0
    assert result.telemetry["history_size"] == 3
    assert result.telemetry["new_evaluations"] == 3
    assert result.telemetry["evaluation_count"] == 4
    assert result.telemetry["scientific_evaluations"] == 3


class _SentinelSequence:
    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        self.candidates = iter(candidates)
        self.calls = 0

    def generate(self, *_args: object) -> dict[str, Any]:
        self.calls += 1
        return next(self.candidates)


def _evaluate_deficit(candidate: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
    return {
        "simulation_results": {
            "budget_deficit": candidate["x"],
            "metric_units": {"budget_deficit": "EUR"},
        },
        "feedback": {"verdict": "APPROVE"},
    }


@pytest.mark.parametrize("split", [False, True], ids=["full", "split"])
def test_rejected_sentinel_does_not_reduce_the_scientific_stage_b_base(split: bool) -> None:
    source = _SentinelSequence(
        [
            {"candidate_id": "sentinel-pass", "x": -100, "__sentinel__": {"sentinel_id": "pass"}},
            {
                "candidate_id": "sentinel-reject",
                "x": -99,
                "__sentinel__": {"sentinel_id": "reject"},
            },
            {"candidate_id": "ordinary", "x": 7},
        ]
    )
    evaluated: list[str] = []

    def stage_a(candidate: dict[str, Any], _context: dict[str, Any]) -> tuple[float, bool]:
        return 0.0, candidate["candidate_id"] != "sentinel-reject"

    def stage_b(candidate: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        evaluated.append(candidate["candidate_id"])
        return _evaluate_deficit(candidate, context)

    controller = SearchController(
        SearchConfig(
            MaxIterations(1), CompositeObjective([BudgetDeficitObjective(expected_unit="EUR")])
        ),
        source,
        stage_a_evaluator=stage_a,
        stage_b_evaluator=stage_b,
    )
    if split:
        service = LegacySearchServiceAdapter(controller)
        for _ in range(3):
            (proposal,) = service.ask(None, None, {})
            candidate = materialize_candidate_proposal(proposal)
            _, passed = stage_a(candidate, {})
            service.tell(
                proposal.candidate_id,
                EvaluationBundle(
                    objective_value=candidate["x"] if passed else None,
                    is_promising=passed,
                    stage_a_passed=passed,
                    stage_b_result=stage_b(candidate, {}) if passed else None,
                ),
            )
        result = service.snapshot()
    else:
        result = controller.run({})

    assert evaluated == ["sentinel-pass", "ordinary"]
    assert result.stage_a_evaluations == 3 and result.stage_b_evaluations == 2
    assert result.telemetry["sentinel_evaluations"] == 2
    assert result.telemetry["scientific_evaluations"] == 1
    assert result.telemetry["sentinel_stage_b_evaluations"] == 1
    assert result.telemetry["work_attempts"]["evaluation"]["completed"] == 3
    assert result.iterations_completed == 1 and result.best_objective == 7.0
    assert [item.candidate["candidate_id"] for item in result.history] == ["ordinary"]


@pytest.mark.parametrize("split", [False, True], ids=["full", "split"])
def test_sentinel_only_search_uses_finite_shared_evaluation_attempt_limit(split: bool) -> None:
    source = _SentinelSequence(
        [
            {"candidate_id": f"control-{i}", "x": -1, "__sentinel__": {"sentinel_id": f"s-{i}"}}
            for i in range(10)
        ]
    )
    evaluated: list[str] = []

    def stage_b(candidate: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        evaluated.append(candidate["candidate_id"])
        return _evaluate_deficit(candidate, context)

    controller = SearchController(
        SearchConfig(
            MaxIterations(20),
            CompositeObjective([BudgetDeficitObjective(expected_unit="EUR")]),
            max_iterations_hard_limit=1,
            max_evaluation_attempts=3,
        ),
        source,
        stage_a_evaluator=lambda *_: (0.0, True),
        stage_b_evaluator=stage_b,
    )
    if split:
        service = LegacySearchServiceAdapter(controller)
        for _ in range(3):
            (proposal,) = service.ask(None, None, {})
            candidate = materialize_candidate_proposal(proposal)
            service.tell(
                proposal.candidate_id,
                EvaluationBundle(
                    objective_value=-1,
                    is_promising=True,
                    stage_b_result=stage_b(candidate, {}),
                ),
            )
        assert service.ask(None, None, {}) == []
        result = service.snapshot()
    else:
        result = controller.run({})

    assert source.calls == 3 and evaluated == ["control-0", "control-1", "control-2"]
    assert result.stopping_reason == "search_evaluation_attempt_limit_reached"
    assert result.history == [] and result.best_candidate is None
    assert result.iterations_completed == result.telemetry["scientific_evaluations"] == 0
    assert result.telemetry["evaluation_count"] == result.telemetry["sentinel_evaluations"] == 3
    assert result.telemetry["work_attempts"]["evaluation"]["started"] == 3
