from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace

import pytest

from polisyos.foundry.methods.selection.history import RuntimePredictor, SelectionHistoryStore
from polisyos.scientist.methods.search.funnel.types import CheapSignalVector, FunnelStageResult
from polisyos.scientist.methods.search.objective import GDPGrowthObjective
from polisyos.scientist.methods.search.pareto_registry import (
    CandidateIdentityUnavailableError,
    ParetoRegistry,
    ParetoRegistryEntry,
    ParetoRegistrySnapshot,
)
from polisyos.scientist.methods.search.stages import CorrelationTracker, StageResult
from polisyos.scientist.methods.search.transfer_context import TransferContext, TransferSourceScope
from polisyos.scientist.methods.search.uncertainty import UncertaintyEnvelope
from polisyos.scientist.methods.search.voi_scheduler import (
    ParetoSnapshot,
    PredictiveVOIScheduler,
    SimpleVOIScheduler,
    VOITrainingConfig,
)
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.policy_design.objectives import (
    ObjectiveChannelValue,
    ObjectiveDirection,
    ObjectiveKind,
    PolicyEvaluationVector,
)


@dataclass
class _Ticket:
    candidate_hash: str
    current_level: int
    next_level: int | None
    last_result: FunnelStageResult
    stage_results: dict[int, FunnelStageResult]
    context: dict[str, object] | None = None


def _ticket(
    *,
    candidate_hash: str,
    next_level: int | None,
    expected_value_proxy: float,
    expected_information_gain: float,
    timeout_risk: float = 0.0,
    context: dict[str, object] | None = None,
) -> _Ticket:
    result = FunnelStageResult(
        policy_candidate={},
        objective_value=0.0,
        is_promising=True,
        stage_name="L2",
        feedback={"timeout_risk": timeout_risk},
        uncertainty_envelope=UncertaintyEnvelope.unknown(),
        cheap_signal=CheapSignalVector(
            expected_value_proxy=expected_value_proxy,
            expected_information_gain=expected_information_gain,
        ),
        fidelity_level=2,
    )
    return _Ticket(
        candidate_hash=candidate_hash,
        current_level=2,
        next_level=next_level,
        last_result=result,
        stage_results={2: result},
        context=context or {},
    )


def _budget(max_usd: str = "10.0") -> BudgetState:
    return BudgetState(
        limits={"run": BudgetLimit(key="run", max_usd=Decimal(max_usd))},
    )


def test_voi_prioritizes_higher_roi_ticket_first() -> None:
    scheduler = SimpleVOIScheduler(stage_costs={3: Decimal("0.5")})
    decisions = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="a",
                next_level=3,
                expected_value_proxy=0.9,
                expected_information_gain=0.2,
            ),
            _ticket(
                candidate_hash="b",
                next_level=3,
                expected_value_proxy=0.3,
                expected_information_gain=0.9,
            ),
        ],
        _budget(),
        ParetoSnapshot(),
    )
    assert decisions[0].candidate_id == "a"
    assert decisions[0].recommended_action == "advance"


def test_voi_information_advance_distinguishes_missing_proxy_from_known_zero() -> None:
    scheduler = SimpleVOIScheduler(stage_costs={3: Decimal("0.5")})
    available_budget = _budget()
    missing_ticket = SimpleNamespace(
        candidate_hash="informative",
        next_level=3,
        last_result=SimpleNamespace(cheap_signal=SimpleNamespace(expected_information_gain=0.8)),
    )
    zero_ticket = _ticket(
        candidate_hash="informative",
        next_level=3,
        expected_value_proxy=0.0,
        expected_information_gain=0.8,
    )

    missing, zero = scheduler.prioritize([missing_ticket, zero_ticket], available_budget)

    assert missing.candidate_id == zero.candidate_id == "informative"
    assert missing.recommended_action == zero.recommended_action == "advance"
    assert missing.reason == zero.reason == "advance_by_information_value"
    assert missing.priority == zero.priority
    assert missing.economics.estimated_cost_usd == zero.economics.estimated_cost_usd == 0.5
    assert missing.economics.expected_improvement_per_usd is None
    assert missing.economics.value_proxy_basis == "not_established"
    assert "objective_value" not in missing.economics.predicted_metric_vector
    assert zero.economics.expected_improvement_per_usd == 0.0
    assert zero.economics.value_proxy_basis == "supplied_numeric_proxy"
    assert zero.economics.predicted_metric_vector["objective_value"] == 0.0
    assert available_budget.spent == {}

    exhausted = scheduler.prioritize([missing_ticket, zero_ticket], _budget("0.0"))
    assert {decision.recommended_action for decision in exhausted} == {"defer"}
    assert {decision.reason for decision in exhausted} == {"budget_exhausted_for_next_level"}


