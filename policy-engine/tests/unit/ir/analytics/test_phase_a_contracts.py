from __future__ import annotations

from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.causal.id_engine import IdentificationStatus
from polisyos.ir import (
    AdministrativeMissingnessClass as RootAdministrativeMissingnessClass,
)
from polisyos.ir import (
    MissingnessAssessmentReport as RootMissingnessAssessmentReport,
)
from polisyos.ir.analytics import (
    AdministrativeMissingnessClass as AnalyticsAdministrativeMissingnessClass,
)
from polisyos.ir.analytics import (
    MissingnessAssessmentReport as AnalyticsMissingnessAssessmentReport,
)
from polisyos.ir.analytics.administrative_missingness import (
    AdministrativeMissingnessClass,
    AdministrativeMissingnessScenarioFamily,
    MissingnessAssessmentProvenance,
    MissingnessAssessmentReport,
    MissingnessAssessmentStatus,
    MissingnessEstimandRisk,
    MissingnessEvidenceItem,
    MissingnessRecoverabilitySummary,
    MissingnessTestabilityAudit,
)
from polisyos.ir.analytics.causal import (
    build_data_readiness_report,
    load_data_readiness_report,
    load_proof_bundle,
    persist_data_readiness_report,
    persist_proof_bundle,
    proof_bundle_from_identification_result,
)
from polisyos.ir.analytics.dynamic_causal_semantics import (
    DynamicReductionStatus,
    DynamicSemanticsAttachment,
    DynamicSemanticsFamily,
    GraphicalMarkovCertificate,
    GraphicalOracleKind,
)
from polisyos.ir.analytics.partial_identification import (
    BestInClassClaim,
    BoundMethod,
    BoundsBundle,
    BoundsMethodSummary,
    BoundsReport,
    PartialIdentificationResult,
    TighteningStatus,
    attach_dual_certificate_ref,
    bounds_bundle_from_bounds_report,
    load_bounds_bundle,
    persist_bounds_bundle,
)
from polisyos.ir.registry.refs import CausalGraphModelRef, DualCertificateRef


def _partial(lower: float, upper: float, *, method: BoundMethod) -> PartialIdentificationResult:
    return PartialIdentificationResult(
        method=method,
        lower_bound=lower,
        upper_bound=upper,
        confidence=0.9,
    )


def test_proof_bundle_translation_preserves_identified_status() -> None:
    result = SimpleNamespace(
        status=IdentificationStatus.IDENTIFIED,
        algorithm_version="id_v1",
        estimand_ast=None,
        trace=["rule1", "rule2"],
        query_str="P(Y|do(X))",
        required_distributions=[],
    )

    bundle = proof_bundle_from_identification_result(result)

    assert bundle.proof_status == "identified"
    assert bundle.completeness_regime == "complete"
    assert bundle.proof_trace == ["rule1", "rule2"]
    assert "selected_graph_ref" not in bundle.metadata


