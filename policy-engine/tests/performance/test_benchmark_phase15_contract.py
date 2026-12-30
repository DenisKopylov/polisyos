from __future__ import annotations

import dataclasses
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from benchmarks.claim_gate import build_publication_benchmark_card, evaluate_claim_gate
from benchmarks.comparators import (
    COMPARATOR_GROUPS,
    REQUIRED_ACCEPTANCE_COMPARATORS,
    build_research_acceptance_comparator_status,
    comparator_degraded_reasons,
    comparator_distribution_names,
    comparator_labels_for_group,
    comparator_required_modules,
)
from benchmarks.harness import BenchmarkCircuit, BenchmarkReport, CaseResult, Verdict
from benchmarks.method_registry import (
    build_method_registry,
    canonical_method_name,
    infer_benchmark_role,
    infer_method_group,
)
from benchmarks.metrics import compute_accuracy_metrics
from benchmarks.replay_scorecards import replay_bundle, replay_suite_payload
from benchmarks.reporting import (
    WORKFLOW_LEVELS,
    build_preflight,
    build_report_payload,
    validate_publication_payload,
)
from benchmarks.research_metrics import summarize_calibration_metrics
from benchmarks.runtime import BenchmarkMode, BenchmarkTier, resolve_tier
from benchmarks.scorecards import (
    build_flagship_scorecard,
    compute_method_presence,
    compute_ranking_summary,
    summarize_method_metrics,
)
from benchmarks.suite_registry import (
    VALIDATION_CONTOURS,
    VISIBILITY_LANES,
    alias_targets,
    canonical_suite_id,
    spec_by_suite_id,
    suites_for_claim_profile,
    suites_for_profile,
)


def test_benchmark_report_results_alias_points_to_cases():
    case = CaseResult(
        name="symbolic::dummy",
        circuit=BenchmarkCircuit.SYMBOLIC,
        verdict=Verdict.PASS,
        elapsed_s=0.01,
        memory_delta_mb=0.0,
    )
    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.SYMBOLIC],
        cases=[case],
        circuit_scores={},
    )
    assert report.results == report.cases
    assert report.results[0].name == "symbolic::dummy"


def test_accuracy_metrics_false_positive_rate_uses_exact_confusion_counts():
    metrics = compute_accuracy_metrics(
        [
            (True, True, True),
            (False, False, True),
            (False, True, True),
        ]
    )
    assert metrics.n_true_positive == 1
    assert metrics.n_true_negative == 1
    assert metrics.n_false_positive == 1
    assert metrics.n_false_negative == 0
    assert metrics.false_positive_rate == 0.5


def test_report_payload_uses_unified_schema():
    case = CaseResult(
        name="transport::demo",
        circuit=BenchmarkCircuit.TRANSPORT,
        verdict=Verdict.PASS,
        elapsed_s=0.02,
        memory_delta_mb=0.0,
    )
    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.TRANSPORT],
        cases=[case],
        circuit_scores={},
    )
    preflight = build_preflight(
        mode="smoke",
        benchmark_tier="local_evidence",
        data_source="synthetic_suite",
        run_id="run-123",
        estimator_profile="flagship_competitive",
    )
    payload = build_report_payload(
        report,
        suite_id="transport_core",
        mode="smoke",
        preflight=preflight,
        sub_circuit="transport",
    )

    assert payload["suite_id"] == "transport_core"
    assert payload["run_id"] == "run-123"
    assert payload["mode"] == "smoke"
    assert payload["benchmark_tier"] == "local_evidence"
    assert payload["validation_contour"] == "legacy"
    assert payload["visibility"] == "public"
    assert payload["estimator_profile"] == "flagship_competitive"
    assert payload["core_circuits"] == ["transport"]
    assert payload["data_source"] == "synthetic_suite"
    assert payload["preflight"]["data_source"] == "synthetic_suite"
    assert payload["cases"][0]["name"] == "transport::demo"
    assert payload["cases"][0]["case_id"] == "transport::demo"
    assert payload["cases"][0]["status"] == "passed"
    assert payload["cases"][0]["runtime"]["elapsed_s"] == 0.02
    assert payload["cases"][0]["runtime"]["budget_exceeded"] is False
    assert payload["overall_status"] == "passed"
    assert payload["n_failed"] == 0
    assert payload["n_errors"] == 0
    assert payload["n_skipped"] == 0
    assert payload["n_over_budget"] == 0
    assert "blockers" in payload
    assert "aggregate_metrics" in payload
    assert "standardized_metrics" in payload
    assert payload["epistemic_metrics"] == {}
    assert payload["governance_metrics"] == {}
    assert payload["certificate_metrics"] == {}
    assert payload["lineage_metrics"] == {}
    assert payload["comparator_matrix"] == {}
    assert payload["ablation_matrix"] == {}
    assert payload["leaderboard_tables"] == {}
    assert payload["release_gate_results"] == {}
    assert "method_groups" in payload
    assert "method_manifest" in payload
    assert "gate_method_set" in payload
    assert "flagship_presence" in payload
    assert "exploratory_methods" in payload
    assert payload["proof_class"] == "standard"
    assert payload["claim_profile_targets"] == []
    assert payload["competitor_gap"] == {}
    assert payload["preflight"]["environment"]["python_version"]
    assert "run_config_hash" in payload["preflight"]
    assert "installed_comparator_versions" in payload["preflight"]


def test_report_payload_marks_over_budget_cases_as_non_blocking():
    case = CaseResult(
        name="transport::slow-demo",
        circuit=BenchmarkCircuit.TRANSPORT,
        verdict=Verdict.PASS,
        elapsed_s=12.0,
        memory_delta_mb=1.0,
        runtime_budget_s=10.0,
        runtime_budget_exceeded=True,
        runtime_budget_ratio=1.2,
        runtime_budget_note="elapsed 12.0s > budget 10.0s",
    )
    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.TRANSPORT],
        cases=[case],
        circuit_scores={},
    )
    preflight = build_preflight(
        mode="acceptance",
        benchmark_tier="research_acceptance",
        data_source="synthetic_suite",
    )
    payload = build_report_payload(
        report,
        suite_id="transport_core",
        mode="acceptance",
        preflight=preflight,
        sub_circuit="transport",
    )

    assert payload["cases"][0]["status"] == "over_budget"
    assert payload["cases"][0]["runtime_budget_exceeded"] is True
    assert payload["overall_status"] == "over_budget"
    assert payload["n_failed"] == 0
    assert payload["n_errors"] == 0
    assert payload["n_over_budget"] == 1
    assert payload["blockers"] == []


