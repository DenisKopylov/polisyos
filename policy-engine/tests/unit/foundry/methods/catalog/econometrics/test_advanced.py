from __future__ import annotations

import json
import math
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from polisyos.calibration import load_continuous_evaluation, to_validation_report
from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.catalog.econometrics import _ruptures_worker
from polisyos.foundry.methods.catalog.econometrics.advanced import (
    ChangePointEstimator,
    _build_nonstationary_uncertainty_bundle,
    _detect_group_breaks,
    _summarize_interval_diagnostics,
)
from polisyos.foundry.methods.catalog.econometrics.protocols import (
    VolatilityBreakDetectionMethod,
)
from polisyos.foundry.methods.econometrics import (
    PanelData,
    TimeSeriesData,
    ensure_econometric_methods_registered,
)
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.ir.analytics.forecasting_uncertainty import (
    HorizonDiagnosticState,
    load_forecasting_uncertainty_bundle,
    persist_forecasting_uncertainty_bundle,
)
from polisyos.ir.analytics.uncertainty import NativeValueEstimandBinding


@pytest.fixture(autouse=True)
def _reset_globals():
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()
    yield
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()


def _make_panel_data() -> PanelData:
    rng = np.random.default_rng(11)
    n_entities = 20
    n_periods = 6
    n_obs = n_entities * n_periods
    entity_ids = np.repeat(np.arange(n_entities), n_periods)
    time_ids = np.tile(np.arange(n_periods), n_entities)
    x0 = rng.normal(size=n_obs)
    x1 = rng.normal(size=n_obs)
    x2 = rng.normal(size=n_obs)
    y = (
        1.0
        + 0.7 * x0
        - 0.25 * x1
        + entity_ids.astype(float) * 0.05
        + rng.normal(
            scale=0.2,
            size=n_obs,
        )
    )
    instruments = np.column_stack(
        [
            x2 + rng.normal(scale=0.1, size=n_obs),
            x1 + rng.normal(scale=0.1, size=n_obs),
        ]
    )
    return PanelData(
        dependent=y,
        exog=np.column_stack([x0, x1, x2]),
        entity_ids=entity_ids,
        time_ids=time_ids,
        instrument_ids=instruments,
        feature_names=["x0", "x1", "x2"],
    )


def _make_time_series() -> TimeSeriesData:
    rng = np.random.default_rng(12)
    n_obs = 180
    noise = rng.normal(scale=0.4, size=n_obs)
    signal = np.zeros(n_obs, dtype=float)
    for idx in range(1, n_obs):
        signal[idx] = 0.65 * signal[idx - 1] + noise[idx]
    return TimeSeriesData(
        endog=signal,
        exog=np.column_stack([rng.normal(size=n_obs), rng.normal(size=n_obs)]),
    )


def _make_nonstationary_panel_data() -> PanelData:
    rng = np.random.default_rng(21)
    n_entities = 6
    n_periods = 40
    entity_ids = np.repeat(np.arange(n_entities), n_periods)
    time_ids = np.tile(np.arange(n_periods), n_entities)
    group_labels = ["managed_float"] * 3 + ["clean_float"] * 3

    dependent: list[float] = []
    exog_rows: list[list[float]] = []
    for entity_idx in range(n_entities):
        base_scale = 0.18 if entity_idx < 3 else 0.28
        stress = np.concatenate([np.zeros(20), np.ones(20)])
        reserve_pressure = rng.normal(scale=0.4, size=n_periods)
        shocks = np.concatenate(
            [
                rng.normal(scale=base_scale, size=20),
                rng.normal(scale=base_scale * 1.9, size=20),
            ]
        )
        series = np.zeros(n_periods, dtype=float)
        for t in range(1, n_periods):
            series[t] = 0.25 * series[t - 1] + shocks[t]
        dependent.extend(series.tolist())
        exog_rows.extend(np.column_stack([stress, reserve_pressure]).tolist())

    return PanelData(
        dependent=np.asarray(dependent, dtype=float),
        exog=np.asarray(exog_rows, dtype=float),
        entity_ids=entity_ids,
        time_ids=time_ids,
        feature_names=["stress_window", "reserve_pressure"],
        metadata={"group_labels": group_labels, "target_id": "fx_policy_risk"},
    )