def test_proof_bundle_translation_preserves_exact_selected_graph_profile() -> None:
    selected_graph_ref = CausalGraphModelRef(
        artifact_id="sha256:" + "a" * 64,
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
    source_graph_ref = "sha256:" + "c" * 64
    result = SimpleNamespace(
        status=IdentificationStatus.IDENTIFIED,
        algorithm_version="id_v1",
        estimand_ast=None,
        trace=["rule1"],
        query_str="P(Y|do(X))",
        required_distributions=[],
        source_graph_ref=source_graph_ref,
        source_graph_selection=(
            str(selected_graph_ref.artifact_id),
            selected_graph_ref.manifest_profile_sha256,
        ),
    )

    bundle = proof_bundle_from_identification_result(result)

    assert bundle.proof_status == "identified"
    assert bundle.graph_ref == source_graph_ref
    assert CausalGraphModelRef.model_validate(bundle.metadata["selected_graph_ref"]) == (
        selected_graph_ref
    )
    assert bundle.metadata["structural_basis"] == "conditional_on_selected_graph"
    assert bundle.metadata["empirical_graph_validity"] == "not_established"
    assert bundle.metadata["policy_authority"] is False
    with pytest.raises(ValueError, match="identification_proof_selected_graph_binding_mismatch"):
        proof_bundle_from_identification_result(
            result,
            selected_graph_ref=CausalGraphModelRef(
                artifact_id="sha256:" + "d" * 64,
                manifest_profile_sha256=selected_graph_ref.manifest_profile_sha256,
            ),
        )
    with pytest.raises(ValueError, match="identification_proof_selected_graph_requires_typed_ref"):
        proof_bundle_from_identification_result(
            result,
            graph_ref=str(selected_graph_ref.artifact_id),
        )


def test_unselected_proof_preserves_opaque_caller_graph_artifact_id() -> None:
    graph_artifact_id = "sha256:" + "d" * 64
    result = SimpleNamespace(
        status=IdentificationStatus.IDENTIFIED,
        algorithm_version="distribution_law_id_v1",
        estimand_ast=None,
        trace=["distribution-law"],
        query_str="P(Y|do(X))",
        required_distributions=[],
        source_graph_ref="graph:" + "c" * 64,
        source_graph_selection=None,
    )

    bundle = proof_bundle_from_identification_result(result, graph_ref=graph_artifact_id)

    assert bundle.graph_ref == graph_artifact_id
    assert "selected_graph_ref" not in bundle.metadata
    assert "structural_basis" not in bundle.metadata


def test_proof_bundle_translation_marks_dynamic_cyclic_path_as_heuristic() -> None:
    result = SimpleNamespace(
        status=IdentificationStatus.IDENTIFIED,
        algorithm_version="cyclic_id_experimental_v1",
        estimand_ast=None,
        trace=["cyclic-start", "sigma-check"],
        query_str="P(Y|cyclic do(X))",
        required_distributions=[],
        metadata={
            "dynamic_semantics": DynamicSemanticsAttachment(
                semantics_family=DynamicSemanticsFamily.IOSCM,
                reduction_status=DynamicReductionStatus.HEURISTIC_ONLY,
                markov_criterion_certificate=GraphicalMarkovCertificate(
                    semantics_family=DynamicSemanticsFamily.IOSCM,
                    graphical_oracle=GraphicalOracleKind.SIGMA,
                    theorem_family="Forre-Mooij-2018",
                ),
            ).model_dump(mode="json")
        },
    )

    bundle = proof_bundle_from_identification_result(result)

    assert bundle.proof_status == "identified"
    assert bundle.proof_stratum == "A1_dynamic"
    assert bundle.completeness_regime == "heuristic_backed"
    assert bundle.dynamic_semantics is not None
    assert bundle.dynamic_semantics.reduction_status is DynamicReductionStatus.HEURISTIC_ONLY


def test_bounds_bundle_translation_preserves_consensus_and_gates_sharpness_on_certificate() -> None:
    report = BoundsReport(
        estimand_type="ate",
        results=[
            _partial(-0.5, 0.8, method=BoundMethod.MANSKI),
            PartialIdentificationResult(
                method=BoundMethod.LP_BALKE_PEARL,
                lower_bound=-0.1,
                upper_bound=0.4,
                confidence=0.9,
                bounds_type="sharp_lp",
            ),
        ],
    )

    bundle = bounds_bundle_from_bounds_report(report)

    assert bundle.lower_bound == report.tightest_lower
    assert bundle.upper_bound == report.tightest_upper
    assert bundle.consensus_lower == report.consensus_lower
    assert bundle.consensus_upper == report.consensus_upper
    assert bundle.sharpness_status == "unknown"


def test_attach_dual_certificate_uses_selected_best_in_class_summary_for_sharpness() -> None:
    bundle = BoundsBundle(
        lower_bound=-0.1,
        upper_bound=0.4,
        method_summaries=[
            BoundsMethodSummary(
                method=BoundMethod.LP_BALKE_PEARL,
                lower_bound=-0.2,
                upper_bound=0.2,
                bound_width=0.4,
                bounds_type="sharp_lp",
                display_label="Uncertified tighter candidate",
            ),
            BoundsMethodSummary(
                method=BoundMethod.GENERAL_LP_BOUNDS,
                lower_bound=-0.1,
                upper_bound=0.4,
                bound_width=0.5,
                bounds_type="sharp_lp",
                display_label="Selected certified candidate",
            ),
        ],
        best_in_class_claim=BestInClassClaim(
            class_name="finite_sharp_lp_candidates_v1",
            status=TighteningStatus.IMPROVED,
            selected_method=BoundMethod.GENERAL_LP_BOUNDS,
            lower_bound=-0.1,
            upper_bound=0.4,
        ),
    )
    ref = DualCertificateRef.model_validate(
        {
            "artifact_id": "sha256:" + ("0" * 64),
            "kind": "ir.dual_certificate",
            "media_type": "application/json",
        }
    )

    attached = attach_dual_certificate_ref(bundle, ref)

    selected = next(
        summary
        for summary in attached.method_summaries
        if summary.method is BoundMethod.GENERAL_LP_BOUNDS
    )
    uncertified = next(
        summary
        for summary in attached.method_summaries
        if summary.method is BoundMethod.LP_BALKE_PEARL
    )

    assert attached.sharpness_status == "sharp"
    assert selected.certificate_ref == ref
    assert uncertified.certificate_ref is None


def test_data_readiness_accepts_real_positivity_producer_failure() -> None:
    import numpy as np

    from polisyos.foundry.methods.catalog.causal.diagnostics import PositivityDiagnostic

    rng = np.random.default_rng(42)
    n_obs = 300
    covariates = rng.normal(size=(n_obs, 2))
    logits = 10.0 * covariates[:, 0]
    probabilities = 1.0 / (1.0 + np.exp(-logits))
    treatment = (probabilities > 0.5).astype(float)
    positivity = PositivityDiagnostic.pure_step(
        {"X": covariates, "treatment": treatment},
        {"min_threshold": 0.05},
    )["result"]

    assert positivity["passes_positivity"] is False
    assert positivity["overlap_score"] < 0.5
    assert positivity["n_treated"] + positivity["n_control"] == n_obs

    readiness = build_data_readiness_report(
        positivity=positivity,
        sample_size=n_obs,
        fallback_data_available=True,
    )

    assert readiness.decision == "block"
    assert readiness.can_run_estimation is False
    assert readiness.positivity is not None
    assert readiness.positivity.passes_positivity is False
    assert "positivity_failed" in readiness.blocking_reasons
    assert "positivity_parse_failed" not in readiness.warnings
    assert readiness.metrics["overlap_score"] == positivity["overlap_score"]


def test_data_readiness_keeps_weak_positive_support_limited_and_runnable() -> None:
    positivity = {
        "passes_positivity": False,
        "min_propensity_observed": 0.02,
        "max_propensity_observed": 0.98,
        "effective_sample_size": 70.0,
        "ess_fraction": 0.70,
        "overlap_score": 0.80,
        "n_obs": 100,
        "n_trimmed": 5,
        "support_status": "weak_positive",
        "support_status_basis": "raw_unclipped_propensity",
        "point_estimate_allowed": True,
        "n_estimated_zero_propensities": 0,
        "n_weak_positive_propensities": 5,
        "n_excluded_treated": 2,
        "n_excluded_control": 3,
        "recommendations": [],
        "side_conditions_violated": [],
    }

    readiness = build_data_readiness_report(
        positivity=positivity,
        sample_size=100,
        fallback_data_available=True,
    )

    assert readiness.positivity is not None
    assert readiness.positivity.support_status == "weak_positive"
    assert readiness.decision == "warn"
    assert readiness.can_run_estimation is True
    assert "weak_positive_overlap" in readiness.warnings
    assert "positivity_failed" not in readiness.blocking_reasons


def test_data_readiness_blocks_estimated_zero_even_if_threshold_flag_passes() -> None:
    positivity = {
        "passes_positivity": True,
        "min_propensity_observed": 0.0,
        "max_propensity_observed": 0.99,
        "effective_sample_size": 70.0,
        "ess_fraction": 0.70,
        "overlap_score": 0.80,
        "n_obs": 100,
        "n_trimmed": 1,
        "support_status": "estimated_zero",
        "support_status_basis": "raw_unclipped_propensity",
        "point_estimate_allowed": False,
        "n_estimated_zero_propensities": 1,
        "n_weak_positive_propensities": 0,
        "n_excluded_treated": 1,
        "n_excluded_control": 0,
        "recommendations": [],
        "side_conditions_violated": [],
    }

    readiness = build_data_readiness_report(
        positivity=positivity,
        sample_size=100,
        fallback_data_available=True,
    )

    assert readiness.decision == "block"
    assert readiness.can_run_estimation is False
    assert "estimated_zero_propensity_support" in readiness.blocking_reasons


def test_malformed_raw_support_status_cannot_open_readiness() -> None:
    positivity = {
        "passes_positivity": True,
        "min_propensity_observed": 0.1,
        "max_propensity_observed": 0.9,
        "effective_sample_size": 80.0,
        "ess_fraction": 0.8,
        "overlap_score": 0.8,
        "n_obs": 100,
        "support_status": "unknown",
        "support_status_basis": "not_established",
        # Missing point_estimate_allowed is an incomplete producer contract.
    }

    readiness = build_data_readiness_report(
        positivity=positivity,
        fallback_data_available=True,
    )

    assert readiness.decision == "block"
    assert readiness.can_run_estimation is False
    assert "positivity_parse_failed" in readiness.warnings
    assert "raw_propensity_support_not_established" in readiness.blocking_reasons


def test_data_readiness_thresholds_block_warn_unknown() -> None:
    blocked = build_data_readiness_report(
        positivity={
            "passes_positivity": False,
            "min_propensity_observed": 0.0,
            "max_propensity_observed": 1.0,
            "effective_sample_size": 10.0,
            "ess_fraction": 0.2,
            "overlap_score": 0.4,
            "n_obs": 100,
        },
        sample_size=100,
        fallback_data_available=True,
    )
    warned = build_data_readiness_report(
        sample_size=40,
        measurement_quality="unknown",
        fallback_data_available=True,
    )
    unknown = build_data_readiness_report()

    assert blocked.decision == "block"
    assert warned.decision == "warn"
    assert warned.can_run_estimation is True
    assert unknown.decision == "unknown"
    assert unknown.can_run_estimation is False


def test_recoverability_certificate_embeds_in_proof_and_readiness() -> None:
    from polisyos.ir.analytics.recoverability import (
        MinimalRepairSet,
        RecoverabilityCertificate,
        RecoverabilityCertificateStatus,
        RecoveryScope,
        RepairSetTestability,
        RepairSetType,
    )

    certificate = RecoverabilityCertificate(
        target_query="P(Y|do(X))",
        mgraph_fingerprint="sha256:test",
        status=RecoverabilityCertificateStatus.RECOVERABLE_UNDER_ASSUMPTIONS,
        recovery_scope=RecoveryScope.CAUSAL_QUERY,
        blocking_r_nodes=("R_X",),
        minimal_repair_sets=(
            MinimalRepairSet(
                repair_type=RepairSetType.ASSUMPTION,
                items=("remove_edge(X -> R_X)",),
                testability=RepairSetTestability.NOT_TESTABLE,
            ),
        ),
        warnings=("assumption_dependent_missingness_recovery",),
    )
    result = SimpleNamespace(
        status=IdentificationStatus.IDENTIFIED,
        algorithm_version="id_v1",
        estimand_ast=None,
        trace=[],
        query_str="P(Y|do(X))",
        required_distributions=[],
    )

    proof = proof_bundle_from_identification_result(
        result,
        recoverability_certificate=certificate,
    )
    readiness = build_data_readiness_report(
        recoverability_certificate=certificate,
        fallback_data_available=True,
    )

    assert proof.metadata["recoverability"]["status"] == "recoverable_under_assumptions"
    assert proof.metadata["recoverability"]["blocking_r_nodes"] == ["R_X"]
    assert readiness.decision == "warn"
    assert readiness.can_run_estimation is True
    assert "assumption_dependent_missingness_recovery" in readiness.warnings
    assert readiness.recoverability is not None


def test_data_readiness_blocks_not_recoverable_missingness() -> None:
    from polisyos.ir.analytics.recoverability import (
        RecoverabilityCertificate,
        RecoverabilityCertificateStatus,
        RecoveryScope,
    )

    certificate = RecoverabilityCertificate(
        target_query="P(Y|do(X))",
        mgraph_fingerprint="sha256:test",
        status=RecoverabilityCertificateStatus.NOT_RECOVERABLE,
        recovery_scope=RecoveryScope.CAUSAL_QUERY,
        blocking_r_nodes=("R_X",),
    )

    readiness = build_data_readiness_report(
        recoverability_certificate=certificate,
        fallback_data_available=True,
    )

    assert readiness.decision == "block"
    assert readiness.can_run_estimation is False
    assert "not_recoverable_missingness" in readiness.blocking_reasons


def test_data_readiness_marks_malformed_positivity_as_warning_not_absence() -> None:
    malformed = build_data_readiness_report(
        positivity={"passes_positivity": "bad"},
        fallback_data_available=True,
    )

    assert malformed.decision == "warn"
    assert malformed.can_run_estimation is True
    assert "positivity_parse_failed" in malformed.warnings


def test_rich_positivity_parse_failure_preserves_explicit_negative() -> None:
    base = {
        "passes_positivity": False,
        "min_propensity_observed": 0.01,
        "max_propensity_observed": 0.99,
        "effective_sample_size": 20.0,
        "ess_fraction": 0.2,
        "overlap_score": 0.1,
        "n_obs": 100,
        "n_trimmed": 50,
        "recommendations": [],
        "side_conditions_violated": [],
        "propensity_percentiles": {
            "p5": 0.01,
            "p25": 0.2,
            "p50": 0.4,
            "p75": 0.7,
            "p95": 0.99,
        },
        "n_treated": 40,
        "n_control": 60,
    }
    null_percentiles = {**base, "propensity_percentiles": None}
    invalid_percentiles = dict(base)
    invalid_percentiles["propensity_percentiles"] = {
        **base["propensity_percentiles"],
        "p50": float("nan"),
    }
    out_of_bounds_percentiles = dict(base)
    out_of_bounds_percentiles["propensity_percentiles"] = {
        **base["propensity_percentiles"],
        "p95": 1.01,
    }
    outside_observed_bounds = dict(base)
    outside_observed_bounds["propensity_percentiles"] = {
        "p5": 0.0,
        "p25": 0.2,
        "p50": 0.4,
        "p75": 0.7,
        "p95": 0.99,
    }
    unknown_percentile_key = dict(base)
    unknown_percentile_key["propensity_percentiles"] = {
        **base["propensity_percentiles"],
        "p99": 1.0,
    }
    non_monotonic_percentiles = dict(base)
    non_monotonic_percentiles["propensity_percentiles"] = {
        "p5": 0.1,
        "p25": 0.2,
        "p50": 0.15,
        "p75": 0.3,
        "p95": 0.4,
    }
    mismatched_counts = {**base, "n_treated": 41}
    unknown_extra = {**base, "unrecognized_diagnostic": True}
    incomplete_extras = dict(base)
    incomplete_extras.pop("n_control")

    for positivity in (
        null_percentiles,
        invalid_percentiles,
        out_of_bounds_percentiles,
        outside_observed_bounds,
        unknown_percentile_key,
        non_monotonic_percentiles,
        mismatched_counts,
        unknown_extra,
        incomplete_extras,
    ):
        readiness = build_data_readiness_report(
            positivity=positivity,
            fallback_data_available=True,
        )

        assert readiness.positivity is None
        assert readiness.decision == "block"
        assert readiness.can_run_estimation is False
        assert "positivity_parse_failed" in readiness.warnings
        assert "positivity_failed" in readiness.blocking_reasons


def test_data_readiness_blocks_not_recoverable_missingness_assessment() -> None:
    assessment = MissingnessAssessmentReport(
        status=MissingnessAssessmentStatus.NOT_RECOVERABLE,
        scenario_family=AdministrativeMissingnessScenarioFamily.COMPLIANCE_BASED,
        scenario_confidence=1.0,
        administrative_covariates_present=("filing_complete",),
        key_variables=("income",),
        proof_kernel_requirements=("compliance_indicator",),
        recoverability=MissingnessRecoverabilitySummary(
            status="not_recoverable",
            query_variables=("income",),
            blocking_r_nodes=("R_income",),
            algorithm_version="recover_v1",
        ),
    )

    readiness = build_data_readiness_report(
        missingness_assessment=assessment,
        fallback_data_available=True,
    )

    assert readiness.decision == "block"
    assert "missingness_not_recoverable" in readiness.blocking_reasons
    assert readiness.missingness_assessment is not None


def test_data_readiness_warns_on_unknown_or_failed_missingness_model() -> None:
    assessment = MissingnessAssessmentReport(
        status=MissingnessAssessmentStatus.UNKNOWN,
        scenario_family=AdministrativeMissingnessScenarioFamily.UNKNOWN,
        scenario_confidence=0.0,
        proof_kernel_requirements=(),
        testability_audit=MissingnessTestabilityAudit(
            overall_valid=False,
            implications_tested=2,
            warnings=("implication_test_failed",),
        ),
    )

    readiness = build_data_readiness_report(
        missingness_assessment=assessment,
        fallback_data_available=True,
    )

    assert readiness.decision == "warn"
    assert "missingness_model_underspecified" in readiness.warnings
    assert "missingness_implications_failed" in readiness.warnings


def test_data_readiness_surfaces_decision_grade_missingness_metrics() -> None:
    assessment = MissingnessAssessmentReport(
        status=MissingnessAssessmentStatus.PARTIALLY_RECOVERABLE,
        scenario_family=AdministrativeMissingnessScenarioFamily.HYBRID,
        scenario_class=AdministrativeMissingnessClass.LEGAL_RESTRICTION_OR_REDACTION,
        scenario_confidence=0.84,
        estimands_at_risk=(
            MissingnessEstimandRisk(
                name="E[income]",
                scope="restricted_domain",
                identifiable=None,
                risk_level="medium",
            ),
        ),
        identification_assumptions=("income ⟂ R_income | region",),
        testable_implications_declared=("access_rule_deterministic",),
        evidence=(
            MissingnessEvidenceItem(
                type="artifact",
                ref="artifact://policy/access_rule",
                quality="high",
            ),
        ),
        provenance=MissingnessAssessmentProvenance(
            source_system="benefits_registry_v2",
            assessment_method="mgraph_plus_rule_audit",
        ),
        recommended_method_stack=("restricted_domain_weighting", "partial_identification_bounds"),
        sensitivity_plan=("Report bounds when access rules narrow the estimand.",),
        target_population_after_restriction="Units permitted by the access-control rule.",
    )

    readiness = build_data_readiness_report(
        missingness_assessment=assessment,
        fallback_data_available=True,
    )

    assert readiness.decision == "warn"
    assert readiness.metrics["missingness_estimands_at_risk_count"] == 1.0
    assert readiness.metrics["missingness_estimands_partially_identified_count"] == 1.0
    assert readiness.metrics["missingness_evidence_count"] == 1.0
    assert readiness.metrics["missingness_bounds_or_sensitivity_required"] == 1.0
    assert readiness.metrics["missingness_target_population_restricted"] == 1.0
    assert "missingness_partially_recoverable" in readiness.warnings
    assert "missingness_bounds_or_sensitivity_required" in readiness.warnings
    assert "missingness_target_population_restricted" in readiness.warnings
    assert "access_restricted_estimand_only" in readiness.warnings


def test_ir_facades_export_administrative_missingness_taxonomy() -> None:
    assert RootAdministrativeMissingnessClass is AdministrativeMissingnessClass
    assert AnalyticsAdministrativeMissingnessClass is AdministrativeMissingnessClass
    assert RootMissingnessAssessmentReport is MissingnessAssessmentReport
    assert AnalyticsMissingnessAssessmentReport is MissingnessAssessmentReport


def test_canonical_artifacts_round_trip_via_store(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    proof = proof_bundle_from_identification_result(
        SimpleNamespace(
            status=IdentificationStatus.IDENTIFIED,
            algorithm_version="id_v1",
            estimand_ast=None,
            trace=["rule1"],
            query_str="P(Y|do(X))",
            required_distributions=[],
        )
    )
    bounds = bounds_bundle_from_bounds_report(
        BoundsReport(
            estimand_type="ate",
            results=[_partial(-0.2, 0.4, method=BoundMethod.MANSKI)],
        )
    )
    readiness = build_data_readiness_report(
        sample_size=120,
        measurement_quality="known_good",
        fallback_data_available=True,
    )

    proof_ref = persist_proof_bundle(_ensure_ir_artifact_store(store), proof)
    bounds_ref = persist_bounds_bundle(_ensure_ir_artifact_store(store), bounds)
    readiness_ref = persist_data_readiness_report(_ensure_ir_artifact_store(store), readiness)

    assert load_proof_bundle(_ensure_ir_artifact_store(store), proof_ref) == proof
    assert load_bounds_bundle(_ensure_ir_artifact_store(store), bounds_ref) == bounds
    assert load_data_readiness_report(_ensure_ir_artifact_store(store), readiness_ref) == readiness
