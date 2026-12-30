from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.causal import (
    HTEObservationalData,
    ensure_causal_methods_registered,
)
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    EstimationStatus,
    load_causal_effect_report,
    persist_causal_effect_report,
)
from polisyos.ir.analytics.hte import (
    HTEResult,
    load_hte_result,
    persist_hte_result,
    persist_hte_result_v2,
)
from polisyos.ir.model_layer.canon import CanonViolation

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _reset_globals():
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()
    yield
    MethodRegistry.reset_instance()
    MethodDispatcher.reset_instance()


def _synthetic_hte_data(n: int = 400, seed: int = 42) -> HTEObservationalData:
    rng = np.random.default_rng(seed)
    x = rng.normal(size=(n, 4))
    t = rng.binomial(1, 0.5, size=n)
    tau = 0.5 * x[:, 0] - 0.2 * x[:, 1]
    y = 1.0 + x[:, 2] + tau * t + rng.normal(0.0, 0.4, size=n)
    return HTEObservationalData(outcome=y, treatment=t, covariates=x)


def test_causal_forest_hte_smoke():
    pytest.importorskip("econml")
    ensure_causal_methods_registered()
    method_cls = MethodRegistry.get_instance().get("causal.hte.causal_forest@1.0.0")
    data = _synthetic_hte_data()
    result = MethodDispatcher.get_instance().dispatch(
        method_class=method_cls,
        signature=method_cls.signature,
        state=data,
        params={"n_estimators": 100, "confidence_level": 0.9},
        seed=7,
    )
    report = result.output["report"]
    hte_result = result.output["hte_result"]
    assert report.status == EstimationStatus.SUCCESS
    assert len(hte_result.cate_values) == data.n_obs


def test_policy_tree_smoke():
    pytest.importorskip("econml")
    ensure_causal_methods_registered()
    method_cls = MethodRegistry.get_instance().get("causal.targeting.policy_tree@1.0.0")
    data = _synthetic_hte_data()
    result = MethodDispatcher.get_instance().dispatch(
        method_class=method_cls,
        signature=method_cls.signature,
        state=data,
        params={"budget_fraction": 0.25, "max_depth": 2},
        seed=11,
    )
    report = result.output["report"]
    recommendation = result.output["policy_recommendation"]
    assert report.status == EstimationStatus.SUCCESS
    assert recommendation.n_total_units == data.n_obs


