from __future__ import annotations

import os
import sys
from dataclasses import fields
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../../../src"))

from polisyos.core.observability import DeterminismTier
from polisyos.foundry.methods.backends.protocol import (
    MethodResult,
    MethodTiming,
    ReproducibilityInfo,
)
from polisyos.foundry.methods.catalog.causal._common import bootstrap_ci
from polisyos.foundry.methods.catalog.causal.nuisance_layer import OutcomeScaler
from polisyos.foundry.methods.catalog.causal.tmle_core import (
    ATEFitResult,
    ATENuisanceBundle,
    ATENuisanceContract,
    _interval_from_eif,
    fit_aipw_ate,
    fit_tmle_ate,
)
from polisyos.foundry.methods.catalog.causal.treatment_effects import (
    AIPWEstimator,
    CBPSEstimator,
    EntropyBalancingEstimator,
    IPWEstimator,
    PropensityScoreMatchingEstimator,
    TMLEEstimator,
)
from polisyos.foundry.methods.components.consensus import EstimandSpec
from polisyos.foundry.methods.components.value_evidence import (
    MethodValueRefusal,
    project_method_value_evidence,
    resolve_method_value_projection_capabilities,
)
from polisyos.ir.analytics.causal import CausalEffectReport
from polisyos.ir.analytics.uncertainty import NativeValueEstimandBinding


def _make_state(n: int = 180, seed: int = 7) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, 4))
    logit = 0.45 * X[:, 0] - 0.25 * X[:, 1] + 0.15 * X[:, 2]
    propensity = 1.0 / (1.0 + np.exp(-logit))
    treatment = rng.binomial(1, np.clip(propensity, 0.05, 0.95)).astype(float)
    outcome = 1.5 * treatment + 0.4 * X[:, 0] - 0.3 * X[:, 1] ** 2 + 0.2 * X[:, 2] * treatment
    outcome = outcome + rng.normal(scale=0.2, size=n)
    return {"X": X, "treatment": treatment, "outcome": outcome}


def _params() -> dict[str, object]:
    return {
        "random_seed": 19,
        "random_seed_manifest": [19, 101],
        "crossfit_folds": 3,
        "n_repeats": 2,
        "bootstrap_draws": 40,
        "propensity_backend": "lightgbm",
        "outcome_backend": "lightgbm",
        "propensity_backend_candidates": ["lightgbm", "rf"],
        "outcome_backend_candidates": ["lightgbm", "elastic_net"],
        "backend_selection_policy": "causal_risk+overlap",
        "selection_objective": "causal_risk",
        "overlap_diagnostic_policy": "crossfit_ntv_proxy+ess",
        "calibration_mode": "sigmoid",
        "calibration_fraction": 0.2,
        "min_calibration_size": 12,
        "min_effective_sample_size": 60,
        "propensity_clipping": 0.01,
        "propensity_trimming": 0.02,
        "outcome_scaling": "raw+standardized",
        "inference_backend": "bootstrap_eif",
        "ci_mode": "auto",
        "coverage_guard": "ess_aware",
        "overlap_guard": 0.1,
        "weak_overlap_mode": "trimmed_dr",
    }


def test_aipw_declared_defaults_match_nuisance_contract_defaults() -> None:
    expected = ATENuisanceContract.from_params({})
    declared = {
        parameter.name: parameter.default for parameter in AIPWEstimator.signature.parameters
    }

    for contract_field in fields(ATENuisanceContract):
        assert declared[contract_field.name] == getattr(expected, contract_field.name)
    assert declared["confidence_level"] == 0.95


def test_aipw_default_execution_uses_computed_nuisance_defaults() -> None:
    expected = ATENuisanceContract.from_params({})
    result = AIPWEstimator.pure_step(_make_state(n=180), {})["result"]

    assert result["nuisance_contract"] == expected.as_contract_payload()
    assert result["confidence_level"] == next(
        parameter.default
        for parameter in AIPWEstimator.signature.parameters
        if parameter.name == "confidence_level"
    )