@pytest.mark.parametrize("covered", [95, 0])
def test_interval_summary_persists_actual_pairs_for_fresh_reader(
    covered: int, tmp_path: Path
) -> None:
    outcomes = [float(index) for index in range(100)]
    intervals = [(value - 0.25, value + 0.25) for value in outcomes[:covered]]
    intervals += [(-2.0, -1.0)] * (100 - covered)
    store = FileSystemCAS(tmp_path / "calibration")

    summary = _summarize_interval_diagnostics(
        y_values=outcomes,
        intervals_by_level={0.95: intervals},
        all_levels=(0.95,),
        nominal_coverage=0.95,
        calibration_store=store,
    )
    report = load_continuous_evaluation(FileSystemCAS(store.root), summary["calibration_ref"])
    expected_hits = sum(
        lower <= value <= upper for value, (lower, upper) in zip(outcomes, intervals, strict=True)
    )

    assert expected_hits == covered
    assert summary["empirical_coverage"] == expected_hits / len(outcomes)
    assert report.curves["interval_coverage"][0].mean_observed == expected_hits / len(outcomes)
    assert report.model_dump() == summary["report"].model_dump()
    assert report.to_truthfulness_receipt().runtime_truthfulness_tier == "unverified"
    assert to_validation_report(diagnostics=report).verdict in {"blocked", "fail"}


def test_interval_summary_without_store_preserves_candidate_result() -> None:
    summary = _summarize_interval_diagnostics(
        y_values=[0.0, 1.0],
        intervals_by_level={0.95: [(-0.1, 0.1), (0.8, 1.2)]},
        all_levels=(0.95,),
        nominal_coverage=0.95,
    )

    assert "calibration_ref" not in summary
    assert summary["empirical_coverage"] == 1.0
    assert summary["report"].to_truthfulness_receipt().runtime_truthfulness_tier == "unverified"


def _coverage_summary(
    misses: list[int], coverage: float, sequence_lengths: list[int] | None = None
) -> dict:
    return _summarize_interval_diagnostics(
        y_values=[0.0] * len(misses),
        intervals_by_level={coverage: [(2.0, 3.0) if miss else (-1.0, 1.0) for miss in misses]},
        all_levels=(coverage,),
        nominal_coverage=coverage,
        sequence_lengths=sequence_lengths,
    )


