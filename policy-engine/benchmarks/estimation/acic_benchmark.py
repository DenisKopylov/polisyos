"""Circuit 2: Effect Estimation — ACIC 2016 and synthetic controls.

Evaluates ATE and CATE against OLS, IPW, and difference-in-means baselines.
Reports ATE bias and RMSE among available point estimates, coverage over all
scheduled repetitions, coverage and width among returned intervals, and PEHE
where CATE is available.

The ACIC_DATA_DIR layout selects the ACIC 2016 inputs. With no corpus available,
six synthetic data-generating processes exercise known effects at different
overlap and confounding strengths.

Bar
---
    Mean rank ≤ top-2 across DGPs.
    Maximum deviation from best method ≤ 10% on ATE RMSE.
    No single DGP below top quartile.

Usage
-----
    python benchmarks/estimation/acic_benchmark.py
    python benchmarks/estimation/acic_benchmark.py --json report.json
    python benchmarks/estimation/acic_benchmark.py --n-obs 500 --n-reps 20
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import math
import os
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import TypeAdapter

# ---------------------------------------------------------------------------
# Path bootstrap
# ---------------------------------------------------------------------------

_BENCH_ROOT = Path(__file__).resolve().parent.parent
_SRC = _BENCH_ROOT.parent / "src"
for _p in [str(_SRC), str(_BENCH_ROOT.parent)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ---------------------------------------------------------------------------
# Local imports
# ---------------------------------------------------------------------------

from benchmarks.comparators import (
    REQUIRED_ACCEPTANCE_COMPARATORS,
    ForestDRLearnerComparator,
    build_research_acceptance_comparator_status,
    comparator_degraded_reasons,
    comparator_required_modules,
)
from benchmarks.estimator_profiles import (  # noqa: E402
    ESTIMATION_METHOD_PROFILES,
    benchmark_selection_manifest_from_params,
    external_dml_params,
    policyos_causal_forest_params,
    policyos_forestdr_params,
    policyos_nuisance_params,
    policyos_xlearner_params,
    resolve_estimation_method_profile,
)
from benchmarks.harness import (  # noqa: E402
    BenchmarkCase,
    BenchmarkCircuit,
    BenchmarkHarness,
    BenchmarkReport,
)
from benchmarks.method_registry import build_method_registry, infer_method_group
from benchmarks.policyos_runner import extract_policyos_result, invoke_policyos_method
from benchmarks.replication_evidence import (  # noqa: E402
    BoundIntervalAttempt,
    CaseIntervalPlan,
    IntervalAttempt,
    IntervalReplication,
    interval_observation_digest,
    seed_attempt_ids,
    withhold_interval_metrics,
)
from benchmarks.reporting import build_preflight, build_report_payload, print_preflight
from benchmarks.research_metrics import (
    basic_overlap_diagnostics,
    fit_eval_propensity,
    summarize_calibration_metrics,
    summarize_method_records,
    summarize_overlap_diagnostics,
    summarize_selection_manifest,
)
from benchmarks.runtime import (
    BenchmarkMode,
    BenchmarkTier,
    acceptance_gaps,
    classify_data_source,
    dependency_status,
    env_path_status,
    resolve_mode,
    resolve_tier,
)
from benchmarks.scorecards import (
    build_flagship_scorecard,
    compute_method_presence,
    compute_ranking_summary,
    summarize_method_metrics,
)
from polisyos.foundry.methods.catalog.causal.protocols import (  # noqa: E402
    HTEObservationalData,
)

CIRCUIT = BenchmarkCircuit.ESTIMATION
ACIC_FLAGSHIP_METHOD = "policy_os_xlearner_cf"
ACIC_LITERATURE_ANCHOR = [
    "Dorie et al. (2019). Automated versus Do-It-Yourself Methods for Causal Inference: "
    "Lessons Learned from a Data Analysis Competition.",
    "ACIC 2016/2017 semi-synthetic treatment-effect estimation benchmark.",
]
ACIC_BENCHMARK_ROLES = {
    ACIC_FLAGSHIP_METHOD: "flagship",
    "policy_os_aipw_cf": "production_challenger",
    "policy_os_tmle_cf": "production_challenger",
    "policy_os_causal_forest": "production_challenger",
    "policy_os_drlearner_cf": "exploratory",
    "policy_os_forestdr_cf": "exploratory",
    "external_dml_econml": "exploratory",
}
ACIC_GATE_METHOD_SET = tuple(
    method_name
    for method_name, role in ACIC_BENCHMARK_ROLES.items()
    if role in {"flagship", "production_challenger"}
)
ACIC_BASELINES = ("ols", "ipw", "naive")
_EXPECTED_ACIC_METHODS = (*ACIC_BASELINES, *ACIC_GATE_METHOD_SET)
_REAL_ACIC_MAX_RMSE = 0.30
_REAL_ACIC_MIN_COVERAGE = 0.80
ACIC_PUBLICATION_EVIDENCE_GAPS = (
    "acic_official_corpus_verification_unavailable",
    "acic_independent_comparator_execution_unverified",
)

# Optional real-dataset path (set via environment variable or override)
ACIC_DATA_DIR: Path | None = Path(p) if (p := os.environ.get("ACIC_DATA_DIR", "")) else None


def _acic_nuisance_params(
    tier: BenchmarkTier,
    *,
    seed: int,
) -> dict[str, Any]:
    params = policyos_nuisance_params(tier, seed=seed, hte=False)
    if tier is BenchmarkTier.LOCAL_EVIDENCE:
        params.update(
            {
                "crossfit_folds": 3,
                "propensity_backend": "logistic_regression",
                "propensity_backend_candidates": ["logistic_regression", "histgradientboosting"],
                "outcome_backend": "elastic_net",
                "outcome_backend_candidates": ["elastic_net", "histgradientboosting", "lightgbm"],
                "calibration_mode": "sigmoid",
                "min_calibration_size": 24,
            }
        )
    return params


def _acic_xlearner_params(
    tier: BenchmarkTier,
    *,
    seed: int,
) -> dict[str, Any]:
    params = policyos_xlearner_params(tier, seed=seed)
    params.update(
        {
            "selection_objective": "dr_ate_overlap",
            "split_policy": "holdout_dr_ate_overlap",
            "base_model_candidates": [
                "linear",
                "elastic_net_sparse",
                "gradient_boosting",
            ]
            if tier is BenchmarkTier.LOCAL_EVIDENCE
            else [
                "linear",
                "elastic_net_sparse",
                "gradient_boosting",
                "random_forest",
            ],
        }
    )
    return params


# ---------------------------------------------------------------------------
# Estimation metrics
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class EstimationMetrics:
    ate_true: float
    ate_pred: float
    ate_ci_lower: float
    ate_ci_upper: float
    cate_true: np.ndarray | None
    cate_pred: np.ndarray | None
    method_name: str
    dgp_name: str
    selection_manifest: dict[str, Any] = dataclasses.field(default_factory=dict)
    overlap_diagnostics: dict[str, Any] = dataclasses.field(default_factory=dict)
    failed: bool = False
    fail_reason: str = ""
    ate_interval_reported: bool = True

    @property
    def ate_bias(self) -> float:
        return self.ate_pred - self.ate_true

    @property
    def ci_covers(self) -> bool:
        return self.ate_ci_lower <= self.ate_true <= self.ate_ci_upper

    @property
    def ci_width(self) -> float:
        return self.ate_ci_upper - self.ate_ci_lower

    @property
    def pehe(self) -> float | None:
        if self.cate_true is None or self.cate_pred is None:
            return None
        return float(np.sqrt(np.mean((self.cate_pred - self.cate_true) ** 2)))


# ---------------------------------------------------------------------------
# Synthetic DGPs mimicking ACIC 2016 structure
# ---------------------------------------------------------------------------


def _dgp_linear(
    n: int,
    rng: np.random.Generator,
    *,
    p: int = 10,
    ate: float = 1.0,
    confounding_strength: float = 1.0,
) -> tuple[HTEObservationalData, np.ndarray]:
    """Simple linear DGP with additive confounding.

    Returns (data, cate_true) where cate_true is constant = ate.
    """
    X = rng.standard_normal((n, p))
    # Propensity: sigmoid(alpha @ X)
    alpha = confounding_strength * rng.standard_normal(p) / np.sqrt(p)
    prop = 1 / (1 + np.exp(-X @ alpha))
    T = rng.binomial(1, prop).astype(float)

    beta = rng.standard_normal(p) / np.sqrt(p)
    Y = X @ beta + ate * T + 0.5 * rng.standard_normal(n)

    cate_true = np.full(n, ate)
    data = HTEObservationalData(outcome=Y, treatment=T, covariates=X)
    return data, cate_true


def _dgp_nonlinear(
    n: int,
    rng: np.random.Generator,
    *,
    p: int = 10,
    ate: float = 1.0,
) -> tuple[HTEObservationalData, np.ndarray]:
    """Nonlinear outcome and propensity model."""
    X = rng.standard_normal((n, p))
    alpha = rng.standard_normal(p) / np.sqrt(p)
    prop = 1 / (1 + np.exp(-(X @ alpha + 0.5 * X[:, 0] ** 2)))
    T = rng.binomial(1, np.clip(prop, 0.05, 0.95)).astype(float)

    # Nonlinear outcome: interaction + squared term
    mu = np.sin(X[:, 0]) * X[:, 1] + X[:, 2] ** 2 * 0.3
    Y = mu + ate * T + 0.5 * rng.standard_normal(n)

    cate_true = np.full(n, ate)
    data = HTEObservationalData(outcome=Y, treatment=T, covariates=X)
    return data, cate_true


def _dgp_hte(
    n: int,
    rng: np.random.Generator,
    *,
    p: int = 10,
    base_ate: float = 1.0,
    hte_strength: float = 0.5,
) -> tuple[HTEObservationalData, np.ndarray]:
    """DGP with true CATE variation driven by X[:,0].

    CATE(x) = base_ate + hte_strength * x[0]
    """
    X = rng.standard_normal((n, p))
    alpha = rng.standard_normal(p) / np.sqrt(p)
    prop = 1 / (1 + np.exp(-X @ alpha))
    T = rng.binomial(1, np.clip(prop, 0.05, 0.95)).astype(float)

    cate_true = base_ate + hte_strength * X[:, 0]
    Y = X @ (rng.standard_normal(p) / np.sqrt(p)) + cate_true * T + 0.5 * rng.standard_normal(n)

    data = HTEObservationalData(outcome=Y, treatment=T, covariates=X)
    return data, cate_true


def _dgp_strong_overlap(
    n: int,
    rng: np.random.Generator,
    *,
    p: int = 10,
    ate: float = 0.5,
) -> tuple[HTEObservationalData, np.ndarray]:
    """Near-random-assignment (strong overlap); tests CI calibration."""
    X = rng.standard_normal((n, p))
    T = rng.binomial(1, 0.5, size=n).astype(float)
    beta = rng.standard_normal(p) / np.sqrt(p)
    Y = X @ beta + ate * T + rng.standard_normal(n)
    cate_true = np.full(n, ate)
    data = HTEObservationalData(outcome=Y, treatment=T, covariates=X)
    return data, cate_true


def _dgp_weak_overlap(
    n: int,
    rng: np.random.Generator,
    *,
    p: int = 10,
    ate: float = 2.0,
) -> tuple[HTEObservationalData, np.ndarray]:
    """Severe confounding / weak overlap; stress test for robustness."""
    X = rng.standard_normal((n, p))
    # Very strong propensity signal
    alpha = 3.0 * rng.standard_normal(p) / np.sqrt(p)
    prop = 1 / (1 + np.exp(-X @ alpha))
    T = rng.binomial(1, np.clip(prop, 0.05, 0.95)).astype(float)

    beta = rng.standard_normal(p) / np.sqrt(p)
    Y = X @ beta + ate * T + 0.5 * rng.standard_normal(n)

    cate_true = np.full(n, ate)
    data = HTEObservationalData(outcome=Y, treatment=T, covariates=X)
    return data, cate_true


# ---------------------------------------------------------------------------
# Baselines
# ---------------------------------------------------------------------------


def _baseline_ols(data: HTEObservationalData, rng: np.random.Generator) -> EstimationMetrics:
    """OLS regression with treatment indicator and all covariates."""
    from numpy.linalg import lstsq

    X = np.column_stack([data.covariates, data.treatment, np.ones(len(data.outcome))])
    Y = data.outcome
    coef, _, _, _ = lstsq(X, Y, rcond=None)
    ate_pred = float(coef[-2])  # treatment coefficient

    # Bootstrap CI for OLS ATE
    n = len(Y)
    boot_ates = []
    for _ in range(200):
        idx = rng.integers(0, n, size=n)
        Xb = X[idx]
        Yb = Y[idx]
        try:
            cb, _, _, _ = lstsq(Xb, Yb, rcond=None)
            boot_ates.append(float(cb[-2]))
        except Exception:
            pass
    if boot_ates:
        ci_lo = float(np.percentile(boot_ates, 2.5))
        ci_hi = float(np.percentile(boot_ates, 97.5))
    else:
        ci_lo = ci_hi = float("nan")

    return EstimationMetrics(
        ate_true=0.0,  # filled by caller
        ate_pred=ate_pred,
        ate_ci_lower=ci_lo,
        ate_ci_upper=ci_hi,
        cate_true=None,
        cate_pred=None,
        method_name="ols",
        dgp_name="",
        ate_interval_reported=bool(boot_ates),
    )


def _baseline_ipw(data: HTEObservationalData, rng: np.random.Generator) -> EstimationMetrics:
    """Inverse Probability Weighting estimator."""
    from numpy.linalg import lstsq

    X, T, Y = data.covariates, data.treatment, data.outcome
    n = len(Y)

    # Propensity model via logistic regression (Newton step)
    Xp = np.column_stack([X, np.ones(n)])
    # Simple logistic via iteratively reweighted LS (single Newton step)
    # (Full IRLS for robustness)
    coef = np.zeros(Xp.shape[1])
    for _ in range(30):
        logit = Xp @ coef
        prob = 1 / (1 + np.exp(-np.clip(logit, -20, 20)))
        W = prob * (1 - prob) + 1e-8
        z = logit + (T - prob) / W
        try:
            root_weights = np.sqrt(W)
            coef, _, _, _ = lstsq(root_weights[:, None] * Xp, root_weights * z, rcond=None)
        except Exception:
            break

    prop = 1 / (1 + np.exp(-np.clip(Xp @ coef, -20, 20)))
    prop = np.clip(prop, 0.05, 0.95)

    # Horvitz-Thompson IPW estimator
    ipw_1 = Y * T / prop
    ipw_0 = Y * (1 - T) / (1 - prop)
    ate_pred = float(np.mean(ipw_1) - np.mean(ipw_0))

    # Bootstrap CI
    boot_ates = []
    for _ in range(200):
        idx = rng.integers(0, n, size=n)
        boot_ates.append(float(np.mean(ipw_1[idx]) - np.mean(ipw_0[idx])))
    ci_lo = float(np.percentile(boot_ates, 2.5))
    ci_hi = float(np.percentile(boot_ates, 97.5))

    return EstimationMetrics(
        ate_true=0.0,
        ate_pred=ate_pred,
        ate_ci_lower=ci_lo,
        ate_ci_upper=ci_hi,
        cate_true=None,
        cate_pred=None,
        method_name="ipw",
        dgp_name="",
    )


def _baseline_naive(data: HTEObservationalData) -> EstimationMetrics:
    """Naive difference-in-means (no confounding adjustment)."""
    T, Y = data.treatment, data.outcome
    y1 = Y[T == 1]
    y0 = Y[T == 0]
    if min(len(y0), len(y1)) < 2:
        raise ValueError("Difference-in-means inference requires at least two observations per arm")
    ate_pred = float(np.mean(y1) - np.mean(y0))
    se = float(np.sqrt(np.var(y1, ddof=1) / len(y1) + np.var(y0, ddof=1) / len(y0)))
    z = 1.96
    return EstimationMetrics(
        ate_true=0.0,
        ate_pred=ate_pred,
        ate_ci_lower=ate_pred - z * se,
        ate_ci_upper=ate_pred + z * se,
        cate_true=None,
        cate_pred=None,
        method_name="naive",
        dgp_name="",
    )


# ---------------------------------------------------------------------------
# PolicyOS method runner
# ---------------------------------------------------------------------------


def _run_policy_os_method(
    method_class: type,
    data: HTEObservationalData,
    params: dict[str, Any],
) -> EstimationMetrics:
    """Run a single PolicyOS HTE method and return metrics."""
    result = invoke_policyos_method(method_class, data, params)
    extracted = extract_policyos_result(method_class, data, result, reported_evidence_only=True)
    raw = result.get("result")
    diagnostics = raw.get("nuisance_diagnostics") if isinstance(raw, dict) else None
    selection = raw.get("selection_manifest") if isinstance(raw, dict) else None
    overlap_diagnostics = (
        diagnostics if isinstance(diagnostics, dict) else extracted.nuisance_diagnostics or {}
    )
    selection_manifest = (
        selection if isinstance(selection, dict) else extracted.selection_manifest or {}
    )
    if extracted.failed:
        return EstimationMetrics(
            ate_true=0.0,
            ate_pred=float("nan"),
            ate_ci_lower=float("nan"),
            ate_ci_upper=float("nan"),
            cate_true=None,
            cate_pred=None,
            method_name=method_class.__name__,
            dgp_name="",
            selection_manifest=selection_manifest,
            overlap_diagnostics=overlap_diagnostics,
            failed=True,
            fail_reason=extracted.fail_reason,
        )

    return EstimationMetrics(
        ate_true=0.0,  # filled by caller
        ate_pred=extracted.ate_pred,
        ate_ci_lower=extracted.ate_ci_lower,
        ate_ci_upper=extracted.ate_ci_upper,
        cate_true=None,
        cate_pred=extracted.cate_pred,
        method_name=method_class.__name__,
        dgp_name="",
        selection_manifest=(
            selection_manifest
            or benchmark_selection_manifest_from_params(params, method_label=method_class.__name__)
        ),
        overlap_diagnostics=(
            overlap_diagnostics
            or basic_overlap_diagnostics(
                fit_eval_propensity(data.covariates, data.treatment),
                data.treatment,
                clip=float(params.get("propensity_clipping", 0.01)),
                overlap_guard=float(params.get("overlap_guard", 0.10)),
            )
        ),
        ate_interval_reported=extracted.ate_interval_reported,
    )


# ---------------------------------------------------------------------------
# Multi-replication runner
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class DGPResult:
    """Record every planned attempt, with separate point and interval denominators."""

    dgp_name: str
    method_name: str
    n_reps: int
    ate_true: float | None
    ate_biases: list[float | None] = dataclasses.field(default_factory=list)
    ci_covers: list[bool] = dataclasses.field(default_factory=list)
    ci_widths: list[float | None] = dataclasses.field(default_factory=list)
    pehe_values: list[float] = dataclasses.field(default_factory=list)
    n_failed: int = 0
    selection_records: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    overlap_records: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    calibration_records: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    failure_reasons: dict[str, int] = dataclasses.field(default_factory=dict)
    n_input_failed: int = 0
    n_cate_invalid: int = 0
    dataset_names: list[str] = dataclasses.field(default_factory=list)
    attempts: list[BoundIntervalAttempt] | None = None

    @classmethod
    def from_payload(cls, raw: dict[str, Any]) -> DGPResult:
        """Restore observed attempts, keeping older summaries diagnostic-only."""
        rows = raw.get("attempts")
        if rows is None:
            return cls(**raw)
        attempts = []
        if isinstance(rows, list):
            try:
                attempts = [BoundIntervalAttempt.model_validate(row) for row in rows]
                for attempt in attempts:
                    _ = attempt.width
            except (TypeError, ValueError):
                attempts = []
        return cls(**{**raw, "attempts": attempts})

    @property
    def _point_biases(self) -> list[float | None]:
        if self.attempts is None:
            return self.ate_biases
        return [_observed_bias(attempt) for attempt in self.attempts]

    @property
    def _interval_widths(self) -> list[float | None]:
        if self.attempts is None:
            return self.ci_widths
        return [attempt.width for attempt in self.attempts]

    @property
    def n_estimates(self) -> int:
        return sum(b is not None and math.isfinite(b) for b in self._point_biases)

    @property
    def n_intervals(self) -> int:
        return sum(w is not None and math.isfinite(w) and w >= 0.0 for w in self._interval_widths)

    @property
    def n_covered(self) -> int:
        if self.attempts is None:
            return sum(self.ci_covers)
        return sum(attempt.covers for attempt in self.attempts)

    @property
    def ate_rmse(self) -> float:
        valid = [b for b in self._point_biases if b is not None and math.isfinite(b)]
        if not valid:
            return float("inf")
        denominator = math.sqrt(len(valid))
        return math.hypot(*(b / denominator for b in valid))

    @property
    def ate_bias_mean(self) -> float:
        valid = [b for b in self._point_biases if b is not None and math.isfinite(b)]
        return float(np.mean(valid)) if valid else float("nan")

    @property
    def ci_coverage(self) -> float:
        """Return covered attempts divided by all scheduled attempts."""
        return self.n_covered / self.n_reps if self.n_reps else float("nan")

    @property
    def ci_coverage_conditional(self) -> float:
        """Return coverage conditional on an interval being available."""
        return self.n_covered / self.n_intervals if self.n_intervals else float("nan")

    @property
    def ci_width_mean(self) -> float:
        widths = [
            width
            for width in self._interval_widths
            if width is not None and math.isfinite(width) and width >= 0.0
        ]
        return float(np.mean(widths)) if widths else float("nan")

    @property
    def pehe_mean(self) -> float:
        valid = [v for v in self.pehe_values if math.isfinite(v)]
        return float(np.mean(valid)) if valid else float("nan")

    @property
    def selection_manifest(self) -> dict[str, Any]:
        return summarize_selection_manifest(self.selection_records)

    @property
    def overlap_diagnostics(self) -> dict[str, Any]:
        return summarize_overlap_diagnostics(self.overlap_records)

    @property
    def calibration_metrics(self) -> dict[str, Any]:
        if self.attempts is None:
            return summarize_calibration_metrics(self.calibration_records)
        observed: list[dict[str, Any]] = [
            {"ci_coverage": float(attempt.covers), "ci_width": width}
            for attempt in self.attempts
            if (width := attempt.width) is not None
        ]
        for measurement, reported in zip(observed, self.calibration_records, strict=False):
            measurement["calibration_mode"] = reported.get("calibration_mode")
        return summarize_calibration_metrics(observed)

    def record_failure(self, reason: str, *, replication: IntervalReplication) -> None:
        """Record a missed attempt against the input that was scheduled."""
        self._record_interval(replication, IntervalAttempt(failure=reason))

    def _record_interval(
        self,
        replication: IntervalReplication,
        interval: IntervalAttempt,
        *,
        point: float | None = None,
        calibration_mode: str | None = None,
    ) -> None:
        attempt = replication.record(self.method_name, interval, point=point)
        if self.attempts is None:
            self.attempts = []
        self.attempts.append(attempt)
        self.ate_biases.append(_observed_bias(attempt))
        self.ci_covers.append(attempt.covers)
        self.ci_widths.append(attempt.width)
        if attempt.failure is not None:
            self.n_failed += 1
            self.n_input_failed += int(attempt.input_sha256 is None)
            self.failure_reasons[attempt.failure] = self.failure_reasons.get(attempt.failure, 0) + 1
        else:
            self.calibration_records.append(
                {
                    "ci_coverage": float(attempt.covers),
                    "ci_width": attempt.width,
                    "calibration_mode": calibration_mode,
                }
            )

    def record_estimate(
        self,
        m: EstimationMetrics,
        ate_true: float,
        cate_true: np.ndarray,
        *,
        replication: IntervalReplication,
    ) -> None:
        """Score one result without using missing or invalid estimates and intervals."""
        m.ate_true, m.cate_true = ate_true, cate_true
        if m.selection_manifest:
            self.selection_records.append(m.selection_manifest)
        if m.overlap_diagnostics:
            self.overlap_records.append(m.overlap_diagnostics)
        if m.failed:
            self.record_failure(
                _failure_reason("estimator_withheld", m.fail_reason),
                replication=replication,
            )
            return
        interval = IntervalAttempt.from_estimate(
            truth=ate_true,
            point=m.ate_pred,
            lower=m.ate_ci_lower,
            upper=m.ate_ci_upper,
            reported=m.ate_interval_reported,
        )
        self._record_interval(
            replication,
            interval,
            point=m.ate_pred if interval.estimate_available else None,
            calibration_mode=next(iter(m.selection_manifest.get("calibration_modes") or ()), None),
        )
        if interval.estimate_available and m.cate_pred is not None:
            if m.cate_pred.shape != cate_true.shape or not np.isfinite(m.cate_pred).all():
                self.n_cate_invalid += 1
            elif (value := m.pehe) is not None and math.isfinite(value):
                self.pehe_values.append(value)
            else:
                self.n_cate_invalid += 1


def _observed_bias(attempt: BoundIntervalAttempt) -> float | None:
    if attempt.point is None or attempt.truth is None:
        return None
    bias = attempt.point - attempt.truth
    return bias if math.isfinite(bias) else None


def _failure_reason(kind: str, detail: str) -> str:
    # Preserve a compact diagnostic without copying validation dumps into each report.
    first_line = detail.split("\n", 1)[0][:200].strip()
    return f"{kind}: {first_line}" if first_line else kind


_Estimator = Callable[[HTEObservationalData, np.random.Generator], EstimationMetrics]
_ObservedDataset = tuple[str, HTEObservationalData, np.ndarray]


def _score_replication(
    results: dict[str, DGPResult],
    method_fns: dict[str, _Estimator],
    data: HTEObservationalData,
    cate_true: np.ndarray,
    ate_true: float,
    rng: np.random.Generator,
    *,
    case_id: str,
    replication_id: str,
) -> None:
    replication = IntervalReplication.from_input(case_id, replication_id, data, cate_true, ate_true)
    if replication.input_sha256 is None:
        for res in results.values():
            res.record_failure("invalid_ground_truth", replication=replication)
        return
    for name, method_fn in method_fns.items():
        res = results[name]
        try:
            m = method_fn(data, rng)
        except Exception as exc:
            res.record_failure(
                _failure_reason(f"estimator_error/{type(exc).__name__}", str(exc)),
                replication=replication,
            )
        else:
            res.record_estimate(m, ate_true, cate_true, replication=replication)


def _run_dgp_replications(
    dgp_fn: Callable[..., tuple[HTEObservationalData, np.ndarray]],
    dgp_kwargs: dict[str, Any],
    method_fns: dict[str, _Estimator],
    n_obs: int,
    n_reps: int,
    dgp_name: str,
    base_seed: int = 0,
) -> dict[str, DGPResult]:
    """Run n_reps replications of a DGP and collect results per method."""
    ate_true = float(dgp_kwargs.get("ate", dgp_kwargs.get("base_ate", 1.0)))
    results = {
        name: DGPResult(dgp_name=dgp_name, method_name=name, n_reps=n_reps, ate_true=ate_true)
        for name in method_fns
    }

    for rep, replication_id in enumerate(seed_attempt_ids(base_seed, n_reps)):
        rng = np.random.default_rng(base_seed + rep)
        try:
            data, cate_true = dgp_fn(n_obs, rng, **dgp_kwargs)
        except Exception as exc:
            reason = _failure_reason(f"input_error/{type(exc).__name__}", str(exc))
            replication = IntervalReplication(f"acic::{dgp_name}", replication_id)
            for res in results.values():
                res.record_failure(reason, replication=replication)
            continue
        _score_replication(
            results,
            method_fns,
            data,
            cate_true,
            ate_true,
            rng,
            case_id=f"acic::{dgp_name}",
            replication_id=replication_id,
        )
    return results


def _run_real_replications(
    datasets: list[_ObservedDataset],
    method_fns: dict[str, _Estimator],
    *,
    dgp_name: str,
    seed: int,
) -> dict[str, DGPResult]:
    case_ate = float(np.mean(datasets[0][2])) if len(datasets) == 1 else None
    results = {
        name: DGPResult(
            dgp_name,
            name,
            len(datasets),
            case_ate,
            dataset_names=[dataset[0] for dataset in datasets],
        )
        for name in method_fns
    }
    for offset, (dataset_name, data, cate_true) in enumerate(datasets):
        _score_replication(
            results,
            method_fns,
            data,
            cate_true,
            float(np.mean(cate_true)),
            np.random.default_rng(seed + offset),
            case_id=f"acic::{dgp_name}",
            replication_id=dataset_name,
        )
    return results


# ---------------------------------------------------------------------------
# BenchmarkCase builders
# ---------------------------------------------------------------------------


def _acic_case(
    name: str,
    dgp_fn: Callable[..., tuple[HTEObservationalData, np.ndarray]],
    dgp_kwargs: dict[str, Any],
    method_fns: dict[str, _Estimator],
    n_obs: int,
    n_reps: int,
    *,
    ate_bias_threshold: float = 0.3,
    min_ci_coverage: float = 0.80,
    seed: int = 42,
    expected_methods: tuple[str, ...] = (),
) -> BenchmarkCase:
    """Build a BenchmarkCase for one ACIC-style DGP × all methods."""

    def runner() -> dict[str, DGPResult]:
        return _run_dgp_replications(
            dgp_fn=dgp_fn,
            dgp_kwargs=dgp_kwargs,
            method_fns=method_fns,
            n_obs=n_obs,
            n_reps=n_reps,
            dgp_name=name,
            base_seed=seed,
        )

    def checker(results: dict[str, DGPResult]) -> bool:
        return _check_acic_results(
            case_name=name,
            results=results,
            ate_bias_threshold=ate_bias_threshold,
            min_ci_coverage=min_ci_coverage,
            expected_methods=expected_methods,
        )

    return BenchmarkCase(
        name=f"acic::{name}",
        circuit=CIRCUIT,
        runner=runner,
        checker=checker,
        tags=("acic",),
        timeout_s=1800.0,
        interval_plan=CaseIntervalPlan(
            kind="estimation",
            methods=tuple(method_fns),
            replications=seed_attempt_ids(seed, n_reps),
        ),
    )


def _check_acic_results(
    results: dict[str, DGPResult],
    *,
    case_name: str,
    ate_bias_threshold: float,
    min_ci_coverage: float,
    expected_methods: tuple[str, ...] = (),
) -> bool:
    missing = sorted(set(expected_methods) - results.keys())
    if missing:
        raise AssertionError(f"{case_name}: required methods did not run: {', '.join(missing)}")
    # Find the best (lowest) RMSE across all methods
    rmse_vals = [r.ate_rmse for r in results.values() if math.isfinite(r.ate_rmse)]
    if not rmse_vals:
        raise AssertionError(f"{case_name}: all methods failed")
    best_rmse = min(rmse_vals)
    relative_reference = max(best_rmse, float(ate_bias_threshold) / 6.0)

    # Check each PolicyOS method
    policy_os_names = [k for k in results if infer_method_group(k) == "policy_os_competitive"]
    if not policy_os_names:
        return True  # baselines only, trivially pass

    issues = []
    for pname in policy_os_names:
        res = results[pname]
        if res.ate_rmse > ate_bias_threshold:
            issues.append(f"{pname}: ATE RMSE={res.ate_rmse:.3f} > threshold={ate_bias_threshold}")
        if not math.isfinite(res.ci_coverage) or res.ci_coverage < min_ci_coverage:
            issues.append(
                f"{pname}: CI coverage={res.ci_coverage:.2f} < {min_ci_coverage} "
                f"({res.n_covered}/{res.n_reps} covered, {res.n_intervals} intervals)"
            )
        # Guard against near-oracle winners making the relative bar degenerate.
        if math.isfinite(res.ate_rmse) and res.ate_rmse > 3.0 * relative_reference + 1e-6:
            issues.append(
                f"{pname}: RMSE={res.ate_rmse:.3f} is >3x reference={relative_reference:.3f} "
                f"(best={best_rmse:.3f}, quartile floor)"
            )
    if issues:
        raise AssertionError(f"{case_name}: " + "; ".join(issues))
    return True


# ---------------------------------------------------------------------------
# ACIC dataset loader (graceful degradation)
# ---------------------------------------------------------------------------


def _try_load_acic_2016(
    data_dir: Path,
) -> list[_ObservedDataset] | None:
    """Attempt to load real ACIC 2016 data.

    Returns a list of (name, data, cate_true) triples, or None if not available.
    Supported structures:
      1. Normalized:
         data_dir/acic_2016/covariates.csv + dgp_*.csv
      2. Official causallib sample:
         data_dir/acic_challenge_2016/x.csv + zymu_*.csv
    """
    normalized_dir = data_dir / "acic_2016"
    causallib_dir = data_dir / "acic_challenge_2016"

    cov_file = normalized_dir / "covariates.csv"
    dgp_dir = normalized_dir
    dgp_pattern = "dgp_*.csv"
    official_layout = False
    if not cov_file.exists():
        cov_file = causallib_dir / "x.csv"
        dgp_dir = causallib_dir
        dgp_pattern = "zymu_*.csv"
        official_layout = cov_file.exists()
    if not cov_file.exists():
        return None

    with cov_file.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    if not rows:
        raise ValueError(f"ACIC covariates are empty: {cov_file.name}")
    feature_names = [name for name in rows[0] if name not in {"id", "sample_id"}]
    encoded_cols: list[np.ndarray] = []
    for name in feature_names:
        values = [row[name] for row in rows]
        try:
            col = np.asarray(values, dtype=float)
        except ValueError:
            categories = {value: float(idx) for idx, value in enumerate(sorted(set(values)))}
            col = np.array([categories[value] for value in values], dtype=float)
        encoded_cols.append(col)
    covariates = (
        np.column_stack(encoded_cols) if encoded_cols else np.empty((len(rows), 0), dtype=float)
    )
    if not np.isfinite(covariates).all():
        raise ValueError(f"ACIC covariates contain nonfinite values: {cov_file.name}")

    datasets = []
    for dgp_file in sorted(dgp_dir.glob(dgp_pattern)):
        try:
            with dgp_file.open(encoding="utf-8", newline="") as file:
                dgp_rows = list(csv.DictReader(file))
            if len(dgp_rows) != len(rows):
                raise ValueError("covariates and outcomes have different row counts")
            for key in ("id", "sample_id"):
                if key in rows[0] and key in dgp_rows[0]:
                    ids = [row[key] for row in rows]
                    if len(set(ids)) != len(ids) or ids != [row[key] for row in dgp_rows]:
                        raise ValueError("covariate and outcome identifiers do not align")
            treatment = np.array([float(row["z"]) for row in dgp_rows])
            if official_layout:
                y0 = np.array([float(row["y0"]) for row in dgp_rows])
                y1 = np.array([float(row["y1"]) for row in dgp_rows])
                outcome = np.where(treatment > 0.5, y1, y0)
            else:
                outcome = np.array([float(row["y"]) for row in dgp_rows])
            mean_columns = {"mu0", "mu1"}
            if not mean_columns <= dgp_rows[0].keys():
                raise ValueError("missing ground-truth conditional means mu0 and mu1")
            mu1 = np.array([float(row["mu1"]) for row in dgp_rows])
            mu0 = np.array([float(row["mu0"]) for row in dgp_rows])
            cate_true = mu1 - mu0
            if not np.isfinite(cate_true).all():
                raise ValueError("nonfinite ground-truth effects")
            if not np.isfinite(outcome).all() or not np.array_equal(
                np.unique(treatment), [0.0, 1.0]
            ):
                raise ValueError("expected finite outcomes and both binary treatment arms")
            data = HTEObservationalData(
                outcome=outcome,
                treatment=treatment,
                covariates=covariates,
                feature_names=feature_names,
            )
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"ACIC dataset {dgp_file.name}: {exc}") from exc
        datasets.append((dgp_file.stem, data, cate_true))
    return datasets or None


# ---------------------------------------------------------------------------
# Main harness builder
# ---------------------------------------------------------------------------


def _make_method_fns(
    seed_offset: int = 0,
    *,
    tier: BenchmarkTier = BenchmarkTier.LOCAL_EVIDENCE,
    method_profile: str = "production_estimation",
) -> dict[str, _Estimator]:
    """Build method callables — PolicyOS + baselines."""
    if method_profile not in ESTIMATION_METHOD_PROFILES:
        valid = ", ".join(ESTIMATION_METHOD_PROFILES)
        raise ValueError(
            f"Unknown estimation method profile: {method_profile!r}. Expected one of: {valid}"
        )
    fns: dict[str, _Estimator] = {}
    flagship_params = _acic_nuisance_params(tier, seed=seed_offset)

    # Baselines (always available)
    fns["ols"] = lambda data, rng: _baseline_ols(data, rng)
    fns["ipw"] = lambda data, rng: _baseline_ipw(data, rng)
    fns["naive"] = lambda data, _rng: _baseline_naive(data)

    try:
        from polisyos.foundry.methods.catalog.causal.treatment_effects import (
            AIPWEstimator,
            TMLEEstimator,
        )

        fns["policy_os_aipw_cf"] = lambda data, rng: _run_policy_os_method(
            AIPWEstimator, data, dict(flagship_params)
        )
        fns["policy_os_tmle_cf"] = lambda data, rng: _run_policy_os_method(
            TMLEEstimator,
            data,
            dict(flagship_params),
        )
    except Exception:
        pass

    try:
        from polisyos.foundry.methods.catalog.causal.cate import CausalForestEstimator

        fns["policy_os_causal_forest"] = lambda data, rng: _run_policy_os_method(
            CausalForestEstimator,
            data,
            policyos_causal_forest_params(tier, seed=seed_offset),
        )
    except Exception:
        pass

    try:
        from polisyos.foundry.methods.catalog.causal.meta_learners import MetaLearnerEstimator

        fns["policy_os_xlearner_cf"] = lambda data, rng: _run_policy_os_method(
            MetaLearnerEstimator,
            data,
            _acic_xlearner_params(tier, seed=seed_offset),
        )
    except Exception:
        pass

    if method_profile == "full_matrix_estimation":
        try:
            from polisyos.foundry.methods.catalog.causal.advanced_designs import DRLearnerEstimator

            fns["policy_os_drlearner_cf"] = lambda data, rng: _run_policy_os_method(
                DRLearnerEstimator,
                data,
                {**dict(flagship_params), "estimation_backend": "econml_direct"},
            )
        except Exception:
            pass

        try:
            fns["policy_os_forestdr_cf"] = lambda data, rng: _run_policy_os_method(
                ForestDRLearnerComparator,
                data,
                policyos_forestdr_params(tier, seed=seed_offset),
            )
        except Exception:
            pass

        try:
            from polisyos.foundry.methods.catalog.causal.dml import DoubleMachineLearning

            fns["external_dml_econml"] = lambda data, rng: _run_policy_os_method(
                DoubleMachineLearning,
                data,
                external_dml_params(seed=seed_offset),
            )
        except Exception:
            pass

    return fns


def _register_real_case(
    harness: BenchmarkHarness,
    datasets: list[_ObservedDataset],
    methods: dict[str, _Estimator],
    *,
    name: str,
    tier: BenchmarkTier,
    seed: int,
) -> None:
    harness.register(
        BenchmarkCase(
            name=f"acic::{name}",
            circuit=CIRCUIT,
            runner=partial(_run_real_replications, datasets, methods, dgp_name=name, seed=seed),
            checker=partial(
                _check_acic_results,
                case_name=name,
                ate_bias_threshold=_REAL_ACIC_MAX_RMSE,
                min_ci_coverage=_REAL_ACIC_MIN_COVERAGE,
                expected_methods=_EXPECTED_ACIC_METHODS,
            ),
            tags=("acic", "real", tier.value),
            timeout_s=1800.0,
            interval_plan=CaseIntervalPlan(
                kind="estimation",
                methods=tuple(methods),
                replications=tuple(dataset[0] for dataset in datasets),
            ),
        )
    )


def _research_batches(count: int) -> Iterator[tuple[str, slice]]:
    batch_size = min(20, max(5, count))
    for index, start in enumerate(range(0, count, batch_size), start=1):
        yield f"research_batch_{index:02d}", slice(start, start + batch_size)


def build_acic_harness(
    n_obs: int = 500,
    n_reps: int = 10,
    seed: int = 42,
    tier: BenchmarkTier = BenchmarkTier.LOCAL_EVIDENCE,
    method_profile: str = "production_estimation",
    *,
    real_datasets: list[_ObservedDataset] | None = None,
) -> BenchmarkHarness:
    """Build a BenchmarkHarness with all ACIC-style estimation cases."""
    if n_obs < 2 or n_reps < 1:
        raise ValueError("ACIC requires at least two observations and one repetition")
    harness = BenchmarkHarness()
    method_fns = _make_method_fns(seed_offset=seed, tier=tier, method_profile=method_profile)

    # Check if real ACIC data is available
    if real_datasets is None and ACIC_DATA_DIR is not None:
        real_datasets = _try_load_acic_2016(ACIC_DATA_DIR)

    if real_datasets:
        if tier is BenchmarkTier.RESEARCH_ACCEPTANCE:
            for name, indices in _research_batches(len(real_datasets)):
                _register_real_case(
                    harness,
                    real_datasets[indices],
                    method_fns,
                    name=name,
                    tier=tier,
                    seed=seed,
                )
        else:
            for dataset in real_datasets[:6]:
                _register_real_case(
                    harness, [dataset], method_fns, name=f"real_{dataset[0]}", tier=tier, seed=seed
                )

    else:
        # Synthetic DGPs
        dgps = [
            (
                "linear_moderate_confounding",
                _dgp_linear,
                {"p": 10, "ate": 1.0, "confounding_strength": 1.0},
                0.30,
                0.80,
            ),
            (
                "linear_strong_confounding",
                _dgp_linear,
                {"p": 10, "ate": 1.0, "confounding_strength": 2.5},
                0.35,
                0.75,
            ),
            (
                "nonlinear_outcome",
                _dgp_nonlinear,
                {"p": 10, "ate": 1.0},
                0.35,
                0.75,
            ),
            (
                "hte_effect_modification",
                _dgp_hte,
                {"p": 10, "base_ate": 1.0, "hte_strength": 0.5},
                0.35,
                0.75,
            ),
            (
                "strong_overlap_rct_like",
                _dgp_strong_overlap,
                {"p": 10, "ate": 0.5},
                0.25,
                0.85,
            ),
            (
                "weak_overlap_severe_confounding",
                _dgp_weak_overlap,
                {"p": 10, "ate": 2.0},
                0.50,
                0.70,
            ),
        ]

        for dgp_name, dgp_fn, dgp_kwargs, bias_thresh, cov_thresh in dgps:
            case = _acic_case(
                name=dgp_name,
                dgp_fn=dgp_fn,
                dgp_kwargs=dgp_kwargs,
                method_fns=method_fns,
                n_obs=n_obs,
                n_reps=n_reps,
                ate_bias_threshold=bias_thresh,
                min_ci_coverage=cov_thresh,
                seed=seed,
                expected_methods=_EXPECTED_ACIC_METHODS,
            )
            harness.register(case)

    return harness


# ---------------------------------------------------------------------------
# Ranking analysis
# ---------------------------------------------------------------------------


def compute_method_ranks(report: BenchmarkReport) -> dict[str, Any]:
    """Compute per-case standardized ATE RMSE ranks and aggregated summary."""
    return compute_ranking_summary(
        report,
        primary_metric="ate_rmse_standardized",
        metric_getter=lambda result: getattr(result, "ate_rmse", float("nan")),
        scale_getter=lambda result: getattr(result, "ate_true", float("nan")),
        standardized=True,
    )


def _acic_case_group(case_name: str) -> str:
    leaf = case_name.split("::", 1)[-1]
    if leaf.startswith("research_batch_"):
        return "research_batch"
    if leaf.startswith("real_"):
        return "real_case"
    return "synthetic_case"


def summarize_acic_report(
    report: BenchmarkReport,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build the same scorecard from live and replayed ACIC results."""
    aggregate_summary, standardized_summary, grouped_summary = summarize_method_metrics(
        report,
        metric_getters={
            "ate_rmse": lambda result: getattr(result, "ate_rmse", float("nan")),
            "ci_coverage": lambda result: getattr(result, "ci_coverage", float("nan")),
            "ci_coverage_conditional": lambda result: getattr(
                result, "ci_coverage_conditional", float("nan")
            ),
            "ci_width": lambda result: getattr(
                result, "ci_width_mean", getattr(result, "ci_width", float("nan"))
            ),
            "pehe": lambda result: getattr(
                result, "pehe_mean", getattr(result, "pehe", float("nan"))
            ),
        },
        standardized_metrics={"ate_rmse", "ci_width", "pehe"},
        scale_getter=lambda result: getattr(result, "ate_true", float("nan")),
        case_group_getter=_acic_case_group,
    )
    ranking_summary = compute_method_ranks(report)
    method_presence = compute_method_presence(report, ACIC_GATE_METHOD_SET)
    flagship_scorecard = build_flagship_scorecard(
        flagship_method=ACIC_FLAGSHIP_METHOD,
        aggregate_metrics=aggregate_summary,
        ranking_summary=ranking_summary,
        thresholds={
            "mean_rank_max": 2,
            "max_deviation_from_best_max": 0.10,
            "top_quartile_failures_max": 0,
            "ci_coverage_mean_min": 0.80,
        },
        gate_method_set=ACIC_GATE_METHOD_SET,
        method_presence=method_presence,
    )
    method_attempts: dict[str, list[DGPResult]] = {}
    for case in report.cases:
        if isinstance(case.result_payload, dict):
            for method, result in case.result_payload.items():
                if isinstance(result, DGPResult):
                    method_attempts.setdefault(method, []).append(result)
    return (
        {
            "method_summary": aggregate_summary,
            "ranking_summary": ranking_summary,
            "case_groups": grouped_summary,
            "flagship_scorecard": flagship_scorecard,
            "replication_counts": {
                method: {
                    key: sum(getattr(case, key) for case in cases)
                    for key in (
                        "n_reps",
                        "n_input_failed",
                        "n_failed",
                        "n_estimates",
                        "n_intervals",
                        "n_covered",
                        "n_cate_invalid",
                    )
                }
                for method, cases in method_attempts.items()
            },
        },
        standardized_summary,
        method_presence,
    )


