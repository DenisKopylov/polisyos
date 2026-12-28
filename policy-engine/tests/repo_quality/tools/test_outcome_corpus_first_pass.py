from __future__ import annotations

# ruff: noqa: S101
from pathlib import Path

from polisyos.corpus import load_universal_corpus_fixtures
from tools.quality.validation import check_compilation_truthfulness as truthfulness
from tools.quality.validation import check_critic_ensemble_diversity as critic_diversity
from tools.quality.validation import check_domain_coverage_breadth as domain_breadth

REPO_ROOT = Path(__file__).resolve().parents[3]
CORPUS_ROOT = REPO_ROOT / "tests" / "fixtures" / "universal-corpus"


def test_i11_outcome_corpus_first_pass_exercises_truthfulness_breadth_and_diversity() -> None:
    fixtures = load_universal_corpus_fixtures(CORPUS_ROOT)
    assert len(fixtures) >= 12
    assert len({fixture.domain for fixture in fixtures}) >= 6

    truthfulness_report = truthfulness.build_compilation_truthfulness_report(
        repo_root=REPO_ROOT,
        corpus_path=CORPUS_ROOT,
    )
    truthfulness_validation = truthfulness.validate_compilation_truthfulness_report(
        truthfulness_report
    )
    assert truthfulness_validation["status"] == "pass", truthfulness_validation["issues"]
    truthfulness_summary = truthfulness_report["summary"]
    assert truthfulness_summary["measured_case_count"] == 0
    assert truthfulness_summary["not_measured_case_count"] == len(fixtures)
    assert truthfulness_summary["scored_case_denominator"] == 0
    assert truthfulness_summary["aggregate_compilation_truthfulness_rate"] is None
    assert truthfulness_report["measurement_capability"]["status"] == "verification_missing"
    unmeasured_cases = [
        case
        for case in truthfulness_report["cases"]
        if case["measurement_status"] == "not_measured"
    ]
    assert len(unmeasured_cases) == len(fixtures)
    candidate_only_cases = []
    for case in unmeasured_cases:
        assert case["per_case_truthfulness_score"] is None
        assert {
            "true_positive_obligations",
            "missed_obligations",
            "hallucinated_obligations",
            "scope_drift_obligations",
            "authority_drift_obligations",
        } <= set(case)
        assert all(
            not case[bucket]
            for bucket in (
                "true_positive_obligations",
                "missed_obligations",
                "hallucinated_obligations",
                "scope_drift_obligations",
                "authority_drift_obligations",
            )
        )
        candidate_diagnostic = case["candidate_diagnostic"]
        if case["measurement_reason_code"] == "w11e_w6c_source_basis_not_established":
            assert candidate_diagnostic["status"] == "candidate_only_not_measured"
            assert candidate_diagnostic["source_basis_status"] == "not_established"
            assert candidate_diagnostic["candidate_frontier_count"] >= 0
            assert candidate_diagnostic["candidate_bundle_denominator"] >= 0
            assert candidate_diagnostic["candidate_proposal_denominator"] >= 0
            candidate_only_cases.append(case)
        else:
            assert candidate_diagnostic is None
            assert case["measurement_reason_code"]
    assert len(candidate_only_cases) >= 3
    candidate_summary = truthfulness_summary["candidate_diagnostic_summary"]
    assert candidate_summary["status"] == "candidate_only_not_measured"
    assert candidate_summary["candidate_only_case_count"] == len(candidate_only_cases)
    assert candidate_summary["candidate_frontier_count"] >= 0
    assert candidate_summary["candidate_bundle_denominator"] >= 0
    assert candidate_summary["candidate_proposal_denominator"] >= 0
    required_verified_case_floor = 3
    assert truthfulness_summary["measured_case_count"] < required_verified_case_floor

    breadth_report = domain_breadth.build_domain_coverage_breadth_report(
        repo_root=REPO_ROOT,
        corpus_path=CORPUS_ROOT,
        min_candidates_per_family_layer=1,
        min_family_layers=2,
    )
    breadth_validation = domain_breadth.validate_domain_coverage_breadth_report(breadth_report)
    assert breadth_validation["status"] == "pass", breadth_validation["issues"]
    breadth_summary = breadth_report["summary"]
    assert breadth_report["thresholds"] == {
        "min_candidates_per_family_layer": 1,
        "min_family_layers": 2,
    }
    assert breadth_summary["domain_coverage_breadth"] == 0
    assert breadth_report["capability_trace"]["capability_reality_label"] == (
        "verification_missing"
    )
    # Keep the former acceptance floor; candidate-only coverage does not satisfy it.
    required_verified_domain_breadth_floor = 3
    assert breadth_summary["domain_coverage_breadth"] < required_verified_domain_breadth_floor
    assert breadth_summary["candidate_domain_coverage_breadth"] >= 3
    assert breadth_summary["coverage_status"] == "partial"
    denominator = breadth_summary["coverage_denominator"]
    assert denominator["case_count"] == len(fixtures)
    assert denominator["input_read_complete"] is True
    assert denominator["verified_case_count"] == 0
    assert denominator["verified_domain_count"] == 0
    assert (
        denominator["candidate_domain_count"]
        == breadth_summary["candidate_domain_coverage_breadth"]
    )
    assert denominator["candidate_only_case_count"] + denominator["blocked_case_count"] == len(
        fixtures
    )
    assert denominator["unpassed_domain_count"] >= 3
    assert sum(1 for case in breadth_report["cases"] if case["non_trivial_graph"]) == 0
    candidate_cases = [
        case for case in breadth_report["cases"] if case["candidate_non_trivial_graph"]
    ]
    assert len(candidate_cases) >= 3
    assert all(case["graph_status"] == "candidate_only" for case in candidate_cases)
    assert all(case["verified_frontier_item_count"] == 0 for case in candidate_cases)

    critic_report = critic_diversity.build_critic_ensemble_diversity_report(
        repo_root=REPO_ROOT,
        input_path=CORPUS_ROOT,
        diversity_floor=0.25,
    )
    critic_validation = critic_diversity.validate_critic_ensemble_diversity_report(critic_report)
    assert critic_validation["status"] == "pass", critic_validation["issues"]
    measured_critic_cases = [
        case
        for case in critic_report["cases"]
        if case["critic_count"] == 8 and case["unique_failure_mode_count"] > 0
    ]
    assert len(measured_critic_cases) >= 3
