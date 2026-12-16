from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_REPORT_DIR = REPO_ROOT / "benchmarks" / "_reports"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _env() -> dict[str, str]:
    env = os.environ.copy()
    pythonpath = f"{REPO_ROOT / 'src'}:{REPO_ROOT}"
    if env.get("PYTHONPATH"):
        pythonpath = f"{pythonpath}:{env['PYTHONPATH']}"
    env["PYTHONPATH"] = pythonpath
    env["BENCH_TEST_FAST"] = "1"
    return env


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=REPO_ROOT,
        env=_env(),
        text=True,
        capture_output=True,
        check=False,
    )


def test_lbidd_cli_smoke_emits_unified_json(tmp_path: Path):
    out = tmp_path / "lbidd.json"
    result = _run(
        [
            "python3",
            "benchmarks/estimation/lbidd_benchmark.py",
            "--mode",
            "smoke",
            "--n-obs",
            "40",
            "--n-reps",
            "1",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert out.exists(), result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["suite_id"] == "estimation_lbidd"
    assert payload["mode"] == "smoke"
    assert payload["benchmark_tier"] == "local_evidence"
    assert payload["estimator_profile"] == "flagship_plus_production"
    assert payload["cases"]
    assert payload["preflight"]["data_source"] in {"synthetic_replica", "real_lbidd"}
    assert payload["preflight"]["dataset_family"] == "lbidd"
    assert payload["standardized_metrics"]
    assert payload["literature_anchor"]
    assert payload["method_profile"] == "production_estimation"
    assert "flagship_scorecard" in payload["aggregate_metrics"]
    assert "ranking_summary" in payload["aggregate_metrics"]


def test_lbidd_cli_acceptance_fails_fast_without_real_data():
    result = _run(
        [
            "python3",
            "benchmarks/estimation/lbidd_benchmark.py",
            "--mode",
            "acceptance",
            "--quiet",
        ]
    )
    assert result.returncode == 2
    assert "acceptance" in result.stdout.lower()
    assert "failed" in result.stdout.lower()


def test_realcause_cli_smoke_emits_unified_json(tmp_path: Path):
    out = tmp_path / "realcause.json"
    result = _run(
        [
            "python3",
            "benchmarks/estimation/realcause_benchmark.py",
            "--mode",
            "smoke",
            "--n-reps",
            "1",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert out.exists(), result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["suite_id"] == "estimation_realcause"
    assert payload["mode"] == "smoke"
    assert payload["benchmark_tier"] == "local_evidence"
    assert payload["estimator_profile"] == "flagship_plus_production"
    assert payload["cases"]
    assert payload["preflight"]["data_source"] in {"synthetic_replica", "real_realcause"}
    assert payload["preflight"]["dataset_family"] == "realcause"
    assert payload["standardized_metrics"]
    assert payload["literature_anchor"]
    assert payload["method_profile"] == "production_estimation"
    assert "flagship_scorecard" in payload["aggregate_metrics"]
    assert "distributional_ranking_summary" in payload["aggregate_metrics"]


def test_realcause_cli_acceptance_fails_fast_without_real_data():
    result = _run(
        [
            "python3",
            "benchmarks/estimation/realcause_benchmark.py",
            "--mode",
            "acceptance",
            "--quiet",
        ]
    )
    assert result.returncode == 2
    assert "acceptance" in result.stdout.lower()
    assert "failed" in result.stdout.lower()


def test_hte_cli_smoke_emits_unified_json(tmp_path: Path):
    out = tmp_path / "hte.json"
    result = _run(
        [
            "python3",
            "benchmarks/hte/interpretable_hte_benchmark.py",
            "--mode",
            "smoke",
            "--n-obs",
            "80",
            "--n-reps",
            "1",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert out.exists(), result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["suite_id"] == "hte_interpretable"
    assert payload["mode"] == "smoke"
    assert payload["benchmark_tier"] == "local_evidence"
    assert payload["estimator_profile"] == "production_hte"
    assert payload["cases"]
    assert payload["preflight"]["data_source"] == "synthetic_ground_truth"
    assert payload["preflight"]["dataset_family"] == "hte_interpretable"
    assert payload["literature_anchor"]
    assert payload["aggregate_metrics"]["acceptance_bar"]["checks"]
    assert "final_milestone_bar" in payload["aggregate_metrics"]


def test_acic_cli_smoke_emits_literature_anchor_and_production_profile(tmp_path: Path):
    out = tmp_path / "acic.json"
    result = _run(
        [
            "python3",
            "benchmarks/estimation/acic_benchmark.py",
            "--mode",
            "smoke",
            "--n-obs",
            "40",
            "--n-reps",
            "1",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert out.exists(), result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["suite_id"] == "estimation_acic"
    assert payload["literature_anchor"]
    assert payload["method_profile"] == "production_estimation"


def test_run_all_estimation_filter_matches_suites(tmp_path: Path):
    json_dir = tmp_path / "estimation-run"
    result = _run(
        [
            "bash",
            "benchmarks/run_all_benchmarks.sh",
            "--mode",
            "acceptance",
            "--circuit",
            "estimation",
            "--json-dir",
            str(json_dir),
            "--quiet",
        ]
    )
    assert result.returncode != 0
    summary = json.loads((json_dir / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["filter"] == "estimation"
    assert summary["mode"] == "acceptance"
    assert summary["tier"] == "research_acceptance"
    assert summary["matched"] == 3
    assert len(summary["suite_results"]) == 3


def test_run_all_research_tier_is_reflected_in_summary(tmp_path: Path):
    json_dir = tmp_path / "research-tier"
    result = _run(
        [
            "bash",
            "benchmarks/run_all_benchmarks.sh",
            "--mode",
            "smoke",
            "--tier",
            "research_acceptance",
            "--circuit",
            "missing_mgraph",
            "--json-dir",
            str(json_dir),
            "--quiet",
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads((json_dir / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["filter"] == "missing_mgraph"
    assert summary["tier"] == "research_acceptance"


def test_suite_registry_cli_emits_extended_contour_fields():
    result = _run(
        [
            "python3",
            "benchmarks/suite_registry.py",
            "--format",
            "json",
            "--validation-contour",
            "academic",
            "--alias",
            "proof_closure",
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert {item["suite_id"] for item in payload} == {
        "proof_closure_public",
        "proof_closure_hidden_release",
    }
    assert all(item["validation_contours"] == ["academic"] for item in payload)
    assert {item["visibility"] for item in payload} == {"public", "hidden_release"}


def test_run_all_contour_and_visibility_filters_are_reflected_in_summary(tmp_path: Path):
    json_dir = tmp_path / "academic-hidden"
    result = _run(
        [
            "bash",
            "benchmarks/run_all_benchmarks.sh",
            "--mode",
            "smoke",
            "--contour",
            "academic",
            "--visibility",
            "hidden_release",
            "--circuit",
            "proof_closure",
            "--json-dir",
            str(json_dir),
            "--quiet",
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads((json_dir / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["validation_contour"] == "academic"
    assert summary["visibility"] == "hidden_release"
    assert summary["matched"] == 1
    assert summary["suite_results"][0]["suite_id"] == "proof_closure_hidden_release"


def test_run_all_invalid_filter_fails(tmp_path: Path):
    json_dir = tmp_path / "invalid-filter"
    result = _run(
        [
            "bash",
            "benchmarks/run_all_benchmarks.sh",
            "--mode",
            "smoke",
            "--circuit",
            "does-not-exist",
            "--json-dir",
            str(json_dir),
            "--quiet",
        ]
    )
    assert result.returncode == 2
    assert "No benchmark suites matched" in (result.stdout + result.stderr)


def test_run_all_estimation_acceptance_fails_fast(tmp_path: Path):
    json_dir = tmp_path / "acceptance-estimation"
    result = _run(
        [
            "bash",
            "benchmarks/run_all_benchmarks.sh",
            "--mode",
            "acceptance",
            "--circuit",
            "estimation",
            "--json-dir",
            str(json_dir),
            "--quiet",
        ]
    )
    assert result.returncode != 0
    assert "acceptance" in result.stdout.lower()


def test_run_all_legacy_suite_filter_resolves_to_canonical_last_suite_summary(tmp_path: Path):
    json_dir = tmp_path / "legacy-suite"
    result = _run(
        [
            "bash",
            "benchmarks/run_all_benchmarks.sh",
            "--mode",
            "smoke",
            "--circuit",
            "repro_deterministic",
            "--json-dir",
            str(json_dir),
            "--quiet",
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads((json_dir / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["matched"] == 1
    assert summary["suite_results"][0]["suite_id"] == "reproducibility_deterministic"
    last_suite = json.loads((json_dir / "last_suite_summary.json").read_text(encoding="utf-8"))
    assert last_suite["suite_id"] == "reproducibility_deterministic"


def test_suite_registry_cli_supports_alias_and_claim_profile_filters():
    alias_result = _run(
        [
            "python3",
            "benchmarks/suite_registry.py",
            "--profile",
            "air-m2",
            "--alias",
            "stress",
            "--format",
            "json",
        ]
    )
    assert alias_result.returncode == 0, alias_result.stdout + alias_result.stderr
    alias_payload = json.loads(alias_result.stdout)
    assert {item["suite_id"] for item in alias_payload} == {
        "adversarial_symbolic_stress",
        "temporal_hidden",
    }

    claim_result = _run(
        [
            "python3",
            "benchmarks/suite_registry.py",
            "--profile",
            "air-m2",
            "--claim-profile",
            "frontier_frontier_claim",
            "--format",
            "json",
        ]
    )
    assert claim_result.returncode == 0, claim_result.stdout + claim_result.stderr
    claim_payload = json.loads(claim_result.stdout)
    suite_ids = {item["suite_id"] for item in claim_payload}
    assert "symbolic" in suite_ids
    assert "adversarial_symbolic_stress" in suite_ids
    assert "temporal_gold" in suite_ids
    assert "temporal_hidden" in suite_ids
    assert "estimation_acic" not in suite_ids


def test_temporal_gold_cli_smoke_emits_publication_payload(tmp_path: Path):
    out = tmp_path / "temporal_gold.json"
    result = _run(
        [
            "python3",
            "benchmarks/temporal/temporal_gold_benchmark.py",
            "--mode",
            "smoke",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert out.exists(), result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["suite_id"] == "temporal_gold"
    assert payload["benchmark_family"] == "temporal_causal_dynamics"
    assert payload["baseline_snapshot_ref"] == "temporal_gold@synthetic-v1"
    assert payload["public_claim_eligible"] is True
    assert payload["literature_anchor"]
    scorecard = payload["aggregate_metrics"]["temporal_scorecard"]
    assert scorecard["engine_route_coverage_rate"] == 1.0
    assert scorecard["bundle_presence_rate"] == 1.0
    assert scorecard["artifact_loadability_rate"] == 1.0
    assert scorecard["policy_lineage_rate"] == 1.0
    assert scorecard["diagnostics_artifact_presence_rate"] == 1.0
    assert scorecard["truthful_fallback_disclosure_rate"] == 1.0
    assert payload["regression_guard"]


def test_temporal_gold_removed_engine_route_refuses_publication(monkeypatch, tmp_path: Path):
    benchmarks_pkg = importlib.import_module("benchmarks")
    monkeypatch.setattr(benchmarks_pkg, "__path__", [str(REPO_ROOT / "benchmarks")])
    importlib.invalidate_caches()

    from benchmarks.temporal.temporal_gold_benchmark import main
    from polisyos.foundry.methods.catalog.causal.causal_engine import CausalEngine

    def removed_route(*args, **kwargs):
        raise RuntimeError("temporal_engine_route_removed")

    monkeypatch.setattr(CausalEngine, "temporal_causal_effect", removed_route)
    out = tmp_path / "removed_engine.json"
    assert main(["--mode", "smoke", "--quiet", "--json", str(out)]) == 1
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["overall_status"] == "error"
    assert payload["n_errors"] == payload["n_total"] == 5
    assert payload["public_claim_eligible"] is False
    assert payload["blockers"] == ["temporal_gold_scorecard_not_met"]
    assert all("temporal_engine_route_removed" in case["error_msg"] for case in payload["cases"])
    scorecard = payload["aggregate_metrics"]["temporal_scorecard"]
    assert scorecard["engine_route_coverage_rate"] == 0.0
    assert scorecard["checks"]["all_registered_cases_evaluated"] is False
    assert scorecard["passes_all"] is False


def test_temporal_gold_missing_route_check_stays_in_scorecard_denominator(monkeypatch):
    from dataclasses import replace

    benchmarks_pkg = importlib.import_module("benchmarks")
    monkeypatch.setattr(benchmarks_pkg, "__path__", [str(REPO_ROOT / "benchmarks")])
    importlib.invalidate_caches()

    from benchmarks.temporal.common import build_gold_scorecard
    from benchmarks.temporal.fixtures import _gold_panel_delayed_effect

    result = _gold_panel_delayed_effect()
    assert result.passes
    missing_route = dict(result.acceptance_checks)
    del missing_route["engine_route_used"]
    scorecard = build_gold_scorecard([result, replace(result, acceptance_checks=missing_route)])
    assert scorecard["engine_route_coverage_rate"] == 0.5
    assert scorecard["passes_all"] is False


def test_temporal_hidden_reload_metric_preserves_nonpersisted_case_applicability(monkeypatch):
    from dataclasses import replace

    benchmarks_pkg = importlib.import_module("benchmarks")
    monkeypatch.setattr(benchmarks_pkg, "__path__", [str(REPO_ROOT / "benchmarks")])
    importlib.invalidate_caches()

    from benchmarks.temporal.common import build_hidden_summary
    from benchmarks.temporal.fixtures import _gold_panel_delayed_effect

    result = _gold_panel_delayed_effect()
    assert result.passes
    failed_reload = {**result.acceptance_checks, "artifact_loadability": False}
    nonpersisted = dict(result.acceptance_checks)
    del nonpersisted["artifact_loadability"]
    summary = build_hidden_summary(
        [
            replace(result, acceptance_checks=failed_reload),
            replace(result, acceptance_checks=nonpersisted),
        ]
    )
    assert summary["artifact_reload_failure_rate"] == 1.0


def test_temporal_dtr_expected_state_curve_follows_the_known_fixture_law(monkeypatch):
    benchmarks_pkg = importlib.import_module("benchmarks")
    monkeypatch.setattr(benchmarks_pkg, "__path__", [str(REPO_ROOT / "benchmarks")])
    importlib.invalidate_caches()

    from benchmarks.temporal.fixtures import _dynamic_dtr_data, _known_dtr_optimal_state_effect

    expected_path = _known_dtr_optimal_state_effect(_dynamic_dtr_data())
    # Independently integrated known-law values for the fixed seed-77 population.
    assert expected_path == pytest.approx((0.0, 0.20596153846153845, 0.3599910751347), abs=1e-12)
    # Even treating every positive state cannot give the former hand-set 0.35 at t=1.
    assert expected_path[1] < 0.35


@pytest.mark.parametrize("removal", ["constant", "old_threshold", "last_stage"])
def test_temporal_adaptive_replay_checks_actions_not_profile_markers(
    monkeypatch, tmp_path: Path, removal: str
):
    import numpy as np

    benchmarks_pkg = importlib.import_module("benchmarks")
    monkeypatch.setattr(benchmarks_pkg, "__path__", [str(REPO_ROOT / "benchmarks")])
    importlib.invalidate_caches()

    from benchmarks.temporal import fixtures
    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.foundry.methods.catalog.causal import g_computation
    from polisyos.ir.analytics.dynamic_regime import (
        DynamicTreatmentRegime,
        RegimeRule,
        load_dynamic_treatment_regime,
        persist_dynamic_treatment_regime,
    )

    data = fixtures._dynamic_dtr_data()
    coefficients = []
    for stage, interaction in enumerate((2.0, -2.0, 1.0)):
        weights = [0.0] * (2 * stage + 4)
        weights[-3] = 0.2  # Action effect changes sign with the current state.
        weights[-2] = interaction
        coefficients.append(tuple(weights))
    regime = DynamicTreatmentRegime(
        schema_version="1.1",
        time_points=(0, 1, 2),
        treatment_variables=("A_0", "A_1", "A_2"),
        time_varying_covariates=("state",),
        outcome="Y",
        rule=RegimeRule.LINEAR_BLIP,
        decision_rule_profile="linear_q_current_interactions.v1",
        n_covariates=1,
        stage_coefficients=tuple(coefficients),
    )
    root = tmp_path / "cas"
    ref = persist_dynamic_treatment_regime(ensure_ir_artifact_store(FileSystemCAS(root)), regime)
    restored = load_dynamic_treatment_regime(ensure_ir_artifact_store(FileSystemCAS(root)), ref)
    assert restored == regime
    assert fixtures._adaptive_policy_replay_check(restored, data)
    original_apply = g_computation._apply_regime

    def removed_adaptiveness(history, current, *args, **kwargs):
        if removal == "old_threshold":
            return (current[:, 0] > 0.6).astype(float)
        if removal == "last_stage" and kwargs["time_index"] != 2:
            return original_apply(history, current, *args, **kwargs)
        return np.ones(len(current))

    monkeypatch.setattr(g_computation, "_apply_regime", removed_adaptiveness)
    assert not fixtures._adaptive_policy_replay_check(restored, data)
    # Artifact bytes/profile/rule survive while only their consumed behavior changes.
    assert (
        load_dynamic_treatment_regime(ensure_ir_artifact_store(FileSystemCAS(root)), ref) == regime
    )


def test_temporal_hidden_adaptive_case_uses_the_known_state_law(monkeypatch):
    benchmarks_pkg = importlib.import_module("benchmarks")
    monkeypatch.setattr(benchmarks_pkg, "__path__", [str(REPO_ROOT / "benchmarks")])
    importlib.invalidate_caches()

    from benchmarks.temporal.fixtures import _hidden_adaptive_policy_lineage_case

    result = _hidden_adaptive_policy_lineage_case()
    assert result.passes
    assert result.acceptance_checks["adaptive_policy_rule"]
    assert result.thresholds["max_path_rmse"] == 0.40
    assert result.thresholds["max_integral_effect_abs_error"] == 0.40
    assert result.thresholds["min_band_coverage"] == 0.70


def test_temporal_hidden_cli_smoke_emits_hidden_summary(tmp_path: Path):
    out = tmp_path / "temporal_hidden.json"
    result = _run(
        [
            "python3",
            "benchmarks/temporal/temporal_hidden_benchmark.py",
            "--mode",
            "smoke",
            "--quiet",
            "--json",
            str(out),
        ]
    )
    assert out.exists(), result.stdout + result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["suite_id"] == "temporal_hidden"
    assert payload["benchmark_family"] == "temporal_causal_dynamics"
    assert payload["baseline_snapshot_ref"] == "temporal_hidden@synthetic-v1"
    assert payload["public_claim_eligible"] is False
    assert "hidden_temporal_summary" in payload["aggregate_metrics"]
    assert (
        payload["aggregate_metrics"]["hidden_temporal_summary"]["artifact_reload_failure_rate"]
        == 0.0
    )
    assert all(case["case_id"].startswith("temporal_hidden::case_") for case in payload["cases"])


@pytest.mark.parametrize("suite_id", ["temporal_gold", "temporal_hidden"])
def test_run_all_temporal_filters_execute_single_suite(tmp_path: Path, suite_id: str):
    json_dir = tmp_path / suite_id
    result = _run(
        [
            "bash",
            "benchmarks/run_all_benchmarks.sh",
            "--mode",
            "smoke",
            "--circuit",
            suite_id,
            "--json-dir",
            str(json_dir),
            "--quiet",
        ]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads((json_dir / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["matched"] == 1
    assert summary["suite_results"][0]["suite_id"] == suite_id


def test_honest_cli_supports_unified_benchmark_contract(tmp_path: Path, monkeypatch):
    for module_name in (
        "benchmarks.honest_comparison.run_honest_benchmark",
        "benchmarks.honest_comparison.metrics",
        "benchmarks.honest_comparison",
    ):
        sys.modules.pop(module_name, None)
    benchmarks_pkg = importlib.import_module("benchmarks")
    benchmarks_pkg.__path__ = [str(REPO_ROOT / "benchmarks")]
    importlib.invalidate_caches()

    honest_cli = importlib.import_module("benchmarks.honest_comparison.run_honest_benchmark")
    metrics = importlib.import_module("benchmarks.honest_comparison.metrics")
    aggregated_metrics = metrics.AggregatedMetrics
    requested = honest_cli.nuisance_config_for_tier(honest_cli.FairnessTier.B)
    assert requested is not None
    check = honest_cli.check_requested_config_constraints(
        {"policyos_tmle": requested, "Raw_DoWhy_Linear": requested}
    )
    manifest = json.loads(check.manifest_json)

    raw_result = {
        "metrics": {
            "best_effort": [
                aggregated_metrics(
                    method_name="policyos_tmle",
                    dataset_name="lalonde_n500",
                    tier="best_effort",
                    n_replications=3,
                    n_failed=0,
                    ate_bias=0.01,
                    ate_bias_se=0.0,
                    ate_rmse=0.02,
                    ate_rmse_se=0.0,
                    ci_coverage=1.0,
                    ci_coverage_se=0.0,
                    ci_width_mean=0.5,
                    pehe=None,
                    pehe_se=None,
                    wall_time_mean=0.1,
                    wall_time_p95=0.1,
                    failure_rate=0.0,
                    per_rep_ate_error=[],
                    per_rep_sq_error=[],
                )
            ]
        },
        "pairwise": {"best_effort": [{"p_value": 0.3}]},
        "fairness_manifests": {"best_effort": manifest},
        "env": {"python_version": "test"},
    }
    raw_result["metrics"]["best_effort"].append(
        aggregated_metrics(
            method_name="Raw_DoWhy_Linear",
            dataset_name="lalonde_n500",
            tier="best_effort",
            n_replications=3,
            n_failed=0,
            ate_bias=0.1,
            ate_bias_se=0.0,
            ate_rmse=0.3,
            ate_rmse_se=0.0,
            ci_coverage=0.5,
            ci_coverage_se=0.25,
            ci_width_mean=3.92,
            pehe=None,
            pehe_se=None,
            wall_time_mean=0.1,
            wall_time_p95=0.1,
            failure_rate=0.0,
            per_rep_ate_error=[],
            per_rep_sq_error=[],
        )
    )

    monkeypatch.setattr(honest_cli, "run_benchmark", lambda cfg, output_path=None: raw_result)
    out = tmp_path / "honest.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_honest_benchmark.py",
            "--mode",
            "smoke",
            "--quiet",
            "--json",
            str(out),
        ],
    )

    assert honest_cli.main() == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["suite_id"] == "honest_comparison"
    assert payload["overall_status"] == "passed"
    assert payload["cases"]

    assert payload["public_claim_eligible"] is False
    assert any("requested input fields only" in note for note in payload["interpretation_notes"])
    assert any(
        "Raw_DoWhy" in note and "ci_coverage_se" in note and "unverified" in note
        for note in payload["interpretation_notes"]
    )
    raw_case = next(
        case for case in payload["cases"] if case["case_id"] == "best_effort::lalonde_n500"
    )
    raw_row = next(
        row
        for row in raw_case["result_payload"]["rows"]
        if row["method_name"] == "Raw_DoWhy_Linear"
    )
    assert raw_row["ci_coverage"] == 0.5
    assert raw_row["ci_coverage_se"] == 0.25
    assert raw_row["ci_width_mean"] == 3.92
    aggregate_json = json.dumps(payload["aggregate_metrics"])
    assert not any(
        field in aggregate_json for field in ("ci_coverage", "ci_coverage_se", "ci_width_mean")
    )
    registry = importlib.import_module("benchmarks.suite_registry")
    suite = next(
        spec for spec in registry.all_suite_specs() if spec.suite_id == "honest_comparison"
    )
    assert suite.suite_id == "honest_comparison"
    assert suite.label == "Causal estimator comparison on synthetic data"
    assert "ci_coverage" not in suite.primary_metrics
    assert payload["fairness_manifests"] == {"best_effort": manifest}
    assert payload["fairness_manifests"] != raw_result["pairwise"]

    for manifests in (None, {"best_effort": {**manifest, "method_digests": {}}}):
        raw_result["fairness_manifests"] = manifests
        assert honest_cli.main() == 0
        rejected = json.loads(out.read_bytes())
        assert rejected["overall_status"] == "failed"
        assert rejected["n_failed"] == 1
        assert rejected["fairness_manifests"] == {}
        assert rejected["public_claim_eligible"] is False


def test_honest_requested_settings_reach_native_and_unified_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare actual baseline runs, then change only the requested configuration."""
    from benchmarks.honest_comparison import run_honest_benchmark as cli
    from benchmarks.honest_comparison import runner
    from benchmarks.honest_comparison.adapters.baseline import NaiveDiffMeans, OLSBaseline
    from benchmarks.honest_comparison.config import (
        BenchmarkConfig,
        FairnessTier,
        nuisance_config_for_tier,
    )
    from benchmarks.honest_comparison.fairness_audit import check_requested_config_constraints

    methods = [NaiveDiffMeans(), OLSBaseline()]
    monkeypatch.setattr(runner, "build_method_registry", lambda: methods)
    monkeypatch.setattr(runner, "DGP_REGISTRY", {"linear": runner.DGP_REGISTRY["linear"]})
    cfg = BenchmarkConfig(smoke=True)
    path = tmp_path / "native.json"
    result = runner.run_benchmark(cfg, output_path=path)
    native = json.loads(path.read_bytes())

    def project() -> dict[str, object]:
        return cli._benchmark_payload(
            mode=cli.BenchmarkMode.SMOKE,
            cfg=cfg,
            raw_result=result,
            raw_output_path=path,
            quiet=True,
        )

    tier = FairnessTier.B.value
    manifests = native["fairness_manifests"]
    assert manifests == result["fairness_manifests"] == project()["fairness_manifests"]
    assert manifests[tier]["scope"] == "requested_configuration_only"
    assert set(manifests[tier]["method_digests"]) == {method.name for method in methods}
    assert native["pairwise_tests"] != manifests
    assert project()["overall_status"] == "passed"

    requested = nuisance_config_for_tier(FairnessTier.B)
    assert requested is not None
    differing = check_requested_config_constraints(
        {methods[0].name: requested, methods[1].name: {**requested, "cv_folds": 3}}
    )
    assert not differing.passed
    assert differing.violations[0].startswith("CV folds mismatch")
    result["fairness_manifests"] = {tier: json.loads(differing.manifest_json)}
    assert project()["overall_status"] == "failed"
    result["fairness_manifests"] = manifests
    for row in result["metrics"][tier]:
        row.ate_rmse = float("nan")
        row.failure_rate = 1.0
        row.n_failed = row.n_replications
    failed = project()
    assert failed["overall_status"] == "failed"
    assert failed["fairness_manifests"] == manifests
    result["metrics"] = {}
    assert project()["overall_status"] == "failed"

    cfg = BenchmarkConfig(tiers=(FairnessTier.C,))
    assert project()["overall_status"] == "skipped"


def test_honest_report_withholds_unverified_raw_dowhy_interval_values() -> None:
    from benchmarks.honest_comparison.metrics import AggregatedMetrics
    from benchmarks.honest_comparison.reporting import (
        build_json_report,
        build_latex_table,
        build_markdown_table,
    )

    raw_dowhy = AggregatedMetrics(
        method_name="Raw_DoWhy_Linear",
        dataset_name="linear_n500",
        tier="B",
        n_replications=3,
        n_failed=0,
        ate_bias=0.1,
        ate_bias_se=0.0,
        ate_rmse=0.3,
        ate_rmse_se=0.0,
        ci_coverage=0.5,
        ci_coverage_se=0.0,
        ci_width_mean=3.92,
        pehe=None,
        pehe_se=None,
        wall_time_mean=0.1,
        wall_time_p95=0.1,
        failure_rate=0.0,
        per_rep_ate_error=[],
        per_rep_sq_error=[],
    )
    baseline = AggregatedMetrics(
        method_name="OLS_Baseline",
        dataset_name="linear_n500",
        tier="B",
        n_replications=3,
        n_failed=0,
        ate_bias=0.05,
        ate_bias_se=0.0,
        ate_rmse=0.2,
        ate_rmse_se=0.0,
        ci_coverage=0.9,
        ci_coverage_se=0.0,
        ci_width_mean=0.5,
        pehe=None,
        pehe_se=None,
        wall_time_mean=0.05,
        wall_time_p95=0.05,
        failure_rate=0.0,
        per_rep_ate_error=[],
        per_rep_sq_error=[],
    )
    rows = [raw_dowhy, baseline]
    markdown = build_markdown_table(rows, "B", "linear_n500")
    raw_line = next(line for line in markdown.splitlines() if "Raw_DoWhy_Linear" in line)
    baseline_line = next(line for line in markdown.splitlines() if "OLS_Baseline" in line)
    assert "Comparison profile B" in markdown
    assert "not verified" in raw_line
    assert "0.900" in baseline_line and "0.500" in baseline_line
    assert "ATE +/- 1.96" in markdown
    assert "native JSON" in markdown and "legacy numeric fields" in markdown

    latex = build_latex_table(rows, "B", "linear_n500")
    raw_latex_row = next(line for line in latex.splitlines() if r"Raw\_DoWhy\_Linear &" in line)
    assert "not verified" in raw_latex_row
    assert "ATE +/- 1.96" in latex

    native = json.loads(
        build_json_report(
            {"B": rows},
            {"B": []},
            {"B": json.dumps({"scope": "requested_configuration_only", "passed": True})},
            {},
        )
    )
    assert native["benchmark"] == "honest_head_to_head"
    assert native["fairness_manifests"]["B"]["scope"] == "requested_configuration_only"
    assert native["results"]["B"][0]["ci_coverage"] == 0.5
    assert native["results"]["B"][0]["ci_coverage_se"] == 0.0
    assert any(
        "Raw_DoWhy_Linear" in note and "ci_coverage_se" in note and "unverified" in note
        for note in native["interpretation_notes"]
    )