def _observed_input_is_consistent(attempt: BoundIntervalAttempt) -> bool:
    if attempt.input_sha256 is None:
        return (
            attempt.truth is None
            and attempt.point is None
            and attempt.lower is None
            and attempt.upper is None
            and attempt.failure is not None
            and attempt.failure.startswith(("input_error/", "invalid_ground_truth"))
        )
    return (
        attempt.truth is not None
        and attempt.estimate_available == (attempt.point is not None)
        and (attempt.point is None or _observed_bias(attempt) is not None)
        and (
            attempt.failure is None
            or (bool(attempt.failure) and attempt.lower is None and attempt.upper is None)
        )
    )


def _reconciled_replications(
    result: DGPResult, *, case_id: str, method: str, plan: CaseIntervalPlan
) -> bool:
    attempts = result.attempts
    if (
        not attempts
        or type(result.n_reps) is not int
        or result.n_reps != len(plan.replications)
        or result.method_name != method
        or case_id != f"acic::{result.dgp_name}"
        or tuple((a.case_id, a.method_id, a.replication_id) for a in attempts)
        != tuple((case_id, method, name) for name in plan.replications)
        or not all(_observed_input_is_consistent(a) for a in attempts)
    ):
        return False
    if _acic_case_group(case_id) != "synthetic_case":
        if tuple(result.dataset_names) != plan.replications or result.ate_true != (
            attempts[0].truth if len(attempts) == 1 else None
        ):
            return False
    elif result.dataset_names or any(
        attempt.truth is not None and attempt.truth != result.ate_true for attempt in attempts
    ):
        return False
    widths = [attempt.width for attempt in attempts]
    hits = [attempt.covers for attempt in attempts]
    computed_failures = Counter(a.failure for a in attempts if a.failure is not None)
    intervals = [(width, hit) for width, hit in zip(widths, hits, strict=True) if width is not None]
    return (
        result.ate_biases == [_observed_bias(attempt) for attempt in attempts]
        and result.ci_widths == widths
        and result.ci_covers == hits
        and all(type(hit) is bool for hit in result.ci_covers)
        and result.n_failed == computed_failures.total()
        and result.n_input_failed == sum(a.input_sha256 is None for a in attempts)
        and result.failure_reasons == computed_failures
        and len(result.calibration_records) == len(intervals)
        and all(
            record.get("ci_coverage") == float(hit) and record.get("ci_width") == width
            for (width, hit), record in zip(intervals, result.calibration_records, strict=True)
        )
    )