def test_voi_defers_when_budget_is_insufficient() -> None:
    scheduler = SimpleVOIScheduler(stage_costs={4: Decimal("5.0")})
    budget = _budget(max_usd="1.0")
    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="a",
                next_level=4,
                expected_value_proxy=0.9,
                expected_information_gain=0.2,
            )
        ],
        budget,
        ParetoSnapshot(),
    )[0]
    assert decision.recommended_action == "defer"


def test_voi_rejects_dominated_candidate() -> None:
    scheduler = SimpleVOIScheduler(stage_costs={3: Decimal("0.5")})
    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="dom",
                next_level=3,
                expected_value_proxy=0.9,
                expected_information_gain=0.2,
            )
        ],
        _budget(),
        ParetoSnapshot(
            dominated_candidate_hashes=frozenset({"dom"}),
            assessment_status="complete",
        ),
    )[0]
    assert decision.recommended_action == "reject"


def test_voi_keeps_unassessed_candidate_in_candidate_computation() -> None:
    scheduler = SimpleVOIScheduler(stage_costs={3: Decimal("0.5")})
    frontier = ParetoSnapshot(unassessed_candidate_hashes=frozenset({"unassessed"}))
    ticket = _ticket(
        candidate_hash="unassessed",
        next_level=3,
        expected_value_proxy=0.9,
        expected_information_gain=0.2,
    )

    decision = scheduler.prioritize([ticket], _budget(), frontier)[0]

    assert frontier.position_for("unassessed") == "unassessed"
    assert decision.economics.current_pareto_position == "unassessed"
    assert decision.recommended_action == "advance"


def test_limited_frontier_snapshot_does_not_receive_frontier_score() -> None:
    candidate_hash = "sha256:" + "a" * 64
    frontier = ParetoSnapshot(
        frontier_candidate_hashes=frozenset({candidate_hash}),
        assessment_status="legacy_limited",
    )
    ticket = _ticket(
        candidate_hash=candidate_hash,
        next_level=3,
        expected_value_proxy=0.9,
        expected_information_gain=0.2,
    )
    scheduler = SimpleVOIScheduler(stage_costs={3: Decimal("0.5")})

    decision = scheduler.prioritize([ticket], _budget(), frontier)[0]

    assert frontier.position_for(candidate_hash) == "unassessed"
    assert decision.economics.current_pareto_position == "unassessed"
    assert decision.economics.expected_governance_value == 0.4
    assert decision.recommended_action == "advance"


def test_unbound_v1_registry_refuses_read_and_preserves_stored_snapshot(tmp_path) -> None:
    candidate_hash = "sha256:" + "b" * 64
    evaluation = PolicyEvaluationVector(
        candidate_id="legacy-candidate",
        primary={
            "policy_value": ObjectiveChannelValue(
                name="policy_value",
                kind=ObjectiveKind.PRIMARY,
                value=1.0,
                direction=ObjectiveDirection.MAXIMIZE,
                source="test",
            )
        },
    )
    entry = ParetoRegistryEntry(
        candidate_hash=candidate_hash,
        candidate_id="legacy-candidate",
        evaluation=evaluation,
    )
    source_context = TransferContext(
        task_family="policy",
        domain="general",
        run_id="legacy-loop",
        tenant_hash="tenant-a",
    )
    historical = ParetoRegistrySnapshot(
        schema_version="1.0",
        loop_id="legacy-loop",
        source_scope=TransferSourceScope.from_context(source_context),
        entries={candidate_hash: entry},
        frontiers={"global_feasible": [candidate_hash]},
    )
    # Transfer scope identifies the source organization, not the subject of this old score.
    registry = ParetoRegistry(root=tmp_path / "pareto")
    registry._write_snapshot("legacy-loop", historical)
    snapshot_path = registry._snapshot_path("legacy-loop")
    historical_bytes = snapshot_path.read_bytes()

    with pytest.raises(
        CandidateIdentityUnavailableError,
        match="^legacy_evaluation_subject_unbound$",
    ):
        registry.get_snapshot("legacy-loop", transfer_context=source_context)

    assert snapshot_path.read_bytes() == historical_bytes


