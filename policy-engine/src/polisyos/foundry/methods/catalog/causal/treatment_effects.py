"""Estimate binary-treatment effects with weighting, matching, and doubly robust estimators."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields
from typing import Any, ClassVar

import numpy as np

from polisyos.core.contracts import MethodPreconditionSpec
from polisyos.core.observability import DeterminismTier
from polisyos.foundry.methods.base import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodSignature,
    ParameterEffectOnTarget,
    ParameterSpec,
    SlotSpec,
    SlotType,
    Unit,
    foundry_method,
)
from polisyos.foundry.methods.catalog.causal._observed_overlap import (
    SUPPORT_STRATA_PARAMETER,
    measure_observed_treatment_support,
)
from polisyos.foundry.methods.catalog.causal.nuisance_layer import (
    classify_propensity_support,
)
from polisyos.foundry.methods.catalog.causal.protocols import HTEObservationalData
from polisyos.foundry.methods.catalog.causal.tmle_core import (
    ATENuisanceContract,
    fit_aipw_ate,
    fit_tmle_ate,
    result_payload,
)
from polisyos.ir.analytics import (
    CausalEffectReport,
    CausalMethod,
    EstimationStatus,
)
from polisyos.ir.analytics.observed_treatment_support import ObservedTreatmentSupport


def _result_slot() -> frozenset[SlotSpec]:
    return frozenset({SlotSpec("result", SlotType.SCALAR, Unit("result", "json"))})


def _causal_report_slot() -> SlotSpec:
    return SlotSpec.for_output_contract(
        "report",
        SlotType.SCALAR,
        Unit("report", "json"),
        output_contract=CausalEffectReport,
    )


def _treatment_slots() -> frozenset[SlotSpec]:
    return frozenset(
        {
            SlotSpec(
                "X", SlotType.MATRIX, Unit("covariate", "value"), shape=("n_obs", "n_features")
            ),
            SlotSpec("treatment", SlotType.VECTOR, Unit("treatment", "binary"), shape=("n_obs",)),
            SlotSpec("outcome", SlotType.VECTOR, Unit("outcome", "value"), shape=("n_obs",)),
        }
    )


_AIPW_FIXED_CONFIDENCE_LEVEL = 0.95
_TARGET_DEFINING_ATE_PARAMETERS = frozenset(
    {"propensity_clipping", "propensity_trimming", "weak_overlap_mode"}
)
_POSITIVITY_PRECONDITION = MethodPreconditionSpec(
    requirement_id="causal.positivity",
    version="1.0.0",
    input_ports=("X", "treatment"),
    checker_fqn="causal.diagnostics.positivity_check@1.0.0",
    evidence_kind="causal.positivity_diagnostic",
    unknown_disposition="blocked",
    violated_disposition="blocked",
)


def _parameter_effect_on_ate_target(name: str) -> ParameterEffectOnTarget:
    """Return the declared target effect for an ATE nuisance parameter."""
    return (
        ParameterEffectOnTarget.TARGET_DEFINING
        if name in _TARGET_DEFINING_ATE_PARAMETERS
        else ParameterEffectOnTarget.EXECUTION_ONLY
    )


def _is_supported_aipw_confidence_level(value: object) -> bool:
    """Return whether a value names AIPW's current native 95% interval."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        normalized = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return bool(np.isfinite(normalized)) and normalized == _AIPW_FIXED_CONFIDENCE_LEVEL


def _weighted_gram(design: np.ndarray, weights: np.ndarray) -> np.ndarray:
    """Accumulate the weighted cross-product without a dense observation diagonal."""
    return design.T @ (weights[:, None] * design)