def test_transport_oracle_needed_is_not_accepted_as_hedge_and_keeps_root_evidence():
    from benchmarks.transport.transport_benchmark import _case_tr_bow_arc_s_on_x, _report_to_dict
    from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

    unresolved = SimpleNamespace(
        status=IdentificationStatus.ORACLE_NEEDED,
        hedge_certificate=None,
        estimand_ast=None,
        required_distributions=[],
        trace=["joint_coupling_not_established"],
        metadata={"limitation_reason": "joint_coupling_not_established"},
        algorithm_version="ctf_transport_v1",
    )
    with pytest.raises(AssertionError, match="requires a hedge witness"):
        _case_tr_bow_arc_s_on_x().checker(unresolved)

    case = CaseResult(
        name="transport::unresolved",
        circuit=BenchmarkCircuit.TRANSPORT,
        verdict=Verdict.FAIL,
        elapsed_s=0.01,
        memory_delta_mb=0.0,
        error_msg="identification remains unresolved",
        result_payload=unresolved,
    )
    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.TRANSPORT],
        cases=[case],
        circuit_scores={},
    )
    payload = _report_to_dict(
        report,
        mode="smoke",
        preflight=build_preflight(mode="smoke", data_source="synthetic_suite"),
    )

    assert payload["cases"][0]["producer_status"] == "oracle_needed"
    assert payload["cases"][0]["estimand_present"] is False
    blocker = payload["root_blockers"][0]
    assert blocker["case_id"] == "transport::unresolved"
    assert blocker["case_status"] == "fail"
    assert blocker["producer_status"] == "oracle_needed"
    assert blocker["cause_code"] == "joint_coupling_not_established"
    assert blocker["evidence"]["estimand_present"] is False
    assert payload["blockers"] == ["transport::unresolved"]


def test_transport_target_law_controls_remain_symbolic_and_separate():
    from benchmarks.transport.transport_benchmark import (
        _report_to_dict,
        _target_law_symbolic_control_report,
    )

    controls = _target_law_symbolic_control_report()

    assert controls["suite_id"] == "transport_target_law_symbolic_controls"
    assert controls["not_part_of_transport_core_denominator"] is True
    assert controls["n_total"] == 2
    assert controls["n_passed"] == 2
    assert controls["measured_data_status"] == "not_established"
    assert controls["source_only_transport"] is False
    for case in controls["cases"]:
        assert case["status"] == "passed"
        evidence = case["evidence"]
        assert evidence["producer_status"] == "identified"
        assert evidence["evidence_scope"] == "symbolic_target_law_requirement"
        assert evidence["measured_data_status"] == "not_established"
        assert evidence["source_only_transport"] is False
        assert evidence["required_distribution_domains"]
        assert set(evidence["required_distribution_domains"]) == {"target"}
        assert all(
            item["dataset_ref"] == evidence["target_law_binding"]
            for item in evidence["required_distribution_bindings"]
        )

    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.TRANSPORT],
        cases=[
            CaseResult(
                name="transport::source_law_case",
                circuit=BenchmarkCircuit.TRANSPORT,
                verdict=Verdict.PASS,
                elapsed_s=0.01,
                memory_delta_mb=0.0,
            )
        ],
        circuit_scores={},
    )
    payload = _report_to_dict(
        report,
        mode="smoke",
        preflight=build_preflight(mode="smoke", data_source="synthetic_suite"),
        target_law_controls=controls,
    )
    assert payload["n_total"] == 1
    assert payload["target_law_symbolic_controls"]["n_total"] == 2
    assert payload["target_law_symbolic_controls"]["not_part_of_transport_core_denominator"]


def test_transport_original_unbound_shift_cases_remain_oracle_blockers():
    from benchmarks.transport.transport_benchmark import (
        _case_ctf_pn_simple,
        _case_tr_chain_all_s_nodes,
        _case_tr_mediator_s_frontdoor,
    )
    from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus

    cases = (
        (_case_tr_mediator_s_frontdoor(), "admg_selection_fallback_requires_s_admissibility"),
        (_case_tr_chain_all_s_nodes(), "query_variable_is_selection_target"),
        (_case_ctf_pn_simple(), "joint_counterfactual_coupling_unverified"),
    )
    for case, limitation in cases:
        result = case.runner()
        assert result.status is IdentificationStatus.ORACLE_NEEDED
        assert result.estimand_ast is None
        assert result.hedge_certificate is None
        assert result.required_distributions == []
        reason = str(
            result.metadata.get("limitation_reason") or result.metadata.get("limitation") or ""
        )
        assert limitation in reason or limitation in "\n".join(result.trace)
        with pytest.raises(AssertionError):
            case.checker(result)


def test_transport_claim_gate_reconciles_registered_cases_and_guards_sibling_card(
    tmp_path: Path,
):
    from benchmarks.claim_gate import _evaluate_suite_payload
    from benchmarks.reporting import build_preflight
    from benchmarks.suite_registry import spec_by_suite_id
    from benchmarks.transport.transport_benchmark import (
        _report_to_dict,
        build_transport_harness,
    )

    report = build_transport_harness().run(circuit=BenchmarkCircuit.TRANSPORT)
    payload = _report_to_dict(
        report,
        mode="smoke",
        preflight=build_preflight(mode="smoke", data_source="synthetic_suite"),
    )
    assert payload["n_total"] == 16
    assert payload["n_passed"] == 13
    assert len(payload["root_blockers"]) == 3

    spec = spec_by_suite_id("transport_core")
    from benchmarks.claim_gate import _transport_core_report_reconciliation

    assert _transport_core_report_reconciliation(json.loads(json.dumps(payload))) == (True, "")
    assert _evaluate_suite_payload(spec, payload) == (False, "requires 100% pass rate")
    for key, altered in (
        ("estimand_present", int(payload["cases"][0]["estimand_present"])),
        ("target_law_binding", "unrecorded"),
    ):
        malformed = json.loads(json.dumps(payload))
        malformed["cases"][0][key] = altered
        assert not _transport_core_report_reconciliation(malformed)[0]

    promoted_counts = json.loads(json.dumps(payload))
    promoted_counts["n_passed"] = 16
    accepted, reason = _evaluate_suite_payload(spec, promoted_counts)
    assert accepted is False
    assert "aggregate counts" in (reason or "")

    truncated = json.loads(json.dumps(payload))
    truncated["cases"] = truncated["cases"][1:]
    truncated["n_total"] = 15
    truncated["n_passed"] = 12
    truncated["n_failed"] = 3
    truncated["pass_rate"] = 0.8
    truncated_result, truncated_reason = _evaluate_suite_payload(spec, truncated)
    assert truncated_result is False
    assert "registered denominator" in (truncated_reason or "")

    substituted = json.loads(json.dumps(payload))
    substituted["cases"][-1]["case_id"] = "transport::unregistered"
    substituted["cases"][-1]["name"] = "transport::unregistered"
    substituted_result, substituted_reason = _evaluate_suite_payload(spec, substituted)
    assert substituted_result is False
    assert "missing, duplicated, reordered, or substituted" in (substituted_reason or "")

    promoted_counts["public_claim_eligible"] = True
    promoted_counts["run_id"] = "same-run"
    (tmp_path / "run_summary.json").write_text(
        json.dumps(
            {
                "run_id": "same-run",
                "json_dir": str(tmp_path),
                "suites": [{"suite_id": "transport_core", "n_passed": 16}],
            }
        )
    )
    report_path = tmp_path / "transport_core.json"
    report_bytes = json.dumps(promoted_counts).encode("utf-8")
    report_path.write_bytes(report_bytes)
    digest = hashlib.sha256(report_bytes).hexdigest()
    forged_claim_result = {
        "profile": "extended",
        "default_claim_profile": "frontier_frontier_claim",
        "headline_claim_profile": "full_stack_publication_claim",
        "headline_claim_ready": True,
        "claim_profiles": {
            "forged": {
                "suite_status": {"transport_core": {"claim_ready": True, "report_sha256": digest}}
            }
        },
    }
    card = build_publication_benchmark_card(tmp_path, claim_result=forged_claim_result)
    row = card["suite_cards"]["transport_core"]
    assert row["public_claim_eligible"] is False
    assert row["n_passed"] is row["pass_rate"] is row["n_total"] is None
    assert "aggregate counts" in row["withheld_reason"]
    assert card["run_summary"]["suites"][0]["n_passed"] is None
    assert card["headline_claim_ready"] is False
    assert card["claim_profiles"] == {}
    assert card["unverified_claim_profiles"] == ["forged"]

    report_path.write_text(json.dumps(payload))
    honest = evaluate_claim_gate(tmp_path, profile="extended")
    card = build_publication_benchmark_card(tmp_path, claim_result=honest)
    assert card["claim_profiles"] == honest["claim_profiles"]
    assert card["suite_cards"]["transport_core"]["n_passed"] == 13
    headline = honest["headline_claim_profile"]
    honest["claim_profiles"][headline]["claim_ready"] = True
    honest["headline_claim_ready"] = True
    card = build_publication_benchmark_card(tmp_path, claim_result=honest)
    assert card["headline_claim_ready"] is False
    assert card["unverified_claim_profiles"] == [headline]


