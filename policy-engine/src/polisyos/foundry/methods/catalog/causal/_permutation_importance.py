"""Compute sample-scoped permutation evidence for heterogeneous effects."""

from __future__ import annotations

from numbers import Integral
from typing import Any

import numpy as np

DEFAULT_FEATURE_IMPORTANCE_ROWS = 256
DEFAULT_FEATURE_IMPORTANCE_REPEATS = 5


def _positive_integer(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def permutation_profile(
    max_rows: Any,
    repeats: Any,
    *,
    row_name: str = "feature_importance_rows",
    repeat_name: str = "feature_importance_repeats",
) -> tuple[int | None, int]:
    """Resolve per-explanation row and repeat limits before model execution."""
    checked_rows = None if max_rows is None else _positive_integer(max_rows, row_name)
    return checked_rows, _positive_integer(repeats, repeat_name)


def selected_row_indices(
    n_rows: int, max_rows: int | None, rng: np.random.Generator
) -> np.ndarray | None:
    """Select original row positions without replacement or use all rows."""
    if max_rows is None or n_rows <= max_rows:
        return None
    return np.sort(rng.choice(n_rows, size=max_rows, replace=False))


def permutation_feature_importances(
    estimator: Any,
    X: np.ndarray,
    *,
    seed: int,
    feature_names: list[str],
    repeats: int = DEFAULT_FEATURE_IMPORTANCE_REPEATS,
    max_rows: int | None = DEFAULT_FEATURE_IMPORTANCE_ROWS,
    minimum_total: float = 1e-10,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return the rankings and the actual scope and completeness of their calculation."""
    max_rows, repeats = permutation_profile(max_rows, repeats)
    if not np.isfinite(minimum_total) or minimum_total < 0:
        raise ValueError("minimum_total must be finite and nonnegative")
    raw = np.asarray(X)
    if raw.ndim != 2:
        raise ValueError("feature importance input must be two-dimensional")
    rng = np.random.default_rng(seed)
    n_rows, n_columns = raw.shape
    subset = selected_row_indices(n_rows, max_rows, rng)
    # Convert only the chosen rows. The fitted effect model and its complete
    # population remain unchanged by this explanation-specific sampling.
    X_eval = np.asarray(raw if subset is None else raw[subset], dtype=float)
    record: dict[str, Any] = {
        "method": "permutation",
        "algorithm_version": "permutation_effect_sensitivity.v2",
        "numpy_version": np.__version__,
        "input_rows": n_rows,
        "selected_rows": int(X_eval.shape[0]),
        "evaluated_rows": None,
        "sampling": "uniform_without_replacement" if subset is not None else "all_rows",
        "max_rows": max_rows,
        "seed": seed,
        "requested_repeats_per_feature": repeats,
        "minimum_total": minimum_total,
        "completed_repeats_per_feature": [0] * n_columns,
        "status": "not_evaluated",
        "limitation": "sample_may_omit_rare_subgroups" if subset is not None else None,
    }
    if not n_rows or not n_columns:
        record["status"] = "empty_input"
        return [], record
    try:
        baseline = np.asarray(estimator.effect(X_eval), dtype=float).reshape(-1)
    except Exception:
        record["status"] = "baseline_failed"
        return [], record
    if baseline.shape[0] != X_eval.shape[0] or not np.isfinite(baseline).all():
        record["status"] = "baseline_invalid"
        return [], record
    record["evaluated_rows"] = int(X_eval.shape[0])

    scores = np.zeros(n_columns, dtype=float)
    completed: list[int] = record["completed_repeats_per_feature"]
    for column_idx in range(n_columns):
        deltas: list[float] = []
        for _ in range(repeats):
            permuted = np.array(X_eval, copy=True)
            permuted[:, column_idx] = permuted[rng.permutation(permuted.shape[0]), column_idx]
            try:
                prediction = np.asarray(estimator.effect(permuted), dtype=float).reshape(-1)
            except Exception:
                continue
            if prediction.shape[0] != baseline.shape[0] or not np.isfinite(prediction).all():
                continue
            with np.errstate(over="ignore", invalid="ignore"):
                delta = float(np.mean((prediction - baseline) ** 2))
            if not np.isfinite(delta):
                continue
            deltas.append(delta)
        completed[column_idx] = len(deltas)
        if deltas:
            scores[column_idx] = max(0.0, float(np.mean(deltas)))

    incomplete = any(count != repeats for count in completed)
    record["status"] = "incomplete" if incomplete else "complete"
    if incomplete:
        return [], record
    if float(np.sum(np.abs(scores))) <= minimum_total:
        return [], record

    output: list[dict[str, Any]] = []
    for rank, idx in enumerate(np.argsort(-np.abs(scores)), start=1):
        index = int(idx)
        name = feature_names[index] if index < len(feature_names) else f"x{index}"
        output.append(
            {
                "feature_name": name,
                "importance_score": float(abs(scores[index])),
                "importance_rank": rank,
                "method": "permutation",
                "metadata": {
                    "evaluation": {
                        "input_rows": n_rows,
                        "algorithm_version": record["algorithm_version"],
                        "selected_rows": record["selected_rows"],
                        "evaluated_rows": record["evaluated_rows"],
                        "sampling": record["sampling"],
                        "max_rows": max_rows,
                        "seed": seed,
                        "requested_repeats": repeats,
                        "completed_repeats": completed[index],
                        "status": record["status"],
                        "limitation": record["limitation"],
                    }
                },
            }
        )
    return output, record