def test_econml_native_and_point_only_reports_survive_selected_artifact_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.scientist.methods.causal.validity import _build_confidence_surface
    from polisyos.scientist.methods.discovery.utility_judge import _score_estimation_quality
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_metrics import (
        _apply_uncertainty_metrics,
    )

    econml_dml = pytest.importorskip("econml.dml")
    ensure_causal_methods_registered()
    method_cls = MethodRegistry.get_instance().get("causal.hte.causal_forest@1.0.0")
    data = _synthetic_hte_data(n=128, seed=812)
    params = {
        "n_estimators": 64,
        "confidence_level": 0.8,
        "feature_importance_method": "tree_based",
    }
    results = []
    for inference_available in (False, True):
        with monkeypatch.context() as context:
            if not inference_available:
                # Remove interval APIs from the installed estimator without changing its fit.
                context.setattr(econml_dml.CausalForestDML, "ate_inference", None)
                context.setattr(econml_dml.CausalForestDML, "effect_interval", None)
            result = MethodDispatcher.get_instance().dispatch(
                method_class=method_cls,
                signature=method_cls.signature,
                state=data,
                params=params,
                seed=623,
            )
        store_path = tmp_path / str(inference_available)
        cas = FileSystemCAS(store_path)
        writer = ensure_ir_artifact_store(cas)
        report_ref = persist_causal_effect_report(
            writer, result.output["report"], return_selected_profile=True
        )
        result_ref = persist_hte_result(writer, result.output["hte_result"])
        for written in (report_ref, result_ref):
            schema = cas.get_manifest(written.artifact_id).artifact_schema
            assert schema is not None and schema.version == "2.0"
        with pytest.raises(CanonViolation, match="ir_owned_artifact_write_override_unregistered"):
            persist_hte_result(writer, result.output["hte_result"], schema_version="1.0")
        with pytest.raises(CanonViolation, match="ir_owned_artifact_write_override_unregistered"):
            persist_causal_effect_report(writer, result.output["report"], schema_version="1.1")
        reader = ensure_ir_artifact_store(FileSystemCAS(store_path))
        results.append(
            (load_causal_effect_report(reader, report_ref), load_hte_result(reader, result_ref))
        )

    (point, point_hte), (native, native_hte) = results
    assert native.status == point.status == EstimationStatus.SUCCESS
    assert point.point_estimate == pytest.approx(native.point_estimate)
    assert point_hte.cate_values == pytest.approx(native_hte.cate_values)
    for observed in (point_hte, native_hte):
        assert observed.subgroup_effects
        assert sum(subgroup.n_units for subgroup in observed.subgroup_effects) == data.n_obs
        for subgroup in observed.subgroup_effects:
            assert subgroup.cate_ci_lower is subgroup.cate_ci_upper is None
            assert subgroup.reported_confidence_interval is subgroup.confidence_level is None
            assert subgroup.fitted_cate_quantiles is not None
            assert subgroup.fitted_cate_quantiles.lower_probability == pytest.approx(0.1)
            assert subgroup.fitted_cate_quantiles.upper_probability == pytest.approx(0.9)
    assert point.confidence_level is point.confidence_interval is None
    assert point_hte.confidence_level is None
    mislabelled = point_hte.model_dump(mode="json")
    mislabelled["schema_version"] = "1.0"
    with pytest.raises(ValueError, match="ate_interval_evidence_requires_hte_result_schema_2_0"):
        HTEResult.model_validate(mislabelled)
    assert point.to_uncertainty_envelope() is None
    with pytest.raises(ValueError, match="hte_native_interval_result_requires_bounds"):
        persist_hte_result_v2(writer, point_hte)
    assert native.ate_interval_evidence == native_hte.ate_interval_evidence
    assert native.ate_interval_evidence is not None
    assert native.ate_interval_evidence.status == "native_interval"
    assert native.confidence_level == 0.8
    assert native.reported_confidence_interval == (native_hte.ate_ci_lower, native_hte.ate_ci_upper)
    envelope = native.to_uncertainty_envelope()
    assert (
        envelope is not None and envelope.confidence_interval == native.reported_confidence_interval
    )
    assert not envelope.gate_eligible

    changed = native.model_dump(mode="json")
    changed["confidence_level"] = 0.95
    with pytest.raises(ValueError, match="ate_interval_projection_does_not_match_native_evidence"):
        CausalEffectReport.model_validate(changed)
    changed["confidence_level"] = 0.8
    changed["metadata"].pop("ate_interval_evidence")
    with pytest.raises(ValueError, match="ate_interval_evidence_requires_causal_report_schema_2_0"):
        CausalEffectReport.model_validate(changed)
    changed["schema_version"] = "1.1"
    historical = CausalEffectReport.model_validate(changed)
    assert historical.confidence_interval == native.confidence_interval
    assert historical.reported_confidence_interval is None
    assert historical.to_uncertainty_envelope() is None
    for report in (point, historical, native):
        surface = _build_confidence_surface(
            report=report, method_fqn=method_cls.signature.fqn, method_params=params
        )
        score, reasons = _score_estimation_quality(report)
        metrics = {"ci_width": 99.0}
        _apply_uncertainty_metrics(
            metrics,
            causal_effect_report=report,
            uncertainty=None,
            governance_report=None,
            source_components=[],
        )
        if report is native:
            assert native.confidence_interval is not None
            assert surface["confidence_interval"] == list(native.confidence_interval)
            assert score > 0.0
            assert (
                metrics["ci_width"] == native.confidence_interval[1] - native.confidence_interval[0]
            )
        else:
            assert surface["confidence_interval"] is None
            assert score == 0.0 and reasons == [
                "estimation_quality:confidence_interval_unavailable"
            ]
            assert "ci_width" not in metrics