def test_voi_requests_retry_cheaper_on_high_timeout_risk_before_level4() -> None:
    scheduler = SimpleVOIScheduler(stage_costs={4: Decimal("0.5")})
    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="slow",
                next_level=4,
                expected_value_proxy=0.9,
                expected_information_gain=0.2,
                timeout_risk=0.95,
            )
        ],
        _budget(),
        ParetoSnapshot(),
    )[0]
    assert decision.recommended_action == "retry_cheaper"


def test_predictive_voi_uses_observations_and_snapshot_round_trip() -> None:
    scheduler = PredictiveVOIScheduler(
        stage_costs={4: Decimal("1.0")},
        training_config=VOITrainingConfig(min_stage_observations=3, min_promotion_observations=2),
    )
    for index, value in enumerate((0.2, 0.5, 0.9), start=1):
        signal = CheapSignalVector(
            expected_value_proxy=value,
            expected_information_gain=0.2 + (0.1 * index),
            structural_validity=0.7,
            causal_identifiability=0.8,
            feasibility=0.75,
            uncertainty_prior=0.3,
        )
        scheduler.observe_stage_result(
            candidate_id=f"c{index}",
            task_family="policy",
            domain="fiscal",
            tenant_hash="tenant",
            stage_level=4,
            frontier_position="near_frontier",
            cheap_signal=signal,
            actual_objective_value=value + 0.1,
            actual_promising=True,
            duration_seconds=1.0 + value,
            compute_cost_usd=1.0,
            compute_cost_origin="reported",
            disagreement=0.05,
        )
    scheduler.observe_promotion_outcome(
        candidate_id="c1",
        promoted=False,
        task_family="policy",
        domain="fiscal",
        tenant_hash="tenant",
        frontier_position="near_frontier",
        cheap_signal=CheapSignalVector(expected_value_proxy=0.2, expected_information_gain=0.3),
    )
    scheduler.observe_promotion_outcome(
        candidate_id="c3",
        promoted=True,
        task_family="policy",
        domain="fiscal",
        tenant_hash="tenant",
        frontier_position="frontier",
        cheap_signal=CheapSignalVector(expected_value_proxy=0.9, expected_information_gain=0.2),
    )

    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="future",
                next_level=4,
                expected_value_proxy=0.85,
                expected_information_gain=0.3,
                context={
                    "transfer_context": type(
                        "Transfer",
                        (),
                        {"task_family": "policy", "domain": "fiscal", "tenant_hash": "tenant"},
                    )()
                },
            )
        ],
        _budget(),
        ParetoSnapshot(
            near_frontier_candidate_hashes=frozenset({"future"}),
            assessment_status="complete",
        ),
    )[0]

    assert decision.economics.scheduler_mode == "predictive"
    assert decision.economics.predicted_metric_vector
    assert 0.0 <= decision.economics.promotion_likelihood <= 1.0

    restored = PredictiveVOIScheduler.from_snapshot(scheduler.snapshot())
    restored_decision = restored.prioritize(
        [
            _ticket(
                candidate_hash="future",
                next_level=4,
                expected_value_proxy=0.85,
                expected_information_gain=0.3,
                context={
                    "transfer_context": type(
                        "Transfer",
                        (),
                        {"task_family": "policy", "domain": "fiscal", "tenant_hash": "tenant"},
                    )()
                },
            )
        ],
        _budget(),
        ParetoSnapshot(
            near_frontier_candidate_hashes=frozenset({"future"}),
            assessment_status="complete",
        ),
    )[0]
    assert restored_decision.economics.scheduler_mode == "predictive"