def _estimated_zero_nuisance() -> tuple[ATENuisanceBundle, ATEFitResult]:
    raw_propensity = np.array([0.0, 0.0, 1.0, 1.0, 0.4, 0.6], dtype=float)
    contract = ATENuisanceContract(
        propensity_clipping=0.01,
        propensity_trimming=0.05,
        weak_overlap_mode="trimmed_dr",
    )
    nuisance = ATENuisanceBundle(
        propensity=np.clip(raw_propensity, 0.01, 0.99),
        raw_propensity=raw_propensity,
        mu1=np.array([1.0, 1.0, 2.0, 2.0, 1.0, 2.0]),
        mu0=np.array([0.0, 0.0, 1.0, 1.0, 0.0, 1.0]),
        trim_mask=(raw_propensity >= 0.05) & (raw_propensity <= 0.95),
        scaler=OutcomeScaler(mean=0.0, scale=1.0, applied=False),
        contract=contract,
    )
    fit_result = ATEFitResult(
        ate=1.25,
        standard_error=0.1,
        ci_lower=1.05,
        ci_upper=1.45,
        interval_method="wald_eif_regular_iid",
        eif_mean=0.0,
        eif_standard_deviation=0.2,
        eif_values=np.array([-0.2, 0.2]),
        nuisance_bundle=nuisance,
        targeting_summary={"converged": True},
    )
    return nuisance, fit_result


def test_aipw_emits_bootstrap_eif_contract_and_diagnostics():
    state = _make_state()
    result = AIPWEstimator.pure_step(state, _params())
    inner = result["result"]

    assert inner["interval_method"].startswith("bootstrap_eif")
    assert inner["confidence_level"] == 0.95
    assert inner["ci_lower"] <= inner["ate"] <= inner["ci_upper"]
    assert inner["nuisance_contract"]["propensity_backend"] == "lightgbm"
    assert inner["nuisance_contract"]["outcome_backend"] == "lightgbm"
    assert inner["nuisance_contract"]["calibration_mode"] == "sigmoid"
    assert inner["nuisance_contract"]["min_calibration_size"] == 12
    assert inner["nuisance_contract"]["ci_mode"] == "auto"
    assert inner["nuisance_contract"]["selection_objective"] == "causal_risk"
    assert inner["nuisance_contract"]["propensity_backend_candidates"]
    assert inner["nuisance_contract"]["outcome_backend_candidates"]
    assert inner["nuisance_contract"]["weak_overlap_mode"] == "trimmed_dr"
    assert inner["nuisance_config"]["n_repeats"] == 2
    assert "effective_sample_size" in inner["nuisance_diagnostics"]
    assert "overlap_ntv" in inner["nuisance_diagnostics"]
    assert "split_manifest" in inner["nuisance_diagnostics"]
    assert "coverage_guard_triggered" in inner["nuisance_diagnostics"]
    assert len(inner["nuisance_diagnostics"]["split_manifest"]) == 2
    assert inner["selection_manifest"]["selection_objective"] == "causal_risk"
    assert inner["selection_manifest"]["tested_propensity_backends"]
    assert inner["selection_manifest"]["tested_outcome_backends"]


def test_aipw_pure_step_emits_native_causal_report_from_its_result() -> None:
    state = _make_state()
    params = _params()

    output = AIPWEstimator.pure_step(state, params)

    report = output["report"]
    native = output["result"]
    assert isinstance(report, CausalEffectReport)
    assert report.method.value == "aipw"
    assert report.point_estimate == native["ate"]
    assert report.confidence_interval == (native["ci_lower"], native["ci_upper"])
    assert report.sample_size == native["n_obs"]
    assert report.metadata["gate_eligible"] is False


