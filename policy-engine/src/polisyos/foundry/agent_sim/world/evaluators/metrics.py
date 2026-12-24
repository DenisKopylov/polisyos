"""Family-aware evaluation metrics for truth-centric worlds."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np


def _numeric_array(value: Any, *, name: str) -> np.ndarray:
    try:
        array = np.asarray(value, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"evaluation_metric_{name}_not_numeric") from exc
    if array.size == 0:
        raise ValueError(f"evaluation_metric_{name}_empty")
    if not np.isfinite(array).all():
        raise ValueError(f"evaluation_metric_{name}_non_finite")
    return array


def _same_shape(lhs: np.ndarray, rhs: np.ndarray, *, metric: str) -> None:
    if lhs.shape != rhs.shape:
        raise ValueError(f"evaluation_metric_{metric}_shape_mismatch")


def _wasserstein_1d(lhs: np.ndarray, rhs: np.ndarray) -> float:
    left = np.sort(_numeric_array(lhs, name="wasserstein_truth"))
    right = np.sort(_numeric_array(rhs, name="wasserstein_prediction"))
    if left.ndim != 1 or right.ndim != 1:
        raise ValueError("evaluation_metric_wasserstein_requires_vectors")
    if left.shape != right.shape:
        grid = np.linspace(
            0.0, 1.0, max(left.shape[0], right.shape[0]), endpoint=False
        ) + 0.5 / max(left.shape[0], right.shape[0])
        left = np.quantile(left, grid)
        right = np.quantile(right, grid)
    return float(np.mean(np.abs(left - right)))


def _binary_log_loss(labels: np.ndarray, probs: np.ndarray) -> float:
    clipped = _numeric_array(probs, name="classification_probability")
    y = _numeric_array(labels, name="classification_label")
    _same_shape(y, clipped, metric="classification")
    if np.any((y != 0.0) & (y != 1.0)):
        raise ValueError("evaluation_metric_classification_label_not_binary")
    if np.any((clipped < 0.0) | (clipped > 1.0)):
        raise ValueError("evaluation_metric_classification_probability_out_of_range")
    clipped = np.clip(clipped, 1.0e-8, 1.0 - 1.0e-8)
    return float(-np.mean(y * np.log(clipped) + (1.0 - y) * np.log(1.0 - clipped)))


def _brier_score(labels: np.ndarray, probs: np.ndarray) -> float:
    y = _numeric_array(labels, name="classification_label")
    p = _numeric_array(probs, name="classification_probability")
    _same_shape(y, p, metric="classification")
    if np.any((y != 0.0) & (y != 1.0)):
        raise ValueError("evaluation_metric_classification_label_not_binary")
    if np.any((p < 0.0) | (p > 1.0)):
        raise ValueError("evaluation_metric_classification_probability_out_of_range")
    return float(np.mean((p - y) ** 2))


def _pinball_loss(values: np.ndarray, prediction: np.ndarray, quantile: float) -> float:
    actual = _numeric_array(values, name="quantile_truth")
    forecast = _numeric_array(prediction, name="quantile_prediction")
    _same_shape(actual, forecast, metric="quantile")
    if not np.isfinite(quantile) or not 0.0 < quantile < 1.0:
        raise ValueError("evaluation_metric_quantile_out_of_range")
    diff = actual - forecast
    return float(np.mean(np.maximum(quantile * diff, (quantile - 1.0) * diff)))


def evaluate_prediction(
    *,
    target_name: str,
    truth_payload: Mapping[str, Any],
    prediction: Any,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Compute default metrics for a single truth target."""
    metrics: dict[str, float] = {}
    diagnostics: dict[str, Any] = {"truth_payload_keys": sorted(truth_payload)}

    if target_name == "ml.classification.probability" and isinstance(prediction, Mapping):
        probs = _numeric_array(prediction.get("values"), name="classification_probability")
        labels = _numeric_array(prediction.get("labels"), name="classification_label")
        _same_shape(labels, probs, metric="classification")
        metrics["brier"] = _brier_score(labels, probs)
        metrics["log_loss"] = _binary_log_loss(labels, probs)
        return metrics, diagnostics

    if target_name.startswith("distributional.quantile.") and isinstance(prediction, Mapping):
        quantile_str = target_name.rsplit("p", 1)[-1]
        try:
            quantile = float(quantile_str) / 100.0
        except ValueError as exc:
            raise ValueError("evaluation_metric_quantile_target_invalid") from exc
        pred_value = _numeric_array(prediction.get("value"), name="quantile_prediction")
        truth_value = _numeric_array(truth_payload.get("value"), name="quantile_truth")
        metrics["pinball_loss"] = _pinball_loss(truth_value, pred_value, quantile)
        return metrics, diagnostics

    if target_name == "distributional.cdf" and isinstance(prediction, Mapping):
        truth_values = _numeric_array(truth_payload.get("values"), name="cdf_truth")
        pred_values = _numeric_array(prediction.get("values"), name="cdf_prediction")
        metrics["wasserstein"] = _wasserstein_1d(truth_values, pred_values)
        return metrics, diagnostics

    if target_name == "distributional.pdf" and isinstance(prediction, Mapping):
        truth_values = _numeric_array(truth_payload.get("values"), name="pdf_truth")
        pred_values = _numeric_array(prediction.get("values"), name="pdf_prediction")
        _same_shape(truth_values, pred_values, metric="pdf")
        metrics["l1_error"] = float(np.mean(np.abs(pred_values - truth_values)))
        return metrics, diagnostics

    if "values" in truth_payload:
        truth_values = _numeric_array(truth_payload["values"], name="truth")
        pred_values = _numeric_array(
            prediction["values"]
            if isinstance(prediction, Mapping) and "values" in prediction
            else prediction,
            name="prediction",
        )
        _same_shape(truth_values, pred_values, metric=target_name)
        rmse = float(np.sqrt(np.mean((pred_values - truth_values) ** 2)))
        metrics["rmse"] = rmse
        if target_name.endswith(("cate", "ite", "dynamic_ite", "spatial_ite")):
            metrics["pehe"] = rmse
        return metrics, diagnostics

    if "lower" in truth_payload and "upper" in truth_payload and isinstance(prediction, Mapping):
        lower = _numeric_array(truth_payload["lower"], name="interval_truth_lower")
        upper = _numeric_array(truth_payload["upper"], name="interval_truth_upper")
        pred_lower = _numeric_array(prediction.get("lower"), name="interval_prediction_lower")
        pred_upper = _numeric_array(prediction.get("upper"), name="interval_prediction_upper")
        _same_shape(lower, upper, metric="interval_truth")
        _same_shape(pred_lower, pred_upper, metric="interval_prediction")
        _same_shape(lower, pred_lower, metric="interval_comparison")
        if np.any(lower > upper) or np.any(pred_lower > pred_upper):
            raise ValueError("evaluation_metric_interval_bounds_reversed")
        midpoint = 0.5 * (lower + upper)
        coverage = (pred_lower <= midpoint) & (midpoint <= pred_upper)
        metrics["coverage"] = float(np.mean(coverage))
        metrics["mean_interval_width"] = float(np.mean(pred_upper - pred_lower))
        return metrics, diagnostics

    if "value" in truth_payload and np.isscalar(truth_payload["value"]):
        truth_value = _numeric_array(truth_payload["value"], name="scalar_truth").item()
        pred_value = _numeric_array(
            prediction["value"]
            if isinstance(prediction, Mapping) and "value" in prediction
            else prediction,
            name="scalar_prediction",
        ).item()
        metrics["abs_error"] = abs(pred_value - truth_value)
        metrics["squared_error"] = (pred_value - truth_value) ** 2
        return metrics, diagnostics

    return metrics, diagnostics


__all__ = ["evaluate_prediction"]