def test_predictive_voi_snapshot_fits_runtime_history_once_after_admission(monkeypatch) -> None:
    scheduler = PredictiveVOIScheduler(
        stage_costs={4: Decimal("1.0")},
        training_config=VOITrainingConfig(min_stage_observations=3, min_promotion_observations=2),
    )
    objective = GDPGrowthObjective(expected_unit="fixture-unit")
    fit_sizes: list[int] = []
    original_fit = RuntimePredictor.fit

    def counted_fit(self: RuntimePredictor, history) -> None:
        fit_sizes.append(len(history.all_records()))
        original_fit(self, history)

    monkeypatch.setattr(RuntimePredictor, "fit", counted_fit)

    for index, value in enumerate((0.1, 0.3, 0.6, 0.8, 0.9), start=1):
        source = {
            "simulation_results": {"gdp_change": value},
            "metric_units": {"gdp_change": "fixture-unit"},
        }
        score = objective.evaluate(source)
        assert score.score_assessment is not None
        scheduler.observe_stage_result(
            candidate_id=f"restore-{index}",
            task_family="policy",
            domain="fiscal",
            tenant_hash="tenant",
            stage_level=4,
            frontier_position="near_frontier",
            cheap_signal=CheapSignalVector(
                expected_value_proxy=value,
                expected_information_gain=0.2 + index / 10,
                uncertainty_prior=0.15,
            ),
            actual_objective_value=score.raw_value,
            score_assessment=score.score_assessment,
            objective_source=source,
            actual_promising=True,
            duration_seconds=0.2 + index / 10,
            compute_cost_usd=None,
            compute_cost_origin="unknown",
            metadata={"timestamp": float(index)},
        )

    # This numeric claim has no source-bound assessment and must remain in the
    # scheduler snapshot without becoming runtime-training evidence.
    scheduler.observe_stage_result(
        candidate_id="unbound-runtime-row",
        task_family="policy",
        domain="fiscal",
        tenant_hash="tenant",
        stage_level=5,
        actual_objective_value=0.7,
        actual_promising=False,
        duration_seconds=0.5,
        compute_cost_usd=None,
        compute_cost_origin="unknown",
    )
    scheduler.observe_promotion_outcome(
        candidate_id="restore-5",
        promoted=True,
        task_family="policy",
        domain="fiscal",
        tenant_hash="tenant",
        stage_level=4,
    )
    scheduler.update_calibration_state({"routing_mode": "normal", "cohort": "fixture"})

    assert fit_sizes == []
    snapshot = scheduler.snapshot()
    assert fit_sizes == [5]
    assert len(snapshot.observations) == 6
    assert snapshot.observations[-1].actual_objective_value is None
    assert len(scheduler._runtime_history.all_records()) == 5
    warm_history = scheduler._runtime_history.all_records()
    warm_predictions = {
        level: scheduler._runtime_predictor.predict_ms(
            f"scientist.funnel.L{level}", n_obs=500, n_features=4
        )
        for level in (4, 5, 6)
    }
    ticket = _ticket(
        candidate_hash="restore-future",
        next_level=4,
        expected_value_proxy=0.85,
        expected_information_gain=0.4,
        context={
            "transfer_context": type(
                "Transfer",
                (),
                {"task_family": "policy", "domain": "fiscal", "tenant_hash": "tenant"},
            )()
        },
    )
    frontier = ParetoSnapshot(
        near_frontier_candidate_hashes=frozenset({"restore-future"}),
        assessment_status="complete",
    )
    warm_decision = scheduler.prioritize([ticket], _budget(), frontier)[0]

    fit_sizes.clear()
    restored = PredictiveVOIScheduler.from_snapshot(snapshot)

    assert fit_sizes == [5]
    assert restored.snapshot() == scheduler.snapshot()
    assert restored._runtime_history.all_records() == warm_history
    assert {
        level: restored._runtime_predictor.predict_ms(
            f"scientist.funnel.L{level}", n_obs=500, n_features=4
        )
        for level in (4, 5, 6)
    } == warm_predictions
    assert restored.prioritize([ticket], _budget(), frontier)[0] == warm_decision