def test_joint_coverage_rejects_when_both_components_do_not_and_fresh_reader_agrees(
    tmp_path: Path,
) -> None:
    misses = [0] * 15 + [
        state for count in ([2] * 5 + [1] * 25) for state in ([1] * count + [0] * 15)
    ]
    n00, n01, n10, n11 = (434, 30, 30, 5)
    nominal = 0.95

    # Oracle uses likelihood products on the audit's exact independently counted populations.
    all_p_hat = 35 / 500
    all_restricted = nominal**465 * (1 - nominal) ** 35
    all_unrestricted = (1 - all_p_hat) ** 465 * all_p_hat**35
    transition_p_hat = 35 / 499
    transition_independent = (1 - transition_p_hat) ** 464 * transition_p_hat**35
    markov_p01, markov_p11 = 30 / 464, 5 / 35
    transition_markov = (
        (1 - markov_p01) ** n00 * markov_p01**n01 * (1 - markov_p11) ** n10 * markov_p11**n11
    )
    transition_restricted = nominal**464 * (1 - nominal) ** 35
    expected_p_uc = math.erfc(math.sqrt(math.log(all_unrestricted / all_restricted)))
    expected_p_ind = math.erfc(math.sqrt(math.log(transition_markov / transition_independent)))
    expected_p_cc = (all_restricted / all_unrestricted) * (
        transition_independent / transition_markov
    )

    summary = _coverage_summary(misses, nominal)
    assert summary["conditional_pvalue"] == pytest.approx(expected_p_cc)
    detail = summary["coverage_likelihood_tests"]
    assert detail["transition_counts"] == {"00": n00, "01": n01, "10": n10, "11": n11}
    assert detail["unconditional"]["pvalue"] == pytest.approx(expected_p_uc)
    assert detail["independence"]["pvalue"] == pytest.approx(expected_p_ind)
    assert detail["unconditional"]["degrees_of_freedom"] == 1
    assert detail["independence"]["degrees_of_freedom"] == 1
    assert detail["conditional"]["degrees_of_freedom"] == 2
    assert detail["conditional_on_first"]["pvalue"] == pytest.approx(
        transition_restricted / transition_markov
    )
    assert detail["conditional_on_first"]["degrees_of_freedom"] == 2
    assert expected_p_cc < 0.05 < min(expected_p_uc, expected_p_ind)

    method_fqn = "econometrics.panel.nonstationary_garch@1.0.0"
    bundle = _build_nonstationary_uncertainty_bundle(
        method_fqn=method_fqn,
        target_id="risk",
        nominal_coverage=nominal,
        empirical_coverage=summary["empirical_coverage"],
        conditional_pvalue=summary["conditional_pvalue"],
        independence_pvalue=summary["independence_pvalue"],
        mean_interval_width=summary["mean_interval_width"],
        wis=summary["wis"],
        sample_count=len(misses),
        point_forecast=0.0,
        sigma_forecast=1.0,
        regime_flags=("blocked_holdout",),
        coverage_likelihood_tests=detail,
        coverage_test_observations=summary["coverage_test_observations"],
        sample_size_assumption="500 ordered synthetic holdout cells",
    )
    store = FileSystemCAS(tmp_path / "cas")
    ref = persist_forecasting_uncertainty_bundle(
        ensure_ir_artifact_store(store), bundle, return_selected_profile=True
    )
    fresh = load_forecasting_uncertainty_bundle(
        ensure_ir_artifact_store(FileSystemCAS(store.root)), ref
    )
    assert fresh.schema_version == "1.1"
    assert fresh.coverage_diagnostic.conditional_coverage_pvalue_by_horizon[1] == pytest.approx(
        expected_p_cc
    )
    assert fresh.horizon_policy.rules[0].diagnostic_state is HorizonDiagnosticState.RED
    assert fresh.metadata["coverage_likelihood_tests"]["conditional"] == detail["conditional"]
    receipt = fresh.to_truthfulness_receipt()
    assert receipt.diagnostics["bundle_gate_eligible"] is False
    assert receipt.runtime_truthfulness_tier.value == "unverified"
    assert receipt.diagnostics["joint_coverage_status_by_horizon"] == {1: "recomputed"}
    assert receipt.diagnostics["conditional_coverage_pvalue_by_horizon"][1] == pytest.approx(
        expected_p_cc
    )

    scope = {
        "query_id": "forecast-risk",
        "estimand_id": "risk",
        "outcome": "risk",
        "population": "ordered synthetic holdout",
        "time_horizon": "1",
        "unit": "percent",
        "scale": "raw",
        "target_role": "predictive",
    }
    estimand = SimpleNamespace(**scope)
    binding = NativeValueEstimandBinding.from_estimand(
        estimand=estimand,
        native_contract_id=fresh.contract_id,
        producer_method_fqn=method_fqn,
        projection_input_content_hash=str(ref.artifact_id),
    )
    envelope = fresh.to_value_uncertainty(estimand=estimand, projection_binding=binding)
    assert envelope is not None
    assert envelope.gate_eligible is False
    assert binding.production_value_eligible is False
    wrong_population = SimpleNamespace(**{**scope, "population": "another population"})
    assert fresh.to_value_uncertainty(estimand=wrong_population, projection_binding=binding) is None

    # An old stored acceptance decision remains readable as history. Its old UC
    # value is not qualified for current joint-statistic or gate projection.
    legacy_payload = bundle.model_dump(mode="python", round_trip=True)
    legacy_payload["schema_version"] = "1.0"
    legacy_payload["metadata"] = {"bundle_scope": "policy_risk_nonstationary_garch"}
    legacy_payload["coverage_diagnostic"]["conditional_coverage_pvalue_by_horizon"] = {
        1: expected_p_uc
    }
    legacy_policy = legacy_payload["horizon_policy"]
    legacy_policy["gate_eligible"] = True
    legacy_policy["rules"][0]["diagnostic_state"] = HorizonDiagnosticState.GREEN
    legacy_policy["rules"][0]["gate_eligible"] = True
    legacy_bundle = type(bundle).model_validate(legacy_payload)
    legacy_ref = persist_forecasting_uncertainty_bundle(
        ensure_ir_artifact_store(store), legacy_bundle, return_selected_profile=True
    )
    historical = load_forecasting_uncertainty_bundle(
        ensure_ir_artifact_store(FileSystemCAS(store.root)), legacy_ref
    )
    assert historical.horizon_policy.rules[0].diagnostic_state is HorizonDiagnosticState.GREEN
    assert historical.coverage_diagnostic.conditional_coverage_pvalue_by_horizon[
        1
    ] == pytest.approx(expected_p_uc)
    historical_receipt = historical.to_truthfulness_receipt()
    assert historical_receipt.diagnostics["joint_coverage_status_by_horizon"] == {
        1: "not_established"
    }
    assert historical_receipt.diagnostics["conditional_coverage_pvalue_by_horizon"] == {1: None}
    assert historical_receipt.diagnostics["bundle_gate_eligible"] is False
    assert "forecast_joint_coverage_not_established" in historical_receipt.degradation_reasons
    legacy_binding = NativeValueEstimandBinding.from_estimand(
        estimand=estimand,
        native_contract_id=historical.contract_id,
        producer_method_fqn=method_fqn,
        projection_input_content_hash=str(legacy_ref.artifact_id),
    )
    historical_envelope = historical.to_value_uncertainty(
        estimand=estimand, projection_binding=legacy_binding
    )
    assert historical_envelope and historical_envelope.gate_eligible is False

    # Relabeling a historic summary or reusing its value with correct raw hits
    # still cannot establish current conditional coverage.
    for metadata in (
        {"coverage_likelihood_tests": detail},
        bundle.metadata,
    ):
        relabeled = historical.model_copy(update={"schema_version": "1.1", "metadata": metadata})
        relabeled_receipt = relabeled.to_truthfulness_receipt()
        assert relabeled_receipt.diagnostics["bundle_gate_eligible"] is False
        assert relabeled_receipt.diagnostics["conditional_coverage_pvalue_by_horizon"] == {1: None}
        with pytest.raises(ValueError, match="forecast_interval_hit_evidence_does_not_reproduce"):
            persist_forecasting_uncertainty_bundle(ensure_ir_artifact_store(store), relabeled)