def _aipw_sample(
    state: HTEObservationalData | Mapping[str, Any],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Materialize the same arrays for fitting and report replay."""
    if isinstance(state, HTEObservationalData):
        x = np.asarray(state.covariates, dtype=float)
        if state.confounders is not None:
            x = np.column_stack((x, np.asarray(state.confounders, dtype=float)))
        treatment = np.asarray(state.treatment, dtype=float)
        outcome = np.asarray(state.outcome, dtype=float)
    else:
        x = np.asarray(state["X"], dtype=float)
        treatment = np.asarray(state["treatment"], dtype=float)
        outcome = np.asarray(state["outcome"], dtype=float)
    if outcome.ndim != 1 or treatment.shape != outcome.shape:
        raise ValueError("AIPW requires aligned outcome and treatment vectors")
    return x, treatment, outcome


def _logistic_propensity(X: np.ndarray, t: np.ndarray, max_iter: int = 50) -> np.ndarray:
    """Fit logistic regression for propensity scores."""
    n, k = X.shape
    X_aug = np.column_stack([np.ones(n), X])
    beta = np.zeros(X_aug.shape[1])
    for _ in range(max_iter):
        eta = np.clip(X_aug @ beta, -20, 20)
        p = 1.0 / (1.0 + np.exp(-eta))
        W = p * (1 - p)
        W = np.maximum(W, 1e-12)
        grad = X_aug.T @ (t - p)
        H = _weighted_gram(X_aug, W)
        try:
            delta = np.linalg.solve(H, grad)
        except np.linalg.LinAlgError:
            # A redundant feature still leaves identifiable fitted odds.
            root_weight = np.sqrt(W)
            delta = np.linalg.lstsq(
                root_weight[:, None] * X_aug, (t - p) / root_weight, rcond=None
            )[0]
        beta += delta
        if np.max(np.abs(delta)) < 1e-8:
            break
    eta = X_aug @ beta
    probabilities = np.empty_like(eta, dtype=float)
    positive = eta >= 0.0
    probabilities[positive] = 1.0 / (1.0 + np.exp(-eta[positive]))
    exp_eta = np.exp(eta[~positive])
    probabilities[~positive] = exp_eta / (1.0 + exp_eta)
    return probabilities


@foundry_method(
    namespace="causal.treatment_effects",
    version="1.0.0",
    tags={"causal", "treatment-effects", "aipw", "doubly-robust"},
)
class AIPWEstimator:
    """Estimate ATE with augmented IPW under consistent nuisance fits.

    The current native interval is fixed at 95%; other requested levels are limited.
    """

    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.LIBRARY_DETERMINISTIC
    runtime_stack: ClassVar[tuple[str, ...]] = ("numpy",)

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="aipw",
        namespace="",
        version="0.0.0",
        input_slots=_treatment_slots(),
        output_slots=_result_slot() | frozenset({_causal_report_slot()}),
        parameters=(
            SUPPORT_STRATA_PARAMETER,
            ParameterSpec(
                name="estimation_backend",
                default="custom",
                effect_on_target=ParameterEffectOnTarget.EXECUTION_ONLY,
            ),
            ParameterSpec(
                name="direct_model_type",
                default="linear",
                effect_on_target=ParameterEffectOnTarget.EXECUTION_ONLY,
            ),
            ParameterSpec(
                name="confidence_level",
                default=0.95,
                effect_on_target=ParameterEffectOnTarget.EXECUTION_ONLY,
            ),
            *(
                ParameterSpec(
                    name=item.name,
                    default=getattr(ATENuisanceContract.from_params({}), item.name),
                    effect_on_target=_parameter_effect_on_ate_target(item.name),
                )
                for item in fields(ATENuisanceContract)
            ),
        ),
        preconditions=(_POSITIVITY_PRECONDITION,),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Augmented Inverse Probability Weighting (AIPW) — doubly robust ATE estimator.",
        tags=frozenset({"causal", "treatment-effects", "aipw", "doubly-robust", "ate"}),
        citations=(
            "Robins, J.M., Rotnitzky, A. & Zhao, L.P. (1994). Estimation of Regression Coefficients. JASA.",
        ),
        equations={
            "aipw": "ATE = E[mu1(X) - mu0(X) + T*(Y-mu1(X))/e(X) - (1-T)*(Y-mu0(X))/(1-e(X))]"
        },
        determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
        required_deps=("numpy",),
        when_to_use="Observational study with binary treatment, rich covariate set, and strong overlap; want doubly-robust ATE/ATT",
        when_not_to_use="Weak overlap (propensity scores near 0 or 1); no valid outcome model or propensity model; <50 obs",
        prerequisites=(),
        diagnostic_checks=("causal.validation.overlap_check@1.0.0",),
        typical_min_obs=100,
        output_interpretation="ATE: Average Treatment Effect in full population. ATT: effect on treated units. Doubly robust: consistent if either outcome or propensity model is correct.",
    )

    @staticmethod
    def pure_step(
        state: HTEObservationalData | Mapping[str, Any], params: Mapping[str, Any]
    ) -> dict[str, Any]:
        X, T, Y = _aipw_sample(state)
        if X.ndim == 1:
            X = X[:, None]
        observed = measure_observed_treatment_support(X, T, params.get("support_strata_columns"))
        fit_result, nuisance = fit_aipw_ate(X, T, Y, params)
        payload = result_payload(fit_result, nuisance)
        inference_limitations = list(fit_result.inference_limitations)
        nuisance_diagnostics = payload["nuisance_diagnostics"]
        raw_support_status = nuisance_diagnostics.get("support_status", "unknown")
        support_status = (
            "missing_observed_contrast" if observed.missing_contrast else raw_support_status
        )
        point_estimate_allowed = (
            not observed.missing_contrast and nuisance_diagnostics["point_estimate_allowed"]
        )
        if observed.missing_contrast:
            inference_limitations.append("missing_observed_treatment_contrast")
        if raw_support_status == "estimated_zero":
            inference_limitations.append("estimated_zero_propensity_support")
        elif raw_support_status == "weak_positive":
            inference_limitations.append("weak_positive_overlap")
        elif raw_support_status == "unknown":
            inference_limitations.append("raw_propensity_support_not_established")
        if not _is_supported_aipw_confidence_level(
            params.get("confidence_level", _AIPW_FIXED_CONFIDENCE_LEVEL)
        ):
            inference_limitations.append("unsupported_confidence_level_request")

        result = {
            "ate": fit_result.ate,
            "standard_error": fit_result.standard_error,
            "t_statistic": fit_result.ate / max(fit_result.standard_error, 1e-12),
            "ci_lower": fit_result.ci_lower,
            "ci_upper": fit_result.ci_upper,
            "interval_method": fit_result.interval_method,
            "eif_mean": fit_result.eif_mean,
            "eif_standard_deviation": fit_result.eif_standard_deviation,
            "n_treated": observed.n_treated,
            "n_control": observed.n_control,
            "n_obs": len(Y),
            "n_trimmed": int(np.sum(~nuisance.trim_mask)),
            **payload,
            "status": "blocked"
            if not point_estimate_allowed
            else "limited"
            if inference_limitations
            else "candidate",
            "confidence_level": _AIPW_FIXED_CONFIDENCE_LEVEL,
            "inference_profile": nuisance.contract.inference_profile,
            "inference_limitations": inference_limitations,
            "support_status": support_status,
            "point_estimate_allowed": point_estimate_allowed,
            "observed_treatment_support": observed.model_dump(mode="json"),
            "gate_eligible": False,
            "assumption_basis": "consumer_asserted",
        }
        if not point_estimate_allowed:
            result.update(
                {
                    "ate": None,
                    "standard_error": None,
                    "t_statistic": None,
                    "ci_lower": None,
                    "ci_upper": None,
                }
            )
        report = AIPWEstimator._project_report(observed=observed, params=params, result=result)
        return {"result": result, "report": report}

    @staticmethod
    def report_from_result(
        *,
        data: HTEObservationalData | Mapping[str, Any],
        params: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> CausalEffectReport:
        """Project AIPW's native numerical output into the shared causal report.

        The report preserves the interval returned by the AIPW producer. It is a
        descriptive candidate projection; its regular-iid declaration and
        assumption text do not verify sampling, assignment, or identification.
        """
        x, treatment, _ = _aipw_sample(data)
        observed = measure_observed_treatment_support(
            x, treatment, params.get("support_strata_columns")
        )
        return AIPWEstimator._project_report(observed=observed, params=params, result=result)

    @staticmethod
    def _project_report(
        *,
        observed: ObservedTreatmentSupport,
        params: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> CausalEffectReport:
        """Project against the comparison counts determined from the supplied input rows."""
        contract = ATENuisanceContract.from_params(params)
        limitations = list(result.get("inference_limitations", ()))
        observed_payload = observed.model_dump(mode="json")
        if observed.missing_contrast and "missing_observed_treatment_contrast" not in limitations:
            limitations.append("missing_observed_treatment_contrast")
        if (
            "observed_treatment_support" in result
            and result["observed_treatment_support"] != observed_payload
        ):
            limitations.append("observed_treatment_support_replay_mismatch")
        nuisance_diagnostics = result.get("nuisance_diagnostics")
        raw_support = (
            nuisance_diagnostics.get("support_status")
            if isinstance(nuisance_diagnostics, Mapping)
            else result.get("support_status")
        )
        support_status = "missing_observed_contrast" if observed.missing_contrast else raw_support
        try:
            numerical = tuple(
                float(result[name]) for name in ("ate", "standard_error", "ci_lower", "ci_upper")
            )
            finite_interval = bool(
                np.all(np.isfinite(numerical))
                and numerical[1] >= 0.0
                and numerical[2] <= numerical[3]
            )
        except KeyError, TypeError, ValueError, OverflowError:
            finite_interval = False
        inference_profile = result.get("inference_profile", contract.inference_profile)
        interval_method = str(result.get("interval_method", "unknown"))
        interval_parts = interval_method.split("+")
        interval_suffixes = interval_parts[1:]
        supported_interval_method = (
            interval_parts[0] in {"bootstrap_eif", "wald_eif"}
            and len(interval_suffixes) == len(set(interval_suffixes))
            and interval_suffixes
            == [suffix for suffix in ("coverage_guard", "conformal") if suffix in interval_suffixes]
        )
        confidence_value = result.get("confidence_level")
        result_confidence_level_supported = _is_supported_aipw_confidence_level(confidence_value)
        requested_confidence_level_supported = _is_supported_aipw_confidence_level(
            params.get("confidence_level", _AIPW_FIXED_CONFIDENCE_LEVEL)
        )
        confidence_level_matches = (
            result_confidence_level_supported and requested_confidence_level_supported
        )
        if not confidence_level_matches and "confidence_level_not_established" not in limitations:
            limitations.append("confidence_level_not_established")
        supported = (
            inference_profile == "regular_iid"
            and contract.inference_profile == "regular_iid"
            and result.get("status") == "candidate"
            and supported_interval_method
            and confidence_level_matches
            and not limitations
            and finite_interval
            and result.get("ci_lower") is not None
            and result.get("ci_upper") is not None
        )
        status = EstimationStatus.SUCCESS
        reason = None
        if not supported:
            if not limitations and not finite_interval:
                limitations.append("numerical_result_invalid")
            if not supported_interval_method:
                limitations.append("unsupported_interval_method")
            status = (
                EstimationStatus.NUMERICAL_FAILURE
                if "numerical_result_invalid" in limitations
                else EstimationStatus.ASSUMPTION_FAILED
            )
            reason = ", ".join(str(item) for item in limitations) or (
                "regular_iid_eif_profile_not_established"
            )
        inference_method = (
            "bootstrap"
            if interval_parts[0] == "bootstrap_eif"
            else "asymptotic"
            if supported_interval_method
            else "none"
        )
        confidence_level = float(confidence_value) if confidence_level_matches else None
        method_params = contract.as_contract_payload()
        if observed.resolution == "declared_joint":
            method_params[SUPPORT_STRATA_PARAMETER.name] = list(observed.strata[0].columns)
        return CausalEffectReport(
            method=CausalMethod.AIPW,
            status=status,
            status_reason=reason,
            estimand="ATE",
            point_estimate=float(result["ate"]) if supported else None,
            standard_error=float(result["standard_error"]) if supported else None,
            confidence_interval=(float(result["ci_lower"]), float(result["ci_upper"]))
            if supported
            else None,
            confidence_level=confidence_level if supported else None,
            inference_method=inference_method if supported else "none",
            sample_size=observed.n_treated + observed.n_control,
            n_treated=observed.n_treated,
            n_control=observed.n_control,
            pre_periods=0,
            post_periods=0,
            method_params=method_params,
            assumptions={
                "exchangeability": "Consumer must establish exchangeability conditional on the supplied adjustment basis.",
                "positivity": "Consumer must establish population positivity; diagnostics cover this sample only.",
                "iid_sampling": "The regular_iid profile is consumer asserted, not sampling admission.",
                "consistency": "Consumer must establish consistency and the treatment contrast.",
            },
            metadata={
                "producer_fqn": AIPWEstimator.signature.fqn,
                "inference_profile": inference_profile,
                "inference_limitations": limitations,
                "observed_treatment_support": observed_payload,
                "support_status": support_status,
                "raw_propensity_support_status": raw_support,
                "assumption_basis": "consumer_asserted",
                "gate_eligible": False,
                "interval_method": interval_method,
            },
        )


@foundry_method(
    namespace="causal.treatment_effects",
    version="1.0.0",
    tags={"causal", "treatment-effects", "tmle"},
)
class TMLEEstimator:
    """Estimate ATE with a targeted update that reduces plug-in bias; avoid positivity violations or unstable nuisances."""

    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.LIBRARY_DETERMINISTIC
    runtime_stack: ClassVar[tuple[str, ...]] = ("numpy",)

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="tmle",
        namespace="",
        version="0.0.0",
        input_slots=_treatment_slots(),
        output_slots=frozenset(
            {
                *_result_slot(),
                _causal_report_slot(),
                SlotSpec("envelope", SlotType.SCALAR, Unit("uncertainty", "json")),
            }
        ),
        parameters=tuple(
            ParameterSpec(
                name=item.name,
                default=getattr(ATENuisanceContract.from_params({}), item.name),
                effect_on_target=_parameter_effect_on_ate_target(item.name),
            )
            for item in fields(ATENuisanceContract)
        ),
        preconditions=(_POSITIVITY_PRECONDITION,),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Targeted Maximum Likelihood Estimation for ATE with semiparametric efficiency.",
        tags=frozenset({"causal", "treatment-effects", "tmle", "semiparametric", "efficient"}),
        citations=("van der Laan, M.J. & Rose, S. (2011). Targeted Learning. Springer.",),
        equations={
            "tmle": "Update initial Q via clever covariate H(A,W) = A/g(W) - (1-A)/(1-g(W))"
        },
        determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
        required_deps=("numpy",),
        when_to_use="Semiparametric efficient estimation of ATE; when Super Learner / ML for nuisance functions; targeted towards specific estimand",
        when_not_to_use="Very small samples (<100); when exact closed-form estimator is required; computational budget constraints",
        prerequisites=(),
        diagnostic_checks=("causal.validation.overlap_check@1.0.0",),
        typical_min_obs=200,
        output_interpretation="TMLE ATE: semiparametrically efficient, locally doubly-robust. CI based on efficient influence function.",
    )

    @staticmethod
    def report_from_result(
        *,
        data: HTEObservationalData | Mapping[str, Any],
        params: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> CausalEffectReport:
        """Project a numerical TMLE result through the existing causal report.

        Args:
            data: Actual cross-sectional input used by the producer.
            params: Native fitting and diagnostic parameters for this run.
            result: Numerical result emitted by the canonical TMLE core.

        Returns:
            A non-gating candidate report. Unsupported inference profiles retain
            a point-free failure report; the descriptive estimate stays in the
            legacy result artifact. This projection grants no identification or
            execution admission and does not re-estimate the supplied result.
        """
        treatment = np.asarray(
            data.treatment if isinstance(data, HTEObservationalData) else data["treatment"],
            dtype=float,
        ).reshape(-1)
        outcome = np.asarray(
            data.outcome if isinstance(data, HTEObservationalData) else data["outcome"],
            dtype=float,
        ).reshape(-1)
        limitations = list(result.get("inference_limitations", ()))
        contract = ATENuisanceContract.from_params(params)
        try:
            numerical_values = tuple(
                float(result[name]) for name in ("ate", "standard_error", "ci_lower", "ci_upper")
            )
            finite_interval = bool(
                np.all(np.isfinite(numerical_values))
                and numerical_values[1] >= 0.0
                and numerical_values[2] <= numerical_values[3]
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            finite_interval = False
        targeting = result.get("targeting_summary")
        supported = (
            contract.inference_profile == "regular_iid"
            and result.get("inference_profile") == "regular_iid"
            and result.get("status") == "candidate"
            and result.get("interval_method") == "wald_eif_regular_iid"
            and not limitations
            and isinstance(targeting, Mapping)
            and bool(targeting.get("converged"))
            and finite_interval
            and result.get("ci_lower") is not None
            and result.get("ci_upper") is not None
        )
        status = EstimationStatus.SUCCESS
        reason = None
        if not supported:
            numerical = "targeting_score_not_converged" in limitations
            if not limitations and not finite_interval:
                numerical = True
                limitations.append("numerical_result_invalid")
            status = (
                EstimationStatus.NUMERICAL_FAILURE
                if numerical
                else EstimationStatus.ASSUMPTION_FAILED
            )
            reason = ", ".join(limitations) or "regular_iid_eif_profile_not_established"
        return CausalEffectReport(
            method=CausalMethod.TMLE,
            status=status,
            status_reason=reason,
            estimand="ATE",
            point_estimate=float(result["ate"]) if supported else None,
            standard_error=float(result["standard_error"]) if supported else None,
            confidence_interval=(float(result["ci_lower"]), float(result["ci_upper"]))
            if supported
            else None,
            confidence_level=0.95 if supported else None,
            inference_method="asymptotic" if supported else "none",
            sample_size=len(outcome),
            n_treated=int(np.count_nonzero(treatment > 0.5)),
            n_control=int(np.count_nonzero(treatment <= 0.5)),
            pre_periods=0,
            post_periods=0,
            method_params=contract.as_contract_payload(),
            assumptions={
                "exchangeability": "Consumer must establish exchangeability conditional on the supplied adjustment basis.",
                "positivity": "Consumer must establish population positivity; observed diagnostics cover this sample only.",
                "iid_sampling": "The regular_iid profile is consumer asserted, not sampling admission.",
                "consistency": "Consumer must establish consistency and the treatment contrast.",
            },
            metadata={
                "producer_fqn": TMLEEstimator.signature.fqn,
                "inference_profile": contract.inference_profile,
                "inference_limitations": limitations,
                "assumption_basis": "consumer_asserted",
                "gate_eligible": False,
                "targeting_summary": result.get("targeting_summary"),
            },
        )

    @staticmethod
    def pure_step(
        state: HTEObservationalData | Mapping[str, Any], params: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Estimate native cross-sectional ATE and preserve both result consumers.

        Args:
            state: Typed HTE observations or the legacy X/treatment/outcome mapping.
                Typed confounders join covariates in the nuisance adjustment basis.
            params: Native nuisance fitting and current diagnostic parameters.

        Returns:
            The unchanged descriptive result, a canonical candidate/failure causal
            report, and its existing non-gating uncertainty projection.
        """
        output, _ = TMLEEstimator._fit_and_project(state, params, include_binary_risk_arms=False)
        return output

    @staticmethod
    def replay_selected_binary_risks(
        data: HTEObservationalData, *, params: Mapping[str, Any]
    ) -> tuple[dict[str, Any], tuple[float, float]] | None:
        """Recompute the legacy result and target risks for a bounded binary profile.

        Args:
            data: The independently loaded selected observation rows.
            params: The selected method's persisted effective nuisance parameters.

        Returns:
            The legacy output and the targeted control/treated risks over all
            selected rows, or no result outside the bounded diagnostic profile.
        """
        width = data.covariates.shape[1]
        if data.confounders is not None:
            width += data.confounders.shape[1]
        if (
            data.outcome.size > 128
            or width > 8
            or params.get("outcome_family") != "binary"
            or params.get("propensity_backend") != "logistic"
            or params.get("outcome_backend") != "linear"
            or params.get("calibration_mode") != "none"
            or params.get("inference_profile") != "regular_iid"
            or params.get("parallel_folds") is not False
            or params.get("propensity_backend_candidates")
            or params.get("outcome_backend_candidates")
            or any(key.startswith("__") for key in params)
        ):
            return None
        for key, lower, upper in (
            ("crossfit_folds", 2, 3),
            ("n_repeats", 1, 2),
            ("max_targeting_iter", 1, 3),
        ):
            setting = params.get(key)
            if type(setting) is not int or not lower <= setting <= upper:
                return None
        output, arms = TMLEEstimator._fit_and_project(
            data,
            {**params, "__disable_shared_nuisance_cache": True},
            include_binary_risk_arms=True,
        )
        return (output, arms) if arms is not None else None

    @staticmethod
    def _fit_and_project(
        state: HTEObservationalData | Mapping[str, Any],
        params: Mapping[str, Any],
        *,
        include_binary_risk_arms: bool,
    ) -> tuple[dict[str, Any], tuple[float, float] | None]:
        if isinstance(state, HTEObservationalData):
            X = np.asarray(state.covariates, dtype=float)
            if state.confounders is not None:
                X = np.column_stack((X, np.asarray(state.confounders, dtype=float)))
            T = np.asarray(state.treatment, dtype=float)
            Y = np.asarray(state.outcome, dtype=float)
        else:
            X = np.asarray(state["X"], dtype=float)
            T = np.asarray(state["treatment"], dtype=float)
            Y = np.asarray(state["outcome"], dtype=float)
        fit_result, nuisance = fit_tmle_ate(
            X, T, Y, params, include_binary_risk_arms=include_binary_risk_arms
        )
        payload = result_payload(fit_result, nuisance)
        nuisance_diagnostics = nuisance.diagnostics()
        support_status = nuisance_diagnostics.get("support_status", "unknown")
        point_estimate_allowed = bool(nuisance_diagnostics.get("point_estimate_allowed", False))
        inference_limitations = list(payload.get("inference_limitations", ()))
        if support_status == "estimated_zero":
            inference_limitations.append("estimated_zero_propensity_support")
        elif support_status == "weak_positive":
            inference_limitations.append("weak_positive_overlap")
        elif support_status == "unknown":
            inference_limitations.append("raw_propensity_support_not_established")
        inference_limitations = list(dict.fromkeys(inference_limitations))
        payload["inference_limitations"] = inference_limitations
        payload["status"] = (
            "blocked"
            if support_status in {"estimated_zero", "unknown"}
            else "limited"
            if inference_limitations
            else "candidate"
        )
        result = {
            "ate": fit_result.ate,
            "standard_error": fit_result.standard_error,
            "ci_lower": fit_result.ci_lower,
            "ci_upper": fit_result.ci_upper,
            "interval_method": fit_result.interval_method,
            "eif_mean": fit_result.eif_mean,
            "eif_standard_deviation": fit_result.eif_standard_deviation,
            "targeting_summary": fit_result.targeting_summary,
            "n_obs": len(Y),
            "n_trimmed": int(np.sum(~nuisance.trim_mask)),
            "support_status": support_status,
            **payload,
        }
        if not point_estimate_allowed:
            result.update(
                {
                    "ate": None,
                    "standard_error": None,
                    "ci_lower": None,
                    "ci_upper": None,
                }
            )
        report = TMLEEstimator.report_from_result(data=state, params=params, result=result)
        output = {
            "result": result,
            "report": report,
            "envelope": report.to_uncertainty_envelope(),
        }
        arms = (
            fit_result.binary_risk_arms
            if point_estimate_allowed and fit_result.eif_values.size == len(Y)
            else None
        )
        return output, arms


@foundry_method(
    namespace="causal.treatment_effects",
    version="1.0.0",
    tags={"causal", "treatment-effects", "ipw"},
)
class IPWEstimator:
    """Estimate ATE by inverse propensity weighting under unconfoundedness and overlap; avoid near-zero propensities."""

    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.LIBRARY_DETERMINISTIC
    runtime_stack: ClassVar[tuple[str, ...]] = ("numpy",)

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="ipw",
        namespace="",
        version="0.0.0",
        input_slots=_treatment_slots(),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(
                name="trimming",
                default=0.01,
                bounds=(0.0, 0.2),
                effect_on_target=ParameterEffectOnTarget.TARGET_DEFINING,
            ),
        ),
        preconditions=(_POSITIVITY_PRECONDITION,),
        fidelity=FidelityLevel.MEDIUM,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Inverse Probability Weighting (Horvitz-Thompson) for ATE estimation.",
        tags=frozenset({"causal", "treatment-effects", "ipw", "horvitz-thompson"}),
        citations=("Horvitz, D.G. & Thompson, D.J. (1952). A Generalization of Sampling. JASA.",),
        equations={"ipw": "ATE = E[T*Y/e(X)] - E[(1-T)*Y/(1-e(X))]"},
        determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
        required_deps=("numpy",),
        when_to_use="Observational study with known/estimable propensity score; weighting approach; ATE or ATT",
        when_not_to_use="Extreme propensity scores (near 0 or 1); no covariate overlap; propensity model severely misspecified",
        prerequisites=(),
        diagnostic_checks=("causal.validation.overlap_check@1.0.0",),
        typical_min_obs=50,
        output_interpretation="IPW-ATE: reweights treated and control to represent target population. Sensitive to extreme weights.",
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        X = np.asarray(state["X"], dtype=float)
        T = np.asarray(state["treatment"], dtype=float)
        Y = np.asarray(state["outcome"], dtype=float)
        n = len(Y)
        trim = float(params.get("trimming", 0.01))
        treated = T > 0.5
        control = ~treated
        if not np.any(treated) or not np.any(control):
            raise ValueError("IPW requires both treated and control observations")

        propensity = _logistic_propensity(X, T)
        support_status = classify_propensity_support(propensity, trim_threshold=trim)
        point_estimate_allowed = support_status not in {"estimated_zero", "unknown"}
        e = np.clip(propensity, trim, 1.0 - trim)

        # Hajek (normalized) IPW
        w1 = T / e
        w0 = (1 - T) / (1 - e)
        sum_w1 = float(np.sum(w1))
        sum_w0 = float(np.sum(w0))
        if sum_w1 <= 0.0 or sum_w0 <= 0.0:
            raise ValueError("IPW produced degenerate weights")

        ate_ht = float(np.mean(w1 * Y) - np.mean(w0 * Y))
        mu1 = float(np.sum(w1 * Y) / sum_w1)
        mu0 = float(np.sum(w0 * Y) / sum_w0)
        ate_hajek = float(mu1 - mu0)

        # Ratio-estimator influence approximation around the normalized Hajek target.
        mean_w1 = max(float(np.mean(w1)), 1e-12)
        mean_w0 = max(float(np.mean(w0)), 1e-12)
        psi = (w1 * (Y - mu1)) / mean_w1 - (w0 * (Y - mu0)) / mean_w0
        se = float(np.std(psi, ddof=1) / np.sqrt(n)) if n > 1 else 0.0
        ess_treated = float(sum_w1**2 / max(np.sum(w1**2), 1e-12))
        ess_control = float(sum_w0**2 / max(np.sum(w0**2), 1e-12))
        excluded = (propensity < trim) | (propensity > (1.0 - trim))
        n_clipped = int(np.sum(excluded))

        return {
            "result": {
                "ate": ate_hajek if point_estimate_allowed else None,
                "ate_horvitz_thompson": ate_ht if point_estimate_allowed else None,
                "ate_hajek": ate_hajek if point_estimate_allowed else None,
                "standard_error": se if point_estimate_allowed else None,
                "ci_lower": ate_hajek - 1.96 * se if point_estimate_allowed else None,
                "ci_upper": ate_hajek + 1.96 * se if point_estimate_allowed else None,
                "interval_method": "hajek_influence",
                "effective_sample_size_treated": ess_treated,
                "effective_sample_size_control": ess_control,
                "min_propensity": float(np.min(propensity)),
                "max_propensity": float(np.max(propensity)),
                "n_clipped_propensities": n_clipped,
                "support_status": support_status,
                "support_status_basis": "not_established"
                if support_status == "unknown"
                else "raw_unclipped_propensity",
                "point_estimate_allowed": point_estimate_allowed,
                "n_estimated_zero_propensities": int(
                    np.sum((propensity == 0.0) | (propensity == 1.0))
                ),
                "n_weak_positive_propensities": int(
                    np.sum(
                        ((propensity > 0.0) & (propensity < 1.0))
                        & ((propensity < trim) | (propensity > 1.0 - trim))
                    )
                ),
                "n_excluded_treated": int(np.sum(treated & excluded)),
                "n_excluded_control": int(np.sum(control & excluded)),
                "status": "blocked"
                if support_status in {"estimated_zero", "unknown"}
                else "limited"
                if support_status == "weak_positive"
                else "candidate",
                "inference_limitations": (
                    ["estimated_zero_propensity_support"]
                    if support_status == "estimated_zero"
                    else ["raw_propensity_support_not_established"]
                    if support_status == "unknown"
                    else ["weak_positive_overlap"]
                    if support_status == "weak_positive"
                    else []
                ),
                "n_obs": n,
            }
        }


