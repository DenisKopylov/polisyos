from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.forecasting.uncertainty import build_residual_conformal_bundle
from polisyos.ir.analytics.forecasting_uncertainty import (
    HorizonDiagnosticState,
    load_forecasting_uncertainty_bundle,
    persist_forecasting_uncertainty_bundle,
)
from polisyos.ir.artifacts import get_json_artifact, put_json_artifact
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import ArtifactRefModel, ForecastingUncertaintyBundleRef


def _method_or_skip(registry, fqn):
    return registry.get(fqn)


@pytest.mark.parametrize(
    ("calibration_count", "raw_origin_count", "expected_rank", "expected_bound", "attainable"),
    [
        (8, 13, 9, 8 / 9, False),
        (99, 149, 99, 99 / 100, True),
    ],
)
def test_conformal_bundle_reports_finite_sample_rank_and_temporal_holdout(
    calibration_count: int,
    raw_origin_count: int,
    expected_rank: int,
    expected_bound: float,
    attainable: bool,
) -> None:
    history = np.asarray([index % 2 for index in range(4 + raw_origin_count)], dtype=float)
    bundle = build_residual_conformal_bundle(
        method_fqn="forecasting.univariate.exponential_smoothing@1.0.0",
        target_id="finite-sample-rank",
        history=history,
        point_forecast=np.zeros(1),
        forecast_fn=lambda _train, horizon: np.zeros(horizon),
        nominal_coverage=0.99,
    )

    interval = bundle.prediction_interval[0]
    rank = interval.diagnostics
    split = bundle.metadata["temporal_holdout_by_horizon"]["1"]
    assert rank["calibration_count"] == calibration_count
    assert rank["calibration_required_rank"] == expected_rank
    assert rank["calibration_used_rank"] == min(expected_rank, calibration_count)
    assert rank["finite_sample_coverage_bound"] == pytest.approx(expected_bound)
    assert rank["calibration_rank_attainable"] is attainable
    assert rank["holdout_used_for_selection"] is False
    assert split["calibration_count"] == calibration_count
    assert split["holdout_count"] == raw_origin_count - calibration_count
    assert max(split["calibration_origin_ends"]) < min(split["holdout_origin_ends"])
    assert bundle.coverage_diagnostic.sample_count_by_horizon[1] == split["holdout_count"]
    assert bundle.horizon_policy.gate_eligible is False
    assert bundle.horizon_policy.rules[0].gate_eligible is False
    assert "future coverage not established" in (bundle.horizon_policy.rules[0].note or "")
    assert bundle.interval_semantics.value == (
        "conformalized_prediction_interval" if attainable else "heuristic_range"
    )
    assert bundle.metadata["independent_history_count"] == 1
    assert bundle.metadata["horizons_within_history_independent"] is False


def test_residual_bundle_replays_with_explicit_generation_time() -> None:
    history = np.asarray([1.0, 1.2, 1.7, 1.6, 2.1, 2.5, 2.3], dtype=float)
    generated_at = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    kwargs = {
        "method_fqn": "forecasting.univariate.exponential_smoothing@1.0.0",
        "target_id": "replay-time",
        "history": history,
        "point_forecast": np.asarray([2.7, 2.9], dtype=float),
        "forecast_fn": lambda train, horizon: np.full(horizon, float(train[-1])),
        "generated_at": generated_at,
    }

    first = build_residual_conformal_bundle(**kwargs)
    replay = build_residual_conformal_bundle(**kwargs)

    assert first.generated_at == generated_at
    assert first.model_dump(mode="json") == replay.model_dump(mode="json")


def test_residual_bundle_rejects_naive_generation_time() -> None:
    with pytest.raises(ValueError, match="generated_at must include a timezone"):
        build_residual_conformal_bundle(
            method_fqn="forecasting.univariate.exponential_smoothing@1.0.0",
            target_id="naive-time",
            history=np.asarray([1.0, 1.2, 1.5, 1.9], dtype=float),
            point_forecast=np.asarray([2.0], dtype=float),
            forecast_fn=lambda train, horizon: np.full(horizon, float(train[-1])),
            generated_at=datetime(2026, 12, 24, 10, 0),
        )