def test_equal_miss_rates_keep_unconditional_evidence_and_distinguish_clustering() -> None:
    # Both have 25 misses in 500 observations. Only the clustered order rejects.
    even = _coverage_summary(([0] * 19 + [1]) * 25, 0.95)
    clustered = _coverage_summary([0] * 238 + [1] * 25 + [0] * 237, 0.95)
    assert even["coverage_likelihood_tests"]["unconditional"]["pvalue"] == pytest.approx(1.0)
    assert clustered["coverage_likelihood_tests"]["unconditional"]["pvalue"] == pytest.approx(1.0)
    assert clustered["conditional_pvalue"] < 0.05 < even["conditional_pvalue"]
    assert clustered["independence_pvalue"] < 0.05 < even["independence_pvalue"]
    undercoverage = _coverage_summary([0, 1, 0, 0, 1] * 20, 0.95)
    assert undercoverage["conditional_pvalue"] < 0.05


def test_no_transition_is_invented_between_separate_series() -> None:
    result = _coverage_summary([0] * 10 + [1] * 10, 0.5, sequence_lengths=[10, 10])
    detail = result["coverage_likelihood_tests"]
    assert detail["transition_counts"] == {"00": 9, "01": 0, "10": 0, "11": 9}
    assert detail["sequence_count"] == 2
    assert detail["unconditional"]["pvalue"] == pytest.approx(1.0)
    assert result["conditional_pvalue"] < 0.05


@pytest.mark.parametrize("miss", [0, 1])
def test_constant_hit_sequence_only_identifies_unconditional_coverage(miss: int) -> None:
    result = _coverage_summary([miss] * 20, 0.95)
    detail = result["coverage_likelihood_tests"]
    null_probability = 0.05 if miss else 0.95
    assert detail["unconditional"]["pvalue"] == pytest.approx(
        math.erfc(math.sqrt(-20 * math.log(null_probability)))
    )
    assert result["conditional_pvalue"] is None
    assert result["independence_pvalue"] is None
    assert detail["conditional_on_first"] is None
    assert detail["unavailable_reason"] == "insufficient_transition_variation"


def test_fitted_garch_keeps_holdout_transitions_within_each_entity() -> None:
    pytest.importorskip("arch")
    ensure_econometric_methods_registered()
    method = MethodRegistry.get_instance().get("econometrics.panel.nonstationary_garch@1.0.0")
    result = MethodDispatcher.get_instance().dispatch(
        method_class=method,
        signature=method.signature,
        state=_make_nonstationary_panel_data(),
        params={
            "break_detection_method": "none",
            "holdout_periods": 8,
            "run_policy_benchmark": False,
        },
        seed=17,
    )

    bundle = result.output["forecasting_uncertainty_bundle"]
    summary = result.output["result"].nonstationary_volatility
    assert summary is not None
    tests = bundle.metadata["coverage_likelihood_tests"]
    assert tests == summary.coverage.metadata["coverage_likelihood_tests"]
    assert summary.coverage.metadata["coverage_semantics"] == "blocked_holdout"
    assert tests["observation_count"] == 48
    assert tests["sequence_count"] == 6
    assert sum(tests["transition_counts"].values()) == 42
    assert tests["conditional"] is not None
    assert bundle.coverage_diagnostic.conditional_coverage_pvalue_by_horizon[1] == pytest.approx(
        tests["conditional"]["pvalue"]
    )