def test_resolve_tier_defaults_follow_mode():
    assert resolve_tier(mode=BenchmarkMode.SMOKE) is BenchmarkTier.LOCAL_EVIDENCE
    assert resolve_tier(mode=BenchmarkMode.ACCEPTANCE) is BenchmarkTier.RESEARCH_ACCEPTANCE


def test_suite_registry_resolves_capability_and_legacy_aliases():
    assert canonical_suite_id("capability_pipeline_audit") == "capability_compiled_audit"
    ids = {spec.suite_id for spec in alias_targets("capability_demos")}
    assert "capability_symbolic_nonid" in ids
    assert "capability_compiled_audit" in ids
    publication_ids = {spec.suite_id for spec in alias_targets("publication_core")}
    assert "symbolic" in publication_ids
    assert "estimation_acic" in publication_ids
    assert "temporal_gold" in publication_ids
    assert "capability_multi_source" in publication_ids
    stress_ids = {spec.suite_id for spec in alias_targets("stress")}
    assert stress_ids == {"adversarial_symbolic_stress", "temporal_hidden"}
    temporal_ids = {spec.suite_id for spec in alias_targets("temporal")}
    assert temporal_ids == {"temporal_gold", "temporal_hidden"}
    frontier_ids = {
        spec.suite_id
        for spec in suites_for_claim_profile("frontier_frontier_claim", profile="air-m2")
    }
    assert "symbolic" in frontier_ids
    assert "temporal_gold" in frontier_ids
    assert "temporal_hidden" in frontier_ids
    assert "capability_symbolic_nonid" in frontier_ids


def test_suite_registry_filters_by_contour_and_visibility():
    academic_proof = {
        spec.suite_id for spec in alias_targets("proof_closure", validation_contour="academic")
    }
    assert academic_proof == {"proof_closure_public", "proof_closure_hidden_release"}
    hidden_temporal = {
        spec.suite_id
        for spec in alias_targets(
            "temporal_paths",
            validation_contour="academic",
            visibility="hidden_release",
        )
    }
    assert hidden_temporal == {"temporal_paths_hidden_release"}
    prod_shadow = {
        spec.suite_id for spec in alias_targets("proof_closure", visibility="prod_shadow")
    }
    assert "proof_closure_prod" in prod_shadow
    assert VALIDATION_CONTOURS == ("legacy", "production", "academic")
    assert VISIBILITY_LANES == ("public", "hidden_release", "prod_shadow")


def test_suite_registry_exposes_memory_hints_for_heavy_suites():
    assert spec_by_suite_id("estimation_acic").memory_gib_hint == 14.0
    assert spec_by_suite_id("estimation_lbidd").memory_gib_hint == 13.0
    assert spec_by_suite_id("estimation_realcause").memory_gib_hint == 14.0
    assert spec_by_suite_id("hte_interpretable").memory_gib_hint == 8.0


def test_method_registry_normalizes_flagship_aliases():
    assert canonical_method_name("policy_os_drlearner") == "policy_os_drlearner_cf"
    assert canonical_method_name("external_causal_forest_econml") == "policy_os_causal_forest"
    assert infer_method_group("external_dml_econml") == "external_comparators"
    assert infer_benchmark_role("policy_os_tmle_cf") == "production_challenger"
    registry = build_method_registry(
        {
            "policy_os_drlearner",
            "external_causal_forest_econml",
            "policy_os_causal_bcf",
            "policy_os_forestdr_cf",
        },
        benchmark_roles={"policy_os_causal_bcf": "flagship"},
    )
    assert registry["policy_os_drlearner"]["canonical_name"] == "policy_os_drlearner_cf"
    assert registry["external_causal_forest_econml"]["group"] == "policy_os_competitive"
    assert registry["policy_os_causal_bcf"]["group"] == "policy_os_competitive"
    assert registry["policy_os_forestdr_cf"]["group"] == "policy_os_competitive"
    assert registry["policy_os_causal_bcf"]["benchmark_role"] == "flagship"


def test_comparator_scaffold_covers_research_acceptance_env():
    status = build_research_acceptance_comparator_status()
    assert set(status) == set(REQUIRED_ACCEPTANCE_COMPARATORS)
    assert set(comparator_distribution_names()) == set(REQUIRED_ACCEPTANCE_COMPARATORS)
    assert set(comparator_required_modules()) == set(REQUIRED_ACCEPTANCE_COMPARATORS)
    degraded = comparator_degraded_reasons({"econml": "missing", "zepid": "available"})
    assert "econml comparator unavailable" in degraded


def test_comparator_status_surfaces_import_errors(monkeypatch):
    from benchmarks.comparators import stack
    from benchmarks.runtime import ModuleProbe

    monkeypatch.setattr(
        stack,
        "probe_comparator",
        lambda label: ModuleProbe(
            module_name=label,
            available=False,
            status="import_error",
            error="ModuleNotFoundError: broken comparator install",
            python_executable=sys.executable,
        ),
    )

    status = build_research_acceptance_comparator_status(
        required_labels=("pygformula",),
        default_to_legacy_required=False,
    )
    assert status["pygformula"].startswith("import_error:")


def test_suite_scoped_comparator_groups_resolve_custom_subsets():
    assert "effect_estimation_core" in COMPARATOR_GROUPS
    assert comparator_labels_for_group("effect_estimation_core")[:3] == (
        "dowhy",
        "causallib",
        "econml",
    )
    discovery_status = build_research_acceptance_comparator_status(
        groups=("discovery",),
        default_to_legacy_required=False,
    )
    assert set(discovery_status) == {"causal-learn", "pgmpy", "tigramite"}
    temporal_modules = comparator_required_modules(
        required_labels=("pygformula", "econml"),
        default_to_legacy_required=False,
    )
    assert set(temporal_modules) == {"pygformula", "econml"}
    graph_dists = comparator_distribution_names(
        groups=("graph_ops",),
        default_to_legacy_required=False,
    )
    assert set(graph_dists) == {"pywhy-graphs", "pgmpy"}


def test_y0_reference_suite_agrees_when_installed():
    pytest = __import__("pytest")
    pytest.importorskip("y0")
    from benchmarks.symbolic.run_symbolic_benchmark import _run_y0_comparison

    summary = _run_y0_comparison(None)
    assert summary["skipped"] is False
    assert summary["all_agreed"] is True


