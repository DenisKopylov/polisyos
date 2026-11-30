"""Readiness mapping acceptance tests for DDM."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from functools import partial

import pytest

from polisyos.ddm.detectors import FeatureContract, adapt_shift_event, evaluate_data_quality
from polisyos.ddm.integration import (
    AffectedSlice,
    DataQualitySignal,
    DriftAndDegradationMonitor,
    MetricDirection,
    MonitoringWindow,
    PerformanceDegradationEvent,
    ReadinessState,
    ShiftDetectedEvent,
)
from polisyos.ddm.readiness import ReadinessPolicy, map_readiness, metric_budget_used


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


@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_numeric_feature_is_a_hard_failure_for_a_fresh_monitor(
    nonfinite: float,
) -> None:
    timestamp = datetime(2026, 4, 26, tzinfo=UTC)
    contract = FeatureContract(feature="age", dtype="number", min_value=0, max_value=100)
    quality = evaluate_data_quality(
        records=[{"age": 24.0}, {"age": nonfinite}],
        contracts=[contract],
        model_id="model",
        model_version="v1",
        timestamp=timestamp,
    )
    fresh = DataQualitySignal.model_validate_json(quality.model_dump_json())
    readiness = (
        DriftAndDegradationMonitor()
        .evaluate_window(
            model_id="model", model_version="v1", data_quality_signals=[fresh], timestamp=timestamp
        )
        .readiness_event
    )

    assert fresh.violations == ["age: 1 non-finite numeric values"]
    assert fresh.risk_score == 1.0
    assert readiness.readiness_state is ReadinessState.R0
    assert readiness.promotion_allowed is False


@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), -float("inf")])
def test_undefined_intervals_and_risk_are_refused_before_clipping(nonfinite: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        metric_budget_used(
            metric_direction=MetricDirection.LOWER_IS_BETTER,
            reference_value=1.0,
            current_estimate=1.1,
            confidence_interval_95=(1.0, nonfinite),
            maximum_acceptable_value=2.0,
        )
    with pytest.raises(ValueError, match="finite"):
        map_readiness(model_id="model", model_version="v1", critical_slice_budget_used=nonfinite)


@pytest.mark.parametrize("via_copy", [False, True])
def test_data_quality_refuses_a_feature_contract_with_unchecked_nonfinite_bound(
    via_copy: bool,
) -> None:
    contract = FeatureContract(feature="age", dtype="number", min_value=0, max_value=100)
    evaluate = partial(
        evaluate_data_quality, records=[{"age": 101}], model_id="model", model_version="v1"
    )
    baseline = evaluate(contracts=[contract])
    assert baseline.hard_failure
    assert baseline.violations == ["age: 1 range errors"]

    if via_copy:
        contract = contract.model_copy(update={"max_value": float("nan")})
    else:
        contract.max_value = float("nan")

    with pytest.raises(ValueError, match="finite"):
        evaluate(contracts=[contract])


def test_absent_required_metric_estimate_is_refused_before_clipping() -> None:
    with pytest.raises(ValueError, match="finite"):
        metric_budget_used(
            metric_direction=MetricDirection.LOWER_IS_BETTER,
            reference_value=1.0,
            current_estimate=None,  # type: ignore[arg-type]
            confidence_interval_95=(1.0, 1.0),
            maximum_acceptable_value=2.0,
        )


def test_unknown_metric_direction_is_refused_before_choosing_a_bound() -> None:
    with pytest.raises(ValueError, match="MetricDirection"):
        metric_budget_used(
            metric_direction="unknown",  # type: ignore[arg-type]
            reference_value=1.0,
            current_estimate=1.0,
            confidence_interval_95=(1.0, 1.0),
            maximum_acceptable_value=2.0,
        )


def test_monitor_refuses_invalid_quality_risk_after_a_valid_predecessor() -> None:
    quality = evaluate_data_quality(
        records=[{"age": 32}],
        contracts=[FeatureContract(feature="age", dtype="number")],
        model_id="model",
        model_version="v1",
    )
    evaluate = partial(
        DriftAndDegradationMonitor().evaluate_window, model_id="model", model_version="v1"
    )
    assert (
        evaluate(data_quality_signals=[quality]).readiness_event.readiness_state
        is ReadinessState.R4
    )

    invalid = quality.model_copy(update={"signal_id": "invalid", "risk_score": float("nan")})
    with pytest.raises(ValueError, match="finite"):
        evaluate(data_quality_signals=[quality, invalid])


def test_readiness_refuses_invalid_shift_risk_after_a_valid_predecessor() -> None:
    shift = adapt_shift_event(_shift(0.72))
    evaluate = partial(map_readiness, model_id="model", model_version="v1")
    assert evaluate(shift_events=[shift]).readiness_state is ReadinessState.R3

    invalid = shift.model_copy(update={"event_id": "invalid"})
    invalid.risk_score = float("nan")
    with pytest.raises(ValueError, match="finite"):
        evaluate(shift_events=[shift, invalid])


def test_finite_budget_inputs_with_overflowing_span_or_loss_are_refused() -> None:
    calculate = partial(
        metric_budget_used,
        metric_direction=MetricDirection.HIGHER_IS_BETTER,
        reference_value=1e308,
        current_estimate=0.0,
    )
    with pytest.raises(ValueError, match="finite"):
        calculate(confidence_interval_95=(0.0, 1.0), minimum_acceptable_value=-1e308)
    with pytest.raises(ValueError, match="finite"):
        calculate(confidence_interval_95=(-1e308, 1.0), minimum_acceptable_value=0.0)


@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_historical_event_payload_is_refused_at_readback(nonfinite: float) -> None:
    payload = {
        "event_id": "degrade-nonfinite",
        "timestamp": "2026-04-26T00:00:00Z",
        "model_id": "model",
        "model_version": "v1",
        "metric": "mae",
        "metric_direction": "lower_is_better",
        "source": "realized_performance",
        "estimator": "delayed_label_metric",
        "reference_value": 1.0,
        "maximum_acceptable_value": 2.0,
        "current_estimate": 1.0,
        "confidence_interval_95": [0.0, nonfinite],
        "budget_used": 0.0,
    }
    with pytest.raises(ValueError, match="finite"):
        PerformanceDegradationEvent.model_validate_json(json.dumps(payload))
