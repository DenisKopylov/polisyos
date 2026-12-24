from __future__ import annotations

import numpy as np

from polisyos.core.observability import DeterminismTier
from polisyos.foundry.methods.backends.protocol import (
    MethodResult,
    MethodTiming,
    ReproducibilityInfo,
)
from polisyos.foundry.methods.catalog.causal.cross_fit import CrossFitOrchestrator
from polisyos.foundry.methods.catalog.causal.treatment_effects import AIPWEstimator
from polisyos.foundry.methods.components.consensus import EstimandSpec
from polisyos.foundry.methods.components.value_evidence import (
    MethodValueRefusal,
    project_method_value_evidence,
)
from polisyos.ir.analytics.causal import CausalEffectReport, EstimationStatus
from polisyos.ir.analytics.uncertainty import NativeValueEstimandBinding


def _low_overlap_state() -> dict[str, np.ndarray]:
    covariate = np.linspace(-10.0, 10.0, 120)
    treatment = (covariate > 0.0).astype(float)
    outcome = 0.5 * treatment + 0.1 * covariate
    return {
        "X": covariate[:, None],
        "treatment": treatment,
        "outcome": outcome,
    }


def _low_overlap_params() -> dict[str, object]:
    return {
        "propensity_backend": "logistic",
        "propensity_backend_candidates": ["logistic"],
        "outcome_backend": "linear",
        "outcome_backend_candidates": ["linear"],
        "calibration_mode": "none",
        "outcome_scaling": "raw",
        "crossfit_folds": 3,
        "n_repeats": 1,
        "random_seed": 19,
        "random_seed_manifest": [19],
        "propensity_clipping": 0.01,
        "propensity_trimming": 0.02,
        "inference_backend": "bootstrap_eif",
        "bootstrap_draws": 20,
        "ci_mode": "auto",
        "coverage_guard": "off",
        "weak_overlap_mode": "diagnostic_only",
        "max_parallel_folds": 0,
    }


def _estimand() -> EstimandSpec:
    return EstimandSpec(
        query_id="synthetic-aipw-overlap-probe",
        estimand_id="ATE",
        outcome="outcome",
        treatment_or_exposure="treatment",
        covariates_or_conditioning=("x",),
        adjustment_set=("x",),
        population="synthetic_low_overlap",
        unit="unitless",
        target_role="estimate",
    )


def _method_result(output: dict[str, object], method: type[object]) -> MethodResult:
    signature = method.signature
    return MethodResult(
        output=output,
        slot_outputs=output,
        timing=MethodTiming(wall_time_ms=1.0),
        reproducibility=ReproducibilityInfo(
            backend=signature.backend,
            determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
            seed=19,
        ),
    )


def test_aipw_overlap_limit_blocks_the_real_value_projection_consumer() -> None:
    output = AIPWEstimator.pure_step(_low_overlap_state(), _low_overlap_params())
    native = output["result"]
    report = output["report"]

    assert native["support_status"] in {"weak_positive", "estimated_zero", "unknown"}
    assert native["status"] in {"limited", "blocked"}
    assert native["gate_eligible"] is False
    assert native["inference_limitations"]
    assert isinstance(report, CausalEffectReport)
    assert report.status is EstimationStatus.ASSUMPTION_FAILED
    assert report.point_estimate is None
    assert report.confidence_interval is None
    assert report.status_reason

    estimand = _estimand()
    binding = NativeValueEstimandBinding.from_estimand(
        estimand=estimand,
        native_contract_id=CausalEffectReport.contract_id,
        producer_method_fqn=AIPWEstimator.signature.fqn,
        projection_input_content_hash="sha256:" + "a" * 64,
    )
    refusal = project_method_value_evidence(
        method_signature=AIPWEstimator.signature,
        method_result=_method_result(output, AIPWEstimator),
        estimand=estimand,
        selected_output_slot="report",
        projection_binding=binding,
    )

    assert isinstance(refusal, MethodValueRefusal)
    assert refusal.reason_code == "method_estimand_binding_mismatch"


def test_cross_fit_numeric_result_has_no_native_readiness_contract() -> None:
    output = CrossFitOrchestrator.pure_step(
        _low_overlap_state(),
        {
            "n_folds": 3,
            "seed": 19,
            "inner_method_fqn": AIPWEstimator.signature.fqn,
        },
    )
    result = output["result"]
    assert result["n_folds"] == 3
    assert np.isfinite(result["ate"])
    assert "gate_eligible" not in result

    refusal = project_method_value_evidence(
        method_signature=CrossFitOrchestrator.signature,
        method_result=_method_result(output, CrossFitOrchestrator),
        estimand=_estimand(),
        selected_output_slot="result",
    )
    assert isinstance(refusal, MethodValueRefusal)
    assert refusal.reason_code == "method_output_contract_unresolved"
