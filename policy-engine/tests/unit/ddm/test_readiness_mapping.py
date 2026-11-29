"""Readiness mapping acceptance tests for DDM."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import partial

import pytest

from polisyos.ddm.detectors import FeatureContract, adapt_shift_event, evaluate_data_quality
from polisyos.ddm.integration import (
    AffectedSlice,
    MetricDirection,
    MonitoringWindow,
    PerformanceDegradationEvent,
    ReadinessState,
    ShiftDetectedEvent,
)
from polisyos.ddm.readiness import ReadinessPolicy, map_readiness


def test_metric_budget_policy_has_one_canonical_contract_owner() -> None:
    import polisyos.ddm.readiness as readiness
    from polisyos.ddm.contracts.metric_budget import (
        MetricBudgetPolicy as CanonicalMetricBudgetPolicy,
    )
    from polisyos.ddm.readiness import MetricBudgetPolicy as PublicMetricBudgetPolicy
    from polisyos.ddm.readiness import readiness_mapper

    assert PublicMetricBudgetPolicy is CanonicalMetricBudgetPolicy
    assert readiness_mapper.MetricBudgetPolicy is CanonicalMetricBudgetPolicy
    assert "MetricBudgetPolicy" in readiness.__all__
    assert "MetricBudgetPolicy" in readiness_mapper.__all__

    policy = CanonicalMetricBudgetPolicy(
        model_id="model",
        model_version="v1",
        metric="accuracy",
        metric_direction=MetricDirection.HIGHER_IS_BETTER,
        reference_value=0.90,
        minimum_acceptable_value=0.80,
    )
    assert policy.model_dump() == {
        "model_id": "model",
        "model_version": "v1",
        "metric": "accuracy",
        "metric_direction": MetricDirection.HIGHER_IS_BETTER,
        "reference_value": 0.90,
        "minimum_acceptable_value": 0.80,
        "maximum_acceptable_value": None,
    }

    with pytest.raises(ValueError, match="reference_value must be above"):
        CanonicalMetricBudgetPolicy(
            model_id="model",
            model_version="v1",
            metric="accuracy",
            metric_direction=MetricDirection.HIGHER_IS_BETTER,
            reference_value=0.80,
            minimum_acceptable_value=0.80,
        )


def test_readiness_mapper_refuses_unordered_effective_policy() -> None:
    policy = ReadinessPolicy()
    altered = policy.model_copy(update={"ready_threshold": 0.75})
    with pytest.raises(ValueError, match="thresholds must increase"):
        map_readiness(
            model_id="model",
            model_version="v1",
            policy=altered,
            timestamp=datetime(2026, 4, 26, tzinfo=UTC),
        )


def _window() -> MonitoringWindow:
    return MonitoringWindow(
        start=datetime(2026, 4, 1, tzinfo=UTC),
        end=datetime(2026, 4, 2, tzinfo=UTC),
        n=100,
    )


def _shift(severity: float) -> ShiftDetectedEvent:
    return ShiftDetectedEvent(
        event_id="shift-1",
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
        model_id="model",
        model_version="v1",
        detector_id="input_mmd_global_v3",
        detector_family="online_mmd",
        signal="input_shift",
        representation="feature_embedding_v2",
        reference_window=_window(),
        current_window=_window(),
        stationarity_regime_id="SR-1-model-v1",
        calibration_id="calib-1",
        test_statistic=0.2,
        ert=10000,
        empirical_fp_rate=0.001,
        shift_severity=severity,
        affected_slices=[AffectedSlice(slice="region=west", score=0.44)],
    )


def test_drift_only_alert_maps_to_watch_not_r0() -> None:
    readiness = map_readiness(
        model_id="model",
        model_version="v1",
        shift_events=[adapt_shift_event(_shift(0.72))],
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert readiness.readiness_state == ReadinessState.R3
    assert readiness.promotion_allowed is True
    assert readiness.affected_slices == ["region=west"]


def test_zero_high_risk_threshold_still_requires_an_active_shift() -> None:
    policy = ReadinessPolicy(high_risk_shift_threshold=0.0)
    shift = adapt_shift_event(_shift(0.10))
    evaluate = partial(
        map_readiness,
        model_id="model",
        model_version="v1",
        policy=policy,
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
    )
    empty = evaluate()
    diagnostic = evaluate(shift_events=[shift.model_copy(update={"diagnostic_only": True})])
    active = evaluate(shift_events=[shift])
    assert empty.readiness_state is diagnostic.readiness_state is ReadinessState.R4
    assert active.readiness_state is ReadinessState.R2


def test_high_metric_budget_maps_to_not_ready_for_expansion() -> None:
    degradation = PerformanceDegradationEvent(
        event_id="degrade-1",
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
        model_id="model",
        model_version="v1",
        metric="accuracy",
        metric_direction=MetricDirection.HIGHER_IS_BETTER,
        source="estimated_performance",
        estimator="cbpe",
        reference_value=0.90,
        minimum_acceptable_value=0.80,
        current_estimate=0.84,
        confidence_interval_95=(0.82, 0.86),
        budget_used=0.80,
    )

    readiness = map_readiness(
        model_id="model",
        model_version="v1",
        degradation_event=degradation,
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert readiness.readiness_state == ReadinessState.R1
    assert readiness.promotion_allowed is False
    assert "freeze_rollout" in readiness.required_actions


def test_hard_data_quality_failure_maps_to_r0() -> None:
    quality = evaluate_data_quality(
        records=[{"age": None}, {"age": 120.0}],
        contracts=[FeatureContract(feature="age", dtype="number", min_value=0, max_value=100)],
        model_id="model",
        model_version="v1",
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
    )

    readiness = map_readiness(
        model_id="model",
        model_version="v1",
        data_quality_signals=[quality],
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert quality.hard_failure is True
    assert readiness.readiness_state == ReadinessState.R0
    assert readiness.promotion_allowed is False