@pytest.mark.parametrize(
    ("fqn", "params", "required_packages"),
    [
        ("econometrics.regression.quantile_regression@1.0.0", {"quantile": 0.5}, ("statsmodels",)),
        ("econometrics.timeseries.local_projections@1.0.0", {"max_horizon": 3}, ("statsmodels",)),
        ("econometrics.timeseries.garch@1.0.0", {"p": 1, "q": 1}, ("arch",)),
        (
            "econometrics.panel.nonstationary_garch@1.0.0",
            {"p": 1, "q": 1, "max_breaks": 1, "min_segment_length": 12},
            ("arch",),
        ),
        ("econometrics.timeseries.change_point@1.0.0", {"penalty": 4.0}, ()),
    ],
)
def test_advanced_estimators_run(
    fqn: str,
    params: dict[str, float],
    required_packages: tuple[str, ...],
) -> None:
    for package in required_packages:
        pytest.importorskip(package)

    if "change_point" in fqn or "nonstationary_garch" in fqn:
        if "POLISYOS_RUPTURES_WORKER_PYTHON" not in os.environ:
            pytest.skip("requires configured Python 3.12 ruptures worker")
        assert _ruptures_worker.worker_available()

    ensure_econometric_methods_registered()
    registry = MethodRegistry.get_instance()
    dispatcher = MethodDispatcher.get_instance()
    if "quantile_regression" in fqn:
        state = _make_panel_data()
    elif "nonstationary_garch" in fqn:
        state = _make_nonstationary_panel_data()
    else:
        state = _make_time_series()

    method_cls = registry.get(fqn)
    result = dispatcher.dispatch(
        method_class=method_cls,
        signature=method_cls.signature,
        state=state,
        params=params,
        seed=17,
    )

    assert result.output["result"].method_name
    if "change_point" in fqn:
        receipt = result.output["result"].model_info["break_worker"]
        assert receipt["operation"] == "pelt"
        assert receipt["versions"]["ruptures"] == "1.1.10"
        assert receipt["candidate_only"] is True
    if "nonstationary_garch" in fqn:
        receipts = result.output["result"].model_info["break_workers"]
        assert receipts and all(row["operation"] == "binseg" for row in receipts)
        assert result.output["result"].nonstationary_volatility is not None
        assert result.output["forecasting_uncertainty_bundle"] is not None
        assert "policy_risk_benchmark" in result.output["result"].diagnostics
        assert result.output["result"].nonstationary_volatility.coverage is not None
        assert (
            "scenario_benchmarks"
            in result.output["result"].nonstationary_volatility.coverage.metadata
        )


def test_event_study_runs() -> None:
    ensure_econometric_methods_registered()
    registry = MethodRegistry.get_instance()
    dispatcher = MethodDispatcher.get_instance()

    rng = np.random.default_rng(13)
    outcome = np.vstack(
        [np.linspace(1.0, 3.0, 8) + rng.normal(scale=0.1, size=8) for _ in range(8)]
    )
    outcome[4:, 4:] += 0.6
    state = {
        "outcome": outcome,
        "treatment": np.array([0, 0, 0, 0, 1, 1, 1, 1]),
        "time_treatment": 4,
        "treatment_timing": np.array([-1, -1, -1, -1, 4, 4, 4, 4]),
    }

    method_cls = registry.get("econometrics.panel.event_study@1.0.0")
    result = dispatcher.dispatch(
        method_class=method_cls,
        signature=method_cls.signature,
        state=state,
        params={"pre_window": 2, "post_window": 2},
        seed=19,
    )

    assert result.output["result"].method_name == "event_study"
    assert result.output["uncertainty_envelope"] is not None