@foundry_method(
    namespace="causal.treatment_effects",
    version="1.0.0",
    tags={"causal", "treatment-effects", "propensity-matching"},
)
class PropensityScoreMatchingEstimator:
    """Estimate treatment effects by propensity-score matching; avoid high-dimensional covariates with weak common support."""

    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.LIBRARY_DETERMINISTIC
    runtime_stack: ClassVar[tuple[str, ...]] = ("numpy",)

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="propensity_matching",
        namespace="",
        version="0.0.0",
        input_slots=_treatment_slots(),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(
                name="n_matches",
                default=1,
                effect_on_target=ParameterEffectOnTarget.EXECUTION_ONLY,
            ),
            ParameterSpec(
                name="caliper",
                default=0.2,
                bounds=(0.01, 1.0),
                effect_on_target=ParameterEffectOnTarget.TARGET_DEFINING,
            ),
        ),
        preconditions=(_POSITIVITY_PRECONDITION,),
        fidelity=FidelityLevel.MEDIUM,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Nearest-neighbor propensity score matching for ATE/ATT estimation.",
        tags=frozenset({"causal", "treatment-effects", "propensity-matching", "nearest-neighbor"}),
        citations=(
            "Rosenbaum, P.R. & Rubin, D.B. (1983). The Central Role of the Propensity Score. Biometrika.",
        ),
        equations={"psm": "Match treated i to control j minimizing |e(X_i) - e(X_j)|"},
        determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
        required_deps=("numpy",),
        when_to_use="Observational study requiring matched comparison group; ATT estimation; when covariate balance is goal",
        when_not_to_use="Many binary/categorical covariates; high-dimensional covariate space; continuous treatment; <30 treated units",
        prerequisites=(),
        diagnostic_checks=("causal.validation.balance_check@1.0.0",),
        typical_min_obs=60,
        output_interpretation=(
            "All-treated ATT when every treated unit is matched; otherwise a limited "
            "matched-subset ATT with the all-treated ATT withheld. Check post-matching "
            "covariate balance (SMD < 0.1)."
        ),
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        X = np.asarray(state["X"], dtype=float)
        T = np.asarray(state["treatment"], dtype=float)
        Y = np.asarray(state["outcome"], dtype=float)
        n = len(Y)
        n_matches = int(params.get("n_matches", 1))
        caliper = float(params.get("caliper", 0.2))

        e = _logistic_propensity(X, T)
        support_status = classify_propensity_support(e, trim_threshold=0.01)
        if support_status in {"estimated_zero", "unknown"}:
            return {
                "result": {
                    "att": None,
                    "n_matched": 0,
                    "n_obs": n,
                    "status": "blocked",
                    "support_status": support_status,
                    "point_estimate_allowed": False,
                    "inference_limitations": [
                        "estimated_zero_propensity_support"
                        if support_status == "estimated_zero"
                        else "raw_propensity_support_not_established"
                    ],
                }
            }
        ps_std = max(float(np.std(e)), 1e-6)
        caliper_abs = caliper * ps_std

        treated_idx = np.where(T > 0.5)[0]
        control_idx = np.where(T <= 0.5)[0]

        matched_diffs = []
        matched_control_indices: list[int] = []
        n_matched = 0

        for i in treated_idx:
            dists = np.abs(e[control_idx] - e[i])
            within_caliper = dists <= caliper_abs
            if not np.any(within_caliper):
                continue
            eligible = control_idx[within_caliper]
            eligible_dists = dists[within_caliper]
            k = min(n_matches, len(eligible))
            best_k = eligible[np.argsort(eligible_dists)[:k]]
            matched_control_indices.extend(int(index) for index in best_k)
            matched_diffs.append(Y[i] - float(np.mean(Y[best_k])))
            n_matched += 1

        if n_matched == 0:
            return {
                "result": {
                    "att": None,
                    "n_matched": 0,
                    "n_obs": n,
                    "status": "blocked",
                    "support_status": support_status,
                    "n_unique_matched_controls": 0,
                    "n_reused_control_matches": 0,
                    "reused_control_indices": [],
                    "point_estimate_allowed": False,
                    "inference_limitations": ["no_matched_treated_units"],
                }
            }

        unique_control_ids, control_use_counts = np.unique(
            np.asarray(matched_control_indices, dtype=int), return_counts=True
        )
        reused_control_mask = control_use_counts > 1
        n_unique_matched_controls = int(unique_control_ids.size)
        n_reused_control_matches = int(np.sum(control_use_counts[reused_control_mask] - 1))
        reused_control_indices = unique_control_ids[reused_control_mask].astype(int).tolist()
        inference_available = (
            n_matched > 1 and n_unique_matched_controls > 1 and n_reused_control_matches == 0
        )
        matched_subset_att = float(np.mean(matched_diffs))
        matched_subset_standard_error = (
            float(np.std(matched_diffs) / np.sqrt(n_matched)) if inference_available else None
        )
        n_unmatched = len(treated_idx) - n_matched
        inference_limitations = []
        if n_unmatched:
            inference_limitations.extend(
                ["caliper_excluded_treated_units", "all_treated_att_not_established"]
            )
        if support_status == "weak_positive":
            inference_limitations.append("weak_positive_overlap")
        if n_matched < 2:
            inference_limitations.append("insufficient_matched_treated_units_for_inference")
        if n_unique_matched_controls < 2:
            inference_limitations.append("fewer_than_two_unique_matched_controls_for_inference")
        if n_reused_control_matches:
            inference_limitations.append("matched_control_reuse")

        if n_unmatched:
            return {
                "result": {
                    "att": None,
                    "standard_error": None,
                    "ci_lower": None,
                    "ci_upper": None,
                    "matched_subset_att": matched_subset_att,
                    "matched_subset_standard_error": matched_subset_standard_error,
                    "matched_subset_ci_lower": (
                        matched_subset_att - 1.96 * matched_subset_standard_error
                        if matched_subset_standard_error is not None
                        else None
                    ),
                    "matched_subset_ci_upper": (
                        matched_subset_att + 1.96 * matched_subset_standard_error
                        if matched_subset_standard_error is not None
                        else None
                    ),
                    "n_matched": n_matched,
                    "n_unmatched": n_unmatched,
                    "n_obs": n,
                    "n_unique_matched_controls": n_unique_matched_controls,
                    "n_reused_control_matches": n_reused_control_matches,
                    "reused_control_indices": reused_control_indices,
                    "status": "limited",
                    "support_status": support_status,
                    "point_estimate_allowed": False,
                    "inference_limitations": inference_limitations,
                }
            }

        att = matched_subset_att
        se = matched_subset_standard_error

        return {
            "result": {
                "att": att,
                "standard_error": se,
                "ci_lower": att - 1.96 * se if se is not None else None,
                "ci_upper": att + 1.96 * se if se is not None else None,
                "n_matched": n_matched,
                "n_unmatched": n_unmatched,
                "n_obs": n,
                "n_unique_matched_controls": n_unique_matched_controls,
                "n_reused_control_matches": n_reused_control_matches,
                "reused_control_indices": reused_control_indices,
                "status": (
                    "limited"
                    if support_status == "weak_positive" or not inference_available
                    else "candidate"
                ),
                "support_status": support_status,
                "point_estimate_allowed": True,
                "inference_limitations": inference_limitations,
            }
        }