def test_predictive_voi_refits_once_for_each_consumed_history(monkeypatch) -> None:
    scheduler = PredictiveVOIScheduler(stage_costs={3: Decimal("0.5"), 4: Decimal("1.0")})
    objective = GDPGrowthObjective(expected_unit="fixture-unit")
    fit_sizes: list[int] = []
    original_fit = RuntimePredictor.fit
    fit_unavailable = False

    def counted_fit(self: RuntimePredictor, history: SelectionHistoryStore) -> None:
        fit_sizes.append(len(history))
        if fit_unavailable:
            raise RuntimeError("runtime fit unavailable")
        original_fit(self, history)

    monkeypatch.setattr(RuntimePredictor, "fit", counted_fit)

    def observe(
        index: int,
        stage_level: int,
        seconds: float,
        *,
        bind_score: bool = True,
        timed_out: bool = False,
        cost: float | None = None,
    ) -> None:
        value = 0.3 + index / 20
        source = {
            "simulation_results": {"gdp_change": value},
            "metric_units": {"gdp_change": "fixture-unit"},
        }
        score = objective.evaluate(source)
        assert score.score_assessment is not None
        scheduler.observe_stage_result(
            candidate_id=f"row-{index}",
            task_family="policy",
            domain="fiscal",
            tenant_hash="tenant",
            stage_level=stage_level,
            frontier_position="near_frontier",
            cheap_signal=CheapSignalVector(
                expected_value_proxy=value,
                expected_information_gain=0.3,
                uncertainty_prior=0.1 + index / 20,
            ),
            actual_objective_value=score.raw_value,
            score_assessment=score.score_assessment if bind_score else None,
            objective_source=source,
            actual_promising=not timed_out,
            duration_seconds=seconds,
            compute_cost_usd=cost,
            compute_cost_origin="unknown",
            timeout_occurred=timed_out,
        )

    context = {"task_family": "policy", "domain": "fiscal", "tenant_hash": "tenant"}
    tickets = [
        _ticket(
            candidate_hash=name,
            next_level=level,
            expected_value_proxy=proxy,
            expected_information_gain=0.3,
            context=context,
        )
        for name, level, proxy in (("fast", 3, 0.85), ("slow", 4, 0.63))
    ]
    frontier = ParetoSnapshot(
        near_frontier_candidate_hashes=frozenset({"fast", "slow"}),
        assessment_status="complete",
    )

    def decide():
        return scheduler.prioritize(tickets, _budget(), frontier)

    cold = decide()
    assert [item.economics.estimated_wall_seconds for item in cold] == [0.0, 0.0]
    assert fit_sizes == []
    for index, (level, seconds) in enumerate(
        ((3, 0.3), (4, 1.0), (3, 0.35), (4, 1.1), (3, 0.4), (4, 1.2)), start=1
    ):
        observe(index, level, seconds)
    assert scheduler.prioritize([], _budget(), frontier) == []
    assert fit_sizes == []

    warm = decide()
    assert [item.candidate_id for item in warm] == ["fast", "slow"]
    durations = [item.economics.estimated_wall_seconds for item in warm]
    assert durations[0] < durations[1]
    assert decide() == warm
    assert fit_sizes == [6]

    observe(7, 4, 1.3, bind_score=False)
    with pytest.raises(ValueError, match="cost amount and origin"):
        observe(8, 4, 2.0, cost=1.0)
    assert decide() == warm
    assert fit_sizes == [6]

    observe(9, 4, 5.0, timed_out=True)
    assert fit_sizes == [6]
    fit_unavailable = True
    for read in (scheduler.snapshot, scheduler.model_status, decide):
        with pytest.raises(RuntimeError, match="runtime fit unavailable"):
            read()
    assert fit_sizes == [6, 7, 7, 7]

    fit_unavailable = False
    status = next(
        status for status in scheduler.model_status() if status.model_name == "runtime_timeout"
    )
    assert status.notes == ["runtime_predictor_fitted"]
    refreshed = decide()
    assert [item.candidate_id for item in refreshed] == ["fast", "slow"]
    assert [item.economics.estimated_wall_seconds for item in refreshed] != durations
    assert len(scheduler.snapshot().observations) == 8
    assert fit_sizes == [6, 7, 7, 7, 7]


def test_predictive_voi_falls_back_under_drift() -> None:
    scheduler = PredictiveVOIScheduler(
        stage_costs={4: Decimal("1.0")},
        training_config=VOITrainingConfig(min_stage_observations=2, min_promotion_observations=2),
    )
    scheduler.update_calibration_state({"routing_mode": "conservative_routing"})

    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="a",
                next_level=4,
                expected_value_proxy=0.9,
                expected_information_gain=0.2,
            )
        ],
        _budget(),
        ParetoSnapshot(),
    )[0]

    assert decision.economics.scheduler_mode == "simple"


