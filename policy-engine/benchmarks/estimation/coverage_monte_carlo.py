"""Monte Carlo coverage validation for CI calibration.

Generates K synthetic datasets with known ground truth ATE, runs each
estimator, and computes empirical coverage = fraction of times the 95%
CI contains the true ATE.

Three DGP regimes:
  1. Good overlap   — strong signal, balanced propensity
  2. Moderate overlap — mild positivity issues
  3. Poor overlap    — near-violations, heavy-tailed weights

Target: all estimators ≥ 0.90 empirical coverage at nominal 0.95.

Parameters are tuned for MacBook Air M2 16GB (K=50, n=300, folds=2,
bootstrap_draws=30). Coverage uses all scheduled attempts as its denominator;
conditional coverage is reported separately for finite, ordered intervals.

Usage
-----
    python benchmarks/estimation/coverage_monte_carlo.py
    python benchmarks/estimation/coverage_monte_carlo.py --k 100 --n-obs 500
    python benchmarks/estimation/coverage_monte_carlo.py --json report.json
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import statistics
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "src"))
sys.path.insert(0, str(_REPO_ROOT))


# ---------------------------------------------------------------------------
# DGP definitions
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class DGPSpec:
    name: str
    regime: str  # "good" | "moderate" | "poor"
    true_ate: float
    propensity_strength: float  # controls overlap: higher = worse

    def generate(self, n: int, seed: int) -> dict[str, np.ndarray]:
        rng = np.random.default_rng(seed)
        p = 5
        covariates = rng.standard_normal((n, p))

        # Propensity: logistic(strength * covariates[:,0])
        logit_e = self.propensity_strength * covariates[:, 0]
        e = 1.0 / (1.0 + np.exp(-logit_e))
        e = np.clip(e, 0.005, 0.995)
        treatment = rng.binomial(1, e, size=n).astype(float)

        # Outcome: Y = f(X) + tau * treatment + noise
        f_x = 0.5 * covariates[:, 0] + 0.3 * covariates[:, 1] - 0.2 * covariates[:, 2]
        noise = rng.standard_normal(n) * 1.0
        outcome = f_x + self.true_ate * treatment + noise

        return {
            "X": covariates,
            "T": treatment,
            "Y": outcome,
            "true_ate": np.float64(self.true_ate),
        }


_DGPS: tuple[DGPSpec, ...] = (
    DGPSpec(name="good_overlap", regime="good", true_ate=1.0, propensity_strength=0.3),
    DGPSpec(name="moderate_overlap", regime="moderate", true_ate=1.0, propensity_strength=1.2),
    DGPSpec(name="poor_overlap", regime="poor", true_ate=1.0, propensity_strength=2.5),
)


# ---------------------------------------------------------------------------
# Estimator runners
# ---------------------------------------------------------------------------


def _run_aipw(data: dict[str, np.ndarray], seed: int) -> dict[str, Any]:
    from benchmarks.policyos_runner import extract_policyos_result
    from polisyos.foundry.methods.catalog.causal.treatment_effects import AIPWEstimator

    result = AIPWEstimator.pure_step(
        {"X": data["X"], "treatment": data["T"], "outcome": data["Y"]},
        {
            "crossfit_folds": 2,
            "n_repeats": 1,
            "bootstrap_draws": 30,
            "propensity_clipping": 0.01,
            "random_seed": seed,
            "nuisance_model_family": "fast",
        },
    )
    status = _explicit_status(result, result.get("report"), result.get("result"))
    if _is_refusal({"status": status}) or _is_estimator_failure({"status": status}):
        return {"status": status}
    extracted = extract_policyos_result(AIPWEstimator, data, result, reported_evidence_only=True)
    return {
        "ate": extracted.ate_pred,
        "ci_lower": extracted.ate_ci_lower,
        "ci_upper": extracted.ate_ci_upper,
        "status": "assumption_failed" if extracted.failed else "success",
        "interval_reported": extracted.ate_interval_reported,
    }


def _run_tmle(data: dict[str, np.ndarray], seed: int) -> dict[str, Any]:
    from benchmarks.policyos_runner import extract_policyos_result
    from polisyos.foundry.methods.catalog.causal.treatment_effects import TMLEEstimator

    result = TMLEEstimator.pure_step(
        {"X": data["X"], "treatment": data["T"], "outcome": data["Y"]},
        {
            "crossfit_folds": 2,
            "n_repeats": 1,
            "bootstrap_draws": 30,
            "propensity_clipping": 0.01,
            "random_seed": seed,
            "nuisance_model_family": "fast",
        },
    )
    status = _explicit_status(result, result.get("report"), result.get("result"))
    if _is_refusal({"status": status}) or _is_estimator_failure({"status": status}):
        return {"status": status}
    extracted = extract_policyos_result(TMLEEstimator, data, result, reported_evidence_only=True)
    return {
        "ate": extracted.ate_pred,
        "ci_lower": extracted.ate_ci_lower,
        "ci_upper": extracted.ate_ci_upper,
        "status": "assumption_failed" if extracted.failed else "success",
        "interval_reported": extracted.ate_interval_reported,
    }


def _extract_float(obj: object, *keys: str) -> tuple[float | None, bool]:
    """Read an optional number and separately report malformed present values."""
    for k in keys:
        if isinstance(obj, Mapping):
            if k not in obj:
                continue
            val = obj[k]
        elif hasattr(obj, k):
            val = getattr(obj, k)
        else:
            continue
        if val is None:
            return None, False
        if isinstance(val, (bool, np.bool_)):
            return None, True
        try:
            return float(val), False
        except (TypeError, ValueError, OverflowError):
            return None, True
    return None, False


def _explicit_status(*objects: object) -> str | None:
    """Return a reported status so a refusal cannot be hidden by fallback values."""
    statuses: list[str] = []
    for obj in objects:
        raw = obj.get("status") if isinstance(obj, Mapping) else getattr(obj, "status", None)
        if raw is not None:
            value = getattr(raw, "value", raw)
            statuses.append(str(value))
    if not statuses:
        return None
    refusal = next(
        (
            status
            for status in statuses
            if any(
                part in status.strip().lower().replace("-", "_").replace(" ", "_")
                for part in _REFUSAL_STATUS_PARTS
            )
        ),
        None,
    )
    if refusal is not None:
        return refusal
    for status in statuses:
        normalized = status.strip().lower().replace("-", "_").replace(" ", "_")
        if normalized in {"failed", "failure", "error", "exception"} or any(
            marker in normalized for marker in ("_failed", "_failure", "_error")
        ):
            return status
    return statuses[0]


_REFUSAL_STATUS_PARTS = (
    "assumption_failed",
    "blocked",
    "refused",
    "rejected",
    "unavailable",
    "not_established",
    "abstain",
)


def _is_refusal(out: object) -> bool:
    status = _explicit_status(out)
    if status is None:
        return False
    normalized = status.strip().lower().replace("-", "_").replace(" ", "_")
    return any(part in normalized for part in _REFUSAL_STATUS_PARTS)


def _is_estimator_failure(out: object) -> bool:
    status = _explicit_status(out)
    if status is None:
        return False
    normalized = status.strip().lower().replace("-", "_").replace(" ", "_")
    return normalized in {"failed", "failure", "error", "exception"} or any(
        marker in normalized for marker in ("_failed", "_failure", "_error")
    )


def _dgp_seed(base_seed: int, replication: int, dgp_name: str) -> int:
    """Derive an experiment seed from stable name bytes, independent of hash randomization."""
    digest = hashlib.sha256(dgp_name.encode("utf-8")).digest()
    name_offset = int.from_bytes(digest[:4], "big")
    return base_seed + replication * 1000 + name_offset


_ESTIMATORS: dict[str, Any] = {
    "aipw": _run_aipw,
    "tmle": _run_tmle,
}


# ---------------------------------------------------------------------------
# Monte Carlo loop
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class CoverageResult:
    estimator: str
    regime: str
    dgp_name: str
    n_runs: int
    n_covered: int
    n_valid_estimates: int
    n_valid_intervals: int
    n_input_failures: int
    n_estimator_failures: int
    n_refused: int
    n_missing_results: int
    n_malformed_results: int
    n_nonfinite_results: int
    n_invalid_intervals: int
    n_covered_valid: int
    mean_width: float | None
    mean_bias: float | None

    @property
    def coverage(self) -> float:
        """Coverage among every scheduled attempt, with unusable outputs as misses."""
        return self.n_covered / max(self.n_runs, 1)

    @property
    def conditional_coverage(self) -> float | None:
        """Coverage among attempts that produced a finite, ordered interval."""
        if self.n_valid_intervals == 0:
            return None
        return self.n_covered_valid / self.n_valid_intervals

    def as_report(self) -> dict[str, Any]:
        """Serialize counters with both coverage rates and their denominators."""
        return {
            **dataclasses.asdict(self),
            "coverage": self.coverage,
            "coverage_denominator": self.n_runs,
            "n_covered_all_attempts": self.n_covered,
            "conditional_coverage": self.conditional_coverage,
            "conditional_coverage_denominator": self.n_valid_intervals,
            "n_covered_valid_intervals": self.n_covered_valid,
        }


def run_coverage_monte_carlo(
    k: int = 50,
    n_obs: int = 300,
    base_seed: int = 2026,
) -> list[CoverageResult]:
    """Run Monte Carlo coverage validation across all DGPs and estimators."""
    if k < 1:
        raise ValueError("k must be positive so every result has a defined denominator")
    if n_obs < 1:
        raise ValueError("n_obs must be positive")
    if base_seed < 0:
        raise ValueError("base_seed must be non-negative")
    if not _DGPS:
        raise ValueError("at least one DGP must be selected")
    if not _ESTIMATORS:
        raise ValueError("at least one estimator must be selected")
    results: list[CoverageResult] = []

    for dgp in _DGPS:
        for est_name, est_fn in _ESTIMATORS.items():
            n_covered = 0
            n_covered_valid = 0
            widths: list[float] = []
            biases: list[float] = []
            n_valid_estimates = 0
            n_valid_intervals = 0
            n_input_failures = 0
            n_estimator_failures = 0
            n_refused = 0
            n_missing_results = 0
            n_malformed_results = 0
            n_nonfinite_results = 0
            n_invalid_intervals = 0

            for i in range(k):
                seed = _dgp_seed(base_seed, i, dgp.name)
                try:
                    data = dgp.generate(n_obs, seed)
                except Exception:
                    n_input_failures += 1
                    continue

                try:
                    out = est_fn(data, seed + 1)
                except Exception:
                    n_estimator_failures += 1
                    continue

                if _is_refusal(out):
                    n_refused += 1
                    continue
                if _is_estimator_failure(out):
                    n_estimator_failures += 1
                    continue
                if not isinstance(out, Mapping):
                    n_missing_results += 1
                    continue

                ate, ate_malformed = _extract_float(out, "ate", "point_estimate")
                ci_lo, lower_malformed = _extract_float(out, "ci_lower")
                ci_hi, upper_malformed = _extract_float(out, "ci_upper")
                if ate is not None and np.isfinite(ate):
                    bias = ate - dgp.true_ate
                    if not np.isfinite(bias):
                        n_nonfinite_results += 1
                        continue
                    n_valid_estimates += 1
                    biases.append(bias)
                if ate_malformed or lower_malformed or upper_malformed:
                    n_malformed_results += 1
                    continue
                if out.get("interval_reported") is False:
                    n_missing_results += 1
                    continue
                if ate is None or ci_lo is None or ci_hi is None:
                    n_missing_results += 1
                    continue
                if not (np.isfinite(ate) and np.isfinite(ci_lo) and np.isfinite(ci_hi)):
                    n_nonfinite_results += 1
                    continue
                if ci_lo > ci_hi:
                    n_invalid_intervals += 1
                    continue

                width = ci_hi - ci_lo
                if not np.isfinite(width):
                    n_nonfinite_results += 1
                    continue
                n_valid_intervals += 1
                widths.append(width)
                if ci_lo <= dgp.true_ate <= ci_hi:
                    n_covered += 1
                    n_covered_valid += 1

            accounted = (
                n_valid_intervals
                + n_input_failures
                + n_estimator_failures
                + n_refused
                + n_missing_results
                + n_malformed_results
                + n_nonfinite_results
                + n_invalid_intervals
            )
            if accounted != k:
                raise AssertionError(f"attempt accounting mismatch: {accounted} != {k}")

            results.append(
                CoverageResult(
                    estimator=est_name,
                    regime=dgp.regime,
                    dgp_name=dgp.name,
                    n_runs=k,
                    n_covered=n_covered,
                    n_valid_estimates=n_valid_estimates,
                    n_valid_intervals=n_valid_intervals,
                    n_input_failures=n_input_failures,
                    n_estimator_failures=n_estimator_failures,
                    n_refused=n_refused,
                    n_missing_results=n_missing_results,
                    n_malformed_results=n_malformed_results,
                    n_nonfinite_results=n_nonfinite_results,
                    n_invalid_intervals=n_invalid_intervals,
                    n_covered_valid=n_covered_valid,
                    mean_width=statistics.mean(widths) if widths else None,
                    mean_bias=statistics.mean(biases) if biases else None,
                )
            )

    return results


def print_coverage_report(results: list[CoverageResult]) -> None:
    """Print a formatted coverage report."""
    expected = {(dgp.name, dgp.regime, key) for dgp in _DGPS for key in _ESTIMATORS}
    observed = {(r.dgp_name, r.regime, r.estimator) for r in results}
    if (
        not expected
        or len(expected) != len(_DGPS) * len(_ESTIMATORS)
        or observed != expected
        or len(results) != len(expected)
        or len({r.n_runs for r in results}) != 1
        or any(r.n_runs < 1 for r in results)
    ):
        raise ValueError("incomplete or inconsistent coverage experiment")
    lines: list[str] = []
    lines.append("\n" + "=" * 132)
    lines.append(
        "Monte Carlo Coverage Validation Report\n"
        "Scope: listed synthetic DGPs and estimators only. "
        "Real ACIC data and external comparators are not loaded."
    )
    lines.append(
        f"{'Estimator':<10} {'Regime':<12} {'DGP':<20} "
        f"{'All-attempt':<12} {'Conditional':<12} {'Estimates':<10} "
        f"{'Intervals':<10} {'Runs':<6} "
        f"{'Fail':<6} {'Refused':<8} {'Missing':<8} "
        f"{'Malformed':<10} {'Nonfinite':<10} {'Bad CI':<8} "
        f"{'Width':<10} {'Bias':<10}"
    )
    lines.append("-" * 132)

    all_pass = True
    for r in results:
        cov = r.coverage
        status = "OK" if cov >= 0.90 else "FAIL"
        conditional = "n/a" if r.conditional_coverage is None else f"{r.conditional_coverage:.3f}"
        width = "n/a" if r.mean_width is None else f"{r.mean_width:.3f}"
        bias = "n/a" if r.mean_bias is None else f"{r.mean_bias:+.4f}"
        if cov < 0.90:
            all_pass = False
        lines.append(
            f"{r.estimator:<10} {r.regime:<12} {r.dgp_name:<20} "
            f"{cov:<12.3f} {conditional:<12} {r.n_valid_estimates:<10} "
            f"{r.n_valid_intervals:<10} "
            f"{r.n_runs:<6} {r.n_input_failures + r.n_estimator_failures:<6} "
            f"{r.n_refused:<8} {r.n_missing_results:<8} {r.n_malformed_results:<10} "
            f"{r.n_nonfinite_results:<10} "
            f"{r.n_invalid_intervals:<8} "
            f"{width:<10} {bias:<10} {status}"
        )

    lines.append("-" * 132)
    lines.append(
        f"Overall: {'PASS' if all_pass else 'NEEDS WORK'} "
        f"(target: all-attempt coverage >= 0.90 at nominal 0.95)"
    )
    lines.append("=" * 132)
    sys.stdout.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="Monte Carlo CI coverage validation")
    parser.add_argument("--k", type=int, default=50, help="Number of MC replications")
    parser.add_argument("--n-obs", type=int, default=300, help="Observations per dataset")
    parser.add_argument("--seed", type=int, default=2026, help="Base random seed")
    parser.add_argument("--json", type=str, default=None, help="Save JSON report to path")
    args = parser.parse_args()

    t0 = time.perf_counter()
    results = run_coverage_monte_carlo(k=args.k, n_obs=args.n_obs, base_seed=args.seed)
    elapsed = time.perf_counter() - t0

    print_coverage_report(results)
    sys.stdout.write(f"\nCompleted in {elapsed:.1f}s\n")

    if args.json:
        report = {
            "params": {"k": args.k, "n_obs": args.n_obs, "seed": args.seed},
            "design": {
                "dgps": [dataclasses.asdict(dgp) for dgp in _DGPS],
                "estimators": list(_ESTIMATORS),
                "seed_derivation": (
                    "base_seed + replication_index * 1000 + uint32_big_endian "
                    "from the first four SHA-256 bytes of the DGP name"
                ),
                "all_attempt_coverage_target": 0.90,
                "conditional_coverage_is_descriptive": True,
            },
            "unresolved_by_construction": [
                "This run uses only the listed synthetic DGPs and estimators; "
                "it does not load real ACIC data or external comparators."
            ],
            "elapsed_s": round(elapsed, 2),
            "results": [r.as_report() for r in results],
        }
        Path(args.json).write_text(json.dumps(report, indent=2, allow_nan=False))
        sys.stdout.write(f"JSON report saved to {args.json}\n")


if __name__ == "__main__":
    main()