@foundry_method(
    namespace="causal.treatment_effects",
    version="1.0.0",
    tags={"causal", "treatment-effects", "entropy-balancing"},
)
class EntropyBalancingEstimator:
    """Estimate effects by reweighting moments to match covariates; avoid infeasible balance constraints."""

    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.LIBRARY_DETERMINISTIC
    runtime_stack: ClassVar[tuple[str, ...]] = ("numpy",)

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="entropy_balancing",
        namespace="",
        version="0.0.0",
        input_slots=_treatment_slots(),
        output_slots=_result_slot(),
        parameters=(ParameterSpec(name="max_iter", default=200),),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Entropy balancing weights for exact covariate balance in causal inference.",
        tags=frozenset({"causal", "treatment-effects", "entropy-balancing", "reweighting"}),
        citations=(
            "Hainmueller, J. (2012). Entropy Balancing for Causal Effects. Political Analysis.",
        ),
        equations={"ebal": "min KL(w, q) s.t. sum(w_i * X_i) = X_bar_treated for control units"},
        determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
        required_deps=("numpy",),
        when_to_use="Observational study; want exact covariate balance up to specified moments without discarding observations",
        when_not_to_use="Very small control group (relative to treated); many continuous covariates requiring high-order moment matching",
        prerequisites=(),
        diagnostic_checks=("causal.validation.balance_check@1.0.0",),
        typical_min_obs=50,
        output_interpretation="ATT with entropy-balanced weights. Weights minimize KL-divergence subject to exact moment constraints.",
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        X = np.asarray(state["X"], dtype=float)
        T = np.asarray(state["treatment"], dtype=float)
        Y = np.asarray(state["outcome"], dtype=float)
        n = len(Y)
        max_iter = int(params.get("max_iter", 200))

        treated = T > 0.5
        control = ~treated
        n_t = int(np.sum(treated))
        n_c = int(np.sum(control))

        X_t = X[treated]
        X_c = X[control]
        target_means = np.mean(X_t, axis=0)

        # Initialize uniform weights
        lam = np.zeros(X.shape[1])
        base_w = np.ones(n_c) / n_c

        for _ in range(max_iter):
            # Exponential tilting
            w = base_w * np.exp(X_c @ lam)
            w /= np.sum(w)

            # Moment condition
            achieved = X_c.T @ w
            gap = achieved - target_means

            if np.max(np.abs(gap)) < 1e-6:
                break

            # Newton update
            H = _weighted_gram(X_c, w)
            try:
                delta = np.linalg.solve(H, gap)
            except np.linalg.LinAlgError:
                break
            lam -= delta

        # Final weights
        w_final = base_w * np.exp(X_c @ lam)
        w_final /= np.sum(w_final)

        # ATT
        y_t_mean = float(np.mean(Y[treated]))
        y_c_weighted = float(np.sum(w_final * Y[control]))
        att = y_t_mean - y_c_weighted

        # Balance check
        balanced_means = X_c.T @ w_final
        max_imbalance = float(np.max(np.abs(balanced_means - target_means)))

        return {
            "result": {
                "att": att,
                "y_treated_mean": y_t_mean,
                "y_control_weighted": y_c_weighted,
                "max_covariate_imbalance": max_imbalance,
                "effective_sample_size": float(1.0 / np.sum(w_final**2)),
                "n_treated": n_t,
                "n_control": n_c,
                "n_obs": n,
            }
        }