def test_predictive_voi_falls_back_on_tracker_short_and_constant_windows() -> None:
    cases = {
        "short": ((1.0, 1.0),),
        "constant": ((1.0, 2.0), (1.0, 3.0), (1.0, 4.0)),
    }
    for case_name, score_pairs in cases.items():
        tracker = CorrelationTracker()
        for index, (score_a, score_b) in enumerate(score_pairs):
            tracker.record(
                StageResult(
                    policy_candidate={},
                    objective_value=1.0,
                    predicted_score=score_a,
                    is_promising=True,
                    stage_name="L2",
                ),
                StageResult(
                    policy_candidate={},
                    objective_value=1.0,
                    actual_score=score_b,
                    is_promising=True,
                    stage_name="L4",
                ),
                f"{case_name}-{index}",
            )

        metrics = tracker.compute_metrics()
        assert metrics["calibration_state"] == "not_established"
        assert metrics["promotion_ban_active"] is False
        assert metrics["routing_mode"] == "no_promotion"
        assert any(
            alert.code == "CALIBRATION_INSUFFICIENT_EVIDENCE" for alert in tracker.drift_alerts()
        )

        scheduler = PredictiveVOIScheduler(
            stage_costs={4: Decimal("1.0")},
            training_config=VOITrainingConfig(
                min_stage_observations=2,
                min_promotion_observations=2,
            ),
        )
        scheduler.update_calibration_state(metrics)
        decision = scheduler.prioritize(
            [
                _ticket(
                    candidate_hash=case_name,
                    next_level=4,
                    expected_value_proxy=0.9,
                    expected_information_gain=0.2,
                )
            ],
            _budget(),
            ParetoSnapshot(),
        )[0]
        assert decision.economics.scheduler_mode == "simple"


def test_predictive_voi_requests_retry_cheaper_when_model_support_is_too_low() -> None:
    scheduler = PredictiveVOIScheduler(
        stage_costs={4: Decimal("1.0")},
        training_config=VOITrainingConfig(min_stage_observations=5, min_promotion_observations=2),
    )
    scheduler.observe_stage_result(
        candidate_id="c1",
        task_family="policy",
        domain="fiscal",
        tenant_hash="tenant",
        stage_level=4,
        frontier_position="unknown",
        cheap_signal=CheapSignalVector(expected_value_proxy=0.5, expected_information_gain=0.2),
        actual_objective_value=0.6,
        actual_promising=True,
        duration_seconds=1.0,
        compute_cost_usd=1.0,
        compute_cost_origin="reported",
    )

    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="b",
                next_level=4,
                expected_value_proxy=0.9,
                expected_information_gain=0.4,
                context={
                    "transfer_context": type(
                        "Transfer",
                        (),
                        {"task_family": "policy", "domain": "fiscal", "tenant_hash": "tenant"},
                    )()
                },
            )
        ],
        _budget(),
        ParetoSnapshot(),
    )[0]

    assert decision.recommended_action == "retry_cheaper"


def test_voi_reserves_calibration_budget_for_non_sentinels() -> None:
    scheduler = SimpleVOIScheduler(
        stage_costs={4: Decimal("1.0")},
        reserved_calibration_budget_fraction=0.15,
    )
    budget = _budget(max_usd="10.0")
    budget.record_spend("run", Decimal("7.6"))

    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="late",
                next_level=4,
                expected_value_proxy=2.0,
                expected_information_gain=0.4,
            )
        ],
        budget,
        ParetoSnapshot(),
    )[0]

    assert decision.recommended_action == "defer"
    assert decision.reason == "reserved_calibration_budget"


def test_voi_allows_sentinels_to_bypass_reserved_calibration_budget() -> None:
    scheduler = SimpleVOIScheduler(
        stage_costs={4: Decimal("1.0")},
        reserved_calibration_budget_fraction=0.15,
    )
    budget = _budget(max_usd="10.0")
    budget.record_spend("run", Decimal("7.6"))

    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="sentinel",
                next_level=4,
                expected_value_proxy=2.0,
                expected_information_gain=0.4,
                context={"is_sentinel": True},
            )
        ],
        budget,
        ParetoSnapshot(),
    )[0]

    assert decision.recommended_action == "advance"