def test_scorecards_compute_standardized_metrics_and_flagship_bars():
    case_a = CaseResult(
        name="acic::case_a",
        circuit=BenchmarkCircuit.ESTIMATION,
        verdict=Verdict.PASS,
        elapsed_s=0.01,
        memory_delta_mb=0.0,
        result_payload={
            "policy_os_tmle_cf": SimpleNamespace(ate_rmse=0.10, ci_coverage=0.90, ate_true=1.0),
            "baseline": SimpleNamespace(ate_rmse=0.20, ci_coverage=0.85, ate_true=1.0),
        },
    )
    case_b = CaseResult(
        name="acic::case_b",
        circuit=BenchmarkCircuit.ESTIMATION,
        verdict=Verdict.PASS,
        elapsed_s=0.01,
        memory_delta_mb=0.0,
        result_payload={
            "policy_os_tmle_cf": SimpleNamespace(ate_rmse=0.15, ci_coverage=0.95, ate_true=1.5),
            "baseline": SimpleNamespace(ate_rmse=0.30, ci_coverage=0.80, ate_true=1.5),
        },
    )
    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.ESTIMATION],
        cases=[case_a, case_b],
        circuit_scores={},
    )

    aggregate, standardized, grouped = summarize_method_metrics(
        report,
        metric_getters={
            "ate_rmse": lambda result: getattr(result, "ate_rmse", float("nan")),
            "ci_coverage": lambda result: getattr(result, "ci_coverage", float("nan")),
        },
        standardized_metrics={"ate_rmse"},
        scale_getter=lambda result: getattr(result, "ate_true", float("nan")),
        case_group_getter=lambda case_name: case_name.split("::", 1)[-1],
    )
    ranking = compute_ranking_summary(
        report,
        primary_metric="ate_rmse_standardized",
        metric_getter=lambda result: getattr(result, "ate_rmse", float("nan")),
        scale_getter=lambda result: getattr(result, "ate_true", float("nan")),
        standardized=True,
    )
    scorecard = build_flagship_scorecard(
        flagship_method="policy_os_tmle_cf",
        aggregate_metrics=aggregate,
        ranking_summary=ranking,
        thresholds={
            "mean_rank_max": 2,
            "max_deviation_from_best_max": 0.10,
            "top_quartile_failures_max": 0,
            "ci_coverage_mean_min": 0.80,
        },
    )

    assert aggregate["policy_os_tmle_cf"]["ate_rmse_mean"] == 0.125
    assert "ate_rmse_standardized_mean" in standardized["policy_os_tmle_cf"]
    assert grouped["case_a"]["policy_os_tmle_cf"]["ate_rmse_mean"] == 0.10
    assert ranking["aggregate"]["policy_os_tmle_cf"]["mean_rank"] == 1.0
    assert scorecard["checks"]["ci_coverage_mean"] is True
    assert scorecard["passes_all"] is True


def test_scorecard_marks_missing_flagship_instead_of_null() -> None:
    case = CaseResult(
        name="realcause::lalonde_cps_sample0",
        circuit=BenchmarkCircuit.ESTIMATION,
        verdict=Verdict.PASS,
        elapsed_s=0.01,
        memory_delta_mb=0.0,
        result_payload={
            "policy_os_tmle_cf": SimpleNamespace(ate_rmse=0.10, ci_coverage=0.90, ate_true=1.0),
            "baseline": SimpleNamespace(ate_rmse=0.20, ci_coverage=0.80, ate_true=1.0),
        },
    )
    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.ESTIMATION],
        cases=[case],
        circuit_scores={},
    )
    aggregate, _, _ = summarize_method_metrics(
        report,
        metric_getters={
            "ate_rmse": lambda result: getattr(result, "ate_rmse", float("nan")),
            "ci_coverage": lambda result: getattr(result, "ci_coverage", float("nan")),
        },
    )
    ranking = compute_ranking_summary(
        report,
        primary_metric="ate_rmse",
        metric_getter=lambda result: getattr(result, "ate_rmse", float("nan")),
    )
    method_presence = compute_method_presence(
        report,
        ["policy_os_xlearner_cf", "policy_os_tmle_cf"],
    )
    scorecard = build_flagship_scorecard(
        flagship_method="policy_os_xlearner_cf",
        aggregate_metrics=aggregate,
        ranking_summary=ranking,
        thresholds={
            "mean_rank_max": 2,
            "ci_coverage_mean_min": 0.80,
        },
        gate_method_set=["policy_os_tmle_cf"],
        method_presence=method_presence,
    )

    assert scorecard["flagship_status"] == "flagship_missing"
    assert scorecard["passes_all"] is False
    assert scorecard["selected_gate_method"] == "policy_os_tmle_cf"
    assert scorecard["flagship_presence"]["present"] is False


def test_ranking_summary_stabilizes_near_zero_best_values() -> None:
    case = CaseResult(
        name="acic::near_zero",
        circuit=BenchmarkCircuit.ESTIMATION,
        verdict=Verdict.PASS,
        elapsed_s=0.01,
        memory_delta_mb=0.0,
        result_payload={
            "best": SimpleNamespace(ate_rmse=0.0),
            "challenger": SimpleNamespace(ate_rmse=1e-4),
        },
    )
    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.ESTIMATION],
        cases=[case],
        circuit_scores={},
    )
    ranking = compute_ranking_summary(
        report,
        primary_metric="ate_rmse",
        metric_getter=lambda result: getattr(result, "ate_rmse", float("nan")),
    )

    assert ranking["aggregate"]["challenger"]["max_deviation_from_best"] == 0.1


def test_ranking_summary_for_standardized_metrics_does_not_double_normalize() -> None:
    case = CaseResult(
        name="acic::scaled_case",
        circuit=BenchmarkCircuit.ESTIMATION,
        verdict=Verdict.PASS,
        elapsed_s=0.01,
        memory_delta_mb=0.0,
        result_payload={
            "best": SimpleNamespace(ate_rmse=0.0, ate_true=10.0),
            "challenger": SimpleNamespace(ate_rmse=0.1, ate_true=10.0),
        },
    )
    report = BenchmarkReport(
        circuits=[BenchmarkCircuit.ESTIMATION],
        cases=[case],
        circuit_scores={},
    )
    ranking = compute_ranking_summary(
        report,
        primary_metric="ate_rmse_standardized",
        metric_getter=lambda result: getattr(result, "ate_rmse", float("nan")),
        scale_getter=lambda result: getattr(result, "ate_true", float("nan")),
        standardized=True,
    )

    assert ranking["aggregate"]["challenger"]["max_deviation_from_best"] == 0.01


def test_summarize_calibration_metrics_merges_weighted_summary_records() -> None:
    summary = summarize_calibration_metrics(
        [
            {
                "ci_coverage_mean": 0.5,
                "ci_width_mean": 1.0,
                "eceth_mean": 0.2,
                "calibration_mode_counts": {"isotonic": 2},
                "n_records": 2,
            },
            {
                "ci_coverage_mean": 1.0,
                "ci_width_mean": 2.0,
                "eceth_mean": 0.4,
                "calibration_mode_counts": {"identity": 1},
                "n_records": 1,
            },
        ]
    )

    assert summary["ci_coverage_mean"] == 2.0 / 3.0
    assert summary["ci_width_mean"] == 4.0 / 3.0
    assert summary["eceth_mean"] == 0.8 / 3.0
    assert summary["calibration_mode_counts"] == {"isotonic": 2, "identity": 1}


