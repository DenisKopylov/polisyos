"""Self-normalized inverse-probability weighting for backtest bias diagnostics."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class IPWResult:
    """Result of inverse probability weighting correction."""

    raw_estimate: float
    ipw_estimate: float
    effective_sample_size: float
    max_weight: float
    weight_variance: float


def compute_propensity_weights(
    treatment: list[int] | np.ndarray,
    covariates: np.ndarray,
    *,
    clip_min: float = 0.01,
    clip_max: float = 0.99,
) -> np.ndarray:
    """Estimate propensity scores via logistic regression (scipy) or fallback.

    Parameters
    ----------
    treatment:
        Binary treatment indicator (0/1).
    covariates:
        2D array of covariates (n_samples, n_features).
    clip_min/clip_max:
        Propensity score clipping bounds to avoid extreme weights.
    """
    t = _binary_treatment_vector(treatment)
    X = np.asarray(covariates, dtype=float)

    if X.ndim == 1:
        X = X.reshape(-1, 1)
    if X.ndim != 2 or X.shape[0] != t.size:
        raise ValueError("covariates must have one row per treatment observation")
    if not np.all(np.isfinite(X)):
        raise ValueError("covariates must contain only finite values")
    if not (np.isfinite(clip_min) and np.isfinite(clip_max) and 0.0 < clip_min < clip_max < 1.0):
        raise ValueError("propensity clipping bounds must satisfy 0 < clip_min < clip_max < 1")

    # Simple logistic via scipy or fallback to prevalence
    try:
        from scipy.optimize import minimize
        from scipy.special import expit

        def neg_log_lik(beta):
            z = X @ beta[1:] + beta[0]
            p = expit(z)
            p = np.clip(p, 1e-10, 1 - 1e-10)
            return -np.sum(t * np.log(p) + (1 - t) * np.log(1 - p))

        beta0 = np.zeros(X.shape[1] + 1)
        result = minimize(neg_log_lik, beta0, method="BFGS")
        z = X @ result.x[1:] + result.x[0]
        scores = expit(z)
    except ImportError:
        # Fallback: constant propensity = prevalence
        scores = np.full(len(t), np.mean(t))

    return np.clip(scores, clip_min, clip_max)


def ipw_estimate(
    outcomes: list[float] | np.ndarray,
    treatment: list[int] | np.ndarray,
    propensity_scores: np.ndarray,
) -> IPWResult:
    """Compute a self-normalized (Hájek) IPW treatment effect estimate.

    Parameters
    ----------
    outcomes:
        Observed outcome values.
    treatment:
        Binary treatment indicator.
    propensity_scores:
        Estimated P(T=1|X) for each unit.

    The arm estimates divide by their observed inverse-weight totals, so this is
    the Hájek estimator rather than the unnormalized Horvitz-Thompson estimator.
    """
    y = np.asarray(outcomes, dtype=float).ravel()
    t = _binary_treatment_vector(treatment)
    ps = np.asarray(propensity_scores, dtype=float).ravel()
    if y.size != t.size or ps.size != t.size:
        raise ValueError("outcomes, treatment, and propensity scores must have equal lengths")
    if not np.all(np.isfinite(y)):
        raise ValueError("outcomes must contain only finite values")
    if not np.all(np.isfinite(ps)) or np.any((ps <= 0.0) | (ps >= 1.0)):
        raise ValueError("propensity scores must be finite and strictly between zero and one")

    # Raw ATE
    treated_mask = t == 1
    control_mask = t == 0
    raw_treated = float(np.mean(y[treated_mask])) if np.any(treated_mask) else 0.0
    raw_control = float(np.mean(y[control_mask])) if np.any(control_mask) else 0.0
    raw_estimate = raw_treated - raw_control

    # IPW weights
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        weights = np.where(t == 1, 1.0 / ps, 1.0 / (1.0 - ps))
    if not np.all(np.isfinite(weights)):
        raise ValueError("propensity scores produced non-finite inverse weights")

    # Self-normalized inverse-probability arm means (Hájek estimator).
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        ipw_treated = float(np.sum(t * y * weights)) / float(np.sum(t * weights))
        ipw_control = float(np.sum((1 - t) * y * weights)) / float(np.sum((1 - t) * weights))
        ipw_est = ipw_treated - ipw_control

    # Diagnostics
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        ess = float(np.sum(weights) ** 2 / np.sum(weights**2))
        max_weight = float(np.max(weights))
        weight_variance = float(np.var(weights))
    if not np.all(np.isfinite([raw_estimate, ipw_est, ess, max_weight, weight_variance])):
        raise ValueError("IPW produced a non-finite estimate or diagnostic")

    return IPWResult(
        raw_estimate=raw_estimate,
        ipw_estimate=ipw_est,
        effective_sample_size=ess,
        max_weight=max_weight,
        weight_variance=weight_variance,
    )


def _binary_treatment_vector(treatment: list[int] | np.ndarray) -> np.ndarray:
    """Validate a non-empty binary treatment vector with both exposure arms."""
    values = np.asarray(treatment, dtype=float).ravel()
    if values.size == 0 or not np.all(np.isfinite(values)):
        raise ValueError("treatment must be a non-empty finite binary vector")
    if not np.all((values == 0.0) | (values == 1.0)):
        raise ValueError("treatment values must be binary 0/1")
    if not np.any(values == 0.0) or not np.any(values == 1.0):
        raise ValueError("treatment must include both 0 and 1 observations")
    return values