def test_predictive_voi_does_not_mix_cross_domain_observations_by_default() -> None:
    scheduler = PredictiveVOIScheduler(
        stage_costs={4: Decimal("1.0")},
        training_config=VOITrainingConfig(
            min_stage_observations=2,
            min_promotion_observations=2,
        ),
    )
    scheduler.observe_stage_result(
        candidate_id="fiscal-1",
        task_family="policy",
        domain="fiscal",
        tenant_hash="tenant",
        stage_level=4,
        cheap_signal=CheapSignalVector(expected_value_proxy=0.7, expected_information_gain=0.3),
        actual_objective_value=0.8,
        actual_promising=True,
        duration_seconds=1.0,
        compute_cost_usd=1.0,
        compute_cost_origin="reported",
    )
    scheduler.observe_stage_result(
        candidate_id="labor-1",
        task_family="policy",
        domain="labor",
        tenant_hash="tenant",
        stage_level=4,
        cheap_signal=CheapSignalVector(expected_value_proxy=0.2, expected_information_gain=0.1),
        actual_objective_value=0.3,
        actual_promising=False,
        duration_seconds=1.0,
        compute_cost_usd=1.0,
        compute_cost_origin="reported",
    )

    sliced = scheduler._slice_stage_observations(
        {"task_family": "policy", "domain": "fiscal", "tenant_hash": "tenant"}
    )

    assert [item.candidate_id for item, _weight in sliced] == ["fiscal-1"]


def test_unknown_stage_cost_is_retained_without_training_it_as_zero() -> None:
    scheduler = PredictiveVOIScheduler(
        stage_costs={3: Decimal("0.4")},
        training_config=VOITrainingConfig(min_stage_observations=2),
    )
    for index in range(2):
        scheduler.observe_stage_result(
            candidate_id=f"unknown-cost-{index}",
            stage_level=3,
            domain="fiscal",
            tenant_hash="tenant",
            actual_objective_value=0.7,
            actual_promising=True,
            duration_seconds=1.0,
            compute_cost_usd=None,
            compute_cost_origin="unknown",
        )

    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="future",
                next_level=3,
                expected_value_proxy=0.8,
                expected_information_gain=0.2,
                context={
                    "transfer_context": type(
                        "Transfer",
                        (),
                        {"task_family": "policy", "domain": "fiscal", "tenant_hash": "tenant"},
                    )()
                },
            )
        ],
        _budget(),
        ParetoSnapshot(),
    )[0]

    assert all(observation.compute_cost_usd is None for observation in scheduler._observations)
    assert all(
        observation.compute_cost_origin == "unknown" for observation in scheduler._observations
    )
    assert decision.economics.estimated_cost_usd == 0.4
    assert decision.economics.estimated_cost_basis == "stage_cost_configuration"


def test_estimated_stage_costs_can_train_only_the_heuristic_cost_model() -> None:
    scheduler = PredictiveVOIScheduler(
        stage_costs={3: Decimal("0.05")},
        training_config=VOITrainingConfig(min_stage_observations=2),
    )
    for index, amount in enumerate((0.5, 0.6)):
        scheduler.observe_stage_result(
            candidate_id=f"estimated-cost-{index}",
            stage_level=3,
            domain="fiscal",
            tenant_hash="tenant",
            actual_objective_value=0.7,
            actual_promising=True,
            duration_seconds=1.0,
            compute_cost_usd=amount,
            compute_cost_origin="estimated",
        )

    decision = scheduler.prioritize(
        [
            _ticket(
                candidate_hash="future",
                next_level=3,
                expected_value_proxy=0.8,
                expected_information_gain=0.2,
                context={
                    "transfer_context": type(
                        "Transfer",
                        (),
                        {"task_family": "policy", "domain": "fiscal", "tenant_hash": "tenant"},
                    )()
                },
            )
        ],
        _budget(),
        ParetoSnapshot(),
    )[0]

    assert decision.economics.estimated_cost_basis == "estimated_history_heuristic"
    assert decision.economics.estimated_cost_usd > 0.05