def restore_acic_observation_plan(payload: dict[str, Any]) -> dict[str, CaseIntervalPlan]:
    """Read the pre-execution inventory if its observed rows still match."""
    version = payload.get("interval_evidence_version")
    if type(version) is not int or version != 1:
        return {}
    try:
        rows = payload["cases"]
        if (
            not isinstance(rows, list)
            or type(payload.get("n_total")) is not int
            or len(rows) != payload["n_total"]
        ):
            return {}
        if payload["interval_observation_sha256"] != interval_observation_digest(payload):
            return {}
        if any(row["case_id"] != row["name"] for row in rows):
            return {}
        return TypeAdapter(dict[str, CaseIntervalPlan]).validate_json(
            json.dumps(payload["interval_plan"])
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return {}


def acic_observation_limitations(report: BenchmarkReport) -> list[str]:
    """Require the complete recorded cohort before projecting any numerical score."""
    names = {case.name for case in report.cases}
    if not names or len(names) != len(report.cases) or names != set(report.interval_plan):
        return ["acic_replication_evidence_incomplete"]
    for case in report.cases:
        results = case.result_payload
        plan = report.interval_plan[case.name]
        if (
            not isinstance(results, dict)
            or not results
            or plan.kind != "estimation"
            or set(results) != set(plan.methods)
            or not all(
                isinstance(result, DGPResult)
                and _reconciled_replications(result, case_id=case.name, method=method, plan=plan)
                for method, result in results.items()
            )
        ):
            return ["acic_replication_evidence_incomplete"]
        input_bases = {
            tuple((attempt.input_sha256, attempt.truth) for attempt in result.attempts or ())
            for result in results.values()
        }
        if len(input_bases) != 1:
            return ["acic_replication_input_basis_mismatch"]
    return []


def acic_research_limitations(
    report: BenchmarkReport,
    *,
    mode: str,
    preflight: dict[str, Any],
    scorecard: dict[str, Any],
    dataset_names: Sequence[str],
) -> list[str]:
    """Check the execution and numerical bar on the recorded research cohort.

    A dataset name and a loadable comparator do not attest to the official
    corpus or repeated comparative execution, which need independent evidence.
    """
    limits = []
    if report.n_total() == 0 or report.n_total() != report.n_passed() or report.n_over_budget():
        limits.append("acic_execution_incomplete_or_failed")
    if len({case.name for case in report.cases}) != report.n_total():
        limits.append("acic_duplicate_case_records")
    if (
        mode != BenchmarkMode.ACCEPTANCE.value
        or preflight.get("benchmark_tier") != BenchmarkTier.RESEARCH_ACCEPTANCE.value
    ):
        limits.append("acic_research_acceptance_mode_required")
    if preflight.get("data_source") != "real_acic" or any(
        _acic_case_group(case.name) != "research_batch" for case in report.cases
    ):
        limits.append("acic_research_dataset_required")
    comparator_status = preflight.get("comparator_status") or {}
    if any(comparator_status.get(name) != "available" for name in REQUIRED_ACCEPTANCE_COMPARATORS):
        limits.append("acic_required_comparators_unavailable")
    if limits:
        return limits
    if (
        not isinstance(dataset_names, (list, tuple))
        or not dataset_names
        or not all(isinstance(name, str) and name for name in dataset_names)
        or len(set(dataset_names)) != len(dataset_names)
    ):
        return ["acic_cohort_inventory_missing_or_invalid"]
    expected_batches = {
        f"acic::{name}": tuple(dataset_names[indices])
        for name, indices in _research_batches(len(dataset_names))
    }
    if set(expected_batches) != {case.name for case in report.cases}:
        return ["acic_cohort_batches_missing_or_unexpected"]
    observation_limits = acic_observation_limitations(report)
    if observation_limits:
        return observation_limits
    for case in report.cases:
        plan = report.interval_plan[case.name]
        if plan.replications != expected_batches[case.name]:
            return ["acic_replication_evidence_incomplete"]
        try:
            _check_acic_results(
                case.result_payload,
                case_name=case.name,
                ate_bias_threshold=_REAL_ACIC_MAX_RMSE,
                min_ci_coverage=_REAL_ACIC_MIN_COVERAGE,
                expected_methods=_EXPECTED_ACIC_METHODS,
            )
        except AssertionError:
            return ["acic_replication_checks_failed"]
    return [] if scorecard.get("passes_all") is True else ["acic_scorecard_failed"]


def _finite_json(value: object) -> object:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_json(item) for item in value]
    return value