@pytest.mark.parametrize("outcome_bump", (0, 6))
def test_aipw_matches_independent_stratified_oracle_on_primary_rows(
    outcome_bump: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check the AIPW statistic and its target against separate calculations.

    A one-row mutation changes the exact target while leaving the method and
    declared preconditions the same. The known-nuisance AIPW formula and a
    stratified-mean calculation independently establish that target. A second
    hand calculation checks the production result against its fitted nuisance
    predictions; its confidence interval is evaluated separately against the
    finite target. This does not establish scientific identification.
    """
    rows: list[tuple[int, int, int]] = []
    for covariate in (0, 1):
        for treatment in (0, 1):
            for replicate in range(30):
                outcome = 8 + 3 * covariate + treatment * (1 + 2 * covariate)
                if outcome_bump and covariate == 0 and treatment == 1 and replicate == 0:
                    outcome += outcome_bump
                rows.append((covariate, treatment, outcome))

    covariates = np.asarray([row[0] for row in rows], dtype=float)
    treatment = np.asarray([row[1] for row in rows], dtype=float)
    outcome = np.asarray([row[2] for row in rows], dtype=float)
    declared_outcome_support = (0.0, 16.0)
    assert np.all(
        (outcome >= declared_outcome_support[0]) & (outcome <= declared_outcome_support[1])
    )
    cell_means = {
        (arm, covariate): Fraction(
            sum(row[2] for row in rows if row[0] == covariate and row[1] == arm),
            sum(1 for row in rows if row[0] == covariate and row[1] == arm),
        )
        for covariate in (0, 1)
        for arm in (0, 1)
    }
    independent_ate = (
        sum(
            (cell_means[(1, covariate)] - cell_means[(0, covariate)] for covariate in (0, 1)),
            Fraction(),
        )
        / 2
    )

    params = {"estimation_backend": "custom", "direct_model_type": "linear"}
    observed_fit: list[ATENuisanceBundle] = []
    from polisyos.foundry.methods.catalog.causal import treatment_effects

    fit_aipw_ate = treatment_effects.fit_aipw_ate

    def capture_fitted_nuisance(
        X: np.ndarray,
        T: np.ndarray,
        Y: np.ndarray,
        fit_params: dict[str, object] | None = None,
    ) -> tuple[ATEFitResult, ATENuisanceBundle]:
        result, nuisance = fit_aipw_ate(X, T, Y, fit_params)
        observed_fit.append(nuisance)
        return result, nuisance

    monkeypatch.setattr(treatment_effects, "fit_aipw_ate", capture_fitted_nuisance)
    output = AIPWEstimator.pure_step(
        {"X": covariates[:, None], "treatment": treatment, "outcome": outcome},
        params,
    )
    native = output["result"]
    report = output["report"]

    maximum_interval_width = (declared_outcome_support[1] - declared_outcome_support[0]) / 8.0
    expected = float(independent_ate)
    exact_propensity = np.full_like(treatment, 0.5)
    exact_mu0 = 8.0 + 3.0 * covariates
    exact_mu1 = 9.0 + 5.0 * covariates
    exact_aipw_statistic = float(
        np.mean(
            exact_mu1
            - exact_mu0
            + treatment * (outcome - exact_mu1) / exact_propensity
            - (1.0 - treatment) * (outcome - exact_mu0) / (1.0 - exact_propensity)
        )
    )
    assert exact_aipw_statistic == pytest.approx(expected, rel=0.0, abs=1e-12)

    known_nuisance_params = {
        **params,
        "ci_mode": "wald",
        "coverage_guard": "off",
        "weak_overlap_mode": "diagnostic_only",
    }
    known_nuisance = ATENuisanceBundle(
        propensity=exact_propensity,
        mu1=exact_mu1,
        mu0=exact_mu0,
        trim_mask=np.ones_like(treatment, dtype=bool),
        scaler=OutcomeScaler(mean=0.0, scale=1.0, applied=False),
        contract=ATENuisanceContract.from_params(known_nuisance_params),
        raw_propensity=exact_propensity,
    )
    from polisyos.foundry.methods.catalog.causal import tmle_core

    with monkeypatch.context() as known_nuisance_patch:
        known_nuisance_patch.setattr(
            tmle_core,
            "fit_crossfit_nuisance_bundle",
            lambda *_args, **_kwargs: known_nuisance,
        )
        known_nuisance_fit, _ = tmle_core.fit_aipw_ate(
            covariates[:, None], treatment, outcome, known_nuisance_params
        )
    assert known_nuisance_fit.ate == pytest.approx(exact_aipw_statistic, rel=0.0, abs=1e-12)

    (nuisance,) = observed_fit
    fitted_propensity = np.asarray(nuisance.propensity, dtype=float)
    fitted_mu0 = np.asarray(nuisance.mu0, dtype=float)
    fitted_mu1 = np.asarray(nuisance.mu1, dtype=float)
    fitted_aipw_statistic = float(
        np.mean(
            fitted_mu1
            - fitted_mu0
            + treatment * (outcome - fitted_mu1) / fitted_propensity
            - (1.0 - treatment) * (outcome - fitted_mu0) / (1.0 - fitted_propensity)
        )
    )
    assert native["ate"] is not None
    assert native["ate"] == pytest.approx(fitted_aipw_statistic, rel=0.0, abs=1e-12)
    assert report.point_estimate == native["ate"]
    assert report.confidence_interval == (native["ci_lower"], native["ci_upper"])
    lower, upper = report.confidence_interval
    assert lower <= expected <= upper
    assert upper - lower <= maximum_interval_width
    assert native["gate_eligible"] is False
    assert report.metadata["gate_eligible"] is False

    if outcome_bump:
        assert expected == pytest.approx(2.1, rel=0.0, abs=1e-12)
        assert exact_aipw_statistic != pytest.approx(2.0, rel=0.0, abs=1e-12)


def test_raw_zero_support_is_preserved_and_aipw_withholds_point_estimate(monkeypatch) -> None:
    import polisyos.foundry.methods.catalog.causal.treatment_effects as treatment_effects

    nuisance, fit_result = _estimated_zero_nuisance()
    diagnostics = nuisance.diagnostics()
    assert diagnostics["support_status"] == "estimated_zero"
    assert diagnostics["support_status_basis"] == "raw_unclipped_propensity"
    assert diagnostics["raw_propensity_min"] == 0.0
    assert diagnostics["raw_propensity_max"] == 1.0
    assert diagnostics["n_estimated_zero_propensities"] == 4
    assert diagnostics["point_estimate_allowed"] is False

    monkeypatch.setattr(
        treatment_effects,
        "fit_aipw_ate",
        lambda *_args, **_kwargs: (fit_result, nuisance),
    )
    state = {
        "X": np.arange(12, dtype=float).reshape(6, 2),
        "treatment": np.array([0.0, 0.0, 1.0, 1.0, 0.0, 1.0]),
        "outcome": np.array([0.0, 0.2, 1.2, 1.4, 0.1, 1.1]),
    }

    output = AIPWEstimator.pure_step(state, {"confidence_level": 0.95})

    assert output["result"]["status"] == "blocked"
    assert output["result"]["support_status"] == "estimated_zero"
    assert output["result"]["ate"] is None
    assert output["result"]["ci_lower"] is None
    assert output["report"].point_estimate is None


def test_raw_zero_support_is_preserved_and_tmle_withholds_point_estimate(monkeypatch) -> None:
    import polisyos.foundry.methods.catalog.causal.treatment_effects as treatment_effects

    nuisance, fit_result = _estimated_zero_nuisance()
    monkeypatch.setattr(
        treatment_effects,
        "fit_tmle_ate",
        lambda *_args, **_kwargs: (fit_result, nuisance),
    )
    state = {
        "X": np.arange(12, dtype=float).reshape(6, 2),
        "treatment": np.array([0.0, 0.0, 1.0, 1.0, 0.0, 1.0]),
        "outcome": np.array([0.0, 0.2, 1.2, 1.4, 0.1, 1.1]),
    }

    output = TMLEEstimator.pure_step(state, {"inference_profile": "regular_iid"})

    assert output["result"]["status"] == "blocked"
    assert output["result"]["support_status"] == "estimated_zero"
    assert output["result"]["ate"] is None
    assert output["result"]["ci_lower"] is None
    assert output["report"].point_estimate is None


@pytest.mark.parametrize(
    "method",
    (AIPWEstimator, TMLEEstimator, IPWEstimator, PropensityScoreMatchingEstimator),
)
def test_propensity_estimators_declare_typed_positivity_precondition(method) -> None:
    assert len(method.signature.preconditions) == 1
    precondition = method.signature.preconditions[0]
    assert precondition.requirement_id == "causal.positivity"
    assert precondition.version == "1.0.0"
    assert precondition.input_ports == ("X", "treatment")
    assert precondition.evidence_kind == "causal.positivity_diagnostic"
    assert precondition.unknown_disposition == "blocked"
    assert precondition.violated_disposition == "blocked"


def test_psm_caliper_keeps_partial_match_separate_from_all_treated_att() -> None:
    # The known untreated outcome is zero for every row. One treated unit overlaps
    # controls at X=0; four treated units at X=1 have no control within the caliper.
    x = np.concatenate([np.zeros(11), np.ones(4), np.full(1, 2.0)])
    treatment = np.asarray([0.0] * 10 + [1.0] + [1.0] * 4 + [0.0])
    outcome = np.asarray([0.0] * 10 + [1.0] + [-5.25] * 4 + [0.0])
    state = {"X": x[:, None], "treatment": treatment, "outcome": outcome}

    output = PropensityScoreMatchingEstimator.pure_step(state, {"caliper": 0.01})
    result = output["result"]
    all_treated_att = float(np.mean([1.0, -5.25, -5.25, -5.25, -5.25]))

    assert all_treated_att == pytest.approx(-4.0)
    assert result["n_matched"] == 1
    assert result["n_unmatched"] == 4
    assert result["support_status"] == "supported"
    assert result["att"] is None
    assert result["matched_subset_att"] == pytest.approx(1.0)
    assert result["standard_error"] is None
    assert result["ci_lower"] is None
    assert result["ci_upper"] is None
    assert result["matched_subset_standard_error"] is None
    assert result["matched_subset_ci_lower"] is None
    assert result["matched_subset_ci_upper"] is None
    assert result["status"] == "limited"
    assert result["point_estimate_allowed"] is False
    assert "caliper_excluded_treated_units" in result["inference_limitations"]
    assert "insufficient_matched_treated_units_for_inference" in result["inference_limitations"]


def test_psm_one_full_match_withholds_standard_error_and_confidence_interval() -> None:
    state = {
        "X": np.zeros((2, 1), dtype=float),
        "treatment": np.asarray([0.0, 1.0]),
        "outcome": np.asarray([0.0, 2.0]),
    }

    result = PropensityScoreMatchingEstimator.pure_step(state, {})["result"]

    assert result["n_matched"] == 1
    assert result["n_unmatched"] == 0
    assert result["att"] == pytest.approx(2.0)
    assert result["standard_error"] is None
    assert result["ci_lower"] is None
    assert result["ci_upper"] is None
    assert result["status"] == "limited"
    assert result["point_estimate_allowed"] is True
    assert "insufficient_matched_treated_units_for_inference" in result["inference_limitations"]


def test_psm_full_match_preserves_positive_support_att() -> None:
    state = {
        "X": np.asarray([[0.0], [0.0], [0.0], [1.0], [1.0]]),
        "treatment": np.asarray([0.0, 0.0, 1.0, 0.0, 1.0]),
        "outcome": np.asarray([0.0, 0.0, 2.0, 0.0, 2.0]),
    }

    result = PropensityScoreMatchingEstimator.pure_step(state, {})["result"]

    assert result["support_status"] == "supported"
    assert result["n_matched"] == 2
    assert result["n_unmatched"] == 0
    assert result["att"] == pytest.approx(2.0)
    assert result["n_unique_matched_controls"] == 2
    assert result["n_reused_control_matches"] == 0
    assert result["status"] == "candidate"
    assert result["point_estimate_allowed"] is True


def test_psm_full_match_preserves_weak_positive_support_limit() -> None:
    x = np.concatenate([np.zeros(101), np.ones(2)])
    treatment = np.asarray([1.0] + [0.0] * 100 + [0.0, 1.0])
    state = {
        "X": x[:, None],
        "treatment": treatment,
        "outcome": x + (2.0 + 2.0 * x) * treatment,
    }

    result = PropensityScoreMatchingEstimator.pure_step(state, {})["result"]

    assert result["support_status"] == "weak_positive"
    assert result["n_matched"] == int(np.sum(treatment))
    assert result["n_unmatched"] == 0
    assert result["att"] == pytest.approx(3.0)
    assert result["n_unique_matched_controls"] == 2
    assert result["n_reused_control_matches"] == 0
    assert result["standard_error"] is not None
    assert result["ci_lower"] is not None
    assert result["ci_upper"] is not None
    assert result["status"] == "limited"
    assert result["point_estimate_allowed"] is True
    assert "weak_positive_overlap" in result["inference_limitations"]


def test_psm_reused_control_with_distinct_control_withholds_full_match_inference() -> None:
    state = {
        "X": np.asarray([[0.0], [0.0], [0.0], [1.0], [1.0]]),
        "treatment": np.asarray([0.0, 1.0, 1.0, 0.0, 1.0]),
        "outcome": np.asarray([0.0, 1.0, 3.0, 10.0, 12.0]),
    }

    result = PropensityScoreMatchingEstimator.pure_step(state, {})["result"]

    assert result["n_matched"] == 3
    assert result["n_unmatched"] == 0
    assert result["att"] == pytest.approx(2.0)
    assert result["standard_error"] is None
    assert result["ci_lower"] is None
    assert result["ci_upper"] is None
    assert result["n_unique_matched_controls"] == 2
    assert result["n_reused_control_matches"] == 1
    assert result["reused_control_indices"] == [0]
    assert result["status"] == "limited"
    assert result["point_estimate_allowed"] is True
    assert "matched_control_reuse" in result["inference_limitations"]


def test_psm_reused_control_with_distinct_control_withholds_subset_interval() -> None:
    state = {
        "X": np.asarray([[0.0], [0.0], [0.0], [1.0], [1.0], [2.0], [3.0], [3.0], [3.0]]),
        "treatment": np.asarray([0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0, 0.0, 0.0]),
        "outcome": np.asarray([0.0, 1.0, 3.0, 10.0, 12.0, 50.0, 0.0, 0.0, 0.0]),
    }

    result = PropensityScoreMatchingEstimator.pure_step(state, {"caliper": 0.01})["result"]

    assert result["n_matched"] == 3
    assert result["n_unmatched"] == 1
    assert result["att"] is None
    assert result["matched_subset_att"] == pytest.approx(2.0)
    assert result["matched_subset_standard_error"] is None
    assert result["matched_subset_ci_lower"] is None
    assert result["matched_subset_ci_upper"] is None
    assert result["n_unique_matched_controls"] == 2
    assert result["n_reused_control_matches"] == 1
    assert result["reused_control_indices"] == [0]
    assert result["status"] == "limited"
    assert result["point_estimate_allowed"] is False
    assert "caliper_excluded_treated_units" in result["inference_limitations"]
    assert "matched_control_reuse" in result["inference_limitations"]


@pytest.mark.parametrize("method", [AIPWEstimator, TMLEEstimator])
def test_native_causal_report_slot_resolves_its_owner_capability(method) -> None:
    capabilities = resolve_method_value_projection_capabilities(
        method_cls=method,
        method_signature=method.signature,
    )

    assert len(capabilities) == 1
    capability = capabilities[0]
    assert capability.output_slot == "report"
    assert capability.contract_id == "ir.causal_effect_report.v1"
    assert capability.owner_module == "polisyos.ir.analytics.causal"
    assert capability.owner_qualname == "CausalEffectReport"


@pytest.mark.parametrize("method", [AIPWEstimator, TMLEEstimator])
def test_native_causal_candidate_projection_stays_non_gating_for_generic_evidence(method) -> None:
    rng = np.random.default_rng(73)
    n = 240
    covariate = rng.normal(size=n)
    treatment = rng.binomial(1, 0.5, size=n).astype(float)
    outcome = rng.binomial(
        1,
        np.clip(0.25 + 0.05 * np.sign(covariate) + 0.30 * treatment, 0.05, 0.95),
    ).astype(float)
    state = {
        "X": covariate[:, None],
        "treatment": treatment,
        "outcome": outcome,
    }
    params = {
        "propensity_backend": "logistic",
        "outcome_backend": "linear",
        "calibration_mode": "none",
        "outcome_scaling": "raw",
        "crossfit_folds": 3,
        "n_repeats": 1,
        "random_seed": 18,
        "ci_mode": "wald",
        "inference_profile": "regular_iid",
        "coverage_guard": "off",
        "max_parallel_folds": 0,
    }
    estimand = EstimandSpec(
        query_id="synthetic-native-causal-report",
        estimand_id="ATE",
        outcome="outcome",
        treatment_or_exposure="treatment",
        covariates_or_conditioning=("covariate",),
        adjustment_set=("covariate",),
        population="synthetic_probe",
        unit="binary",
        target_role="causal",
    )

    output = method.pure_step(state, params)
    report = output["report"]
    binding = NativeValueEstimandBinding.from_estimand(
        estimand=estimand,
        native_contract_id=CausalEffectReport.contract_id,
        producer_method_fqn=method.signature.fqn,
        projection_input_content_hash="sha256:" + "a" * 64,
    )
    direct_projection = report.to_value_uncertainty(
        estimand=estimand,
        projection_binding=binding,
    )
    method_result = MethodResult(
        output=output,
        slot_outputs=output,
        timing=MethodTiming(wall_time_ms=1.0),
        reproducibility=ReproducibilityInfo(
            backend=method.signature.backend,
            determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
            seed=18,
        ),
    )

    refusal = project_method_value_evidence(
        method_signature=method.signature,
        method_result=method_result,
        estimand=estimand,
        selected_output_slot="report",
        projection_binding=binding,
    )

    assert isinstance(report, CausalEffectReport)
    assert report.status.value == "success"
    assert direct_projection is not None and direct_projection.gate_eligible is False
    assert isinstance(refusal, MethodValueRefusal)
    assert refusal.reason_code == "method_uncertainty_not_gate_eligible"


def test_aipw_nondefault_confidence_request_is_limited_at_native_fixed_level() -> None:
    state = _make_state()
    params = {**_params(), "confidence_level": 0.8}

    native = AIPWEstimator.pure_step(state, params)["result"]

    assert native["confidence_level"] == 0.95
    assert native["status"] == "limited"
    assert "unsupported_confidence_level_request" in native["inference_limitations"]
    report = AIPWEstimator.report_from_result(data=state, params=params, result=native)
    assert report.status.value == "assumption_failed"
    assert report.point_estimate is None
    assert report.confidence_interval is None

    for malformed_level in (None, "0.95", True, float("nan")):
        malformed_report = AIPWEstimator.report_from_result(
            data=state,
            params={"confidence_level": malformed_level},
            result={**native, "status": "candidate", "inference_limitations": []},
        )
        assert malformed_report.status.value == "assumption_failed"
        assert malformed_report.point_estimate is None
        assert malformed_report.confidence_interval is None
        assert "confidence_level_not_established" in malformed_report.status_reason


def test_tmle_targets_deterministically_and_reports_targeting_summary():
    state = _make_state()
    params = _params()

    first = TMLEEstimator.pure_step(state, params)
    second = TMLEEstimator.pure_step(state, params)
    inner = first["result"]

    assert inner["interval_method"] == "wald_eif_regular_iid"
    assert inner["ci_lower"] <= inner["ate"] <= inner["ci_upper"]
    assert inner["targeting_summary"]["n_iterations"] >= 1
    assert len(inner["targeting_summary"]["history"]) >= 1
    assert np.isfinite(inner["targeting_summary"]["history"][0]["epsilon"])
    assert first["result"]["ate"] == second["result"]["ate"]
    assert first["result"]["ci_lower"] == second["result"]["ci_lower"]
    assert first["result"]["ci_upper"] == second["result"]["ci_upper"]


def test_tmle_helper_and_aipw_helper_share_stable_contract():
    state = _make_state()
    params = _params()

    aipw_result, aipw_bundle = fit_aipw_ate(
        state["X"], state["treatment"], state["outcome"], params
    )
    tmle_result, tmle_bundle = fit_tmle_ate(
        state["X"], state["treatment"], state["outcome"], params
    )

    assert aipw_result.interval_method.startswith("bootstrap_eif")
    assert tmle_result.interval_method == "wald_eif_regular_iid"
    assert aipw_bundle.contract.random_seed_manifest == (19, 101)
    assert tmle_bundle.contract.random_seed_manifest == (19, 101)
    assert aipw_bundle.diagnostics()["calibration_modes"]
    assert tmle_bundle.diagnostics()["propensity_backends"]
    assert aipw_bundle.contract.selection_objective == "causal_risk"
    assert tmle_bundle.contract.selection_objective == "causal_risk"
    assert aipw_bundle.contract.propensity_backend_candidates
    assert tmle_bundle.contract.outcome_backend_candidates
    assert aipw_bundle is not tmle_bundle
    np.testing.assert_array_equal(aipw_bundle.propensity, tmle_bundle.propensity)


def test_aipw_does_not_delegate_to_dml_when_econml_backend_is_requested():
    state = _make_state()
    params = {**_params(), "estimation_backend": "econml_direct"}

    with patch(
        "polisyos.foundry.methods.catalog.causal.dml.DoubleMachineLearning.pure_step",
        side_effect=AssertionError("AIPWEstimator should not delegate to DML"),
    ):
        result = AIPWEstimator.pure_step(state, params)

    assert np.isfinite(result["result"]["ate"])
    assert result["result"]["interval_method"].startswith("bootstrap_eif")


def test_overlap_ntv_triggers_coverage_guard_interval_inflation() -> None:
    contract = ATENuisanceContract(
        min_effective_sample_size=24.0,
        ci_mode="auto",
        coverage_guard="ess_aware",
        overlap_guard=0.1,
    )
    scaler = SimpleNamespace(mean=0.0, scale=1.0, applied=False)
    eif_values = np.linspace(-0.25, 0.25, 200)
    low_overlap = ATENuisanceBundle(
        propensity=np.full(200, 0.5, dtype=float),
        mu1=np.ones(200, dtype=float),
        mu0=np.zeros(200, dtype=float),
        trim_mask=np.ones(200, dtype=bool),
        scaler=scaler,
        contract=contract,
    )
    high_overlap_skew = ATENuisanceBundle(
        propensity=np.concatenate([np.full(100, 0.9), np.full(100, 0.1)]).astype(float),
        mu1=np.ones(200, dtype=float),
        mu0=np.zeros(200, dtype=float),
        trim_mask=np.ones(200, dtype=bool),
        scaler=scaler,
        contract=contract,
    )

    low_diag = low_overlap.diagnostics()
    high_diag = high_overlap_skew.diagnostics()
    assert low_diag["coverage_guard_triggered"] is False
    assert high_diag["coverage_guard_triggered"] is True
    assert high_diag["overlap_ntv"] > high_diag["overlap_ntv_guard_threshold"]

    _, _, low_ci_lo, low_ci_hi, low_method = _interval_from_eif(
        2.0,
        eif_values,
        contract,
        seed_offset=0,
        nuisance=low_overlap,
    )
    _, _, high_ci_lo, high_ci_hi, high_method = _interval_from_eif(
        2.0,
        eif_values,
        contract,
        seed_offset=1,
        nuisance=high_overlap_skew,
    )

    assert low_method == "bootstrap_eif"
    assert high_method.endswith("+coverage_guard")
    assert (high_ci_hi - high_ci_lo) > (low_ci_hi - low_ci_lo)


def test_ipw_uses_hajek_interval_and_weight_diagnostics() -> None:
    state = _make_state()
    result = IPWEstimator.pure_step(state, {"trimming": 0.02})
    inner = result["result"]

    assert inner["interval_method"] == "hajek_influence"
    assert inner["ci_lower"] <= inner["ate"] <= inner["ci_upper"]
    assert inner["effective_sample_size_treated"] > 0
    assert inner["effective_sample_size_control"] > 0
    assert inner["n_clipped_propensities"] >= 0


def test_bootstrap_ci_ignores_non_finite_draws() -> None:
    lower, upper = bootstrap_ci(np.array([np.nan, 1.0, 2.0, np.inf]), confidence_level=0.9)

    assert lower == pytest.approx(1.05)
    assert upper == pytest.approx(1.95)


def test_aipw_report_projection_preserves_native_interval_and_candidate_limit() -> None:
    state = {
        "outcome": np.asarray([0.0, 2.0, 1.0, 4.0]),
        "treatment": np.asarray([0.0, 1.0, 0.0, 1.0]),
        "X": np.asarray([[0.0], [1.0], [2.0], [3.0]]),
    }
    native = {
        "ate": 1.5,
        "standard_error": 0.25,
        "ci_lower": 1.01,
        "ci_upper": 1.99,
        "interval_method": "wald_eif",
        "confidence_level": 0.95,
        "status": "candidate",
        "inference_profile": "regular_iid",
        "inference_limitations": [],
    }

    report = AIPWEstimator.report_from_result(data=state, params={}, result=native)

    assert report.method.value == "aipw"
    assert report.status.value == "success"
    assert report.confidence_level == 0.95
    assert report.point_estimate == native["ate"]
    assert report.confidence_interval == (native["ci_lower"], native["ci_upper"])
    assert report.metadata["gate_eligible"] is False
    assert report.metadata["inference_profile"] == "regular_iid"
    assert report.metadata["inference_limitations"] == []
    assert report.metadata["assumption_basis"] == "consumer_asserted"
    assert report.metadata["interval_method"] == native["interval_method"]

    wrong_level = AIPWEstimator.report_from_result(
        data=state, params={}, result={**native, "confidence_level": 0.9}
    )
    assert wrong_level.status.value == "assumption_failed"
    assert wrong_level.point_estimate is None
    assert wrong_level.confidence_interval is None
    assert "confidence_level_not_established" in wrong_level.status_reason


def test_aipw_report_projection_keeps_unsupported_profile_point_free() -> None:
    state = {
        "outcome": np.asarray([0.0, 2.0, 1.0, 4.0]),
        "treatment": np.asarray([0.0, 1.0, 0.0, 1.0]),
        "X": np.asarray([[0.0], [1.0], [2.0], [3.0]]),
    }
    native = {
        "ate": 1.5,
        "standard_error": 0.25,
        "ci_lower": 1.01,
        "ci_upper": 1.99,
        "interval_method": "wald_eif",
        "confidence_level": 0.95,
        "status": "candidate",
        "inference_profile": "unverified_rows",
        "inference_limitations": ["unsupported_inference_profile"],
    }

    report = AIPWEstimator.report_from_result(data=state, params={}, result=native)

    assert report.status.value == "assumption_failed"
    assert report.point_estimate is None
    assert report.confidence_interval is None
    assert report.metadata["gate_eligible"] is False

    unsupported_interval = AIPWEstimator.report_from_result(
        data=state,
        params={},
        result={
            **native,
            "inference_profile": "regular_iid",
            "inference_limitations": [],
            "interval_method": "unavailable_eif",
        },
    )
    assert unsupported_interval.status.value == "assumption_failed"
    assert unsupported_interval.point_estimate is None
    assert unsupported_interval.confidence_interval is None


@pytest.mark.parametrize("method", [CBPSEstimator, EntropyBalancingEstimator])
def test_balance_estimates_match_the_dense_reference_without_quadratic_storage(
    method, monkeypatch
) -> None:
    state = {
        "X": np.asarray([[-1.0], [0.0], [1.0], [-1.0], [0.0], [0.5]]),
        "treatment": np.asarray([0.0, 0.0, 0.0, 1.0, 1.0, 1.0]),
        "outcome": np.asarray([1.0, 3.0, 7.0, 9.0, 2.0, 4.0]),
    }

    def dense_product(design, weights):
        return design.T @ np.diag(weights) @ design

    with patch(
        "polisyos.foundry.methods.catalog.causal.treatment_effects._weighted_gram",
        side_effect=dense_product,
    ) as dense:
        expected = method.pure_step(state, {})["result"]
        assert dense.called

    def reject_diagonal(*args, **kwargs):
        pytest.fail("dense observation diagonal")

    monkeypatch.setattr(np, "diag", reject_diagonal)
    actual = method.pure_step(state, {})["result"]
    assert actual == pytest.approx(expected, abs=1e-10)
