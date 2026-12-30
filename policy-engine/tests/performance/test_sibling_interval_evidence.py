"""Coverage denominators and publication boundaries for three estimator suites."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from benchmarks.claim_gate import (
    _evaluate_suite_payload,
    build_publication_benchmark_card,
    evaluate_claim_gate,
)
from benchmarks.estimation import lbidd_benchmark as lbidd
from benchmarks.estimation import realcause_benchmark as realcause
from benchmarks.harness import BenchmarkCase, BenchmarkCircuit, BenchmarkHarness
from benchmarks.hte import interpretable_hte_benchmark as hte
from benchmarks.replay_scorecards import replay_suite_payload
from benchmarks.replication_evidence import (
    CaseIntervalPlan,
    seal_sibling_report,
    seed_attempt_ids,
    summarize_report_intervals,
)
from benchmarks.reporting import build_report_payload
from benchmarks.suite_registry import spec_by_suite_id


class _Estimator:
    pass


def _results(cate: np.ndarray) -> list[dict[str, Any]]:
    def result(ate: float, **kwargs: Any) -> dict[str, Any]:
        return {
            "result": {
                "ate": ate,
                "cate_predictions": cate,
                "nuisance_diagnostics": {"effective_sample_size": 10},
                **kwargs,
            },
        }

    return [
        result(1.0, ci_lower=0.7, ci_upper=1.2),
        result(1.0, ci_lower=1.1, ci_upper=1.2),
        result(1.0),
        result(1.0, ci_lower=1.1, ci_upper=0.9),
        result(1.0, ci_lower=float("inf"), ci_upper=1.0),
        result(float("nan"), ci_lower=0.5, ci_upper=1.5),
        {
            "report": SimpleNamespace(
                status="assumption_failed",
                status_reason="insufficient treated support",
                point_estimate=None,
            ),
            **result(1.0, ci_lower=0.5, ci_upper=1.5),
        },
    ]


@pytest.mark.parametrize(
    ("source", "suite_id"),
    [
        (lbidd, "estimation_lbidd"),
        (realcause, "estimation_realcause"),
        (hte, "hte_interpretable"),
    ],
)
def test_each_suite_counts_scheduled_attempts_and_scores_provided_intervals(
    monkeypatch: pytest.MonkeyPatch, source: Any, suite_id: str, tmp_path: Path
) -> None:
    source_data = hte._dgp_sparse_linear_hte(48, np.random.default_rng(81), p=8)
    # Diverges from truth in a way the old oracle-assisted isotonic fit can hide.
    predictions = 1.0 - (source_data.cate_true - source_data.ate_true)
    returned = iter(_results(predictions))
    monkeypatch.setattr(source, "invoke_policyos_method", lambda *_: next(returned))

    def data_at(repetition: int) -> tuple[Any, np.ndarray]:
        if repetition == 0:
            raise ValueError("input fixture unavailable")
        return source_data.data, source_data.cate_true

    replications = 8
    positions = iter(range(replications))

    if source is lbidd:

        def lbidd_generate(*args: Any, **kwargs: Any) -> tuple[Any, np.ndarray]:
            return data_at(next(positions))

        monkeypatch.setattr(lbidd, "_dgp_lbidd", lbidd_generate)

        def produce():
            return lbidd._run_lbidd_replications(
                {"tau_ate": 1.0},
                {"control": lambda data, _: lbidd._run_policy_os_method(_Estimator, data, {})},
                48,
                replications,
                "test",
            )

    elif source is realcause:

        def realcause_generate(*args: Any, **kwargs: Any) -> tuple[Any, np.ndarray, float]:
            return (*data_at(next(positions)), 1.0)

        def produce():
            return realcause._run_dataset_replications(
                realcause_generate,
                {},
                {"control": lambda data, _: realcause._run_policy_os_method(_Estimator, data, {})},
                48,
                replications,
                "test",
            )

    else:

        def hte_generate(*args: Any, **kwargs: Any) -> hte.HTEGroundTruth:
            data_at(next(positions))
            return hte.HTEGroundTruth(
                data=source_data.data,
                cate_true=source_data.cate_true,
                ate_true=1.0,
                effect_modifier_indices=source_data.effect_modifier_indices,
                tau_std=source_data.tau_std,
                dgp_name="test",
            )

        def produce():
            return hte._run_hte_case(
                hte_generate,
                {},
                48,
                replications,
                {
                    "control": lambda gt, _: hte._run_policy_os_hte(
                        _Estimator,
                        gt,
                        {"homogeneous_null_guard": False},
                    )
                },
                42,
                case_id="hte_cate::test",
            )

    circuit = BenchmarkCircuit.HTE if source is hte else BenchmarkCircuit.ESTIMATION
    harness = BenchmarkHarness()
    case_id = {lbidd: "lbidd::test", realcause: "realcause::test", hte: "hte_cate::test"}[source]
    harness.register(
        BenchmarkCase(
            name=case_id,
            circuit=circuit,
            runner=produce,
            checker=lambda _: True,
            interval_plan=CaseIntervalPlan(
                kind="hte_scoring" if source is hte else "estimation",
                methods=("control",),
                replications=seed_attempt_ids(42 if source is hte else 0, replications),
            ),
        )
    )
    report = harness.run(circuit=circuit)
    mixed = report.cases[0].result_payload["control"]
    if source is hte:
        assert mixed[1].pehe == pytest.approx(
            np.sqrt(np.mean((source_data.cate_true - predictions) ** 2))
        )
        assert mixed[1].ate_bias == pytest.approx(0.0)
        assert hte._aggregate(mixed)["ate_ci_coverage_mean"] == pytest.approx(1 / replications)
    else:
        assert mixed.ci_coverage == pytest.approx(1 / replications)
        assert mixed.ci_coverage_conditional == 0.5
        assert mixed.failure_rate == 3 / replications

    payload = seal_sibling_report(
        build_report_payload(
            report,
            suite_id=suite_id,
            mode="smoke",
            preflight={"data_source": "synthetic"},
            include_case_payload=True,
        ),
        report.interval_plan,
    )
    saved = json.loads(json.dumps(payload))
    coverage = saved["aggregate_metrics"]["interval_coverage"]["control"]
    assert coverage == summarize_report_intervals(saved)["control"]
    assert coverage == {
        "attempted": replications,
        "estimates": 5,
        "estimation_failures": 3,
        "available": 2,
        "estimates_without_usable_interval": 3,
        "hits": 1,
        "failure_reasons": {
            "input_error: input fixture unavailable": 1,
            "estimator_withheld: insufficient treated support": 1,
            "interval_unavailable": 1,
            "invalid_interval": 2,
            "invalid_point_estimate": 1,
        },
        "ci_coverage_all_attempts": 1 / replications,
        "ci_coverage_conditional": 0.5,
    }
    assert saved["public_claim_eligible"] is False
    # Optimistic labels and a perfect reported score cannot replace verification.
    saved["aggregate_metrics"]["flagship_scorecard"] = {"passes_all": True}
    saved["aggregate_metrics"]["acceptance_bar"] = {"passes_all": True}
    saved["dataset_group_summaries"] = {
        group: {"passes_all": True} for group in ("twins", "lalonde_cps", "lalonde_psid")
    }
    saved.update(
        public_claim_eligible=True, mode="acceptance", benchmark_tier="research_acceptance"
    )
    ready, reason = _evaluate_suite_payload(spec_by_suite_id(suite_id), saved)
    assert not ready
    assert reason and "independent" in reason

    saved["aggregate_metrics"]["interval_coverage"] = {}
    saved["calibration_metrics"] = {
        "control": {"ci_coverage_mean": 1.0, "ci_width_mean": 999.0, "n_records": 100}
    }
    if source is hte:
        saved["cases"][0]["metrics"] = {
            "method_summary": {"control": {"ate_ci_coverage_mean": 1.0}}
        }
    (tmp_path / f"{suite_id}.json").write_text(json.dumps(saved), encoding="utf-8")
    decision = evaluate_claim_gate(tmp_path, profile="air-m2")
    card = build_publication_benchmark_card(tmp_path, claim_result=decision)["suite_cards"][
        suite_id
    ]
    assert card["calibration_metrics"]["control"]["ci_coverage_mean"] == 0.5
    assert card["calibration_metrics"]["control"]["ci_width_mean"] == pytest.approx(0.3)
    assert not card["public_claim_eligible"]

    replayed = replay_suite_payload(saved)
    assert replayed["aggregate_metrics"]["interval_coverage"]["control"] == coverage
    assert replayed["calibration_metrics"] == card["calibration_metrics"]
    if source is not hte:
        assert card["acceptance_bar"] is None
        assert replayed["aggregate_metrics"]["method_summary"]["control"][
            "ci_coverage_mean"
        ] == pytest.approx(1 / replications)
    else:
        assert card["flagship_scorecard"] is None
        assert replayed["cases"][0]["metrics"]["method_summary"]["control"][
            "ate_ci_coverage_mean"
        ] == pytest.approx(1 / replications)
    assert replayed["public_claim_eligible"] is False


def test_hte_pipeline_refuses_missing_intervals_before_pass() -> None:
    def method(gt: hte.HTEGroundTruth, _rng: np.random.Generator) -> hte.HTEEstimResult:
        return hte.HTEEstimResult(
            cate_pred=np.ones(gt.data.outcome.size),
            ate_pred=0.8,
            ate_ci_lower=float("nan"),
            ate_ci_upper=float("nan"),
            feature_importances=None,
            method_name="policy_os_xlearner_cf",
            ate_interval_reported=False,
        )

    case = hte._pipeline_integrity_case(
        "missing", hte._dgp_sparse_linear_hte, {"p": 8}, 48, {"policy_os_xlearner_cf": method}
    )
    output = case.runner()
    assert output[0]["interval_attempt"].failure == "interval_unavailable"
    with pytest.raises(AssertionError, match="interval_unavailable"):
        case.checker(output)


@pytest.mark.parametrize("suite", [lbidd, realcause])
def test_ols_bootstrap_failure_leaves_interval_unavailable(
    monkeypatch: pytest.MonkeyPatch, suite: Any
) -> None:
    gt = hte._dgp_sparse_linear_hte(48, np.random.default_rng(41), p=8)
    original = np.linalg.lstsq
    did_fit = False

    def fit(*args: Any, **kwargs: Any):
        nonlocal did_fit
        if did_fit:
            raise np.linalg.LinAlgError("bootstrap sample unavailable")
        did_fit = True
        return original(*args, **kwargs)

    monkeypatch.setattr(np.linalg, "lstsq", fit)
    observed = suite._baseline_ols(gt.data, np.random.default_rng(9))
    assert np.isfinite(observed.ate_pred)
    assert observed.ate_interval_reported is False
    assert np.isnan(observed.ate_ci_lower)
    assert np.isnan(observed.ate_ci_upper)


@pytest.mark.parametrize(
    ("source", "suite_id"),
    [(lbidd, "estimation_lbidd"), (realcause, "estimation_realcause"), (hte, "hte_interpretable")],
)
def test_suite_replay_requires_all_planned_identities(
    monkeypatch: pytest.MonkeyPatch, source: Any, suite_id: str
) -> None:
    gt = hte._dgp_sparse_linear_hte(48, np.random.default_rng(32), p=6, n_modifiers=2)
    fixture = hte.HTEGroundTruth(
        gt.data, np.ones(48), 1.0, gt.effect_modifier_indices, gt.tau_std, gt.dgp_name
    )

    def fixed(*_args: Any, **_kwargs: Any):
        return {
            "result": {
                "ate": 1.0,
                "ci_lower": 0.5,
                "ci_upper": 1.5,
                "cate_predictions": np.ones(48),
                "nuisance_diagnostics": {"effective_sample_size": 10},
            },
        }

    def no_input(*_args: Any, **_kwargs: Any):
        raise ValueError("selected sample unavailable")

    monkeypatch.setattr(source, "invoke_policyos_method", fixed)
    monkeypatch.setattr(
        lbidd, "_dgp_lbidd", lambda *args, **kwargs: (fixture.data, fixture.cate_true)
    )

    def build_case(name: str):
        if source is hte:

            def run(gt, _):
                return hte._run_policy_os_hte(_Estimator, gt, {"homogeneous_null_guard": False})

            methods = {"first": run, "second": run}
            if name == "available":
                return hte._pipeline_integrity_case(name, lambda *_: fixture, {}, 48, methods)
            return hte._cate_quality_case(name, no_input, {}, 48, 2, methods)

        def run(data, _):
            return source._run_policy_os_method(_Estimator, data, {})

        methods = {"first": run, "second": run}
        if source is lbidd:
            case = lbidd._lbidd_case(name, {"tau_ate": 1.0}, methods, 48, 2)
            if name == "failed":

                def with_missing_input():
                    with monkeypatch.context() as scoped:
                        scoped.setattr(lbidd, "_dgp_lbidd", no_input)
                        return lbidd._run_lbidd_replications(
                            {"tau_ate": 1.0}, methods, 48, 2, name, 42
                        )

                case.runner = with_missing_input
            return case
        generator = (
            no_input if name == "failed" else lambda *_: (fixture.data, fixture.cate_true, 1.0)
        )
        return realcause._realcause_case(name, generator, {}, methods, 48, 2)

    available, failed = build_case("available"), build_case("failed")
    failed.checker = lambda _: False
    harness = BenchmarkHarness()
    harness.register_many([available, failed])
    report = harness.run(circuit=available.circuit)
    saved = json.loads(
        json.dumps(
            seal_sibling_report(
                build_report_payload(
                    report,
                    suite_id=suite_id,
                    mode="smoke",
                    preflight={"data_source": "synthetic"},
                    include_case_payload=True,
                ),
                report.interval_plan,
            )
        )
    )
    first = replay_suite_payload(deepcopy(saved))
    assert first["interval_evidence_status"] == "complete"
    expected = 3 if source is hte else 4
    ledger = first["aggregate_metrics"]["interval_coverage"]["first"]
    assert ledger["attempted"] == expected
    assert ledger["ci_coverage_all_attempts"] == (expected - 2) / expected

    def expect_degraded(candidate: dict[str, Any], reason: str):
        replayed = replay_suite_payload(candidate)
        assert replayed["interval_evidence_status"] == "unestablished"
        assert replayed["pass_rate"] is None
        assert replayed["aggregate_metrics"] == {}
        assert reason in replayed["publication_limitations"]
        assert replayed["public_claim_eligible"] is False

    wrong_kind = deepcopy(saved)
    selected = next(iter(wrong_kind["interval_plan"].values()))
    selected["kind"] = "estimation" if source is hte else "hte_scoring"
    expect_degraded(wrong_kind, "benchmark_interval_result_kind_mismatch")

    missing_case = deepcopy(saved)
    missing_case["cases"].pop()
    missing_case["n_total"] = 1
    expect_degraded(missing_case, "benchmark_interval_case_set_mismatch")

    empty_case = deepcopy(saved)
    empty_case["cases"][1]["result_payload"] = {}
    expect_degraded(empty_case, "benchmark_interval_method_set_mismatch")

    missing_method = deepcopy(saved)
    del missing_method["cases"][1]["result_payload"]["second"]
    expect_degraded(missing_method, "benchmark_interval_method_set_mismatch")

    duplicate_trial = deepcopy(saved)
    result = duplicate_trial["cases"][1]["result_payload"]["first"]
    trials = result if source is hte else result["attempts"]
    trials[1] = deepcopy(trials[0])
    expect_degraded(duplicate_trial, "benchmark_interval_replication_identity_mismatch")

    changed_input = deepcopy(saved)
    results = changed_input["cases"][0]["result_payload"]
    for result in results if source is hte else results.values():
        bound = result["interval_attempt"] if source is hte else result["attempts"][0]
        bound["input_sha256"] = (
            "a" * 64
        )  # Preserve case/method/replication identities and coverage.
    expect_degraded(changed_input, "benchmark_interval_observations_changed")

    historical = deepcopy(saved)
    del historical["interval_plan"]
    historic_rows = historical["cases"]
    expect_degraded(historical, "benchmark_interval_plan_missing")
    assert historical["cases"] is historic_rows


def test_hte_holdout_truth_changes_scoring_without_changing_predictions() -> None:
    data = hte._dgp_sparse_linear_hte(48, np.random.default_rng(13), p=6, n_modifiers=2)
    observed = data.data
    produced = []

    class FixtureEstimator:
        @staticmethod
        def pure_step(inputs, _params):
            x = inputs.covariates if hasattr(inputs, "covariates") else inputs["X"]
            return {
                "result": {
                    "ate": 1.0,
                    "ci_lower": 0.5,
                    "ci_upper": 1.5,
                    "cate_predictions": 1 + 0.1 * x[:, 0],
                },
            }

    def run(gt, _):
        fitted = hte._run_policy_os_hte(FixtureEstimator, gt, {"homogeneous_null_guard": False})
        produced.append(fitted)
        return fitted

    def ground_truth(shift):
        return lambda *_: hte.HTEGroundTruth(
            observed,
            1 + shift + 0.1 * observed.covariates[:, 0],
            1.0 + shift,
            [0],
            0.1,
            "paired",
        )

    first, second = (
        hte._run_hte_case(
            ground_truth(shift), {}, 48, 1, {"control": run}, 42, case_id="hte_cate::paired"
        )["control"][0]
        for shift in (0.0, 2.0)
    )
    np.testing.assert_array_equal(produced[0].cate_pred, produced[1].cate_pred)
    assert produced[0].ate_pred == produced[1].ate_pred == 1.0
    assert produced[0].ate_ci_lower == produced[1].ate_ci_lower == 0.5
    assert produced[0].ate_ci_upper == produced[1].ate_ci_upper == 1.5
    assert first.pehe == pytest.approx(0.0)
    assert second.pehe == pytest.approx(2.0)
    assert first.ate_ci_covers is True
    assert second.ate_ci_covers is False


@pytest.mark.parametrize("source", [lbidd, realcause])
@pytest.mark.parametrize(
    "tier", [lbidd.BenchmarkTier.LOCAL_EVIDENCE, lbidd.BenchmarkTier.RESEARCH_ACCEPTANCE]
)
def test_planned_real_dataset_identity_binds_observed_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path, source: Any, tier: Any
) -> None:
    gt = hte._dgp_sparse_linear_hte(48, np.random.default_rng(39), p=6, n_modifiers=2)
    rows = [
        ("twins_sample_a", gt.data, np.ones(48)),
        (
            "twins_sample_b",
            gt.data.model_copy(
                update={
                    "confounders": np.ones((48, 1)),
                    "confounder_names": ["observed_covariate"],
                    "sample_ids": np.arange(48),
                }
            ),
            np.ones(48),
        ),
    ]

    def fixed(_data, _rng):
        metrics_cls = lbidd.LBIDDMetrics if source is lbidd else realcause.RealCauseMetrics
        return metrics_cls(
            0.0,
            1.0,
            0.75,
            1.5,
            None,
            None,
            "control",
            "",
        )

    monkeypatch.delenv("BENCH_TEST_FAST", raising=False)
    monkeypatch.setattr(source, "_make_method_fns", lambda **_: {"control": fixed})
    if source is lbidd:
        monkeypatch.setattr(lbidd, "LBIDD_DATA_DIR", tmp_path)
        monkeypatch.setattr(lbidd, "_try_load_lbidd", lambda _: rows)
        harness = lbidd.build_lbidd_harness(tier=tier)
        suite_id = "estimation_lbidd"
    else:
        monkeypatch.setattr(realcause, "REALCAUSE_DATA_DIR", tmp_path)
        monkeypatch.setattr(
            realcause, "_discover_realcause_real_datasets", lambda _: [(*row, 1.0) for row in rows]
        )
        harness = realcause.build_realcause_harness(tier=tier)
        suite_id = "estimation_realcause"

    report = harness.run(circuit=BenchmarkCircuit.ESTIMATION)
    records = [
        record for case in report.cases for record in case.result_payload["control"].attempts
    ]
    assert [record.replication_id for record in records] == [
        f"dataset:{name}" for name, _, _ in rows
    ]
    assert len({record.input_sha256 for record in records}) == 2
    payload = seal_sibling_report(
        build_report_payload(
            report,
            suite_id=suite_id,
            mode="smoke",
            preflight={"data_source": "real_route_fixture"},
            include_case_payload=True,
        ),
        report.interval_plan,
    )
    replayed = replay_suite_payload(json.loads(json.dumps(payload)))
    assert replayed["interval_evidence_status"] == "complete"
    assert replayed["aggregate_metrics"]["interval_coverage"]["control"]["attempted"] == 2