def test_validate_publication_payload_rejects_capability_without_gap_matrix():
    payload = {
        "suite_id": "capability_multi_source",
        "proof_class": "capability_gap",
        "workflow_levels": list(WORKFLOW_LEVELS),
        "competitor_gap": {},
        "evidence_bundle_complete": False,
        "public_claim_eligible": False,
    }
    errors = validate_publication_payload(payload)
    assert any("competitor_gap" in error for error in errors)
    assert any("evidence_bundle_complete" in error for error in errors)


def test_validate_publication_payload_requires_literature_anchor_for_public_claim_suite() -> None:
    errors = validate_publication_payload(
        {
            "suite_id": "estimation_acic",
            "public_claim_eligible": True,
            "aggregate_metrics": {"flagship_scorecard": {"passes_all": True}},
            "selection_manifest": {},
            "overlap_diagnostics": {},
            "calibration_metrics": {},
            "blockers": [],
        }
    )
    assert "public_claim_eligible suites require literature_anchor" in errors


def test_validate_publication_payload_requires_temporal_suite_fields() -> None:
    gold_errors = validate_publication_payload(
        {
            "suite_id": "temporal_gold",
            "aggregate_metrics": {"temporal_scorecard": {}},
            "proof_class": "publication_benchmark",
        }
    )
    assert "temporal_gold requires baseline_snapshot_ref=temporal_gold@synthetic-v1" in gold_errors
    assert (
        "temporal_gold requires aggregate_metrics.temporal_scorecard.engine_route_coverage_rate"
        in gold_errors
    )
    assert (
        "temporal_gold requires aggregate_metrics.temporal_scorecard.artifact_loadability_rate"
        in gold_errors
    )

    hidden_errors = validate_publication_payload(
        {
            "suite_id": "temporal_hidden",
            "aggregate_metrics": {"hidden_temporal_summary": {}, "accuracy": {}},
            "proof_class": "stress_evidence",
            "benchmark_family": "temporal_causal_dynamics",
            "public_claim_eligible": True,
        }
    )
    assert (
        "temporal_hidden requires baseline_snapshot_ref=temporal_hidden@synthetic-v1"
        in hidden_errors
    )
    assert "temporal_hidden requires public_claim_eligible=false" in hidden_errors
    assert (
        "temporal_hidden requires aggregate_metrics.hidden_temporal_summary.artifact_reload_failure_rate"
        in hidden_errors
    )


def test_claim_gate_withholds_symbolic_counts_and_unproved_multi_source_claim(tmp_path: Path):
    for spec in suites_for_profile("air-m2"):
        payload = {
            "suite_id": spec.suite_id,
            "n_total": 1,
            "n_passed": 1,
            "aggregate_metrics": {},
            "proof_class": spec.proof_class,
            "claim_profile_targets": list(spec.claim_profiles),
        }
        if spec.suite_id.startswith("estimation_"):
            payload["aggregate_metrics"]["flagship_scorecard"] = {"passes_all": True}
            payload["selection_manifest"] = {"policy_os_xlearner_cf": {"n_records": 1}}
            payload["overlap_diagnostics"] = {"policy_os_xlearner_cf": {"n_records": 1}}
            payload["calibration_metrics"] = {"policy_os_xlearner_cf": {"n_records": 1}}
            payload["public_claim_eligible"] = True
            payload["literature_anchor"] = "synthetic estimation anchor"
            if spec.suite_id == "estimation_realcause":
                payload["dataset_group_summaries"] = {
                    "twins": {"passes_all": True},
                    "lalonde_cps": {"passes_all": True},
                    "lalonde_psid": {"passes_all": True},
                }
        elif spec.suite_id == "hte_interpretable":
            payload["aggregate_metrics"]["acceptance_bar"] = {"passes_all": True}
            payload["selection_manifest"] = {"policy_os_xlearner_cf": {"n_records": 1}}
            payload["calibration_metrics"] = {"policy_os_xlearner_cf": {"n_records": 1}}
            payload["prioritization_metrics"] = {"policy_os_xlearner_cf": {"n_records": 1}}
            payload["blockers"] = []
            payload["public_claim_eligible"] = True
            payload["literature_anchor"] = "synthetic hte anchor"
            payload["cases"] = [
                {
                    "case_id": "hte_cate::demo",
                    "name": "hte_cate::demo",
                    "status": "passed",
                    "verdict": "PASS",
                    "acceptance": {"passed": True},
                    "metrics": {"method_summary": {}},
                    "runtime": {"elapsed_s": 0.1},
                }
            ]
        elif spec.suite_id in {"policy_natural_experiments", "policy_did_interference"}:
            payload["aggregate_metrics"]["flagship_scorecard"] = {"passes_all": True}
            payload["aggregate_metrics"]["ranking_summary"] = {
                "aggregate": {"policy_os_flagship": {"mean_rank": 1.0}}
            }
            payload["aggregate_metrics"]["case_groups"] = {
                "dev_batch": {"policy_os_flagship": {"ate_rmse_mean": 0.1}}
            }
            payload["benchmark_family"] = spec.suite_id
            payload["dataset_regime"] = "synthetic_policy_regime"
            payload["baseline_snapshot_ref"] = f"{spec.suite_id}-v1"
            payload["regression_guard"] = {"rule": "no_regression"}
        elif spec.suite_id == "temporal_gold":
            payload["aggregate_metrics"]["temporal_scorecard"] = {
                "passes_all": True,
                "engine_route_coverage_rate": 1.0,
                "bundle_presence_rate": 1.0,
                "artifact_loadability_rate": 1.0,
                "policy_lineage_rate": 1.0,
                "diagnostics_artifact_presence_rate": 1.0,
                "truthful_fallback_disclosure_rate": 1.0,
            }
            payload["benchmark_family"] = "temporal_causal_dynamics"
            payload["baseline_snapshot_ref"] = "temporal_gold@synthetic-v1"
            payload["regression_guard"] = {"rule": "no_regression"}
            payload["public_claim_eligible"] = True
            payload["literature_anchor"] = "synthetic temporal anchor"
        elif spec.suite_id == "temporal_hidden":
            payload["aggregate_metrics"]["hidden_temporal_summary"] = {
                "n_total": 1,
                "n_passed": 1,
                "safe_rejection_rate": 1.0,
                "diagnostics_presence_rate": 1.0,
                "fallback_success_rate": 1.0,
                "artifact_reload_failure_rate": 0.0,
                "passes_all": True,
            }
            payload["aggregate_metrics"]["accuracy"] = {
                "n_total": 1,
                "n_passed": 1,
                "pass_rate": 1.0,
            }
            payload["benchmark_family"] = "temporal_causal_dynamics"
            payload["baseline_snapshot_ref"] = "temporal_hidden@synthetic-v1"
            payload["regression_guard"] = {"rule": "no_regression"}
            payload["public_claim_eligible"] = False
        elif spec.suite_id == "adversarial_symbolic_stress":
            payload["aggregate_metrics"]["accuracy"] = {"false_positive_rate": 0.0}
            payload["benchmark_family"] = "adversarial_symbolic"
            payload["baseline_snapshot_ref"] = "adversarial-v1"
        elif spec.suite_id.startswith("capability_"):
            payload["workflow_levels"] = list(WORKFLOW_LEVELS)
            payload["competitor_gap"] = {
                "y0": {
                    level: {"status": "unsupported" if level != "expressible" else "partial"}
                    for level in WORKFLOW_LEVELS
                }
            }
            payload["evidence_bundle_complete"] = True
            payload["public_claim_eligible"] = True
            payload["literature_anchor"] = "synthetic capability anchor"
        elif spec.suite_id.startswith("discovery_"):
            payload["benchmark_family"] = spec.suite_id
            payload["baseline_snapshot_ref"] = f"{spec.suite_id}-v1"
            payload["regression_guard"] = {"rule": "no_regression"}
        (tmp_path / f"{spec.suite_id}.json").write_text(json.dumps(payload), encoding="utf-8")

    result = evaluate_claim_gate(tmp_path, profile="air-m2")
    assert result["claim_ready"] is False
    assert result["headline_claim_ready"] is False
    findings = {item["suite_id"]: item["reason"] for item in result["findings"]}
    withheld = {
        spec.suite_id: (
            "capability promotion requires independently verified workflow and comparator evidence"
        )
        for spec in suites_for_claim_profile("frontier_frontier_claim", profile="air-m2")
        if spec.proof_class == "capability_gap" and spec.suite_id != "capability_multi_source"
    }
    assert len(withheld) == 10
    assert findings == {
        **withheld,
        "symbolic": "symbolic claim requires the full registered case report",
        "transport_core": "transport case records do not match the registered denominator",
        "capability_multi_source": (
            "multi-source promotion requires verified complementary laws from multiple sources"
        ),
    }
    card = build_publication_benchmark_card(tmp_path, claim_result=result)
    assert card["suite_cards"]["symbolic"]["proof_class"] == "frontier_correctness"
    assert card["suite_cards"]["transport_core"]["public_claim_eligible"] is False
    assert card["suite_cards"]["transport_core"]["n_passed"] is None
    assert card["suite_cards"]["capability_multi_source"]["public_claim_eligible"] is False