@pytest.mark.parametrize(
    ("fqn", "params", "required_packages"),
    [
        ("econometrics.diagnostics.hausman_test@1.0.0", {}, ("linearmodels", "scipy")),
        ("econometrics.diagnostics.weak_iv_test@1.0.0", {"n_endogenous": 1}, ("statsmodels",)),
        ("econometrics.diagnostics.sargan_hansen@1.0.0", {"n_endogenous": 1}, ("linearmodels",)),
    ],
)
def test_econometric_diagnostics_run(
    fqn: str,
    params: dict[str, float],
    required_packages: tuple[str, ...],
) -> None:
    for package in required_packages:
        pytest.importorskip(package)

    ensure_econometric_methods_registered()
    registry = MethodRegistry.get_instance()
    dispatcher = MethodDispatcher.get_instance()
    method_cls = registry.get(fqn)
    result = dispatcher.dispatch(
        method_class=method_cls,
        signature=method_cls.signature,
        state=_make_panel_data(),
        params=params,
        seed=23,
    )

    assert result.output["result"].test_name


def test_cointegration_and_forecast_backtest_run() -> None:
    pytest.importorskip("statsmodels")

    ensure_econometric_methods_registered()
    registry = MethodRegistry.get_instance()
    dispatcher = MethodDispatcher.get_instance()
    base = _make_time_series()

    cointegration_cls = registry.get("econometrics.diagnostics.cointegration_test@1.0.0")
    coint_state = TimeSeriesData(
        endog=np.column_stack(
            [
                np.asarray(base.endog, dtype=float),
                np.asarray(base.endog, dtype=float)
                + np.random.default_rng(14).normal(scale=0.1, size=base.n_obs),
            ]
        )
    )
    coint_result = dispatcher.dispatch(
        method_class=cointegration_cls,
        signature=cointegration_cls.signature,
        state=coint_state,
        params={},
        seed=29,
    )
    assert coint_result.output["result"].test_name == "cointegration_test"

    backtest_cls = registry.get("econometrics.diagnostics.forecast_backtest@1.0.0")
    backtest_result = dispatcher.dispatch(
        method_class=backtest_cls,
        signature=backtest_cls.signature,
        state=base,
        params={"holdout": 12},
        seed=31,
    )
    assert backtest_result.output["result"].overall_rmse >= 0.0


def test_selected_break_estimator_does_not_change_algorithm_on_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("POLISYOS_RUPTURES_WORKER_PYTHON", raising=False)
    ensure_econometric_methods_registered()
    method = MethodRegistry.get_instance().get("econometrics.timeseries.change_point@1.0.0")
    with pytest.raises(_ruptures_worker.WorkerUnavailableError):
        method.pure_step(_make_time_series(), {})


def test_both_production_callers_consume_operator_selected_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured = os.environ.get("POLISYOS_RUPTURES_WORKER_PYTHON")
    if not configured:
        pytest.skip("locked Python 3.12 worker environment is not installed")
    executable = Path(configured)
    if not executable.is_absolute() or not executable.is_file():
        pytest.skip("locked Python 3.12 worker environment is not installed")
    profile_setting = json.dumps(
        {
            "schema": "polisyos.ruptures.resource-profile.v2",
            "max_rows": 100_003,
            "rbf_max_rows": 3_200,
            "max_working_set_bytes": 384 * 1024 * 1024,
        }
    )
    monkeypatch.setenv(_ruptures_worker._RESOURCE_PROFILE_ENV, profile_setting)
    operator_profile = _ruptures_worker._selected_operator_resource_profile()
    monkeypatch.setenv("POLISYOS_RESOURCE_RESERVATION_DIR", str(tmp_path / "leases"))
    pelt_receipts: list[dict] = []
    _detect_group_breaks(
        np.exp(np.r_[np.zeros(4), np.ones(4)]),
        method=VolatilityBreakDetectionMethod.PELT_LOG_VARIANCE,
        max_breaks=1,
        min_segment_length=2,
        penalty=1.0,
        receipts=pelt_receipts,
    )
    change_point = ChangePointEstimator.pure_step(
        TimeSeriesData(endog=np.r_[np.zeros(4), np.ones(4)]), {}
    )

    receipts = [pelt_receipts[0], change_point["result"].model_info["break_worker"]]
    assert len(receipts) == 2
    for receipt in receipts:
        assert receipt["operator_resource_profile"] == operator_profile.to_worker_mapping()
        assert receipt["active_max_rows"] == 100_003
        assert receipt["resource_preflight"]["partition_strategy"] == "whole_input_only"
        assert receipt["resource_preflight"]["profile_version"] == (operator_profile.profile_id)
    assert (
        receipts[0]["operator_resource_profile"]["profile_id"]
        == (receipts[1]["operator_resource_profile"]["profile_id"])
    )