@foundry_method(
    namespace="causal.treatment_effects",
    version="1.0.0",
    tags={"causal", "treatment-effects", "cbps"},
)
class CBPSEstimator:
    """Estimate covariate-balancing propensities for ATE/ATT; avoid severe overlap failures or misspecified moments."""

    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.LIBRARY_DETERMINISTIC
    runtime_stack: ClassVar[tuple[str, ...]] = ("numpy",)

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="cbps",
        namespace="",
        version="0.0.0",
        input_slots=_treatment_slots(),
        output_slots=_result_slot(),
        parameters=(ParameterSpec(name="max_iter", default=100),),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Covariate Balancing Propensity Score: propensity model optimized for balance.",
        tags=frozenset({"causal", "treatment-effects", "cbps", "covariate-balance"}),
        citations=(
            "Imai, K. & Ratkovic, M. (2014). Covariate Balancing Propensity Score. JRSS-B.",
        ),
        equations={
            "cbps": "Solve E[X*(T - e(X;beta))] = 0 (score) and E[X*(T/e - (1-T)/(1-e))] = 0 (balance)"
        },
        determinism_tier=DeterminismTier.LIBRARY_DETERMINISTIC,
        required_deps=("numpy",),
        when_to_use="Observational study where propensity score model may be misspecified; want covariate balance by construction",
        when_not_to_use="Treatment mechanism well-known and simple; very large datasets where CBPS optimization is slow",
        prerequisites=(),
        diagnostic_checks=("causal.validation.balance_check@1.0.0",),
        typical_min_obs=50,
        output_interpretation="ATE/ATT via covariate balancing propensity score. More robust to propensity misspecification than standard IPW.",
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        X = np.asarray(state["X"], dtype=float)
        T = np.asarray(state["treatment"], dtype=float)
        Y = np.asarray(state["outcome"], dtype=float)
        n, k = X.shape
        max_iter = int(params.get("max_iter", 100))

        X_aug = np.column_stack([np.ones(n), X])
        p_dim = X_aug.shape[1]
        beta = np.zeros(p_dim)

        for _ in range(max_iter):
            eta = np.clip(X_aug @ beta, -20, 20)
            e = 1.0 / (1.0 + np.exp(-eta))
            e = np.clip(e, 0.01, 0.99)

            # Combined score + balance moment conditions
            score = X_aug.T @ (T - e) / n
            w1 = T / e
            w0 = (1 - T) / (1 - e)
            balance = X_aug.T @ (w1 - w0) / n

            g = np.concatenate([score, balance])

            # Jacobian
            W = e * (1 - e)
            J_score = -_weighted_gram(X_aug, W) / n
            dw1 = -T * W / (e**2)
            dw0 = -(1 - T) * W / ((1 - e) ** 2)
            J_balance = _weighted_gram(X_aug, dw1 - dw0) / n
            J = np.vstack([J_score, J_balance])

            # GMM-style update
            try:
                delta = np.linalg.lstsq(J, g, rcond=None)[0]
            except np.linalg.LinAlgError:
                break
            beta -= delta
            if np.max(np.abs(delta)) < 1e-8:
                break

        eta = np.clip(X_aug @ beta, -20, 20)
        e_final = np.clip(1.0 / (1.0 + np.exp(-eta)), 0.01, 0.99)

        # IPW with CBPS weights
        w1 = T / e_final
        w0 = (1 - T) / (1 - e_final)
        ate = float(np.sum(w1 * Y) / np.sum(w1) - np.sum(w0 * Y) / np.sum(w0))

        # Balance diagnostics
        std_diffs = []
        for j in range(k):
            mean_t = float(np.sum(w1 * X[:, j]) / np.sum(w1))
            mean_c = float(np.sum(w0 * X[:, j]) / np.sum(w0))
            pooled_sd = max(float(np.std(X[:, j])), 1e-6)
            std_diffs.append(abs(mean_t - mean_c) / pooled_sd)

        return {
            "result": {
                "ate": ate,
                "max_standardized_diff": max(std_diffs) if std_diffs else 0.0,
                "mean_standardized_diff": float(np.mean(std_diffs)) if std_diffs else 0.0,
                "n_obs": n,
            }
        }


__all__ = [
    "AIPWEstimator",
    "CBPSEstimator",
    "EntropyBalancingEstimator",
    "IPWEstimator",
    "PropensityScoreMatchingEstimator",
    "TMLEEstimator",
]