def test_temporal_holdout_changes_diagnostics_without_reselecting_interval() -> None:
    history = np.zeros(40, dtype=float)
    shifted_future = history.copy()
    shifted_future[28:] = 1.0

    def build(values: np.ndarray):
        return build_residual_conformal_bundle(
            method_fqn="forecasting.univariate.exponential_smoothing@1.0.0",
            target_id="temporal-holdout",
            history=values,
            point_forecast=np.zeros(1),
            forecast_fn=lambda _train, horizon: np.zeros(horizon),
            nominal_coverage=0.90,
        )

    stable = build(history)
    shifted = build(shifted_future)
    stable_interval = stable.prediction_interval[0]
    shifted_interval = shifted.prediction_interval[0]
    assert stable_interval.lower == shifted_interval.lower
    assert stable_interval.upper == shifted_interval.upper
    assert (
        stable_interval.diagnostics["calibration_count"]
        == (shifted_interval.diagnostics["calibration_count"])
    )
    assert stable.coverage_diagnostic.empirical_coverage_by_horizon[1] == 1.0
    assert shifted.coverage_diagnostic.empirical_coverage_by_horizon[1] == 0.0
    assert stable_interval.diagnostics["holdout_used_for_selection"] is False
    assert shifted_interval.diagnostics["holdout_used_for_selection"] is False