def summarize_acic_diagnostics(report: BenchmarkReport) -> dict[str, Any]:
    """Summarize observed estimator metadata from the recorded attempts."""
    return {
        key: _finite_json(summarize_method_records(report, attribute=attribute, reducer=reducer))
        for key, attribute, reducer in (
            ("selection_manifest", "selection_manifest", summarize_selection_manifest),
            ("overlap_diagnostics", "overlap_diagnostics", summarize_overlap_diagnostics),
            ("calibration_metrics", "calibration_metrics", summarize_calibration_metrics),
        )
    }


# ---------------------------------------------------------------------------
# JSON serialisation
# ---------------------------------------------------------------------------


def _report_to_dict(
    report: BenchmarkReport,
    *,
    mode: BenchmarkMode,
    preflight: dict[str, Any],
    dataset_names: Sequence[str] = (),
) -> dict[str, Any]:
    aggregate, standardized, method_presence = summarize_acic_report(report)
    observation_limits = acic_observation_limitations(report)
    research_limitations = acic_research_limitations(
        report,
        mode=mode.value,
        preflight=preflight,
        scorecard=aggregate["flagship_scorecard"],
        dataset_names=dataset_names,
    )
    present_methods = {
        method_name
        for case in report.cases
        if isinstance(case.result_payload, dict)
        for method_name in case.result_payload
    }
    method_manifest = build_method_registry(
        present_methods,
        benchmark_roles=ACIC_BENCHMARK_ROLES,
    )
    payload = build_report_payload(
        report,
        suite_id="estimation_acic",
        mode=mode.value,
        preflight=preflight,
        sub_circuit="acic",
        include_case_payload=True,
        aggregate_metrics=aggregate,
        standardized_metrics=standardized,
        method_groups=method_manifest,
        method_manifest=method_manifest,
        gate_method_set=list(ACIC_GATE_METHOD_SET),
        flagship_presence=method_presence.get(ACIC_FLAGSHIP_METHOD, {}),
        exploratory_methods=[
            method_name
            for method_name, meta in method_manifest.items()
            if meta.get("benchmark_role") == "exploratory"
        ],
        **summarize_acic_diagnostics(report),
        claim_profile_targets=["full_stack_publication_claim"],
        literature_anchor=ACIC_LITERATURE_ANCHOR,
        public_claim_eligible=False,
        blockers=[case.name for case in report.cases if not case.passed],
        extra={
            "ranking_summary": aggregate["ranking_summary"],
            "method_profile": preflight.get("method_profile"),
            "research_profile_passed": not research_limitations,
            "publication_limitations": list(
                dict.fromkeys(
                    [*research_limitations, *observation_limits, *ACIC_PUBLICATION_EVIDENCE_GAPS]
                )
            ),
            "interval_evidence_status": "unestablished" if observation_limits else "complete",
            "dataset_names": list(dataset_names),
            "interval_evidence_version": 1,
            "interval_plan": {
                name: plan.model_dump(mode="json") for name, plan in report.interval_plan.items()
            },
        },
    )
    output = {key: _finite_json(value) for key, value in payload.items()}
    output["interval_observation_sha256"] = interval_observation_digest(output)
    if observation_limits:
        withhold_interval_metrics(output)
    return output


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Circuit 2 — ACIC Effect Estimation benchmark")
    parser.add_argument("--n-obs", type=int, default=500)
    parser.add_argument("--n-reps", type=int, default=10)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--json", metavar="FILE", help="Write JSON report to FILE")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--mode", choices=[mode.value for mode in BenchmarkMode], default=None)
    parser.add_argument("--tier", choices=[tier.value for tier in BenchmarkTier], default=None)
    parser.add_argument(
        "--method-profile",
        choices=list(ESTIMATION_METHOD_PROFILES),
        default=None,
        help="Use production-only estimation methods or the wider exploratory matrix",
    )
    args = parser.parse_args(argv)
    if args.n_obs < 2 or args.n_reps < 1:
        parser.error("ACIC requires --n-obs >= 2 and --n-reps >= 1")

    mode = resolve_mode(args.mode)
    tier = resolve_tier(args.tier, mode=mode)
    method_profile = resolve_estimation_method_profile(tier, requested=args.method_profile)
    real_data_status = env_path_status("ACIC_DATA_DIR")
    try:
        real_datasets = (_try_load_acic_2016(ACIC_DATA_DIR) or []) if ACIC_DATA_DIR else []
    except (OSError, ValueError, csv.Error) as exc:
        parser.error(str(exc))
    has_real_data = bool(real_datasets)

    comparator_status = build_research_acceptance_comparator_status()
    planned_n_obs = (
        400 if tier is BenchmarkTier.LOCAL_EVIDENCE and args.n_obs == 500 else args.n_obs
    )
    planned_n_reps = (
        6 if tier is BenchmarkTier.LOCAL_EVIDENCE and args.n_reps == 10 else args.n_reps
    )
    degraded_reasons = []
    if not has_real_data:
        degraded_reasons.append(
            "using synthetic ACIC replicas because real ACIC data is unavailable"
        )
    if tier is BenchmarkTier.LOCAL_EVIDENCE:
        degraded_reasons.append(
            "local_evidence tier uses thermal-safe subsets and lighter defaults"
        )
    degraded_reasons.extend(comparator_degraded_reasons(comparator_status))

    preflight = build_preflight(
        mode=mode.value,
        benchmark_tier=tier.value,
        data_source=classify_data_source(
            has_real_data=has_real_data, synthetic_label="synthetic_replica", real_label="real_acic"
        ),
        dependency_status={
            **real_data_status,
            "python_modules": dependency_status(
                [
                    "numpy",
                    "scipy",
                    "sklearn",
                    "econml",
                    "zepid",
                    "stochtree",
                    "dowhy",
                    "y0",
                    "lightgbm",
                ]
            ),
        },
        comparator_status=comparator_status,
        degraded_reasons=degraded_reasons,
        dataset_family="acic",
        batch_id=f"n_obs={planned_n_obs};n_reps={planned_n_reps}",
        estimator_profile="flagship_plus_production",
    )
    preflight["method_profile"] = method_profile
    print_preflight(preflight)

    gaps = acceptance_gaps(
        mode,
        tier=tier,
        require_real_data=False,
        has_real_data=has_real_data,
        require_modules=comparator_required_modules(),
    )
    if gaps:
        print("ACIC acceptance preflight failed:")
        for gap in gaps:
            print(f"  - {gap}")
        return 2

    harness = build_acic_harness(
        n_obs=planned_n_obs,
        n_reps=planned_n_reps,
        seed=args.seed,
        tier=tier,
        method_profile=method_profile,
        real_datasets=real_datasets,
    )
    report = harness.run(circuit=BenchmarkCircuit.ESTIMATION)
    harness.print_report(report, verbose=not args.quiet)

    if args.json:
        path = Path(args.json)
        path.write_text(
            json.dumps(
                _report_to_dict(
                    report,
                    mode=mode,
                    preflight=preflight,
                    dataset_names=[name for name, _data, _truth in real_datasets],
                ),
                indent=2,
                allow_nan=False,
            ),
            encoding="utf-8",
        )
        print(f"\nJSON report written to: {path}")

    return int(
        report.n_total() == 0 or report.n_total() != report.n_passed() or report.n_over_budget() > 0
    )


if __name__ == "__main__":
    sys.exit(main())
