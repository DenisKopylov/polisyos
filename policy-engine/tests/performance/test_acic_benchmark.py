"""Behavioral checks for ACIC replication accounting and publication evidence."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from benchmarks.estimation import acic_benchmark as acic
from benchmarks.harness import BenchmarkHarness, Verdict
from benchmarks.policyos_runner import extract_policyos_result
from benchmarks.replication_evidence import interval_observation_digest
from benchmarks.runtime import BenchmarkMode
from benchmarks.suite_registry import spec_by_suite_id


def _estimate(
    *,
    point: float = 1.0,
    lower: float = 0.5,
    upper: float = 1.5,
) -> acic.EstimationMetrics:
    return acic.EstimationMetrics(
        ate_true=0.0,
        ate_pred=point,
        ate_ci_lower=lower,
        ate_ci_upper=upper,
        cate_true=None,
        cate_pred=None,
        method_name="control",
        dgp_name="",
    )


def test_synthetic_coverage_counts_failed_inputs_and_nonfinite_results() -> None:
    replicas = iter((None, "hit", "miss", "invalid_interval", "invalid_point", "error"))

    def generate(
        n_obs: int, rng: np.random.Generator
    ) -> tuple[acic.HTEObservationalData, np.ndarray]:
        if next(replicas) is None:
            raise ValueError("synthetic input unavailable")
        return acic._dgp_linear(n_obs, rng, p=2)

    returns = iter(
        (
            _estimate(),
            _estimate(lower=1.1, upper=1.3),
            _estimate(lower=float("nan")),
            _estimate(point=float("inf")),
        )
    )

    def estimate(
        _data: acic.HTEObservationalData, _rng: np.random.Generator
    ) -> acic.EstimationMetrics:
        estimate = next(returns, None)
        if estimate is None:
            raise ValueError("fit unavailable")
        return estimate

    result = acic._run_dgp_replications(generate, {}, {"control": estimate}, 60, 6, "mixed")[
        "control"
    ]

    assert (result.n_reps, result.n_input_failed, result.n_failed) == (6, 1, 4)
    assert (result.n_estimates, result.n_intervals, result.n_covered) == (3, 2, 1)
    assert result.ci_coverage == pytest.approx(1 / 6)
    assert result.ci_coverage_conditional == 0.5
    assert result.calibration_metrics["n_records"] == 2
    assert result.ate_biases == [None, 0.0, 0.0, 0.0, None, None]
    assert result.ci_covers == [False, True, False, False, False, False]
    assert result.ci_widths[0] is None
    assert result.ci_widths[3:] == [None, None, None]
    assert len(result.failure_reasons) == 4
    assert result.attempts is not None
    assert [attempt.replication_id for attempt in result.attempts] == [
        f"seed:{index}" for index in range(6)
    ]
    assert result.attempts[0].input_sha256 is None and result.attempts[0].truth is None
    assert result.attempts[1].input_sha256 is not None
    assert (result.attempts[1].lower, result.attempts[1].truth, result.attempts[1].upper) == (
        0.5,
        1.0,
        1.5,
    )
    assert result.attempts[2].covers is False
    assert result.attempts[3].point == 1.0
    assert result.attempts[3].failure == "invalid_interval"


def test_reported_evidence_keeps_missing_interval_and_explicit_refusal() -> None:
    data, _ = acic._dgp_linear(40, np.random.default_rng(5))

    class Estimator:
        pass

    refusal = SimpleNamespace(
        status="assumption_failed", status_reason="observed positivity failure", point_estimate=None
    )
    fallback = {"ate": 1.0, "ci_lower": 0.6, "ci_upper": 1.6}
    for options in ({}, {"reported_evidence_only": False}):
        rejected = extract_policyos_result(
            Estimator, data, {"report": refusal, "result": fallback}, **options
        )
        assert rejected.failed
        assert rejected.fail_reason == "observed positivity failure"

        for payload in ({"ate": 1.0}, {"ate": 1.0, "ci_lower": None}):
            partial = extract_policyos_result(Estimator, data, {"result": payload}, **options)
            assert not partial.failed
            assert partial.ate_pred == 1.0
            assert np.isnan(partial.ate_ci_lower)
            assert np.isnan(partial.ate_ci_upper)
            assert partial.ate_interval_reported is False


def test_estimator_mappings_preserve_refusals_and_interval_availability() -> None:
    class Estimator:
        pass

    data, _ = acic._dgp_linear(40, np.random.default_rng(5))
    stale = {"ate": 1.0, "ci_lower": 0.6, "ci_upper": 1.6}
    for compatibility in (False, True):
        options = {"reported_evidence_only": compatibility}
        for result in (
            {"result": {**stale, "status": "assumption_failed", "status_reason": "weak support"}},
            {"status": "assumption_failed", "status_reason": "weak support", "result": stale},
            {
                "report": SimpleNamespace(status="success", point_estimate=1.0),
                "result": {**stale, "status": "assumption_failed", "status_reason": "weak support"},
            },
        ):
            refused = extract_policyos_result(Estimator, data, result, **options)
            assert refused.failed
            assert refused.fail_reason == "weak support"
            assert np.isnan(refused.ate_pred)
            assert not refused.ate_interval_reported

        for result in (
            {"result": {**stale, "interval_reported": False}},
            {"ate_interval_reported": False, "result": stale},
        ):
            point = extract_policyos_result(Estimator, data, result, **options)
            assert not point.failed and point.ate_pred == 1.0
            assert not point.ate_interval_reported
            assert np.isnan(point.ate_ci_lower) and np.isnan(point.ate_ci_upper)

        for fields in (
            {"ci_lower": 0.6},
            {"ci_lower": 0.6, "ci_upper": "broken"},
            {"ci_lower": 1.6, "ci_upper": 0.6},
            {"interval_reported": True},
        ):
            invalid = extract_policyos_result(
                Estimator, data, {"result": {"status": "success", "ate": 1.0, **fields}}, **options
            )
            assert not invalid.failed and invalid.ate_pred == 1.0
            assert invalid.ate_interval_reported
            assert np.isnan(invalid.ate_ci_lower) and np.isnan(invalid.ate_ci_upper)

        candidate = extract_policyos_result(
            Estimator, data, {"result": {**stale, "status": "candidate"}}, **options
        )
        assert not candidate.failed and candidate.ate_interval_reported
        assert (candidate.ate_ci_lower, candidate.ate_ci_upper) == (0.6, 1.6)


def test_strict_extraction_preserves_typed_interval_evidence_after_reload() -> None:
    from polisyos.ir.analytics.causal import ATEIntervalEvidence, CausalEffectReport

    data, _ = acic._dgp_linear(40, np.random.default_rng(7))

    class Estimator:
        pass

    old = CausalEffectReport.model_validate(
        {
            "method": "causal_forest",
            "estimand": "ATE_from_CATE",
            "inference_method": "legacy_fixed_wald_fallback",
            "point_estimate": 1.0,
            "confidence_interval": [0.0, 2.0],
            "sample_size": 40,
            "n_treated": 20,
            "n_control": 20,
            "pre_periods": 0,
            "post_periods": 0,
        }
    )

    def current_report(evidence: ATEIntervalEvidence) -> CausalEffectReport:
        return CausalEffectReport.model_validate(
            {
                **old.model_dump(),
                "schema_version": "2.0",
                "confidence_interval": evidence.native_interval,
                "confidence_level": 0.95 if evidence.native_interval is not None else None,
                "metadata": {"ate_interval_evidence": evidence.model_dump(mode="json")},
            }
        )

    point_only = current_report(
        ATEIntervalEvidence(
            source="econml", status="interval_unavailable", requested_confidence_level=0.95
        )
    )
    native = current_report(
        ATEIntervalEvidence(
            source="econml",
            status="native_interval",
            requested_confidence_level=0.95,
            native_route="conf_int_mean",
            native_interval=(0.6, 1.5),
        )
    )
    for report, expected in ((old, None), (point_only, None), (native, (0.6, 1.5))):
        reloaded = CausalEffectReport.model_validate_json(report.model_dump_json())
        result = {
            "report": reloaded,
            "hte_result": SimpleNamespace(ate_ci_lower=0.1, ate_ci_upper=2.0),
            "result": {"ate": 1.0, "ci_lower": 0.2, "ci_upper": 1.8},
        }
        for options in ({}, {"reported_evidence_only": False}):
            extracted = extract_policyos_result(Estimator, data, result, **options)
            assert not extracted.failed
            assert extracted.ate_pred == 1.0
            if expected is None:
                assert extracted.ate_interval_reported is False
                assert np.isnan(extracted.ate_ci_lower) and np.isnan(extracted.ate_ci_upper)
            else:
                assert extracted.ate_interval_reported is True
                assert (extracted.ate_ci_lower, extracted.ate_ci_upper) == expected

    legacy = extract_policyos_result(
        Estimator,
        data,
        {"report": SimpleNamespace(point_estimate=1.0, confidence_interval=(0.0, 2.0))},
        reported_evidence_only=False,
    )
    assert legacy.ate_interval_reported
    assert (legacy.ate_ci_lower, legacy.ate_ci_upper) == (0.0, 2.0)

    malformed = extract_policyos_result(
        Estimator,
        data,
        {
            "report": SimpleNamespace(
                status="success", point_estimate=1.0, confidence_interval=(0.6,)
            ),
            "hte_result": SimpleNamespace(ate_ci_lower=0.0, ate_ci_upper=2.0),
        },
    )
    assert not malformed.failed and malformed.ate_interval_reported
    assert np.isnan(malformed.ate_ci_lower) and np.isnan(malformed.ate_ci_upper)


def test_failed_harness_remains_ineligible_after_round_trip(
    tmp_path: Path,
) -> None:
    from benchmarks.claim_gate import (
        HEADLINE_CLAIM_PROFILE,
        build_publication_benchmark_card,
        evaluate_claim_gate,
    )
    from benchmarks.replay_scorecards import replay_suite_payload

    case = acic._acic_case(
        "single_control",
        acic._dgp_linear,
        {"p": 2},
        {acic.ACIC_FLAGSHIP_METHOD: lambda _data, _rng: _estimate(lower=1.1, upper=1.7)},
        n_obs=60,
        n_reps=3,
    )
    harness = BenchmarkHarness()
    harness.register(case)
    report = harness.run(circuit=acic.CIRCUIT)
    payload = acic._report_to_dict(
        report, mode=BenchmarkMode.SMOKE, preflight={"data_source": "synthetic_replica"}
    )
    assert payload["overall_status"] == "failed"
    assert payload["public_claim_eligible"] is False
    reloaded = json.loads(json.dumps(payload, allow_nan=False))
    replayed = replay_suite_payload(reloaded)
    assert replayed["public_claim_eligible"] is False
    assert (
        payload["aggregate_metrics"]["method_summary"]
        == replayed["aggregate_metrics"]["method_summary"]
    )

    # Historical reports could assert a favorable flag and scorecard despite a failed run.
    replayed["public_claim_eligible"] = True
    replayed["aggregate_metrics"]["flagship_scorecard"]["passes_all"] = True
    (tmp_path / "estimation_acic.json").write_text(json.dumps(replayed), encoding="utf-8")
    gate = evaluate_claim_gate(tmp_path, profile="air-m2")
    assertion = gate["claim_profiles"][HEADLINE_CLAIM_PROFILE]["suite_status"]["estimation_acic"]
    assert assertion["claim_ready"] is False
    assert not build_publication_benchmark_card(tmp_path, claim_result=gate)["suite_cards"][
        "estimation_acic"
    ]["public_claim_eligible"]


def _research_profile_payload(*, number_of_datasets: int, flagship_covers: bool) -> dict[str, Any]:
    from benchmarks.comparators import REQUIRED_ACCEPTANCE_COMPARATORS
    from benchmarks.runtime import BenchmarkTier

    data, truth = acic._dgp_linear(60, np.random.default_rng(23), p=2)
    lower, upper = (0.5, 1.5) if flagship_covers else (1.1, 1.5)
    methods = {
        acic.ACIC_FLAGSHIP_METHOD: lambda _data, _rng: _estimate(
            point=1.001, lower=lower, upper=upper
        )
    }
    for idx, method in enumerate(
        name for name in acic._EXPECTED_ACIC_METHODS if name not in methods
    ):
        methods[method] = lambda _data, _rng, i=idx: _estimate(point=1.02 + i * 0.01)

    harness = BenchmarkHarness()
    dataset_names = [f"control_{index:02d}" for index in range(number_of_datasets)]
    for name, indices in acic._research_batches(len(dataset_names)):
        acic._register_real_case(
            harness,
            [(dataset_name, data, truth) for dataset_name in dataset_names[indices]],
            methods,
            name=name,
            tier=BenchmarkTier.RESEARCH_ACCEPTANCE,
            seed=42,
        )
    report = harness.run(circuit=acic.CIRCUIT)
    return acic._report_to_dict(
        report,
        mode=BenchmarkMode.ACCEPTANCE,
        preflight={
            "data_source": "real_acic",
            "benchmark_tier": "research_acceptance",
            "comparator_status": dict.fromkeys(REQUIRED_ACCEPTANCE_COMPARATORS, "available"),
        },
        dataset_names=dataset_names,
    )


def test_research_evidence_is_recomputed_after_round_trip(tmp_path: Path) -> None:
    from benchmarks.claim_gate import _adjudicate_report
    from benchmarks.replay_scorecards import replay_suite_payload

    payload = _research_profile_payload(number_of_datasets=21, flagship_covers=True)
    assert payload["research_profile_passed"] is True
    assert payload["public_claim_eligible"] is False
    assert json.loads(json.dumps(payload, allow_nan=False)) == payload
    path = tmp_path / "report.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    reloaded = json.loads(path.read_text(encoding="utf-8"))
    replayed = replay_suite_payload(reloaded)
    assert replayed["research_profile_passed"] is True
    assert replayed["aggregate_metrics"] == payload["aggregate_metrics"]
    spec = spec_by_suite_id("estimation_acic")
    assert spec is not None
    reviewed = _adjudicate_report(spec, reloaded)
    assert reviewed["claim_ready"] is False
    assert reviewed["reason"] == ", ".join(acic.ACIC_PUBLICATION_EVIDENCE_GAPS)

    fabricated = {
        **reloaded,
        "calibration_metrics": {acic.ACIC_FLAGSHIP_METHOD: {"ci_coverage_mean": 0.5}},
    }
    discrepancy = _adjudicate_report(spec, fabricated)
    assert discrepancy["claim_ready"] is False
    assert discrepancy["reason"] == "ACIC reported metrics disagree with the recorded replications"

    incomplete = {**reloaded, "cases": reloaded["cases"][:1], "n_total": 1, "n_passed": 1}
    omitted = _adjudicate_report(spec, incomplete)
    assert omitted["claim_ready"] is False
    assert omitted["reason"].startswith("acic_cohort_batches_missing_or_unexpected")

    # Preserve the former green summary and omit one recorded repetition.
    record = reloaded["cases"][0]["result_payload"][acic.ACIC_FLAGSHIP_METHOD]
    record["ci_widths"].clear()
    assert reloaded["aggregate_metrics"]["flagship_scorecard"]["passes_all"]
    declined = _adjudicate_report(spec, reloaded)
    assert declined["claim_ready"] is False
    assert declined["reason"].startswith("acic_replication_evidence_incomplete")


def test_replay_checks_registered_attempts_against_their_original_inputs() -> None:
    from benchmarks.replay_scorecards import replay_suite_payload

    initial = _research_profile_payload(number_of_datasets=3, flagship_covers=True)

    removed = deepcopy(initial)
    methods = removed["cases"][0]["result_payload"]
    methods[acic.ACIC_FLAGSHIP_METHOD]["attempts"].pop()

    duplicate = deepcopy(initial)
    records = duplicate["cases"][0]["result_payload"][acic.ACIC_FLAGSHIP_METHOD]["attempts"]
    records[0] = records[1]

    missing_method = deepcopy(initial)
    del missing_method["cases"][0]["result_payload"]["naive"]

    for edited in (removed, duplicate, missing_method):
        edited["interval_observation_sha256"] = interval_observation_digest(edited)
        replayed = replay_suite_payload(edited)
        assert replayed["research_profile_passed"] is False
        assert "acic_replication_evidence_incomplete" in replayed["publication_limitations"]

    foreign_input = deepcopy(initial)
    attempt = foreign_input["cases"][0]["result_payload"][acic.ACIC_FLAGSHIP_METHOD]["attempts"][0]
    attempt["input_sha256"] = "0" * 64
    foreign_input["interval_observation_sha256"] = interval_observation_digest(foreign_input)
    checked = replay_suite_payload(foreign_input)
    assert checked["research_profile_passed"] is False
    assert "acic_replication_input_basis_mismatch" in checked["publication_limitations"]

    historical = deepcopy(initial)
    for result in historical["cases"][0]["result_payload"].values():
        del result["attempts"]
    historical.pop("interval_plan")
    historical.pop("interval_observation_sha256")
    historical.pop("interval_evidence_version")
    replayed = replay_suite_payload(historical)
    assert replayed["research_profile_passed"] is False
    assert replayed["interval_evidence_status"] == "historical_unverified"
    assert replayed["aggregate_metrics"] == {}
    assert (
        replayed["historical_diagnostics"]["aggregate_metrics"]["method_summary"]
        == initial["aggregate_metrics"]["method_summary"]
    )


def test_replay_recomputes_misses_after_both_derived_coverage_fields_change() -> None:
    from benchmarks.replay_scorecards import replay_suite_payload

    payload = _research_profile_payload(number_of_datasets=3, flagship_covers=False)
    assert payload["research_profile_passed"] is False
    assert payload["calibration_metrics"][acic.ACIC_FLAGSHIP_METHOD]["ci_coverage_mean"] == 0.0

    edited = deepcopy(payload)
    case = edited["cases"][0]
    case["verdict"] = Verdict.PASS.value
    case["status"] = "passed"
    edited["interval_observation_sha256"] = interval_observation_digest(edited)
    unchanged = replay_suite_payload(deepcopy(edited))
    assert unchanged["research_profile_passed"] is False
    assert "acic_replication_checks_failed" in unchanged["publication_limitations"]
    assert unchanged["calibration_metrics"][acic.ACIC_FLAGSHIP_METHOD]["ci_coverage_mean"] == 0.0

    record = case["result_payload"][acic.ACIC_FLAGSHIP_METHOD]
    record["ci_covers"] = [True] * len(record["ci_covers"])
    for calibration in record["calibration_records"]:
        calibration["ci_coverage"] = 1.0
    edited["interval_observation_sha256"] = interval_observation_digest(edited)

    replayed = replay_suite_payload(edited)
    assert replayed["research_profile_passed"] is False
    assert "acic_replication_evidence_incomplete" in replayed["publication_limitations"]
    assert replayed["calibration_metrics"] == {}


def test_dropped_acic_case_withholds_coverage_on_replay_and_publication(tmp_path: Path) -> None:
    from benchmarks.claim_gate import build_publication_benchmark_card, evaluate_claim_gate
    from benchmarks.replay_scorecards import replay_suite_payload

    harness = BenchmarkHarness()
    for name, lower in (("favorable", 0.5), ("unfavorable", 1.1)):
        harness.register(
            acic._acic_case(
                name,
                acic._dgp_linear,
                {"p": 2},
                {acic.ACIC_FLAGSHIP_METHOD: lambda _, rng, lo=lower: _estimate(lower=lo)},
                n_obs=60,
                n_reps=1,
            )
        )
    payload = acic._report_to_dict(
        harness.run(circuit=acic.CIRCUIT),
        mode=BenchmarkMode.SMOKE,
        preflight={"data_source": "synthetic_replica"},
    )
    method = acic.ACIC_FLAGSHIP_METHOD
    complete = replay_suite_payload(deepcopy(payload))
    assert complete["calibration_metrics"][method]["ci_coverage_mean"] == 0.5
    path = tmp_path / "estimation_acic.json"
    replaced_alias = deepcopy(payload)
    replaced_alias["calibration_metrics"][method]["ci_coverage_mean"] = 1.0
    path.write_text(json.dumps(replaced_alias), encoding="utf-8")
    decision = evaluate_claim_gate(tmp_path, profile="air-m2")
    complete_card = build_publication_benchmark_card(tmp_path, claim_result=decision)[
        "suite_cards"
    ]["estimation_acic"]
    assert complete_card["calibration_metrics"][method]["ci_coverage_mean"] == 0.5

    for matching_counts in (False, True):
        truncated = deepcopy(payload)
        truncated["cases"].pop()
        if matching_counts:
            truncated.update(n_total=1, n_passed=1, n_failed=0, pass_rate=1.0)
            truncated["interval_observation_sha256"] = interval_observation_digest(truncated)
        path.write_text(json.dumps(truncated), encoding="utf-8")
        replayed = replay_suite_payload(deepcopy(truncated))
        assert replayed["interval_evidence_status"] == "unestablished"
        assert replayed["aggregate_metrics"] == replayed["calibration_metrics"] == {}
        assert replayed["pass_rate"] is None
        assert "historical_diagnostics" not in replayed

        decision = evaluate_claim_gate(tmp_path, profile="air-m2")
        card = build_publication_benchmark_card(tmp_path, claim_result=decision)["suite_cards"][
            "estimation_acic"
        ]
        assert card["calibration_metrics"] == {}
        assert card["flagship_scorecard"] is None
        assert card["pass_rate"] is card["n_total"] is card["n_passed"] is None
        assert not card["public_claim_eligible"]


def test_acic_loader_refuses_a_dgp_without_ground_truth(tmp_path: Path) -> None:
    corpus = tmp_path / "acic_2016"
    corpus.mkdir()
    ids = range(40)
    (corpus / "covariates.csv").write_text(
        "id,x\n" + "".join(f"{index},{index / 20}\n" for index in ids), encoding="utf-8"
    )
    (corpus / "dgp_control.csv").write_text(
        "id,z,y,mu0,mu1\n" + "".join(f"{index},{index % 2},{1 + index % 2},1,2\n" for index in ids),
        encoding="utf-8",
    )
    cases = acic._try_load_acic_2016(tmp_path)
    assert cases is not None
    assert cases[0][2].tolist() == [1.0] * len(ids)

    (corpus / "dgp_missing.csv").write_text(
        "id,z,y\n" + "".join(f"{index},{index % 2},{1 + index % 2}\n" for index in ids),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"dgp_missing.csv: missing ground-truth conditional"):
        acic._try_load_acic_2016(tmp_path)