def test_exponential_smoothing_limits_short_history_bundle(isolated_registry, tmp_path) -> None:
    method = _method_or_skip(
        isolated_registry, "forecasting.univariate.exponential_smoothing@1.0.0"
    )
    store = FileSystemCAS(tmp_path / "cas")
    result = method.pure_step(
        {
            "series": np.array([10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0, 19.0]),
            "target_id": "metric",
        },
        {"horizon": 3, "alpha": 0.4, "beta": 0.2, "artifact_store": store},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    assert bundle.interval_semantics.value == "heuristic_range"
    assert bundle.calibration_method.value == "conformal"
    assert bundle.target_id == "metric"
    assert len(bundle.prediction_interval) == 3
    assert bundle.horizon_policy.gate_eligible is False
    assert bundle.prediction_interval[0].diagnostics["calibration_rank_attainable"] is False
    assert bundle.prediction_interval[0].diagnostics["holdout_count"] >= 1
    assert bundle.coverage_diagnostic.pit_summary_ref is not None
    pit_payload = get_json_artifact(
        _ensure_ir_artifact_store(store), bundle.coverage_diagnostic.pit_summary_ref.artifact_id
    )
    assert pit_payload["target_id"] == "metric"
    receipt = bundle.to_truthfulness_receipt()
    assert receipt.truthfulness_scope == "predictive_calibration"
    assert receipt.runtime_truthfulness_tier in {"approximate_calibrated", "unverified"}


def test_rolling_hit_sidecar_persists_joint_statistic_and_its_exact_hit_sequence(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    history = np.asarray([0.0] * 360 + [2.0] * 8 + [0.0] * 136)
    bundle = build_residual_conformal_bundle(
        method_fqn="forecasting.univariate.exponential_smoothing@1.0.0",
        target_id="coverage",
        history=history,
        point_forecast=np.zeros(1),
        forecast_fn=lambda _train, horizon: np.zeros(horizon),
        nominal_coverage=0.95,
        artifact_store=store,
    )
    bundle_ref = persist_forecasting_uncertainty_bundle(
        _ensure_ir_artifact_store(store), bundle, return_selected_profile=True
    )
    fresh_store = FileSystemCAS(store.root)
    fresh_reader = _ensure_ir_artifact_store(fresh_store)
    fresh_bundle = load_forecasting_uncertainty_bundle(fresh_reader, bundle_ref)
    pit_ref = fresh_bundle.coverage_diagnostic.pit_summary_ref
    assert pit_ref is not None
    pit = get_json_artifact(fresh_reader, pit_ref)
    manifest = fresh_store.get_manifest(str(pit_ref.artifact_id))
    assert manifest.artifact_schema.version == "1.1"
    split = fresh_bundle.metadata["temporal_holdout_by_horizon"]["1"]
    assert len(pit["hit_sequences_by_horizon"]["1"]) == split["holdout_count"]
    assert 0 in pit["hit_sequences_by_horizon"]["1"]
    tests = pit["coverage_likelihood_tests_by_horizon"]["1"]
    assert tests["transition_counts"] == {"00": 157, "01": 1, "10": 1, "11": 7}
    assert tests["unconditional"]["pvalue"] > 0.05
    assert tests["conditional"]["pvalue"] < 0.05
    assert tests == fresh_bundle.metadata["coverage_likelihood_tests_by_horizon"]["1"]
    assert fresh_bundle.coverage_diagnostic.conditional_coverage_pvalue_by_horizon[1] == (
        pytest.approx(tests["conditional"]["pvalue"], abs=1e-12)
    )
    assert fresh_bundle.horizon_policy.rules[0].diagnostic_state is HorizonDiagnosticState.RED
    assert fresh_bundle.to_truthfulness_receipt().truthfulness_scope.value == "marginal_coverage"


def test_rolling_marginal_intervals_do_not_supply_a_multivariate_joint_nominal_rate() -> None:
    bundle = build_residual_conformal_bundle(
        method_fqn="forecasting.univariate.exponential_smoothing@1.0.0",
        target_id="coverage",
        history=np.arange(40.0).reshape(20, 2),
        point_forecast=np.zeros((1, 2)),
        forecast_fn=lambda _train, horizon: np.zeros((horizon, 2)),
        nominal_coverage=0.95,
    )
    assert bundle.coverage_diagnostic.empirical_coverage_by_horizon[1] is not None
    assert bundle.coverage_diagnostic.conditional_coverage_pvalue_by_horizon[1] is None
    assert bundle.coverage_diagnostic.independence_pvalue_by_horizon[1] is None
    detail = bundle.metadata["coverage_likelihood_tests_by_horizon"]["1"]
    assert detail["unavailable_reason"] == "joint_nominal_coverage_not_established"
    assert detail["unconditional"] is None


@pytest.mark.parametrize(
    "mutation", ["legacy_sidecar", "peer_hits", "peer_uc", "foreign_horizon", "wrong_wire"]
)
def test_fresh_forecast_reader_refuses_wrong_hit_basis(tmp_path, mutation: str) -> None:
    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path / "cas"))
    history = np.asarray([0.0] * 360 + [2.0] * 8 + [0.0] * 136)
    bundle = build_residual_conformal_bundle(
        method_fqn="forecasting.univariate.exponential_smoothing@1.0.0",
        target_id="coverage",
        history=history,
        point_forecast=np.zeros(1),
        forecast_fn=lambda _train, horizon: np.zeros(horizon),
        nominal_coverage=0.95,
        artifact_store=store,
    )
    pit_ref = bundle.coverage_diagnostic.pit_summary_ref
    assert pit_ref is not None
    sidecar = get_json_artifact(store, pit_ref)
    assert isinstance(sidecar, dict)
    if mutation == "peer_hits":
        altered = sidecar["hit_sequences_by_horizon"]["1"]
        # Move a miss within the *held-out* sequence. Preserve both marginal counts.
        miss, hit = altered.index(0), altered.index(1)
        before = list(altered)
        altered[miss], altered[hit] = altered[hit], altered[miss]
        assert before != altered and sorted(before) == sorted(altered)
    if mutation == "peer_uc":
        uc = sidecar["coverage_likelihood_tests_by_horizon"]["1"]["unconditional"]
        sidecar["conditional_coverage_pvalue_by_horizon"]["1"] = uc["pvalue"]
    if mutation == "foreign_horizon":
        for key in ("hit_sequences_by_horizon", "coverage_likelihood_tests_by_horizon"):
            sidecar[key]["2"] = sidecar[key]["1"]
    peer = ArtifactRefModel.from_selected_write(
        put_json_artifact(
            store,
            sidecar,
            kind="ir.forecasting_pit_summary",
            schema_name="ir.forecasting_pit_summary",
            schema_version="1.0" if mutation == "legacy_sidecar" else "1.1",
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    raw_bundle = bundle.model_dump(mode="json", round_trip=True)
    raw_bundle["coverage_diagnostic"]["pit_summary_ref"] = peer.model_dump(mode="json")
    bad = ForecastingUncertaintyBundleRef.from_selected_write(
        put_json_artifact(
            store,
            raw_bundle,
            kind="ir.forecasting_uncertainty_bundle",
            schema_name="ir.forecasting_uncertainty_bundle",
            schema_version="1.0" if mutation == "wrong_wire" else "1.1",
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    )
    expected = {
        "wrong_wire": "ir_owned_artifact_representation_unreadable",
        "foreign_horizon": "forecast_interval_hit_sidecar_missing_evidence",
    }.get(mutation, "forecast_interval_hit_sidecar_.*_mismatch")
    fresh_store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path / "cas"))
    with pytest.raises(ValueError, match=expected):
        load_forecasting_uncertainty_bundle(fresh_store, bad)


def test_exponential_smoothing_rejects_parameters_below_effective_floor(
    isolated_registry,
) -> None:
    method = _method_or_skip(
        isolated_registry, "forecasting.univariate.exponential_smoothing@1.0.0"
    )
    state = {"series": np.array([10.0, 11.0, 12.0, 13.0, 14.0, 15.0])}

    with pytest.raises(ValueError, match="alpha.*1e-06"):
        method.pure_step(state, {"horizon": 2, "alpha": 1e-7, "beta": 0.2})


def test_ensemble_bundle_is_heuristic_when_only_member_paths_are_available(
    isolated_registry,
) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.ensemble.simple_average@1.0.0")
    result = method.pure_step(
        {"forecast_matrix": np.array([[1.0, 2.0, 3.0], [1.5, 2.5, 3.5], [0.5, 1.5, 2.5]])},
        {},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    assert bundle.interval_semantics.value == "heuristic_range"
    assert bundle.horizon_policy.gate_eligible is False
    assert bundle.coverage_diagnostic.recommended_fallback.value == "conformal"
    receipt = bundle.to_truthfulness_receipt()
    assert receipt.runtime_truthfulness_tier == "unverified"
    assert receipt.truthfulness_scope == "predictive_calibration"


def test_stl_bundle_marks_attached_output_only(isolated_registry) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.decomposition.stl@1.0.0")
    result = method.pure_step(
        {"series": np.array([7.0] * 16)},
        {"period": 4},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    assert bundle.prediction_interval == ()
    assert "attached_output_only" in bundle.coverage_diagnostic.regime_flags
    assert bundle.horizon_policy.gate_eligible is False


def test_prophet_bundle_persists_predictive_refs_when_artifact_store_is_available(
    isolated_registry,
    tmp_path,
) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.advanced.prophet@1.0.0")
    store = FileSystemCAS(tmp_path / "cas")

    result = method.pure_step(
        {
            "series": np.array(
                [10.0, 10.5, 11.0, 11.8, 12.1, 12.6, 13.4, 13.8, 14.2, 14.9, 15.3, 15.7]
            )
        },
        {
            "horizon": 4,
            "period": 4,
            "artifact_store": store,
            "predictive_draws": 8,
            "random_seed": 11,
        },
    )

    bundle = result["forecasting_uncertainty_bundle"]
    assert bundle.posterior_predictive_ref is not None
    assert bundle.posterior_predictive_ref.kind == "ir.forecasting_posterior_predictive"
    assert bundle.coverage_diagnostic.pit_summary_ref is not None
    assert bundle.horizon_policy.gate_eligible is False
    assert bundle.prediction_interval[0].diagnostics["calibration_rank_attainable"] is False
    assert bundle.to_truthfulness_receipt().truthfulness_scope.value == "predictive_calibration"


def test_ensemble_bundle_can_attach_member_path_ref(isolated_registry, tmp_path) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.ensemble.simple_average@1.0.0")
    store = FileSystemCAS(tmp_path / "cas")

    result = method.pure_step(
        {"forecast_matrix": np.array([[1.0, 2.0, 3.0], [1.5, 2.5, 3.5], [0.5, 1.5, 2.5]])},
        {"artifact_store": store},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    assert bundle.posterior_predictive_ref is not None
    assert bundle.coverage_diagnostic.sample_count_by_horizon[1] == 3
    assert bundle.coverage_diagnostic.mean_interval_width_by_horizon[2] == 1.0


def test_bottom_up_bundle_uses_coherent_bootstrap_when_sample_paths_are_provided(
    isolated_registry,
) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.reconciliation.bottom_up@1.0.0")
    bottom_forecasts = np.array([[10.0, 11.0, 12.0], [5.0, 5.5, 6.0]])
    bottom_sample_paths = np.array(
        [
            [[9.8, 10.7, 11.6], [4.9, 5.3, 5.9]],
            [[10.1, 11.2, 12.1], [5.1, 5.6, 6.1]],
            [[10.3, 11.1, 12.4], [5.2, 5.7, 6.3]],
        ]
    )

    result = method.pure_step(
        {
            "bottom_forecasts": bottom_forecasts,
            "aggregation_matrix": np.array([[1.0, 1.0], [1.0, 0.0], [0.0, 1.0]]),
            "bottom_sample_paths": bottom_sample_paths,
        },
        {},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    assert bundle.calibration_method.value == "coherent_bootstrap"
    assert bundle.interval_semantics.value == "prediction_interval"
    assert bundle.coverage_diagnostic.sample_count_by_horizon[1] == 3
    assert bundle.reconciliation_certificate.status.value == "fallback"
    assert bundle.reconciliation_certificate.coherent_paths is True
    assert "aggregation_gap_by_horizon" in bundle.reconciliation_certificate.diagnostics


def test_bottom_up_bundle_certifies_reconciled_conformal_when_calibration_bank_is_provided(
    isolated_registry,
) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.reconciliation.bottom_up@1.0.0")
    aggregation_matrix = np.array([[1.0, 1.0], [1.0, 0.0], [0.0, 1.0]])
    bottom_forecasts = np.array([[10.0, 11.0], [5.0, 5.5]])
    calibration_bottom_forecasts = np.repeat(bottom_forecasts[None, :, :], 9, axis=0)
    calibration_actuals = np.einsum(
        "ij,pjk->pik",
        aggregation_matrix,
        calibration_bottom_forecasts,
        optimize=True,
    )

    result = method.pure_step(
        {
            "bottom_forecasts": bottom_forecasts,
            "aggregation_matrix": aggregation_matrix,
            "calibration_bottom_forecasts": calibration_bottom_forecasts,
            "calibration_actuals": calibration_actuals,
        },
        {"min_reconciliation_calibration_count": 5},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    assert bundle.schema_version == "2.0"
    assert bundle.calibration_method.value == "conformal_after_reconciliation"
    assert bundle.interval_semantics.value == "conformalized_prediction_interval"
    assert bundle.reconciliation_certificate.status.value == "certified"
    assert bundle.reconciliation_certificate.coverage_scope == "per_series_marginal"
    assert (
        bundle.reconciliation_certificate.diagnostics["max_point_aggregation_error_by_horizon"][1]
        == 0.0
    )
    receipt = bundle.to_truthfulness_receipt()
    assert receipt.runtime_truthfulness_tier.value == "approximate_calibrated"
    assert receipt.truthfulness_scope.value == "marginal_coverage"


def test_bottom_up_fallback_reports_unreconciled_interval_aggregation_gap(
    isolated_registry,
) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.reconciliation.bottom_up@1.0.0")
    aggregation_matrix = np.array([[1.0, 1.0], [1.0, 0.0], [0.0, 1.0]])

    result = method.pure_step(
        {
            "bottom_forecasts": np.array([[10.0], [5.0]]),
            "aggregation_matrix": aggregation_matrix,
            "unreconciled_interval_lower": np.array([[20.0], [9.0], [5.0]]),
            "unreconciled_interval_upper": np.array([[21.0], [10.0], [6.0]]),
        },
        {},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    diagnostics = bundle.reconciliation_certificate.diagnostics

    assert bundle.schema_version == "2.0"
    assert bundle.horizon_policy.gate_eligible is False
    assert bundle.reconciliation_certificate.status.value == "fallback"
    assert diagnostics["aggregation_gap_by_horizon"][1] == pytest.approx(4.0)
    assert diagnostics["fallback_interval_source"] == "unreconciled_per_series_intervals"
    assert diagnostics["base_interval_point_containment_adjustment_by_horizon"][1] > 0.0
    assert "intervals_not_reconciled" in bundle.coverage_diagnostic.regime_flags


def test_bottom_up_certified_bundle_records_tightening_and_coherent_path_fan_chart(
    isolated_registry,
) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.reconciliation.bottom_up@1.0.0")
    aggregation_matrix = np.array([[1.0, 1.0], [1.0, 0.0], [0.0, 1.0]])
    bottom_forecasts = np.array([[10.0, 11.0], [5.0, 5.5]])
    calibration_bottom_forecasts = np.repeat(bottom_forecasts[None, :, :], 9, axis=0)
    calibration_actuals = np.einsum(
        "ij,pjk->pik",
        aggregation_matrix,
        calibration_bottom_forecasts,
        optimize=True,
    )
    calibration_unreconciled = calibration_actuals + 1.0
    bottom_sample_paths = np.array(
        [
            [[9.5, 10.6], [4.8, 5.1]],
            [[10.0, 11.0], [5.0, 5.5]],
            [[10.5, 11.4], [5.2, 5.9]],
        ]
    )

    result = method.pure_step(
        {
            "bottom_forecasts": bottom_forecasts,
            "aggregation_matrix": aggregation_matrix,
            "bottom_sample_paths": bottom_sample_paths,
            "calibration_bottom_forecasts": calibration_bottom_forecasts,
            "calibration_actuals": calibration_actuals,
            "calibration_unreconciled_forecasts": calibration_unreconciled,
        },
        {"min_reconciliation_calibration_count": 5},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    diagnostics = bundle.reconciliation_certificate.diagnostics

    assert bundle.reconciliation_certificate.status.value == "certified"
    assert bundle.reconciliation_certificate.coherent_paths is True
    assert diagnostics["fan_chart_source"] == "coherent_sample_paths"
    assert diagnostics["width_reduction_vs_unreconciled_by_horizon"][1] > 0.0
    assert (
        diagnostics["unreconciled_mean_interval_width_by_horizon"][1]
        > diagnostics["mean_interval_width_by_horizon"][1]
    )


@pytest.mark.parametrize(("count", "attainable"), [(6, False), (40, True)])
def test_general_linear_reconciliation_certifies_constraint_projection(
    isolated_registry,
    count: int,
    attainable: bool,
) -> None:
    method = _method_or_skip(
        isolated_registry,
        "forecasting.reconciliation.general_linear_projection@1.0.0",
    )
    constraints = np.array([[1.0, -1.0, -1.0]])
    base_forecasts = np.array([[20.0, 21.0], [8.0, 9.0], [5.0, 5.5]])
    projection = (
        np.eye(3) - constraints.T @ np.linalg.pinv(constraints @ constraints.T) @ constraints
    )
    calibration_base = np.repeat(base_forecasts[None, :, :], count, axis=0)
    calibration_actuals = np.einsum(
        "ij,pjk->pik",
        projection,
        calibration_base,
        optimize=True,
    )

    result = method.pure_step(
        {
            "base_forecasts": base_forecasts,
            "constraint_matrix": constraints,
            "constraints_kind": "grouped",
            "calibration_base_forecasts": calibration_base,
            "calibration_actuals": calibration_actuals,
        },
        {"min_reconciliation_calibration_count": 5},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    reconciled = np.asarray(result["result"]["reconciled_forecasts"], dtype=float)
    diagnostics = bundle.reconciliation_certificate.diagnostics

    assert np.max(np.abs(constraints @ reconciled)) < 1e-9
    assert bundle.schema_version == "2.0"
    certificate = bundle.reconciliation_certificate
    assert certificate.preconditions["minimum_calibration_count"] is True
    assert certificate.preconditions["finite_sample_rank_attainable"] is attainable
    assert certificate.status.value == ("certified" if attainable else "fallback")
    assert certificate.coverage_scope == ("per_series_marginal" if attainable else "uncertified")
    assert bundle.reconciliation_certificate.method.value == "general_linear_projection"
    assert bundle.reconciliation_certificate.constraints_kind == "grouped"
    assert diagnostics["max_point_constraint_error_by_horizon"][1] < 1e-9


def test_guarded_neural_red_zone_routes_to_baseline_source(
    isolated_registry,
    tmp_path,
) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.hybrid.guarded_neural@1.0.0")
    store = FileSystemCAS(tmp_path / "selection-cas")
    t = np.arange(48, dtype=float)
    series = 10.0 + 0.2 * t + 2.0 * np.sin((2.0 * np.pi * t) / 12.0)

    result = method.pure_step(
        {"series": series},
        {
            "horizon": 4,
            "period": 12,
            "neural_family": "nbeats",
            "artifact_store": store,
        },
    )

    bundle = result["forecasting_uncertainty_bundle"]
    selection = bundle.metadata["method_selection"]
    assert bundle.method_fqn == "forecasting.hybrid.guarded_neural@1.0.0"
    assert bundle.source_method == result["result"]["baseline_method"]
    assert result["result"]["source_method"] == result["result"]["baseline_method"]
    assert selection["trust_region_state"] == "red"
    assert selection["shadow_only"] is True
    assert selection["selection_reason"] == "prefit_trust_region_backoff"
    assert selection["neural_backend_status"] == "available"
    assert selection["decision_thresholds"]["red_min_obs"] == 60
    assert selection["selection_artifact_ref"]["kind"] == "ir.forecasting_method_selection"
    assert "neural_outside_trust_region" in bundle.coverage_diagnostic.regime_flags
    assert "shadow_only_neural" in bundle.coverage_diagnostic.regime_flags
    assert result["result"]["shadow_forecast"] is not None


def test_guarded_neural_amber_zone_keeps_nbeats_in_shadow(isolated_registry) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.hybrid.guarded_neural@1.0.0")
    t = np.arange(72, dtype=float)
    series = 20.0 + 0.1 * t + 1.5 * np.sin((2.0 * np.pi * t) / 12.0)

    result = method.pure_step(
        {"series": series},
        {"horizon": 5, "period": 12, "neural_family": "nbeats"},
    )

    bundle = result["forecasting_uncertainty_bundle"]
    selection = bundle.metadata["method_selection"]
    assert selection["trust_region_state"] == "amber"
    assert selection["shadow_only"] is True
    assert selection["neural_method"] == "forecasting.neural.nbeats_like_challenger@1.0.0"
    assert result["result"]["source_method"] == result["result"]["baseline_method"]
    assert result["result"]["shadow_forecast"] is not None
    assert "shadow_only_neural" in bundle.coverage_diagnostic.regime_flags
    assert "neural_outside_trust_region" not in bundle.coverage_diagnostic.regime_flags


def test_guarded_neural_records_global_family_backoff(isolated_registry) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.hybrid.guarded_neural@1.0.0")
    t = np.arange(120, dtype=float)
    series = 30.0 + 0.08 * t + 1.2 * np.sin((2.0 * np.pi * t) / 12.0)

    result = method.pure_step(
        {"series": series},
        {
            "horizon": 4,
            "period": 12,
            "neural_family": "deepar",
            "related_series_count": 3,
        },
    )

    bundle = result["forecasting_uncertainty_bundle"]
    selection = bundle.metadata["method_selection"]
    assert selection["trust_region_state"] == "red"
    assert selection["neural_method"] == "forecasting.neural.deepar_challenger@1.0.0"
    assert selection["neural_backend_status"] == "adapter_not_configured"
    assert "forecasting.neural.deepar_challenger@1.0.0" in selection["candidate_methods"]
    assert "global_pool_insufficient" in selection["trust_region_reasons"]
    assert "global_pool_insufficient" in bundle.coverage_diagnostic.regime_flags
    assert "neural_backend_unavailable" in bundle.coverage_diagnostic.regime_flags
    assert result["result"]["shadow_forecast"] is None


def test_guarded_neural_green_zone_can_emit_guarded_ensemble(isolated_registry) -> None:
    method = _method_or_skip(isolated_registry, "forecasting.hybrid.guarded_neural@1.0.0")
    t = np.arange(120, dtype=float)
    series = 10.0 + 0.2 * t + 2.0 * np.sin((2.0 * np.pi * t) / 12.0)

    result = method.pure_step(
        {"series": series},
        {
            "horizon": 6,
            "period": 12,
            "neural_family": "nbeats",
            "minimum_point_improvement": -1.0,
            "coverage_gap_tolerance": 1.0,
        },
    )

    bundle = result["forecasting_uncertainty_bundle"]
    selection = bundle.metadata["method_selection"]
    assert result["result"]["source_method"] == "forecasting.hybrid.guarded_ensemble@1.0.0"
    assert bundle.source_method == "forecasting.hybrid.guarded_ensemble@1.0.0"
    assert selection["trust_region_state"] == "green"
    assert selection["shadow_only"] is False
    assert selection["selection_reason"] == "guarded_ensemble_serving"
    assert selection["guarded_weights_by_horizon"]["1"] > 0.0
    assert "final_uq" in selection["validation_metrics"]
    assert bundle.interval_semantics.value == "conformalized_prediction_interval"
