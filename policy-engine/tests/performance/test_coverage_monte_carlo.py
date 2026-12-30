"""Behavioral controls for Monte Carlo coverage accounting."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.estimation import coverage_monte_carlo as coverage


def test_coverage_counts_each_attempt_and_separates_conditional_coverage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class DGP:
        name = "mixed_outcomes"
        regime = "test"
        true_ate = 1.0
        propensity_strength = 0.0

        def __init__(self) -> None:
            self.seeds: list[int] = []

        def generate(self, _n_obs: int, seed: int) -> dict[str, float]:
            self.seeds.append(seed)
            if len(self.seeds) == 2:
                raise ValueError("synthetic input-generation failure")
            return {"seed": float(seed)}

    dgp = DGP()
    outcomes = iter(
        (
            {"ate": 1.0, "ci_lower": 0.5, "ci_upper": 1.5},
            {"status": "error"},
            {"status": "assumption_failed", "ate": 1.0, "ci_lower": 0.5, "ci_upper": 1.5},
            {"ate": 1.0},
            {"ate": 1.0, "ci_lower": "not-a-number", "ci_upper": 1.5},
            {"ate": 1.0, "ci_lower": float("nan"), "ci_upper": 1.5},
            {"ate": 1.0, "ci_lower": 1.2, "ci_upper": 0.8},
            {"ate": 1.0, "ci_lower": 1.1, "ci_upper": 1.5},
        )
    )
    estimator_calls = 0

    def estimate(_data: dict[str, float], _seed: int) -> dict[str, float]:
        nonlocal estimator_calls
        estimator_calls += 1
        if estimator_calls == 2:
            raise RuntimeError("synthetic estimator failure")
        return next(outcomes)

    monkeypatch.setattr(coverage, "_DGPS", (dgp,))
    monkeypatch.setattr(coverage, "_ESTIMATORS", {"controlled": estimate})

    result = coverage.run_coverage_monte_carlo(k=10, n_obs=10, base_seed=31)[0]

    assert dgp.seeds == [coverage._dgp_seed(31, i, dgp.name) for i in range(10)]
    assert result.n_runs == 10
    assert result.n_input_failures == 1
    assert result.n_estimator_failures == 2
    assert result.n_refused == 1
    assert result.n_missing_results == 1
    assert result.n_malformed_results == 1
    assert result.n_nonfinite_results == 1
    assert result.n_invalid_intervals == 1
    assert result.n_valid_estimates == 6
    assert result.n_valid_intervals == 2
    assert result.n_covered == result.n_covered_valid == 1
    assert result.coverage == pytest.approx(1 / 10)
    assert result.conditional_coverage == pytest.approx(0.5)
    assert result.mean_width == pytest.approx(0.7)
    assert result.mean_bias == pytest.approx(0.0)
    serialized = result.as_report()
    assert serialized["coverage_denominator"] == 10
    assert serialized["n_covered_all_attempts"] == 1
    assert serialized["conditional_coverage_denominator"] == 2
    assert serialized["n_covered_valid_intervals"] == 1
    json.dumps(serialized, allow_nan=False)

    coverage.print_coverage_report([result])
    report = capsys.readouterr().out
    assert "All-attempt" in report
    assert "Conditional" in report
    assert "NEEDS WORK" in report


def test_summary_rejects_removed_repeated_or_mixed_cells(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing estimator or changed replication budget cannot turn into a pass."""
    from dataclasses import replace

    def exact(data: dict[str, float], _seed: int) -> dict[str, float]:
        return {"ate": float(data["true_ate"]), "ci_lower": 0.0, "ci_upper": 2.0}

    monkeypatch.setattr(coverage, "_ESTIMATORS", {"one": exact, "two": exact})
    rows = coverage.run_coverage_monte_carlo(k=3, n_obs=10)
    coverage.print_coverage_report(rows)
    assert "Overall: PASS" in capsys.readouterr().out
    for invalid in (
        [],
        rows[:-1],
        [*rows[:-1], rows[0]],
        [*rows[:-1], replace(rows[-1], n_runs=4)],
    ):
        with pytest.raises(ValueError, match="incomplete or inconsistent"):
            coverage.print_coverage_report(invalid)
        assert not capsys.readouterr().out


def test_dgp_seed_and_generated_data_match_across_cold_hash_seed_processes() -> None:
    root = Path(__file__).resolve().parents[2]
    script = "\n".join(
        (
            "import hashlib, json",
            "from benchmarks.estimation import coverage_monte_carlo as m",
            "dgp = m._DGPS[0]",
            "seed = m._dgp_seed(2026, 7, dgp.name)",
            "data = dgp.generate(24, seed)",
            "raw = b''.join(data[k].tobytes() for k in sorted(data))",
            "digest = hashlib.sha256(raw).hexdigest()",
            "legacy = 2026 + 7 * 1000 + hash(dgp.name) % 10000",
            "print(json.dumps({'seed': seed, 'data': digest, 'legacy_seed': legacy}))",
        )
    )
    process_results: list[dict[str, object]] = []
    for hash_seed in ("1", "98765"):
        env = {**os.environ, "PYTHONHASHSEED": hash_seed}
        completed = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=root,
            env=env,
            capture_output=True,
            check=True,
            text=True,
        )
        process_results.append(json.loads(completed.stdout))

    assert process_results[0]["seed"] == process_results[1]["seed"]
    assert process_results[0]["data"] == process_results[1]["data"]
    assert process_results[0]["legacy_seed"] != process_results[1]["legacy_seed"]