def test_claim_gate_replays_experimental_laws_and_checks_report_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmarks.symbolic import run_symbolic_benchmark as symbolic

    report = symbolic.build_harness().run(circuit=BenchmarkCircuit.SYMBOLIC)
    payload = symbolic._report_to_dict(
        report,
        mode=BenchmarkMode.SMOKE,
        preflight=build_preflight(mode="smoke", data_source="symbolic_gold_suite"),
    )
    report_path = tmp_path / "symbolic.json"

    def evaluate_symbolic() -> dict[str, Any]:
        replayed = replay_bundle(tmp_path)
        frontier = replayed["claim_gate"]["claim_profiles"]["frontier_frontier_claim"]
        return frontier["suite_status"]["symbolic"]

    report_path.write_text(json.dumps(payload), encoding="utf-8")
    verified = evaluate_symbolic()
    assert set(verified["verified_experimental_id_case_ids"]) == {
        case.name for case in symbolic._build_transport_id_cases()
    }, verified

    cases = payload["cases"]
    assert all(row["status"] == "passed" for row in cases), [
        (row["case_id"], row["error_msg"]) for row in cases if row["status"] != "passed"
    ]
    assert verified["claim_ready"] is False
    assert "requires verified resolution of frontier limits" in verified["reason"]
    assert payload["release_gate_results"] == {
        "checks": {
            "full_registered_selection": True,
            "all_cases_passed_within_budget": True,
            "native_frontier_obligations_resolved": False,
        },
        "passes_all": False,
    }
    limitations = {row["case_id"]: row for row in verified["symbolic_frontier_limitations"]}
    bow = limitations["idc_star::bow_opposite_arm_ett"]
    unconfounded = limitations["idc_star::unconfounded_opposite_arm_ett"]
    assert bow["status"] == unconfounded["status"] == "oracle_needed"
    assert bow["reason"] == unconfounded["reason"] == "conflicting_event_joint_binding_unavailable"
    assert bow["is_identifiable_ground_truth"] is False
    assert unconfounded["is_identifiable_ground_truth"] is True
    assert limitations["transport::pag_completion_unavailable"]["status"] == "unsupported"
    assert limitations["transport::cpdag_completion_unavailable"]["status"] == "unsupported"
    assert (
        limitations["cyclic::exact_linear_unbound"]["reason"] == "validated_reduction_unavailable"
    )
    for case_id in (
        "id_star::joint_outcomes_without_coupling",
        "id_star::bow_opposite_arm_ett",
        "id_star::pn_without_coupling",
        "idc_star::pn_without_coupling",
        "ctf_transport::pn_without_coupling",
    ):
        outcome = limitations[case_id]
        assert outcome["status"] == "oracle_needed"
        assert outcome["is_identifiable_ground_truth"] is False
        assert outcome["reason"] == "joint_counterfactual_coupling_unverified"
    target = limitations["ctf_transport::target_observation_unbound"]
    assert target["status"] == "identified"
    assert target["reason"] == "CTF_TARGET_OBSERVATION_REQUIRED"
    assert "trace::ctf_transport_source_reduction" not in limitations
    assert set(verified["verified_symbolic_frontier_case_ids"]) == {
        case.name for case in symbolic._build_cases() if "symbolic_frontier_control" in case.tags
    }
    exact_trial = next(row for row in cases if row["case_id"] == "z_id::exact_treatment_trial")
    joint_trial = next(
        row
        for row in cases
        if row["case_id"] == "z_id::joint_trial_with_observations_needs_derivation"
    )
    assert joint_trial["is_identifiable_gt"] is True
    assert joint_trial["identification_evidence"]["status"] == "oracle_needed"
    assert (
        joint_trial["identification_evidence"]["limitation"]
        == "z_experimental_derivation_unsupported"
    )

    removed = [row for row in cases if row is not joint_trial]
    report_path.write_text(
        json.dumps(
            {
                **payload,
                "cases": removed,
                "n_total": len(removed),
                "n_passed": payload["n_passed"] - 1,
            }
        ),
        encoding="utf-8",
    )
    missing = evaluate_symbolic()
    assert missing["claim_ready"] is False
    assert missing["verified_experimental_id_case_ids"] == []
    assert joint_trial["case_id"] in missing["reason"]

    repeated = [*cases, joint_trial]
    report_path.write_text(
        json.dumps(
            {
                **payload,
                "cases": repeated,
                "n_total": len(repeated),
                "n_passed": payload["n_passed"] + 1,
            }
        ),
        encoding="utf-8",
    )
    duplicate = evaluate_symbolic()
    assert duplicate["claim_ready"] is False
    assert "duplicate case identity" in duplicate["reason"]

    original = json.dumps(payload)
    exact_trial["identification_evidence"]["estimand_ast"]["root"]["dataset_ref"] = "substituted"
    report_path.write_text(json.dumps(payload), encoding="utf-8")
    forged = evaluate_symbolic()
    assert forged["claim_ready"] is False
    assert exact_trial["case_id"] not in forged["verified_experimental_id_case_ids"]
    assert "reported identification evidence differs" in forged["reason"]

    report_path.write_text(original, encoding="utf-8")
    run_z_id = symbolic.z_id_algorithm

    def swap_live_exact_trial(**kwargs: Any) -> Any:
        if kwargs.get("z_interventions") == frozenset({"X"}) and kwargs.get(
            "experimental_dataset_ref"
        ):
            kwargs["experimental_dataset_ref"] = "substituted"
        return run_z_id(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(symbolic, "z_id_algorithm", swap_live_exact_trial)
        regressed = evaluate_symbolic()
    assert regressed["claim_ready"] is False
    assert "current symbolic replay failed for z_id::exact_treatment_trial" in regressed["reason"]

    original_transport = symbolic._transport_payload

    def promote_unresolved_pag(diagram: Any, **kwargs: Any) -> dict[str, Any]:
        if diagram.base_graph.graph_type is symbolic.GraphType.PAG:
            diagram = diagram.model_copy(update={"base_graph": symbolic._dag([("X", "Y")])})
            return original_transport(diagram, **{**kwargs, "params": None})
        return original_transport(diagram, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(symbolic, "_transport_payload", promote_unresolved_pag)
        regressed = evaluate_symbolic()
    assert regressed["claim_ready"] is False
    assert (
        "current symbolic replay failed for transport::pag_completion_unavailable"
        in regressed["reason"]
    )

    original_id_star = symbolic.id_star_algorithm

    def promote_joint_from_marginal(query: Any, graph: Any) -> Any:
        if query.kind != "pns":
            return original_id_star(query, graph)
        marginal = original_id_star(
            dataclasses.replace(query, kind="single_world", reference_intervention=()), graph
        )
        return dataclasses.replace(marginal, query_str="P(Y_{X=1}, Y_{X=0})")

    monkeypatch.setattr(symbolic, "id_star_algorithm", promote_joint_from_marginal)
    regressed = evaluate_symbolic()
    assert regressed["claim_ready"] is False
    assert (
        "current symbolic replay failed for id_star::joint_outcomes_without_coupling"
        in regressed["reason"]
    )


def test_id_star_bow_ett_rejects_late_reduction_refusal() -> None:
    from benchmarks.symbolic import run_symbolic_benchmark as symbolic

    case = next(
        case
        for case in symbolic._build_id_star_cases()
        if case.name == "id_star::bow_opposite_arm_ett"
    )
    result = case.runner()
    assert case.checker(result)
    early = result.proof_steps[-1]
    legacy = dataclasses.replace(
        result,
        proof_steps=[
            *result.proof_steps[:-1],
            dataclasses.replace(early, rule_name="ID_STAR_STEP3"),
            dataclasses.replace(early, rule_name="ORACLE"),
        ],
        trace=[*result.trace, "query admission failed: treatment/outcome overlap=['X']"],
    )
    with pytest.raises(AssertionError, match="mixed-world district before Layer-2 reduction"):
        case.checker(legacy)


def test_symbolic_claim_card_withholds_a_reporter_claim_over_unresolved_frontiers(tmp_path: Path):
    from benchmarks.symbolic import run_symbolic_benchmark as symbolic

    report = symbolic.build_harness().run(circuit=BenchmarkCircuit.SYMBOLIC)
    payload = symbolic._report_to_dict(report, mode=BenchmarkMode.SMOKE, preflight={})
    payload.update({"public_claim_eligible": True, "literature_anchor": "synthetic controls"})
    payload["release_gate_results"]["passes_all"] = True
    (tmp_path / "symbolic.json").write_text(json.dumps(payload), encoding="utf-8")

    replayed = replay_bundle(tmp_path)
    assert (
        replayed["publication_benchmark_card"]["suite_cards"]["symbolic"]["public_claim_eligible"]
        is False
    )


def test_execution_cannot_verify_claims_or_unmeasured_comparators(tmp_path: Path) -> None:
    from benchmarks.capability_wins import demo_cyclic_policy_feedback as demo
    from tools.research.benchmarks.build_release_summary import _release_gate_input

    report = demo.build_cyclic_policy_feedback_harness().run(circuit=demo.CIRCUIT)
    payload = demo._report_to_dict(report, mode="smoke", preflight={})
    assert payload["n_total"] == len(report.cases) > 0
    assert payload["evidence_bundle_complete"] is False
    assert payload["public_claim_eligible"] is False
    assert payload["release_gate_results"]["passes_all"] is False
    assert payload["workflow_verdicts"]["identifiable"] == "UNKNOWN"
    assert payload["declared_workflow_verdicts"]["identifiable"] == "PASS"
    assert payload["competitor_gap"]["econml"]["reproducible"]["status"] == "unknown"

    payload.update(
        evidence_bundle_complete=True,
        public_claim_eligible=True,
        release_gate_results={"checks": {"claim_evidence_verified": True}, "passes_all": True},
        overall_status="passed",
    )
    assert _release_gate_input(payload)["passes_all"] is not True
    path = tmp_path / "capability_cyclic_feedback.json"
    path.write_text(json.dumps(payload))
    result = evaluate_claim_gate(tmp_path)
    for profile in result["claim_profiles"].values():
        row = profile["suite_status"]["capability_cyclic_feedback"]
        assert row["claim_ready"] is False
    card = build_publication_benchmark_card(tmp_path, claim_result=result)
    assert card["suite_cards"]["capability_cyclic_feedback"]["public_claim_eligible"] is False
    payload["run_id"] = "swapped-after-evaluation"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="changed after evaluation"):
        build_publication_benchmark_card(tmp_path, claim_result=result)

    path.unlink()
    with pytest.raises(ValueError, match="changed after evaluation"):
        build_publication_benchmark_card(tmp_path, claim_result=result)


def test_release_inputs_cannot_silently_drop_a_damaged_report(tmp_path: Path) -> None:
    from tools.research.benchmarks.build_release_summary import _load_suite_payloads

    (tmp_path / "intact.json").write_text('{"suite_id":"intact"}')
    assert _load_suite_payloads(tmp_path) == [{"suite_id": "intact"}]
    (tmp_path / "incomplete.json").write_text('{"suite_id":"other"')
    with pytest.raises(ValueError, match=r"incomplete\.json"):
        _load_suite_payloads(tmp_path)


def test_multi_study_demo_admits_only_the_exact_trial_law() -> None:
    from benchmarks.capability_wins import demo_multi_source_transport as demo

    report = demo.build_multi_source_transport_harness().run(circuit=demo.CIRCUIT)
    assert report.n_passed() == report.n_total() == 6, [
        case.one_line() for case in report.cases if not case.passed
    ]
    payload = demo._report_to_dict(report, mode="smoke", preflight={})
    assert payload["public_claim_eligible"] is False
    assert payload["evidence_bundle_complete"] is False
    assert payload["release_gate_results"]["passes_all"] is False
    cases = {row["case_id"]: row for row in payload["cases"]}
    with_registry = cases["capability::multi_source::registry_and_joint_trial"]
    trial_only = cases["capability::multi_source::joint_trial_without_registry"]
    assert with_registry["is_identifiable_gt"] is True
    assert trial_only["is_identifiable_gt"] is False
    assert with_registry["is_identifiable_pred"] is trial_only["is_identifiable_pred"] is False


def test_validate_publication_payload_requires_research_fields_for_estimation_and_hte() -> None:
    estimation_errors = validate_publication_payload(
        {
            "suite_id": "estimation_acic",
            "aggregate_metrics": {"flagship_scorecard": {"passes_all": True}},
            "proof_class": "standard",
        }
    )
    assert "estimation suites require selection_manifest" in estimation_errors
    assert "estimation suites require overlap_diagnostics" in estimation_errors
    assert "estimation suites require calibration_metrics" in estimation_errors

    hte_errors = validate_publication_payload(
        {
            "suite_id": "hte_interpretable",
            "aggregate_metrics": {"acceptance_bar": {"passes_all": True}},
            "proof_class": "standard",
        }
    )
    assert "hte_interpretable requires selection_manifest" in hte_errors
    assert "hte_interpretable requires calibration_metrics" in hte_errors
    assert "hte_interpretable requires prioritization_metrics" in hte_errors
    assert "hte_interpretable requires non-empty cases" in hte_errors


def test_publication_card_tracks_overlay_suite_sources(tmp_path: Path) -> None:
    (tmp_path / "run_summary.json").write_text(
        json.dumps({"run_id": "parent-run", "json_dir": str(tmp_path.parent)}),
        encoding="utf-8",
    )
    suite_payload = {
        "suite_id": "estimation_realcause",
        "run_id": "overlay-run",
        "n_total": 1,
        "n_passed": 1,
        "proof_class": "standard",
        "aggregate_metrics": {"flagship_scorecard": {"passes_all": True}},
        "selection_manifest": {"policy_os_xlearner_cf": {"n_records": 2}},
        "overlap_diagnostics": {"policy_os_xlearner_cf": {"n_records": 2}},
        "calibration_metrics": {"policy_os_xlearner_cf": {"n_records": 2}},
        "dataset_group_summaries": {
            "twins": {"passes_all": True},
            "lalonde_cps": {"passes_all": True},
            "lalonde_psid": {"passes_all": True},
        },
    }
    (tmp_path / "estimation_realcause.json").write_text(json.dumps(suite_payload), encoding="utf-8")
    claim_result = {
        "profile": "air-m2",
        "default_claim_profile": "frontier_frontier_claim",
        "headline_claim_profile": "full_stack_publication_claim",
        "headline_claim_ready": False,
        "claim_profiles": {},
    }

    card = build_publication_benchmark_card(tmp_path, claim_result=claim_result)
    assert card["overlay_parent_run_id"] == "parent-run"
    assert card["overlay_run_id"] == "overlay-run"
    assert card["run_summary"]["run_id"] == "overlay-run"


def test_replay_bundle_recomputes_claim_artifacts_for_directory(tmp_path: Path) -> None:
    suite_payload = {
        "suite_id": "estimation_acic",
        "run_id": "overlay-run",
        "core_circuits": ["estimation"],
        "benchmark_tier": "local_evidence",
        "public_claim_eligible": True,
        "literature_anchor": "synthetic estimation anchor",
        "claim_profile_targets": ["full_stack_publication_claim"],
        "cases": [
            {
                "case_id": "acic::demo",
                "name": "acic::demo",
                "circuit": "estimation",
                "verdict": "PASS",
                "elapsed_s": 0.1,
                "memory_delta_mb": 0.0,
                "result_payload": {
                    "policy_os_xlearner_cf": {"ate_rmse": 0.1, "ci_coverage": 0.9, "ate_true": 1.0},
                    "policy_os_tmle_cf": {"ate_rmse": 0.2, "ci_coverage": 0.8, "ate_true": 1.0},
                },
            }
        ],
        "aggregate_metrics": {},
        "selection_manifest": {"policy_os_xlearner_cf": {"n_records": 1}},
        "overlap_diagnostics": {"policy_os_xlearner_cf": {"n_records": 1}},
        "calibration_metrics": {"policy_os_xlearner_cf": {"n_records": 1}},
        "blockers": [],
    }
    (tmp_path / "estimation_acic.json").write_text(json.dumps(suite_payload), encoding="utf-8")

    replayed = replay_bundle(tmp_path, write=True, profile="air-m2")

    assert (tmp_path / "claim_gate.json").exists()
    assert (tmp_path / "publication_benchmark_card.json").exists()
    assert replayed["claim_gate"]["profile"] == "air-m2"


def test_replay_suite_payload_keeps_legacy_acic_scorecard_in_unverified_diagnostics() -> None:
    payload = {
        "suite_id": "estimation_acic",
        "cases": [
            {
                "name": "acic::case_a",
                "case_id": "acic::case_a",
                "circuit": "estimation",
                "verdict": "PASS",
                "elapsed_s": 0.01,
                "memory_delta_mb": 0.0,
                "result_payload": {
                    "policy_os_xlearner_cf": {
                        "ate_rmse": 0.1,
                        "ci_coverage": 1.0,
                        "ci_width_mean": 1.0,
                        "pehe_mean": 0.5,
                        "ate_true": 1.0,
                    },
                    "policy_os_tmle_cf": {
                        "ate_rmse": 0.2,
                        "ci_coverage": 0.8,
                        "ci_width_mean": 0.5,
                        "ate_true": 1.0,
                    },
                    "policy_os_aipw_cf": {
                        "ate_rmse": 0.3,
                        "ci_coverage": 0.8,
                        "ci_width_mean": 0.5,
                        "ate_true": 1.0,
                    },
                    "policy_os_causal_forest": {
                        "ate_rmse": 0.4,
                        "ci_coverage": 1.0,
                        "ci_width_mean": 0.5,
                        "pehe_mean": 0.7,
                        "ate_true": 1.0,
                    },
                },
            }
        ],
        "aggregate_metrics": {},
        "standardized_metrics": {},
    }

    updated = replay_suite_payload(payload)
    scorecard = updated["historical_diagnostics"]["aggregate_metrics"]["flagship_scorecard"]
    assert scorecard["flagship_method"] == "policy_os_xlearner_cf"
    assert scorecard["flagship_presence"]["present"] is True
    assert updated["interval_evidence_status"] == "historical_unverified"
    assert updated["aggregate_metrics"] == {}
    assert updated["blockers"] == []


def test_claim_gate_full_stack_fails_without_new_policy_suites(tmp_path: Path):
    frontier_specs = suites_for_claim_profile("frontier_frontier_claim", profile="air-m2")
    for spec in frontier_specs:
        payload = {
            "suite_id": spec.suite_id,
            "n_total": 1,
            "n_passed": 1,
            "aggregate_metrics": {},
            "proof_class": spec.proof_class,
            "claim_profile_targets": list(spec.claim_profiles),
        }
        if spec.suite_id == "adversarial_symbolic_stress":
            payload["aggregate_metrics"]["accuracy"] = {"false_positive_rate": 0.0}
            payload["benchmark_family"] = "adversarial_symbolic"
            payload["baseline_snapshot_ref"] = "adversarial-v1"
        elif spec.suite_id.startswith("capability_"):
            payload["workflow_levels"] = list(WORKFLOW_LEVELS)
            payload["competitor_gap"] = {
                "y0": {level: {"status": "unsupported"} for level in WORKFLOW_LEVELS}
            }
            payload["evidence_bundle_complete"] = True
            payload["public_claim_eligible"] = True
            payload["literature_anchor"] = "synthetic capability anchor"
        (tmp_path / f"{spec.suite_id}.json").write_text(json.dumps(payload), encoding="utf-8")

    result = evaluate_claim_gate(
        tmp_path, profile="air-m2", claim_profile="full_stack_publication_claim"
    )
    assert result["claim_ready"] is False
    assert any(item["status"] == "missing_report" for item in result["findings"])
