"""Delayed-label degradation replay tests for the canonical DDM package."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from polisyos.ddm.detectors import (
    BinaryPredictionRecord,
    LabeledBinaryPrediction,
    LabeledRegressionPrediction,
    RegressionLossEstimate,
    estimate_binary_classification_degradation,
    estimate_regression_loss_degradation,
    monitor_realized_binary_performance,
    monitor_realized_regression_performance,
)
from polisyos.ddm.integration import (
    DriftAndDegradationMonitor,
    MetricDirection,
    PerformanceDegradationEvent,
    ReadinessState,
)
from polisyos.ddm.readiness import MetricBudgetPolicy

_TIME = datetime(2026, 4, 26, tzinfo=UTC)
_ROUTES = ("estimated_binary", "estimated_regression", "realized_binary", "realized_regression")


def _accuracy_budget() -> MetricBudgetPolicy:
    return MetricBudgetPolicy(
        model_id="model",
        model_version="v1",
        metric="accuracy",
        metric_direction=MetricDirection.HIGHER_IS_BETTER,
        reference_value=0.90,
        minimum_acceptable_value=0.80,
    )


def _loss_budget() -> MetricBudgetPolicy:
    return MetricBudgetPolicy(
        model_id="model",
        model_version="v1",
        metric="mae",
        metric_direction=MetricDirection.LOWER_IS_BETTER,
        reference_value=0.5,
        maximum_acceptable_value=1.0,
    )


def _produce_performance(
    route: str,
    subjects: tuple[tuple[str, str], ...],
    *,
    budget: MetricBudgetPolicy | None = None,
    observed_value: float | None = None,
    label: float = 0.0,
) -> PerformanceDegradationEvent:
    identities = [
        {"request_id": f"r{index}", "model_id": model_id, "model_version": version}
        for index, (model_id, version) in enumerate(subjects)
    ]
    if route.endswith("binary"):
        budget = _accuracy_budget() if budget is None else budget
        probability = 0.95 if observed_value is None else observed_value
        if route == "estimated_binary":
            return estimate_binary_classification_degradation(
                predictions=[
                    BinaryPredictionRecord(timestamp=_TIME, probability=probability, **row)
                    for row in identities
                ],
                budget=budget,
                timestamp=_TIME,
            )
        return monitor_realized_binary_performance(
            records=[
                LabeledBinaryPrediction(
                    prediction_timestamp=_TIME,
                    label_timestamp=_TIME,
                    probability=probability,
                    label=1,
                    **row,
                )
                for row in identities
            ],
            budget=budget,
            timestamp=_TIME,
        )

    budget = _loss_budget() if budget is None else budget
    value = 0.4 if observed_value is None else observed_value
    if route == "estimated_regression":
        return estimate_regression_loss_degradation(
            losses=[
                RegressionLossEstimate(timestamp=_TIME, predicted_loss=value, **row)
                for row in identities
            ],
            budget=budget,
            timestamp=_TIME,
        )
    return monitor_realized_regression_performance(
        records=[
            LabeledRegressionPrediction(
                prediction_timestamp=_TIME,
                label_timestamp=_TIME,
                prediction=value,
                label=label,
                **row,
            )
            for row in identities
        ],
        budget=budget,
        timestamp=_TIME,
    )


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize(
    "subjects",
    [
        (("foreign", "v1"),),
        (("model", "v2"),),
        (("model", "v1"), ("foreign", "v2")),
        (("model", "v2"), ("model", "v1")),
    ],
)
def test_performance_producers_refuse_foreign_and_mixed_subjects(
    route: str, subjects: tuple[tuple[str, str], ...]
) -> None:
    with pytest.raises(ValueError, match="model identity mismatch"):
        _produce_performance(route, subjects)


@pytest.mark.parametrize(
    ("route", "estimate"),
    [
        ("estimated_binary", 0.95),
        ("estimated_regression", 0.4),
        ("realized_binary", 1.0),
        ("realized_regression", 0.4),
    ],
)
def test_matching_performance_evidence_round_trips_to_a_fresh_monitor(
    route: str, estimate: float
) -> None:
    event = _produce_performance(route, (("model", "v1"), ("model", "v1")))
    fresh = PerformanceDegradationEvent.model_validate_json(event.model_dump_json())
    result = DriftAndDegradationMonitor().evaluate_window(
        model_id="model", model_version="v1", degradation_event=fresh, timestamp=_TIME
    )

    assert fresh == event
    assert fresh.current_estimate == pytest.approx(estimate)
    assert fresh.budget_used == 0.0
    assert result.readiness_event.readiness_state is ReadinessState.R4
    assert result.degradation_event is not None
    assert result.registry_record is None


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("size", [1, 2])
@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_observations_cannot_produce_degradation(
    route: str, size: int, nonfinite: float
) -> None:
    with pytest.raises(ValueError, match=r"finite|less than or equal to|greater than or equal to"):
        _produce_performance(route, (("model", "v1"),) * size, observed_value=nonfinite)


@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_regression_labels_cannot_produce_degradation(nonfinite: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        _produce_performance("realized_regression", (("model", "v1"),), label=nonfinite)


@pytest.mark.parametrize("route", ["estimated_regression", "realized_regression"])
def test_finite_observations_with_overflowing_mean_cannot_produce_degradation(route: str) -> None:
    with pytest.raises(ValueError, match="finite"):
        _produce_performance(route, (("model", "v1"),) * 2, observed_value=1e308)


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("field", ["reference_value", "maximum_acceptable_value"])
@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), -float("inf")])
def test_performance_producers_refuse_nonfinite_budget(
    route: str, field: str, nonfinite: float
) -> None:
    budget = _accuracy_budget() if route.endswith("binary") else _loss_budget()
    payload = budget.model_dump() | {field: nonfinite}
    with pytest.raises(ValueError, match="finite"):
        MetricBudgetPolicy.model_validate(payload)

    # A previously constructed object can carry an unchecked update. Its
    # values must still fail the producer's arithmetic admission.
    modified = budget.model_copy(update={field: nonfinite})
    with pytest.raises(ValueError, match="finite"):
        _produce_performance(route, (("model", "v1"),), budget=modified)


def test_finite_regression_components_with_overflowing_error_are_refused() -> None:
    with pytest.raises(ValueError, match="finite"):
        _produce_performance(
            "realized_regression", (("model", "v1"),), observed_value=1e308, label=-1e308
        )


def test_unchecked_budget_direction_cannot_reverse_performance_arithmetic() -> None:
    budget = _accuracy_budget().model_copy(update={"maximum_acceptable_value": 1.0})
    observations = (("model", "v1"),)
    canonical = _produce_performance(
        "estimated_binary", observations, budget=budget, observed_value=0.7
    )
    assert canonical.metric_direction is MetricDirection.HIGHER_IS_BETTER
    assert canonical.budget_used == 1.0

    copied_budget = budget.model_copy(update={"metric_direction": "higher_is_better"})
    from_unchecked = _produce_performance(
        "estimated_binary", observations, budget=copied_budget, observed_value=0.7
    )
    assert from_unchecked == canonical


@pytest.mark.parametrize("via_copy", [False, True])
def test_estimated_binary_refuses_unchecked_nonfinite_threshold(via_copy: bool) -> None:
    prediction = BinaryPredictionRecord(
        request_id="prediction",
        timestamp=_TIME,
        model_id="model",
        model_version="v1",
        probability=0.02,
        threshold=0.01,
    )
    budget = _accuracy_budget()
    baseline = estimate_binary_classification_degradation(
        predictions=[prediction], budget=budget, timestamp=_TIME
    )
    assert baseline.current_estimate == 0.02
    assert baseline.budget_used == 1.0

    if via_copy:
        prediction = prediction.model_copy(update={"threshold": float("nan")})
    else:
        prediction.threshold = float("nan")

    with pytest.raises(ValueError, match="finite"):
        estimate_binary_classification_degradation(
            predictions=[prediction], budget=budget, timestamp=_TIME
        )


@pytest.mark.parametrize("via_copy", [False, True])
def test_realized_binary_refuses_unchecked_nonfinite_probability(via_copy: bool) -> None:
    record = LabeledBinaryPrediction(
        request_id="labeled",
        prediction_timestamp=_TIME,
        label_timestamp=_TIME,
        model_id="model",
        model_version="v1",
        probability=0.95,
        label=0,
    )
    budget = _accuracy_budget()
    baseline = monitor_realized_binary_performance(records=[record], budget=budget, timestamp=_TIME)
    assert baseline.current_estimate == 0.0
    assert baseline.budget_used == 1.0

    if via_copy:
        record = record.model_copy(update={"probability": float("nan")})
    else:
        record.probability = float("nan")

    with pytest.raises(ValueError, match="finite"):
        monitor_realized_binary_performance(records=[record], budget=budget, timestamp=_TIME)


def test_realized_rmse_preserves_historical_finite_operation() -> None:
    records = [
        LabeledRegressionPrediction(
            request_id=f"rmse-{index}",
            prediction_timestamp=_TIME,
            label_timestamp=_TIME,
            model_id="model",
            model_version="v1",
            prediction=value,
            label=0.0,
        )
        for index, value in enumerate([0.6550977748456746, 0.18802052046832973])
    ]
    event = monitor_realized_regression_performance(
        records=records,
        budget=_loss_budget().model_copy(update={"metric": "rmse"}),
        metric="rmse",
        timestamp=_TIME,
    )
    assert event.current_estimate == 0.48192572598115974


def test_estimated_performance_event_uses_calibrated_probabilities_before_labels() -> None:
    predictions = [
        BinaryPredictionRecord(
            request_id=f"r-{index}",
            timestamp=datetime(2026, 4, 1, tzinfo=UTC),
            model_id="model",
            model_version="v1",
            probability=0.88,
        )
        for index in range(40)
    ]

    event = estimate_binary_classification_degradation(
        predictions=predictions,
        budget=_accuracy_budget(),
        label_delay_days=[1.0, 2.0, 3.0, 4.0, 5.0],
        calibration_id="calib-1",
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert event.source == "estimated_performance"
    assert event.estimator == "cbpe"
    assert event.current_estimate == pytest.approx(0.88)
    assert event.budget_used == pytest.approx(0.2)
    assert event.label_delay_days_p50 == 3.0
    assert event.label_delay_days_p90 == 4.6


def test_realized_performance_event_reports_label_delay_and_budget() -> None:
    prediction_time = datetime(2026, 4, 1, tzinfo=UTC)
    records = [
        LabeledBinaryPrediction(
            request_id=f"ok-{index}",
            prediction_timestamp=prediction_time,
            label_timestamp=prediction_time + timedelta(days=2),
            model_id="model",
            model_version="v1",
            probability=0.9,
            label=1,
        )
        for index in range(36)
    ] + [
        LabeledBinaryPrediction(
            request_id=f"bad-{index}",
            prediction_timestamp=prediction_time,
            label_timestamp=prediction_time + timedelta(days=4),
            model_id="model",
            model_version="v1",
            probability=0.9,
            label=0,
        )
        for index in range(4)
    ]

    event = monitor_realized_binary_performance(
        records=records,
        budget=_accuracy_budget(),
        timestamp=datetime(2026, 4, 26, tzinfo=UTC),
    )

    assert event.source == "realized_performance"
    assert event.current_estimate == 0.9
    assert event.label_delay_days_p50 == 2.0
    assert event.label_delay_days_p90 == pytest.approx(2.2)
    assert event.budget_used >= 0.0