def test_standalone_entrypoint_can_read_shared_benchmark_adapter_outside_checkout() -> None:
    script_path = Path(coverage.__file__).resolve()
    root = script_path.parents[2]
    probe = "\n".join(
        (
            "import runpy",
            f"runpy.run_path({str(script_path)!r}, run_name='coverage_probe')",
            "from benchmarks.policyos_runner import extract_policyos_result",
            "assert callable(extract_policyos_result)",
        )
    )
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)

    completed = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=root.parent,
        env=env,
        capture_output=True,
        check=True,
        text=True,
    )

    assert completed.returncode == 0


def test_coverage_requires_a_nonempty_design() -> None:
    with pytest.raises(ValueError, match="k must be positive"):
        coverage.run_coverage_monte_carlo(k=0)
    assert coverage._extract_float(
        {"ate": None, "point_estimate": 2.0}, "ate", "point_estimate"
    ) == (
        None,
        False,
    )


def test_failed_attempts_without_intervals_serialize_as_measured_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dgp = coverage.DGPSpec(
        name="failure_only", regime="test", true_ate=1.0, propensity_strength=0.0
    )

    def fail(_data: dict[str, object], _seed: int) -> dict[str, object]:
        raise RuntimeError("controlled estimator failure")

    monkeypatch.setattr(coverage, "_DGPS", (dgp,))
    monkeypatch.setattr(coverage, "_ESTIMATORS", {"failing": fail})

    result = coverage.run_coverage_monte_carlo(k=2, n_obs=8)[0]

    assert result.n_runs == 2
    assert result.n_estimator_failures == 2
    assert result.n_valid_intervals == 0
    assert result.coverage == 0.0
    assert result.conditional_coverage is None
    assert result.mean_width is None
    assert result.mean_bias is None
    json.dumps(result.as_report(), allow_nan=False)


def test_aipw_adapter_keeps_typed_refusal_and_unreported_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.foundry.methods.catalog.causal.treatment_effects import AIPWEstimator

    raw_fallback = {"ate": 1.0, "ci_lower": 0.5, "ci_upper": 1.5}
    refused = {
        "report": SimpleNamespace(
            status="assumption_failed", status_reason="positivity was not established"
        ),
        "result": raw_fallback,
    }
    monkeypatch.setattr(AIPWEstimator, "pure_step", staticmethod(lambda *_a, **_k: refused))

    data = {"X": None, "T": None, "Y": None}
    result = coverage._run_aipw(data, 41)

    assert result == {"status": "assumption_failed"}

    nested_refusal = {"result": {"status": "blocked", **raw_fallback}}
    monkeypatch.setattr(AIPWEstimator, "pure_step", staticmethod(lambda *_a, **_k: nested_refusal))
    assert coverage._run_aipw(data, 41)["status"] == "blocked"

    missing_interval = {
        "report": SimpleNamespace(
            status="success",
            point_estimate=1.0,
            confidence_interval=None,
            ci_lower=None,
            ci_upper=None,
            method_params={},
        ),
        "result": raw_fallback,
    }
    monkeypatch.setattr(
        AIPWEstimator, "pure_step", staticmethod(lambda *_a, **_k: missing_interval)
    )

    result = coverage._run_aipw(data, 42)

    assert result["ate"] == 1.0
    assert result["interval_reported"] is False
    assert result["ci_lower"] != result["ci_lower"]
    assert result["ci_upper"] != result["ci_upper"]

    from polisyos.foundry.methods.catalog.causal.treatment_effects import TMLEEstimator

    monkeypatch.setattr(TMLEEstimator, "pure_step", staticmethod(lambda *_a, **_k: refused))
    tmle_result = coverage._run_tmle(data, 43)
    assert tmle_result == {"status": "assumption_failed"}


def test_extreme_attempts_remain_in_the_denominator(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = iter(
        [
            {"ate": 1.0, "ci_lower": -1e308, "ci_upper": 1e308},
            {"ate": 10**400, "ci_lower": 0, "ci_upper": 2},
            {"ate": True, "ci_lower": 0, "ci_upper": 2},
            {"ate": 1e308, "ci_lower": 0.0, "ci_upper": 1e308},
            {"ate": 1e308, "ci_lower": 0.0, "ci_upper": 1e308},
        ]
    )
    monkeypatch.setattr(coverage, "_DGPS", (coverage._DGPS[0],))
    monkeypatch.setattr(coverage, "_ESTIMATORS", {"extreme": lambda *_: next(outputs)})
    row = coverage.run_coverage_monte_carlo(k=5, n_obs=60, base_seed=3)[0]
    assert row.n_runs == 5
    assert row.n_malformed_results == 2
    assert row.n_nonfinite_results == 1
    assert row.n_covered == row.n_valid_intervals == 2
    assert row.mean_width == 1e308
    assert row.mean_bias == pytest.approx(1e308 * (2 / 3))
    json.dumps(row.as_report(), allow_nan=False)
