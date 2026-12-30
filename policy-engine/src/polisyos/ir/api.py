"""Machine-readable manifest for the documented IR package facades.

The root :mod:`polisyos.ir` package remains the compatibility boundary for the
widest schema surface. The package facades below are intentionally narrower:

- ``polisyos.ir.analytics`` is a curated convenience facade, not a wildcard
  mirror of every analytics implementation module.
- ``polisyos.ir.kernel`` and ``polisyos.ir.world`` expose their full stable
  contract sets, but now do so lazily to avoid eager import chains.

Tests use this manifest as the export-audit source of truth, and the reference
docs summarize the same package counts and naming rules.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import sys
import warnings
from types import ModuleType
from typing import Any

LazyExportMap = dict[str, tuple[str, str]]

_IR_LEGACY_MODULE_ALIASES: dict[str, tuple[str, bool]] = {}

_IR_LEGACY_AGGREGATE_MODULES: dict[str, tuple[str, ...]] = {}


class _IRLegacyModuleAliasLoader(importlib.abc.Loader):
    def __init__(
        self,
        alias_fqn: str,
        target_fqn: str,
        *,
        package_alias: bool = False,
    ) -> None:
        self._alias_fqn = alias_fqn
        self._target_fqn = target_fqn
        self._package_alias = package_alias

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType:
        _warn_ir_legacy_import(self._alias_fqn, self._target_fqn)
        module = importlib.import_module(self._target_fqn)
        if self._package_alias and not hasattr(module, "__path__"):
            module.__path__ = []
        sys.modules[spec.name] = module
        return module

    def exec_module(self, module: ModuleType) -> None:
        return None


class _IRLegacyAggregateLoader(importlib.abc.Loader):
    def __init__(self, alias_fqn: str, target_fqns: tuple[str, ...]) -> None:
        self._alias_fqn = alias_fqn
        self._target_fqns = target_fqns

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType:
        _warn_ir_legacy_import(self._alias_fqn, ", ".join(self._target_fqns))
        module = ModuleType(spec.name)
        module.__doc__ = (
            "Compatibility aggregate for moved IR reference contracts. "
            "Use polisyos.ir.registry.refs for artifact refs and "
            "polisyos.ir.loading.citations for citation refs."
        )
        module.__package__ = spec.name
        module.__path__ = []

        exported_names: set[str] = set()
        for target_fqn in self._target_fqns:
            target_module = importlib.import_module(target_fqn)
            for name in getattr(target_module, "__all__", ()):
                setattr(module, name, getattr(target_module, name))
                exported_names.add(name)
        module.__all__ = sorted(exported_names)  # type: ignore[attr-defined]
        sys.modules[spec.name] = module
        return module

    def exec_module(self, module: ModuleType) -> None:
        return None


class _IRLegacyModuleAliasFinder(importlib.abc.MetaPathFinder):
    _polisyos_ir_alias_finder = True

    def find_spec(
        self,
        fullname: str,
        path: object | None,
        target: object | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        alias = _IR_LEGACY_MODULE_ALIASES.get(fullname)
        if alias is None:
            target_fqns = _IR_LEGACY_AGGREGATE_MODULES.get(fullname)
            if target_fqns is None:
                return None
            aggregate_loader = _IRLegacyAggregateLoader(fullname, target_fqns)
            spec = importlib.machinery.ModuleSpec(fullname, aggregate_loader, is_package=True)
            spec.submodule_search_locations = []
            return spec
        else:
            target_fqn, package_alias = alias
            loader = _IRLegacyModuleAliasLoader(
                fullname,
                target_fqn,
                package_alias=package_alias,
            )
            spec = importlib.machinery.ModuleSpec(fullname, loader, is_package=package_alias)
            if package_alias:
                spec.submodule_search_locations = []
            return spec


def _warn_ir_legacy_import(alias_fqn: str, target_fqn: str) -> None:
    warnings.warn(
        (
            f"{alias_fqn} is a deprecated IR compatibility import; use {target_fqn} "
            "instead. This shim is scheduled for removal after 2026-12-31; see "
            "docs/archive/reports/REPOSITORY_BEST_IN_CLASS_LAST_MILE_IMPORT_MAP.md"
            "#ir-shell-packages."
        ),
        DeprecationWarning,
        stacklevel=4,
    )


def install_ir_legacy_module_aliases() -> None:
    """Install lazy compatibility aliases for moved IR shell packages."""
    if any(getattr(finder, "_polisyos_ir_alias_finder", False) for finder in sys.meta_path):
        return
    sys.meta_path.insert(0, _IRLegacyModuleAliasFinder())


def resolve_lazy_export(
    name: str,
    *,
    namespace: dict[str, Any],
    exports: LazyExportMap,
) -> object:
    """Resolve one lazily-exported symbol and memoize it in ``namespace``."""
    try:
        module_name, attr_name = exports[name]
    except KeyError as exc:
        module_name = namespace.get("__name__", "<unknown>")
        raise AttributeError(f"module {module_name!r} has no attribute {name!r}") from exc
    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    namespace[name] = value
    return value


def lazy_dir(namespace: dict[str, Any], exports: LazyExportMap) -> list[str]:
    """Return a stable ``dir()`` view for lazy facades."""
    return sorted(set(namespace) | set(exports))


type RegistryItemId = str
"""Canonical registry item key used by fragment composition/linker diagnostics."""

IR_NAMING_CONVENTIONS: dict[str, str] = {
    "_id": (
        "Stable domain identifier stored in payloads and used for referential integrity. "
        "Prefer '*_id' for author-controlled identifiers such as policy_id or slot_id."
    ),
    "_ref": (
        "Typed reference to another persisted artifact or contract boundary. "
        "Inside IR prefer ArtifactRefModel or typed '*Ref' wrappers; reserve raw "
        "'ArtifactRef' naming for core/runtime CAS manifests."
    ),
    "*_key": (
        "Derived lookup or cache key computed from canonical content. "
        "Keys must be reproducible and never double as mutable business identifiers."
    ),
    "ArtifactRef": (
        "Reserved for runtime/core manifest types. IR contracts should expose "
        "ArtifactRefModel or typed '*Ref' classes instead of untyped ArtifactRef payloads."
    ),
    "RegistryItemId": (
        "Conceptual label for registry fragment item keys used in composition, linker, "
        "and diagnostics. It is not a separate wire-format object."
    ),
}

ANALYTICS_FACADE_EXPORTS: dict[str, tuple[str, str]] = {
    "load_fairness_audit_report": (
        "polisyos.ir.analytics.fairness_audit_report",
        "load_fairness_audit_report",
    ),
    "causal_graph_reconciliation_source_matches": (
        "polisyos.ir.analytics.causal_graph",
        "causal_graph_reconciliation_source_matches",
    ),
    "EstimandAST": ("polisyos.ir.analytics.estimand", "EstimandAST"),
    "load_estimand_ast": ("polisyos.ir.analytics.estimand", "load_estimand_ast"),
    "MethodOutputBindingIdentity": (
        "polisyos.ir.analytics.uncertainty",
        "MethodOutputBindingIdentity",
    ),
    "UncertaintyCompatibilityError": (
        "polisyos.ir.analytics.uncertainty",
        "UncertaintyCompatibilityError",
    ),
    "UncertaintyJoinHandoff": ("polisyos.ir.analytics.uncertainty", "UncertaintyJoinHandoff"),
    "UncertaintyJoinSource": ("polisyos.ir.analytics.uncertainty", "UncertaintyJoinSource"),
    "prepare_uncertainty_join": ("polisyos.ir.analytics.uncertainty", "prepare_uncertainty_join"),
    "graph_content_sha256": ("polisyos.ir.analytics.causal_graph", "graph_content_sha256"),
    "transportability_candidate_query_sha256": (
        "polisyos.ir.analytics.transportability",
        "transportability_candidate_query_sha256",
    ),
    "load_data_readiness_report": ("polisyos.ir.analytics.causal", "load_data_readiness_report"),
    "BoundMethod": ("polisyos.ir.analytics.partial_identification", "BoundMethod"),
    "BoundsBundle": ("polisyos.ir.analytics.partial_identification", "BoundsBundle"),
    "BoundSoundnessLevel": ("polisyos.ir.analytics.partial_identification", "BoundSoundnessLevel"),
    "BinaryRiskSensitivityCandidate": (
        "polisyos.ir.analytics.sensitivity",
        "BinaryRiskSensitivityCandidate",
    ),
    "BinaryRiskSensitivityResult": (
        "polisyos.ir.analytics.sensitivity",
        "BinaryRiskSensitivityResult",
    ),
    "SensitivityResult": ("polisyos.ir.analytics.sensitivity", "SensitivityResult"),
    "load_sensitivity_result": (
        "polisyos.ir.analytics.sensitivity",
        "load_sensitivity_result",
    ),
    "persist_sensitivity_result": (
        "polisyos.ir.analytics.sensitivity",
        "persist_sensitivity_result",
    ),
    "validate_binary_event_estimand": (
        "polisyos.ir.analytics.sensitivity",
        "validate_binary_event_estimand",
    ),
    "AccessTier": ("polisyos.ir.analytics.data_views", "AccessTier"),
    "AdmittedClaimAdjudicationBatch": (
        "polisyos.ir.analytics.literature",
        "AdmittedClaimAdjudicationBatch",
    ),
    "BacktestReport": ("polisyos.ir.analytics.backtest", "BacktestReport"),
    "MetricBiasDiagnostic": ("polisyos.ir.analytics.backtest", "MetricBiasDiagnostic"),
    "BacktestScenario": ("polisyos.ir.analytics.backtest", "BacktestScenario"),
    "BiasDirection": ("polisyos.ir.analytics.backtest", "BiasDirection"),
    "load_backtest_report_candidate": (
        "polisyos.ir.analytics.backtest",
        "load_backtest_report_candidate",
    ),
    "BacktestFixedUnitTransform": (
        "polisyos.ir.analytics.backtest_pooling",
        "BacktestFixedUnitTransform",
    ),
    "BacktestPoolingMeasure": ("polisyos.ir.analytics.backtest_pooling", "BacktestPoolingMeasure"),
    "BacktestPoolingMember": ("polisyos.ir.analytics.backtest_pooling", "BacktestPoolingMember"),
    "BacktestPoolingPolicy": ("polisyos.ir.analytics.backtest_pooling", "BacktestPoolingPolicy"),
    "BacktestPoolingPolicyRef": (
        "polisyos.ir.analytics.backtest_pooling",
        "BacktestPoolingPolicyRef",
    ),
    "BacktestPoolingProjection": (
        "polisyos.ir.analytics.backtest_pooling",
        "BacktestPoolingProjection",
    ),
    "SelectedDefinitionRef": ("polisyos.ir.analytics.backtest_pooling", "SelectedDefinitionRef"),
    "load_backtest_pooling_policy": (
        "polisyos.ir.analytics.backtest_pooling",
        "load_backtest_pooling_policy",
    ),
    "pooling_policy_edge": ("polisyos.ir.analytics.backtest_pooling", "pooling_policy_edge"),
    "project_backtest_pooling": (
        "polisyos.ir.analytics.backtest_pooling",
        "project_backtest_pooling",
    ),
    "read_selected_inputs": ("polisyos.ir.analytics.backtest_pooling", "read_selected_inputs"),
    "verify_pooling_policy_edge": (
        "polisyos.ir.analytics.backtest_pooling",
        "verify_pooling_policy_edge",
    ),
    "AdministrativeMissingnessClass": (
        "polisyos.ir.analytics.administrative_missingness",
        "AdministrativeMissingnessClass",
    ),
    "AdministrativeMissingnessDirection": (
        "polisyos.ir.analytics.administrative_missingness",
        "AdministrativeMissingnessDirection",
    ),
    "AdministrativeMissingnessMetadata": (
        "polisyos.ir.analytics.administrative_missingness",
        "AdministrativeMissingnessMetadata",
    ),
    "AdministrativeMissingnessScenarioFamily": (
        "polisyos.ir.analytics.administrative_missingness",
        "AdministrativeMissingnessScenarioFamily",
    ),
    "AdministrativeMissingnessUnitScope": (
        "polisyos.ir.analytics.administrative_missingness",
        "AdministrativeMissingnessUnitScope",
    ),
    "AlignmentReport": (
        "polisyos.ir.analytics.alignment_certification",
        "AlignmentReport",
    ),
    "ABMBifurcationReport": (
        "polisyos.ir.analytics.phase4_dynamics",
        "ABMBifurcationReport",
    ),
    "ABMIdentifiabilityCertificate": (
        "polisyos.ir.analytics.phase4_dynamics",
        "ABMIdentifiabilityCertificate",
    ),
    "ABMResult": ("polisyos.ir.analytics.phase4_dynamics", "ABMResult"),
    "ABMResultRef": ("polisyos.ir.registry.refs", "ABMResultRef"),
    "CausalCredibility": (
        "polisyos.ir.analytics.literature",
        "CausalCredibility",
    ),
    "CausalDiscoveryReport": (
        "polisyos.ir.analytics.causal_discovery",
        "CausalDiscoveryReport",
    ),
    "CausalBridgeTarget": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "CausalBridgeTarget",
    ),
    "CausalBlockBridge": (
        "polisyos.ir.analytics.network_generative",
        "CausalBlockBridge",
    ),
    "BlockSupportReport": (
        "polisyos.ir.analytics.network_generative",
        "BlockSupportReport",
    ),
    "CausalBlockBridgeRef": (
        "polisyos.ir.registry.refs",
        "CausalBlockBridgeRef",
    ),
    "CausalNexGraphBridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "CausalNexGraphBridge",
    ),
    "CausalEdge": ("polisyos.ir.analytics.causal_graph", "CausalEdge"),
    "CausalEffectReport": ("polisyos.ir.analytics.causal", "CausalEffectReport"),
    "CausalGraphModel": ("polisyos.ir.analytics.causal_graph", "CausalGraphModel"),
    "ClaimAdjudicationInputBatch": (
        "polisyos.ir.analytics.literature",
        "ClaimAdjudicationInputBatch",
    ),
    "ClaimAdjudicationInputItem": (
        "polisyos.ir.analytics.literature",
        "ClaimAdjudicationInputItem",
    ),
    "ClaimAdjudicationResult": (
        "polisyos.ir.analytics.literature",
        "ClaimAdjudicationResult",
    ),
    "ClaimType": (
        "polisyos.ir.analytics.literature",
        "ClaimType",
    ),
    "ClaimVocabularyAxisStatus": (
        "polisyos.ir.analytics.literature",
        "ClaimVocabularyAxisStatus",
    ),
    "CausalInterventionSpec": (
        "polisyos.ir.analytics.causal_queries",
        "CausalInterventionSpec",
    ),
    "CausalAttributionSpec": (
        "polisyos.ir.analytics.causal_queries",
        "CausalAttributionSpec",
    ),
    "CausalContrastRegime": (
        "polisyos.ir.analytics.causal_queries",
        "CausalContrastRegime",
    ),
    "CausalContrastSpec": (
        "polisyos.ir.analytics.causal_queries",
        "CausalContrastSpec",
    ),
    "CausalRegime": ("polisyos.ir.analytics.causal_queries", "CausalRegime"),
    "CausalMethod": ("polisyos.ir.analytics.causal", "CausalMethod"),
    "CausalModelEnsemble": (
        "polisyos.ir.analytics.causal_ensemble",
        "CausalModelEnsemble",
    ),
    "CausalQuery": ("polisyos.ir.analytics.causal_queries", "CausalQuery"),
    "CausalResultKind": ("polisyos.ir.analytics.causal_queries", "CausalResultKind"),
    "CausalEstimatorInterval": ("polisyos.ir.analytics.causal_queries", "CausalEstimatorInterval"),
    "CausalQueryResult": (
        "polisyos.ir.analytics.causal_queries",
        "CausalQueryResult",
    ),
    "CausalRunSnapshot": (
        "polisyos.ir.analytics.causal_run_snapshot",
        "CausalRunSnapshot",
    ),
    "CohortDimension": ("polisyos.ir.analytics.distributional", "CohortDimension"),
    "CohortImpact": ("polisyos.ir.analytics.distributional", "CohortImpact"),
    "DataFilter": ("polisyos.ir.analytics.data_views", "DataFilter"),
    "DataViewRequest": ("polisyos.ir.analytics.data_views", "DataViewRequest"),
    "DataViewType": ("polisyos.ir.analytics.data_views", "DataViewType"),
    "DesignFamily": ("polisyos.ir.analytics.literature", "DesignFamily"),
    "DiagnosticTest": ("polisyos.ir.analytics.causal", "DiagnosticTest"),
    "DetectorResult": (
        "polisyos.ir.analytics.shift_diagnostics",
        "DetectorResult",
    ),
    "DoWhyGraphBridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "DoWhyGraphBridge",
    ),
    "DimensionBreakdown": (
        "polisyos.ir.analytics.distributional",
        "DimensionBreakdown",
    ),
    "DistributionFamily": ("polisyos.ir.analytics.uncertainty", "DistributionFamily"),
    "DependentSensitivityAnalysisBundle": (
        "polisyos.ir.analytics.dependent_sensitivity",
        "DependentSensitivityAnalysisBundle",
    ),
    "DependentSensitivityAnalysisBundleRef": (
        "polisyos.ir.analytics.dependent_sensitivity",
        "DependentSensitivityAnalysisBundleRef",
    ),
    "DependentSensitivityResult": (
        "polisyos.ir.analytics.dependent_sensitivity",
        "DependentSensitivityResult",
    ),
    "DependentSensitivityResultRef": (
        "polisyos.ir.analytics.dependent_sensitivity",
        "DependentSensitivityResultRef",
    ),
    "RiskOfBias": (
        "polisyos.ir.analytics.literature",
        "RiskOfBias",
    ),
    "SensitivityAnalysisBundle": (
        "polisyos.ir.analytics.sensitivity",
        "SensitivityAnalysisBundle",
    ),
    "SensitivityAnalysisIndex": (
        "polisyos.ir.analytics.sensitivity",
        "SensitivityAnalysisIndex",
    ),
    "SourceBasis": ("polisyos.ir.analytics.literature", "SourceBasis"),
    "SupportStatus": (
        "polisyos.ir.analytics.literature",
        "SupportStatus",
    ),
    "load_ate_inference_basis": (
        "polisyos.ir.analytics.hte",
        "load_ate_inference_basis",
    ),
    "load_hte_outcome": ("polisyos.ir.analytics.hte", "load_hte_outcome"),
    "load_hte_result_v2": ("polisyos.ir.analytics.hte", "load_hte_result_v2"),
    "load_hte_point_result": ("polisyos.ir.analytics.hte", "load_hte_point_result"),
    "load_hte_refusal_diagnostic": (
        "polisyos.ir.analytics.hte",
        "load_hte_refusal_diagnostic",
    ),
    "load_dependent_sensitivity_result": (
        "polisyos.ir.analytics.dependent_sensitivity",
        "load_dependent_sensitivity_result",
    ),
    "persist_ate_inference_basis": (
        "polisyos.ir.analytics.hte",
        "persist_ate_inference_basis",
    ),
    "persist_hte_outcome": ("polisyos.ir.analytics.hte", "persist_hte_outcome"),
    "persist_hte_result_v2": ("polisyos.ir.analytics.hte", "persist_hte_result_v2"),
    "persist_hte_point_result": (
        "polisyos.ir.analytics.hte",
        "persist_hte_point_result",
    ),
    "persist_hte_refusal_diagnostic": (
        "polisyos.ir.analytics.hte",
        "persist_hte_refusal_diagnostic",
    ),
    "persist_dependent_sensitivity_result": (
        "polisyos.ir.analytics.dependent_sensitivity",
        "persist_dependent_sensitivity_result",
    ),
    "DistributionalReport": (
        "polisyos.ir.analytics.distributional",
        "DistributionalReport",
    ),
    "modeled_cohort_denominator_metadata": (
        "polisyos.ir.analytics.distributional",
        "modeled_cohort_denominator_metadata",
    ),
    "reconcile_modeled_cohort_denominator": (
        "polisyos.ir.analytics.distributional",
        "reconcile_modeled_cohort_denominator",
    ),
    "EvidenceStrength": ("polisyos.ir.analytics.literature", "EvidenceStrength"),
    "VersionedClaimVocabularyEnvelope": (
        "polisyos.ir.analytics.literature",
        "VersionedClaimVocabularyEnvelope",
    ),
    "adapt_legacy_claim_occurrence_as_v2_absence": (
        "polisyos.ir.analytics.literature",
        "adapt_legacy_claim_occurrence_as_v2_absence",
    ),
    "CounterfactualLawEstimate": (
        "polisyos.ir.analytics.endogenous_inequality",
        "CounterfactualLawEstimate",
    ),
    "CounterfactualLawLabel": (
        "polisyos.ir.analytics.endogenous_inequality",
        "CounterfactualLawLabel",
    ),
    "EndogenousGroupDecompositionStatus": (
        "polisyos.ir.analytics.endogenous_inequality",
        "EndogenousGroupDecompositionStatus",
    ),
    "EndogenousGroupInequalityDecompositionRef": (
        "polisyos.ir.registry.refs",
        "EndogenousGroupInequalityDecompositionRef",
    ),
    "EndogenousGroupInequalityDecompositionResult": (
        "polisyos.ir.analytics.endogenous_inequality",
        "EndogenousGroupInequalityDecompositionResult",
    ),
    "ReferencePopulation": (
        "polisyos.ir.analytics.endogenous_inequality",
        "ReferencePopulation",
    ),
    "OperatingCharacteristicKey": (
        "polisyos.ir.analytics.shift_diagnostics",
        "OperatingCharacteristicKey",
    ),
    "OperatingCharacteristicLibrary": (
        "polisyos.ir.analytics.shift_diagnostics",
        "OperatingCharacteristicLibrary",
    ),
    "OperatingCharacteristicRecord": (
        "polisyos.ir.analytics.shift_diagnostics",
        "OperatingCharacteristicRecord",
    ),
    "ReadinessImpact": (
        "polisyos.ir.analytics.shift_diagnostics",
        "ReadinessImpact",
    ),
    "ScalarEstimandEstimate": (
        "polisyos.ir.analytics.endogenous_inequality",
        "ScalarEstimandEstimate",
    ),
    "ShiftComponent": (
        "polisyos.ir.analytics.shift_diagnostics",
        "ShiftComponent",
    ),
    "ShiftDiagnosticReport": (
        "polisyos.ir.analytics.shift_diagnostics",
        "ShiftDiagnosticReport",
    ),
    "ShiftDiagnosticReportRef": (
        "polisyos.ir.registry.refs",
        "ShiftDiagnosticReportRef",
    ),
    "SensitivityAnalysisBundleRef": (
        "polisyos.ir.registry.refs",
        "SensitivityAnalysisBundleRef",
    ),
    "ExplanationBundleRef": (
        "polisyos.ir.registry.refs",
        "ExplanationBundleRef",
    ),
    "JudgeVerdictRef": (
        "polisyos.ir.registry.refs",
        "JudgeVerdictRef",
    ),
    "DriftReadinessRef": (
        "polisyos.ir.registry.refs",
        "DriftReadinessRef",
    ),
    "MetricValidationReport": (
        "polisyos.ir.analytics.metric_validation_report",
        "MetricValidationReport",
    ),
    "FairnessAuditReport": (
        "polisyos.ir.analytics.fairness_audit_report",
        "FairnessAuditReport",
    ),
    "MissingnessAssessmentProvenance": (
        "polisyos.ir.analytics.administrative_missingness",
        "MissingnessAssessmentProvenance",
    ),
    "MissingnessAssessmentReport": (
        "polisyos.ir.analytics.administrative_missingness",
        "MissingnessAssessmentReport",
    ),
    "MissingnessAssessmentStatus": (
        "polisyos.ir.analytics.administrative_missingness",
        "MissingnessAssessmentStatus",
    ),
    "MissingnessEstimandRisk": (
        "polisyos.ir.analytics.administrative_missingness",
        "MissingnessEstimandRisk",
    ),
    "MissingnessEvidenceItem": (
        "polisyos.ir.analytics.administrative_missingness",
        "MissingnessEvidenceItem",
    ),
    "EdgeMark": ("polisyos.ir.analytics.causal_graph", "EdgeMark"),
    "EdgeSource": ("polisyos.ir.analytics.causal_graph", "EdgeSource"),
    "EconMLDesignBridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "EconMLDesignBridge",
    ),
    "EnsembleMember": ("polisyos.ir.analytics.causal_ensemble", "EnsembleMember"),
    "EstimationStatus": ("polisyos.ir.analytics.causal", "EstimationStatus"),
    "FeatureImportance": ("polisyos.ir.analytics.hte", "FeatureImportance"),
    "FiniteStrategicPayoffTable": (
        "polisyos.ir.analytics.strategic",
        "FiniteStrategicPayoffTable",
    ),
    "LatentConfounderContract": (
        "polisyos.ir.analytics.representation_learning",
        "LatentConfounderContract",
    ),
    "RepresentationLearningResult": (
        "polisyos.ir.analytics.representation_learning",
        "RepresentationLearningResult",
    ),
    "RepresentationModelFamily": (
        "polisyos.ir.analytics.representation_learning",
        "RepresentationModelFamily",
    ),
    "GraphType": ("polisyos.ir.analytics.causal_graph", "GraphType"),
    "ATEInferenceBasis": ("polisyos.ir.analytics.hte", "ATEInferenceBasis"),
    "HTEIntervalOutcome": ("polisyos.ir.analytics.hte", "HTEIntervalOutcome"),
    "HTEOutcome": ("polisyos.ir.analytics.hte", "HTEOutcome"),
    "HTEPointEstimate": ("polisyos.ir.analytics.hte", "HTEPointEstimate"),
    "HTEPointOutcome": ("polisyos.ir.analytics.hte", "HTEPointOutcome"),
    "HTEPointResult": ("polisyos.ir.analytics.hte", "HTEPointResult"),
    "HTEResultEvidenceRef": ("polisyos.ir.registry.refs", "HTEResultEvidenceRef"),
    "HTERefusalDiagnostic": ("polisyos.ir.analytics.hte", "HTERefusalDiagnostic"),
    "HTERefusalOutcome": ("polisyos.ir.analytics.hte", "HTERefusalOutcome"),
    "HTEResourceExecutionEvidenceV1": (
        "polisyos.ir.analytics.hte",
        "HTEResourceExecutionEvidenceV1",
    ),
    "HTETargetRelationV1": ("polisyos.ir.analytics.hte", "HTETargetRelationV1"),
    "ATEInferenceBasisRef": ("polisyos.ir.registry.refs", "ATEInferenceBasisRef"),
    "HTEInputSourceRef": ("polisyos.ir.registry.refs", "HTEInputSourceRef"),
    "HTEOutcomeRef": ("polisyos.ir.registry.refs", "HTEOutcomeRef"),
    "HTEPhysicalSourceMaterializationBindingRef": (
        "polisyos.ir.registry.refs",
        "HTEPhysicalSourceMaterializationBindingRef",
    ),
    "HTEPointResultRef": ("polisyos.ir.registry.refs", "HTEPointResultRef"),
    "HTEResourcePolicyRef": ("polisyos.ir.registry.refs", "HTEResourcePolicyRef"),
    "HTERefusalDiagnosticRef": ("polisyos.ir.registry.refs", "HTERefusalDiagnosticRef"),
    "MethodExecutionEvidenceRef": ("polisyos.ir.registry.refs", "MethodExecutionEvidenceRef"),
    "MethodResultEvidenceRef": ("polisyos.ir.registry.refs", "MethodResultEvidenceRef"),
    "OwnedAttemptAnchorRef": ("polisyos.ir.registry.refs", "OwnedAttemptAnchorRef"),
    "SearchUncertaintyTaskBindingRef": (
        "polisyos.ir.registry.refs",
        "SearchUncertaintyTaskBindingRef",
    ),
    "HTEResult": ("polisyos.ir.analytics.hte", "HTEResult"),
    "ImpactDirection": ("polisyos.ir.analytics.distributional", "ImpactDirection"),
    "EnvironmentShiftType": (
        "polisyos.ir.analytics.invariance",
        "EnvironmentShiftType",
    ),
    "InvarianceMethod": ("polisyos.ir.analytics.invariance", "InvarianceMethod"),
    "InvarianceResult": ("polisyos.ir.analytics.invariance", "InvarianceResult"),
    "InvarianceVerdict": ("polisyos.ir.analytics.invariance", "InvarianceVerdict"),
    "RegimeShiftIdentificationCertificate": (
        "polisyos.ir.analytics.invariance",
        "RegimeShiftIdentificationCertificate",
    ),
    "RegimeShiftIdentificationCertificateRef": (
        "polisyos.ir.registry.refs",
        "RegimeShiftIdentificationCertificateRef",
    ),
    "MultiEnvironmentCausalContract": (
        "polisyos.ir.analytics.invariance",
        "MultiEnvironmentCausalContract",
    ),
    "DPUtilityManifest": (
        "polisyos.ir.analytics.privacy_transportability",
        "DPUtilityManifest",
    ),
    "PrivacyAwareTransportCertificate": (
        "polisyos.ir.analytics.privacy_transportability",
        "PrivacyAwareTransportCertificate",
    ),
    "PrivacyAwareTransportCertificateRef": (
        "polisyos.ir.registry.refs",
        "PrivacyAwareTransportCertificateRef",
    ),
    "PrivacyObservedMode": (
        "polisyos.ir.analytics.privacy_transportability",
        "PrivacyObservedMode",
    ),
    "InterventionSpec": ("polisyos.ir.analytics.causal_queries", "InterventionSpec"),
    "InterventionType": ("polisyos.ir.analytics.causal_queries", "InterventionType"),
    "InterventionCertificate": (
        "polisyos.ir.analytics.interventions",
        "InterventionCertificate",
    ),
    "InterventionQuery": (
        "polisyos.ir.analytics.interventions",
        "InterventionQuery",
    ),
    "ExposureMappingType": (
        "polisyos.ir.analytics.interference",
        "ExposureMappingType",
    ),
    "InteractionComplex": ("polisyos.ir.analytics.interference", "InteractionComplex"),
    "InteractionComplexRef": ("polisyos.ir.registry.refs", "InteractionComplexRef"),
    "InterferenceCertificate": (
        "polisyos.ir.analytics.interference",
        "InterferenceCertificate",
    ),
    "InterferenceCertificateRef": (
        "polisyos.ir.registry.refs",
        "InterferenceCertificateRef",
    ),
    "InterferenceEffectDecomposition": (
        "polisyos.ir.analytics.interference",
        "InterferenceEffectDecomposition",
    ),
    "InterferenceMethod": ("polisyos.ir.analytics.interference", "InterferenceMethod"),
    "MAUPInvarianceCertificate": (
        "polisyos.ir.analytics.interference",
        "MAUPInvarianceCertificate",
    ),
    "MAUPInvarianceCertificateRef": (
        "polisyos.ir.registry.refs",
        "MAUPInvarianceCertificateRef",
    ),
    "MAUPPartitionCheck": ("polisyos.ir.analytics.interference", "MAUPPartitionCheck"),
    "NetworkInterferenceReport": (
        "polisyos.ir.analytics.interference",
        "NetworkInterferenceReport",
    ),
    "SpatialResult": ("polisyos.ir.analytics.interference", "SpatialResult"),
    "ProofKernelInterventionType": (
        "polisyos.ir.analytics.interventions",
        "ProofKernelInterventionType",
    ),
    "IntervalSemantics": ("polisyos.ir.analytics.uncertainty", "IntervalSemantics"),
    "CausalDecisionProcessType": (
        "polisyos.ir.analytics.causal_rl",
        "CausalDecisionProcessType",
    ),
    "CausalRLContract": ("polisyos.ir.analytics.causal_rl", "CausalRLContract"),
    "CausalRLResult": ("polisyos.ir.analytics.causal_rl", "CausalRLResult"),
    "CounterfactualPolicyOptimizationSpec": (
        "polisyos.ir.analytics.causal_rl",
        "CounterfactualPolicyOptimizationSpec",
    ),
    "MechanismFamily": (
        "polisyos.ir.analytics.structural_causal_model",
        "MechanismFamily",
    ),
    "MechanismSource": (
        "polisyos.ir.analytics.structural_causal_model",
        "MechanismSource",
    ),
    "MetricUnit": ("polisyos.ir.analytics.distributional", "MetricUnit"),
    "NodeMechanism": (
        "polisyos.ir.analytics.structural_causal_model",
        "NodeMechanism",
    ),
    "NumericPolicySpec": ("polisyos.ir.analytics.uncertainty", "NumericPolicySpec"),
    "OutcomeComparison": ("polisyos.ir.analytics.backtest", "OutcomeComparison"),
    "PAGIdentificationPolicy": (
        "polisyos.ir.analytics.causal_graph",
        "PAGIdentificationPolicy",
    ),
    "PgmpyGraphBridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "PgmpyGraphBridge",
    ),
    "PlaceboResult": ("polisyos.ir.analytics.causal", "PlaceboResult"),
    "PolicyRecommendation": ("polisyos.ir.analytics.hte", "PolicyRecommendation"),
    "PosteriorParameterSummary": (
        "polisyos.ir.analytics.posterior_summary",
        "PosteriorParameterSummary",
    ),
    "PosteriorPointRole": (
        "polisyos.ir.analytics.posterior_summary",
        "PosteriorPointRole",
    ),
    "PosteriorSummaryRef": (
        "polisyos.ir.analytics.posterior_summary",
        "PosteriorSummaryRef",
    ),
    "PosteriorSummaryV11": (
        "polisyos.ir.analytics.posterior_summary",
        "PosteriorSummaryV11",
    ),
    "PropagationMethod": ("polisyos.ir.analytics.uncertainty", "PropagationMethod"),
    "QueryType": ("polisyos.ir.analytics.causal_queries", "QueryType"),
    "RefutationResult": ("polisyos.ir.analytics.causal", "RefutationResult"),
    "RefutationTestType": ("polisyos.ir.analytics.causal", "RefutationTestType"),
    "JointDecisionCertificate": (
        "polisyos.ir.analytics.recoverability",
        "JointDecisionCertificate",
    ),
    "JointDecisionStatus": (
        "polisyos.ir.analytics.recoverability",
        "JointDecisionStatus",
    ),
    "KernelEstimatorSpec": (
        "polisyos.ir.analytics.kernel_causal",
        "KernelEstimatorSpec",
    ),
    "KernelEstimatorSpecRef": (
        "polisyos.ir.registry.refs",
        "KernelEstimatorSpecRef",
    ),
    "KernelEstimatorTemplate": (
        "polisyos.ir.analytics.kernel_causal",
        "KernelEstimatorTemplate",
    ),
    "KernelLoweringDisposition": (
        "polisyos.ir.analytics.kernel_causal",
        "KernelLoweringDisposition",
    ),
    "KernelSpec": (
        "polisyos.ir.analytics.kernel_causal",
        "KernelSpec",
    ),
    "KernelTargetRepresentation": (
        "polisyos.ir.analytics.kernel_causal",
        "KernelTargetRepresentation",
    ),
    "RecoverabilityCertificate": (
        "polisyos.ir.analytics.recoverability",
        "RecoverabilityCertificate",
    ),
    "RecoverabilityCertificateStatus": (
        "polisyos.ir.analytics.recoverability",
        "RecoverabilityCertificateStatus",
    ),
    "SurveyRakingIteration": (
        "polisyos.ir.analytics.survey_raking",
        "SurveyRakingIteration",
    ),
    "SurveyRakingCategoryDiagnostic": (
        "polisyos.ir.analytics.survey_raking",
        "SurveyRakingCategoryDiagnostic",
    ),
    "SurveyRakingDiagnosticReport": (
        "polisyos.ir.analytics.survey_raking",
        "SurveyRakingDiagnosticReport",
    ),
    "SurveyAssumptionComponent": (
        "polisyos.ir.analytics.survey_quality",
        "SurveyAssumptionComponent",
    ),
    "SurveyAssumptionLayer": (
        "polisyos.ir.analytics.survey_quality",
        "SurveyAssumptionLayer",
    ),
    "SurveyAssumptionStatus": (
        "polisyos.ir.analytics.survey_quality",
        "SurveyAssumptionStatus",
    ),
    "SurveyRequestedRegime": (
        "polisyos.ir.analytics.survey_quality",
        "SurveyRequestedRegime",
    ),
    "SurveyValidatedRegime": (
        "polisyos.ir.analytics.survey_quality",
        "SurveyValidatedRegime",
    ),
    "SurveyVarianceMode": (
        "polisyos.ir.analytics.survey_quality",
        "SurveyVarianceMode",
    ),
    "SurveyQualityCertificate": (
        "polisyos.ir.analytics.survey_quality",
        "SurveyQualityCertificate",
    ),
    "SurveyQualityCertificateRef": (
        "polisyos.ir.registry.refs",
        "SurveyQualityCertificateRef",
    ),
    "MicrosimCalibrationReport": (
        "polisyos.ir.analytics.microsim_calibration",
        "MicrosimCalibrationReport",
    ),
    "MicrosimCalibrationReportRef": (
        "polisyos.ir.registry.refs",
        "MicrosimCalibrationReportRef",
    ),
    "DynamicMicrosimValidationReport": (
        "polisyos.ir.analytics.phase4_dynamics",
        "DynamicMicrosimValidationReport",
    ),
    "DynamicMicrosimValidationReportRef": (
        "polisyos.ir.registry.refs",
        "DynamicMicrosimValidationReportRef",
    ),
    "DependenceStructure": (
        "polisyos.ir.analytics.dependence_structure",
        "DependenceStructure",
    ),
    "DependenceStructureRef": (
        "polisyos.ir.registry.refs",
        "DependenceStructureRef",
    ),
    "MobilityReport": (
        "polisyos.ir.analytics.mobility",
        "MobilityReport",
    ),
    "MobilityReportRef": (
        "polisyos.ir.registry.refs",
        "MobilityReportRef",
    ),
    "RecourseAction": ("polisyos.ir.analytics.recourse", "RecourseAction"),
    "RecourseActionType": ("polisyos.ir.analytics.recourse", "RecourseActionType"),
    "RecourseFeasibility": ("polisyos.ir.analytics.recourse", "RecourseFeasibility"),
    "RecoursePlan": ("polisyos.ir.analytics.recourse", "RecoursePlan"),
    "RecourseReport": ("polisyos.ir.analytics.recourse", "RecourseReport"),
    "CounterfactualExplanation": (
        "polisyos.ir.analytics.recourse",
        "CounterfactualExplanation",
    ),
    "ContrastiveExplanation": (
        "polisyos.ir.analytics.recourse",
        "ContrastiveExplanation",
    ),
    "MeanFieldEquilibriumCertificate": (
        "polisyos.ir.analytics.strategic",
        "MeanFieldEquilibriumCertificate",
    ),
    "MeanFieldMacroSimulationConfig": (
        "polisyos.ir.analytics.strategic",
        "MeanFieldMacroSimulationConfig",
    ),
    "MeanFieldPerturbationSpec": (
        "polisyos.ir.analytics.strategic",
        "MeanFieldPerturbationSpec",
    ),
    "PerformativeInstabilityReason": (
        "polisyos.ir.analytics.strategic",
        "PerformativeInstabilityReason",
    ),
    "PerformativeLoopAnalysisScope": (
        "polisyos.ir.analytics.strategic",
        "PerformativeLoopAnalysisScope",
    ),
    "PerformativeLoopCertificate": (
        "polisyos.ir.analytics.strategic",
        "PerformativeLoopCertificate",
    ),
    "PerformativeLoopProofFamily": (
        "polisyos.ir.analytics.strategic",
        "PerformativeLoopProofFamily",
    ),
    "PerformativeLoopRecommendedAction": (
        "polisyos.ir.analytics.strategic",
        "PerformativeLoopRecommendedAction",
    ),
    "PerformativeLoopStabilityStatus": (
        "polisyos.ir.analytics.strategic",
        "PerformativeLoopStabilityStatus",
    ),
    "PerformativeLoopWitnessStrength": (
        "polisyos.ir.analytics.strategic",
        "PerformativeLoopWitnessStrength",
    ),
    "PerformativeShiftSummary": (
        "polisyos.ir.analytics.strategic",
        "PerformativeShiftSummary",
    ),
    "StrategicAdmissibilityRecord": (
        "polisyos.ir.analytics.strategic",
        "StrategicAdmissibilityRecord",
    ),
    "StrategicDecompositionCertificate": (
        "polisyos.ir.analytics.strategic",
        "StrategicDecompositionCertificate",
    ),
    "StrategicDecompositionFailureCard": (
        "polisyos.ir.analytics.strategic",
        "StrategicDecompositionFailureCard",
    ),
    "StrategicDecompositionSemantics": (
        "polisyos.ir.analytics.strategic",
        "StrategicDecompositionSemantics",
    ),
    "StrategicDecompositionStatus": (
        "polisyos.ir.analytics.strategic",
        "StrategicDecompositionStatus",
    ),
    "StrategicEquilibriumDescriptor": (
        "polisyos.ir.analytics.strategic",
        "StrategicEquilibriumDescriptor",
    ),
    "StrategicEquilibriumConcept": (
        "polisyos.ir.analytics.strategic",
        "StrategicEquilibriumConcept",
    ),
    "StrategicFallbackMode": (
        "polisyos.ir.analytics.strategic",
        "StrategicFallbackMode",
    ),
    "load_strategic_closure_summary": (
        "polisyos.ir.analytics.strategic",
        "load_strategic_closure_summary",
    ),
    "load_strategic_selection_evidence": (
        "polisyos.ir.analytics.strategic",
        "load_strategic_selection_evidence",
    ),
    "scope_strategic_diagnostics": (
        "polisyos.ir.analytics.strategic",
        "scope_strategic_diagnostics",
    ),
    "StrategicGameClass": (
        "polisyos.ir.analytics.strategic",
        "StrategicGameClass",
    ),
    "StrategicResponseBundle": (
        "polisyos.ir.analytics.strategic",
        "StrategicResponseBundle",
    ),
    "StrategicSCM": ("polisyos.ir.analytics.strategic", "StrategicSCM"),
    "StrategicSolutionConcept": (
        "polisyos.ir.analytics.strategic",
        "StrategicSolutionConcept",
    ),
    "StrategicTractabilityClass": (
        "polisyos.ir.analytics.strategic",
        "StrategicTractabilityClass",
    ),
    "StructuralCausalModelSpec": (
        "polisyos.ir.analytics.structural_causal_model",
        "StructuralCausalModelSpec",
    ),
    "SubgroupEffect": ("polisyos.ir.analytics.hte", "SubgroupEffect"),
    "SystematicBias": ("polisyos.ir.analytics.backtest", "SystematicBias"),
    "TargetingRule": ("polisyos.ir.analytics.hte", "TargetingRule"),
    "TemporalDiscoveryMethod": (
        "polisyos.ir.analytics.temporal_frontier",
        "TemporalDiscoveryMethod",
    ),
    "DynamicProcessFamily": (
        "polisyos.ir.analytics.temporal_frontier",
        "DynamicProcessFamily",
    ),
    "EquivalenceClassType": (
        "polisyos.ir.analytics.temporal_frontier",
        "EquivalenceClassType",
    ),
    "TemporalDiscoveryFrontierReport": (
        "polisyos.ir.analytics.temporal_frontier",
        "TemporalDiscoveryFrontierReport",
    ),
    "TemporalDiscoveryEdge": (
        "polisyos.ir.analytics.temporal_frontier",
        "TemporalDiscoveryEdge",
    ),
    "TigramiteEdge": ("polisyos.ir.analytics.ecosystem_bridges", "TigramiteEdge"),
    "TigramitePCMCIBridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "TigramitePCMCIBridge",
    ),
    "TransportabilityResult": (
        "polisyos.ir.analytics.transportability",
        "TransportabilityResult",
    ),
    "TruthfulnessReceipt": (
        "polisyos.ir.analytics._truthfulness",
        "TruthfulnessReceipt",
    ),
    "TruthfulnessScope": (
        "polisyos.ir.analytics._truthfulness",
        "TruthfulnessScope",
    ),
    "TruthfulnessStatus": (
        "polisyos.ir.analytics._truthfulness",
        "TruthfulnessStatus",
    ),
    "TruthfulnessTier": (
        "polisyos.ir.analytics._truthfulness",
        "TruthfulnessTier",
    ),
    "extract_truthfulness_receipt": (
        "polisyos.ir.analytics._truthfulness",
        "extract_truthfulness_receipt",
    ),
    "parse_truthfulness_scope": (
        "polisyos.ir.analytics._truthfulness",
        "parse_truthfulness_scope",
    ),
    "parse_truthfulness_status": (
        "polisyos.ir.analytics._truthfulness",
        "parse_truthfulness_status",
    ),
    "parse_truthfulness_tier": (
        "polisyos.ir.analytics._truthfulness",
        "parse_truthfulness_tier",
    ),
    "reconcile_truthfulness_tiers": (
        "polisyos.ir.analytics._truthfulness",
        "reconcile_truthfulness_tiers",
    ),
    "truthfulness_depth": (
        "polisyos.ir.analytics._truthfulness",
        "truthfulness_depth",
    ),
    "validate_truthfulness_receipt": (
        "polisyos.ir.analytics._truthfulness",
        "validate_truthfulness_receipt",
    ),
    "ForecastCalibrationMethod": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "ForecastCalibrationMethod",
    ),
    "ForecastCoverageDiagnostic": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "ForecastCoverageDiagnostic",
    ),
    "ForecastIntervalSemantics": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "ForecastIntervalSemantics",
    ),
    "ForecastingUncertaintyBundle": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "ForecastingUncertaintyBundle",
    ),
    "ForecastingUncertaintyBundleV2": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "ForecastingUncertaintyBundleV2",
    ),
    "ForecastShiftTypeAssessment": (
        "polisyos.ir.analytics.regime_shift_forecast",
        "ForecastShiftTypeAssessment",
    ),
    "GEUncertaintyBundle": (
        "polisyos.ir.analytics.welfare",
        "GEUncertaintyBundle",
    ),
    "GEUncertaintyBundleRef": ("polisyos.ir.registry.refs", "GEUncertaintyBundleRef"),
    "GEUncertaintyRepresentation": (
        "polisyos.ir.analytics.welfare",
        "GEUncertaintyRepresentation",
    ),
    "FanChartSpec": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "FanChartSpec",
    ),
    "ReconciliationCertificate": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "ReconciliationCertificate",
    ),
    "ReconciliationMethod": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "ReconciliationMethod",
    ),
    "ReconciliationStatus": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "ReconciliationStatus",
    ),
    "HorizonInterval": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "HorizonInterval",
    ),
    "HorizonPolicySpec": (
        "polisyos.ir.analytics.forecasting_uncertainty",
        "HorizonPolicySpec",
    ),
    "RegimeBenchmarkStatus": (
        "polisyos.ir.analytics.regime_shift_forecast",
        "RegimeBenchmarkStatus",
    ),
    "RegimeForecastCalibrationStatus": (
        "polisyos.ir.analytics.regime_shift_forecast",
        "RegimeForecastCalibrationStatus",
    ),
    "RegimeIdentifiabilityStatus": (
        "polisyos.ir.analytics.regime_shift_forecast",
        "RegimeIdentifiabilityStatus",
    ),
    "RegimeModelFamily": (
        "polisyos.ir.analytics.regime_shift_forecast",
        "RegimeModelFamily",
    ),
    "RegimeShiftForecastBundle": (
        "polisyos.ir.analytics.regime_shift_forecast",
        "RegimeShiftForecastBundle",
    ),
    "RegimeShiftForecastBundleRef": (
        "polisyos.ir.registry.refs",
        "RegimeShiftForecastBundleRef",
    ),
    "Phase4DynamicsGate": (
        "polisyos.ir.analytics.phase4_dynamics",
        "Phase4DynamicsGate",
    ),
    "Phase4GateStatus": (
        "polisyos.ir.analytics.phase4_dynamics",
        "Phase4GateStatus",
    ),
    "Phase4TemporalPolicyGateVerdict": (
        "polisyos.ir.analytics.phase4_dynamics",
        "Phase4TemporalPolicyGateVerdict",
    ),
    "TemporalGraphCausalCertificate": (
        "polisyos.ir.analytics.phase4_dynamics",
        "TemporalGraphCausalCertificate",
    ),
    "TemporalGraphCausalCertificateRef": (
        "polisyos.ir.registry.refs",
        "TemporalGraphCausalCertificateRef",
    ),
    "SpaceTimeCausalCertificate": (
        "polisyos.ir.analytics.phase4_dynamics",
        "SpaceTimeCausalCertificate",
    ),
    "SpaceTimeCausalCertificateRef": (
        "polisyos.ir.registry.refs",
        "SpaceTimeCausalCertificateRef",
    ),
    "UncertaintyEnvelope": (
        "polisyos.ir.analytics.uncertainty",
        "UncertaintyEnvelope",
    ),
    "UncertaintySource": ("polisyos.ir.analytics.uncertainty", "UncertaintySource"),
    "EquilibriumMultiplicityWelfareAnnotation": (
        "polisyos.ir.analytics.phase4_dynamics",
        "EquilibriumMultiplicityWelfareAnnotation",
    ),
    "WelfareBundle": ("polisyos.ir.analytics.welfare", "WelfareBundle"),
    "WelfareBundleRef": ("polisyos.ir.registry.refs", "WelfareBundleRef"),
    "WelfareIntervalSemantics": (
        "polisyos.ir.analytics.welfare",
        "WelfareIntervalSemantics",
    ),
    "WelfareMethod": ("polisyos.ir.analytics.welfare", "WelfareMethod"),
    "WelfareSampleBundle": (
        "polisyos.ir.analytics.welfare",
        "WelfareSampleBundle",
    ),
    "WelfareSampleBundleRef": ("polisyos.ir.registry.refs", "WelfareSampleBundleRef"),
    "WelfareStatus": ("polisyos.ir.analytics.welfare", "WelfareStatus"),
    "to_causalnex_graph_bridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "to_causalnex_graph_bridge",
    ),
    "to_dowhy_graph_bridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "to_dowhy_graph_bridge",
    ),
    "to_econml_design_bridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "to_econml_design_bridge",
    ),
    "to_pgmpy_graph_bridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "to_pgmpy_graph_bridge",
    ),
    "to_tigramite_pcmci_bridge": (
        "polisyos.ir.analytics.ecosystem_bridges",
        "to_tigramite_pcmci_bridge",
    ),
    "WinnersLosersEntry": (
        "polisyos.ir.analytics.distributional",
        "WinnersLosersEntry",
    ),
    "WinnersLosersTable": (
        "polisyos.ir.analytics.distributional",
        "WinnersLosersTable",
    ),
}

KERNEL_FACADE_EXPORTS: dict[str, tuple[str, str]] = {
    "ConflictResolution": ("polisyos.ir.kernel.merge_rules", "ConflictResolution"),
    "ConstraintRegistry": ("polisyos.ir.kernel.constraints", "ConstraintRegistry"),
    "ConstraintSpec": ("polisyos.ir.kernel.constraints", "ConstraintSpec"),
    "CountUnit": ("polisyos.ir.kernel.units", "CountUnit"),
    "CountValue": ("polisyos.ir.kernel.values", "CountValue"),
    "DEFAULT_CONSTRAINT_REGISTRY": (
        "polisyos.ir.kernel.constraints",
        "DEFAULT_CONSTRAINT_REGISTRY",
    ),
    "DEFAULT_MECHANISM_REGISTRY": (
        "polisyos.ir.kernel.mechanisms",
        "DEFAULT_MECHANISM_REGISTRY",
    ),
    "DEFAULT_MERGE_RULE_REGISTRY": (
        "polisyos.ir.kernel.merge_rules",
        "DEFAULT_MERGE_RULE_REGISTRY",
    ),
    "DEFAULT_METRIC_REGISTRY": (
        "polisyos.ir.kernel.metrics",
        "DEFAULT_METRIC_REGISTRY",
    ),
    "DEFAULT_SELECTOR_FIELD_REGISTRY": (
        "polisyos.ir.kernel.selector_fields",
        "DEFAULT_SELECTOR_FIELD_REGISTRY",
    ),
    "DEFAULT_SLOT_REGISTRY": ("polisyos.ir.kernel.slots", "DEFAULT_SLOT_REGISTRY"),
    "DEFAULT_TRUST_REGISTRY": ("polisyos.ir.kernel.trust", "DEFAULT_TRUST_REGISTRY"),
    "DEFAULT_UNITS_REGISTRY": ("polisyos.ir.kernel.units", "DEFAULT_UNITS_REGISTRY"),
    "DecimalValue": ("polisyos.ir.kernel.numbers", "DecimalValue"),
    "DimensionlessUnit": ("polisyos.ir.kernel.units", "DimensionlessUnit"),
    "DurationUnit": ("polisyos.ir.kernel.units", "DurationUnit"),
    "DurationValue": ("polisyos.ir.kernel.values", "DurationValue"),
    "GenericUnit": ("polisyos.ir.kernel.units", "GenericUnit"),
    "UnitConversion": ("polisyos.ir.kernel.units", "UnitConversion"),
    "UnitConversionContext": ("polisyos.ir.kernel.units", "UnitConversionContext"),
    "UnitConversionResolution": ("polisyos.ir.kernel.units", "UnitConversionResolution"),
    "ID_PATTERN": ("polisyos.ir.kernel.base", "ID_PATTERN"),
    "KernelModel": ("polisyos.ir.kernel.base", "KernelModel"),
    "MechanismTypeRegistry": (
        "polisyos.ir.kernel.mechanisms",
        "MechanismTypeRegistry",
    ),
    "MechanismTypeSpec": ("polisyos.ir.kernel.mechanisms", "MechanismTypeSpec"),
    "MergeOverride": ("polisyos.ir.kernel.slots", "MergeOverride"),
    "MergeRuleKind": ("polisyos.ir.kernel.merge_rules", "MergeRuleKind"),
    "MergeRuleRef": ("polisyos.ir.kernel.merge_rules", "MergeRuleRef"),
    "MergeRuleRegistry": ("polisyos.ir.kernel.merge_rules", "MergeRuleRegistry"),
    "MergeRuleSpec": ("polisyos.ir.kernel.merge_rules", "MergeRuleSpec"),
    "MethodMetricBackendAttempt": (
        "polisyos.ir.kernel.method_metrics",
        "MethodMetricBackendAttempt",
    ),
    "MethodMetricCapturedInputArray": (
        "polisyos.ir.kernel.method_metrics",
        "MethodMetricCapturedInputArray",
    ),
    "MethodMetricExecutionContext": (
        "polisyos.ir.kernel.method_metrics",
        "MethodMetricExecutionContext",
    ),
    "MethodMetricInputContext": ("polisyos.ir.kernel.method_metrics", "MethodMetricInputContext"),
    "MethodMetricInputRole": ("polisyos.ir.kernel.method_metrics", "MethodMetricInputRole"),
    "MethodMetricInputRoleContext": (
        "polisyos.ir.kernel.method_metrics",
        "MethodMetricInputRoleContext",
    ),
    "MethodMetricParameterContext": (
        "polisyos.ir.kernel.method_metrics",
        "MethodMetricParameterContext",
    ),
    "MethodMetricPredicateEvidence": (
        "polisyos.ir.kernel.method_metrics",
        "MethodMetricPredicateEvidence",
    ),
    "MethodMetricSemanticContract": (
        "polisyos.ir.kernel.method_metrics",
        "MethodMetricSemanticContract",
    ),
    "MethodMetricSourceUnit": ("polisyos.ir.kernel.method_metrics", "MethodMetricSourceUnit"),
    "RegisteredMethodMetricLawResult": (
        "polisyos.ir.kernel.method_metrics",
        "RegisteredMethodMetricLawResult",
    ),
    "RegisteredMethodMetricUnitAdapter": (
        "polisyos.ir.kernel.method_metrics",
        "RegisteredMethodMetricUnitAdapter",
    ),
    "RegisteredMethodMetricUnitResult": (
        "polisyos.ir.kernel.method_metrics",
        "RegisteredMethodMetricUnitResult",
    ),
    "METHOD_METRIC_DIRECT_OUTPUT_LAW_ID": (
        "polisyos.ir.kernel.method_metrics",
        "METHOD_METRIC_DIRECT_OUTPUT_LAW_ID",
    ),
    "METHOD_METRIC_DIRECT_OUTPUT_LAW_VERSION": (
        "polisyos.ir.kernel.method_metrics",
        "METHOD_METRIC_DIRECT_OUTPUT_LAW_VERSION",
    ),
    "METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_ID": (
        "polisyos.ir.kernel.method_metrics",
        "METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_ID",
    ),
    "METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_VERSION": (
        "polisyos.ir.kernel.method_metrics",
        "METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_VERSION",
    ),
    "METHOD_METRIC_UNIT_ADAPTER_ID": (
        "polisyos.ir.kernel.method_metrics",
        "METHOD_METRIC_UNIT_ADAPTER_ID",
    ),
    "METHOD_METRIC_UNIT_ADAPTER_VERSION": (
        "polisyos.ir.kernel.method_metrics",
        "METHOD_METRIC_UNIT_ADAPTER_VERSION",
    ),
    "apply_registered_direct_output_law": (
        "polisyos.ir.kernel.method_metrics",
        "apply_registered_direct_output_law",
    ),
    "apply_registered_ex_ante_mean_change_law": (
        "polisyos.ir.kernel.method_metrics",
        "apply_registered_ex_ante_mean_change_law",
    ),
    "apply_registered_method_metric_unit_adapter": (
        "polisyos.ir.kernel.method_metrics",
        "apply_registered_method_metric_unit_adapter",
    ),
    "registered_ex_ante_quantity_kind": (
        "polisyos.ir.kernel.method_metrics",
        "registered_ex_ante_quantity_kind",
    ),
    "registered_method_metric_input_unit_contract": (
        "polisyos.ir.kernel.method_metrics",
        "registered_method_metric_input_unit_contract",
    ),
    "registered_method_metric_law_metadata": (
        "polisyos.ir.kernel.method_metrics",
        "registered_method_metric_law_metadata",
    ),
    "registered_method_metric_law_metadata_for": (
        "polisyos.ir.kernel.method_metrics",
        "registered_method_metric_law_metadata_for",
    ),
    "registered_method_metric_semantics_match": (
        "polisyos.ir.kernel.method_metrics",
        "registered_method_metric_semantics_match",
    ),
    "registered_method_metric_unit_adapter_metadata": (
        "polisyos.ir.kernel.method_metrics",
        "registered_method_metric_unit_adapter_metadata",
    ),
    "resolve_registered_method_metric_unit_adapter": (
        "polisyos.ir.kernel.method_metrics",
        "resolve_registered_method_metric_unit_adapter",
    ),
    "MetricRegistry": ("polisyos.ir.kernel.metrics", "MetricRegistry"),
    "MetricSpec": ("polisyos.ir.kernel.metrics", "MetricSpec"),
    "MoneyUnit": ("polisyos.ir.kernel.units", "MoneyUnit"),
    "MoneyValue": ("polisyos.ir.kernel.values", "MoneyValue"),
    "NonNegativeDecimal": ("polisyos.ir.kernel.numbers", "NonNegativeDecimal"),
    "ParamSpec": ("polisyos.ir.kernel.mechanisms", "ParamSpec"),
    "ParamType": ("polisyos.ir.kernel.mechanisms", "ParamType"),
    "PositiveDecimal": ("polisyos.ir.kernel.numbers", "PositiveDecimal"),
    "RateUnit": ("polisyos.ir.kernel.units", "RateUnit"),
    "RateValue": ("polisyos.ir.kernel.values", "RateValue"),
    "ParamValue": ("polisyos.ir.kernel.values", "ParamValue"),
    "SLOT_ID_PATTERN": ("polisyos.ir.kernel.base", "SLOT_ID_PATTERN"),
    "SelectorFieldRegistry": (
        "polisyos.ir.kernel.selector_fields",
        "SelectorFieldRegistry",
    ),
    "SelectorFieldSpec": (
        "polisyos.ir.kernel.selector_fields",
        "SelectorFieldSpec",
    ),
    "SlotKind": ("polisyos.ir.kernel.slots", "SlotKind"),
    "SlotRegistry": ("polisyos.ir.kernel.slots", "SlotRegistry"),
    "SlotScope": ("polisyos.ir.kernel.slots", "SlotScope"),
    "SlotSpec": ("polisyos.ir.kernel.slots", "SlotSpec"),
    "SlotValueType": ("polisyos.ir.kernel.slots", "SlotValueType"),
    "TimeSemantics": ("polisyos.ir.kernel.time_semantics", "TimeSemantics"),
    "TrustPolicySpec": ("polisyos.ir.kernel.trust", "TrustPolicySpec"),
    "TrustRegistry": ("polisyos.ir.kernel.trust", "TrustRegistry"),
    "UnitKind": ("polisyos.ir.kernel.units", "UnitKind"),
    "UnitRef": ("polisyos.ir.kernel.units", "UnitRef"),
    "UnitSpecType": ("polisyos.ir.kernel.units", "UnitSpecType"),
    "UnitsRegistry": ("polisyos.ir.kernel.units", "UnitsRegistry"),
}

WORLD_FACADE_EXPORTS: dict[str, tuple[str, str]] = {
    "Claim": ("polisyos.ir.world.claim", "Claim"),
    "ClaimSourceKind": ("polisyos.ir.world.claim", "ClaimSourceKind"),
    "ConflictKind": ("polisyos.ir.world.conflict", "ConflictKind"),
    "ConflictResolution": ("polisyos.ir.world.conflict", "ConflictResolution"),
    "ConflictResolutionCandidate": (
        "polisyos.ir.world.conflict",
        "ConflictResolutionCandidate",
    ),
    "ConflictResolutionInputs": (
        "polisyos.ir.world.conflict",
        "ConflictResolutionInputs",
    ),
    "ConflictSet": ("polisyos.ir.world.conflict", "ConflictSet"),
    "ConflictSetResolution": (
        "polisyos.ir.world.conflict",
        "ConflictSetResolution",
    ),
    "DocFragment": ("polisyos.ir.world.doc", "DocFragment"),
    "DocMeta": ("polisyos.ir.world.doc", "DocMeta"),
    "EdgeKind": ("polisyos.ir.world.abi", "EdgeKind"),
    "EventKind": ("polisyos.ir.world.event", "EventKind"),
    "NodeKind": ("polisyos.ir.world.abi", "NodeKind"),
    "ProvActivity": ("polisyos.ir.world.event", "ProvActivity"),
    "ProvActivityType": ("polisyos.ir.world.event", "ProvActivityType"),
    "ProvAgent": ("polisyos.ir.world.event", "ProvAgent"),
    "ProvAgentType": ("polisyos.ir.world.event", "ProvAgentType"),
    "ProvOActivityRecord": ("polisyos.ir.world.prov_o", "ProvOActivityRecord"),
    "ProvOAgent": ("polisyos.ir.world.prov_o", "ProvOAgent"),
    "ProvODocument": ("polisyos.ir.world.prov_o", "ProvODocument"),
    "ProvOEntity": ("polisyos.ir.world.prov_o", "ProvOEntity"),
    "ProvORelation": ("polisyos.ir.world.prov_o", "ProvORelation"),
    "ProvORelationType": ("polisyos.ir.world.prov_o", "ProvORelationType"),
    "ProvORecordType": ("polisyos.ir.world.prov_o", "ProvORecordType"),
    "QualityIssue": ("polisyos.ir.world.quality", "QualityIssue"),
    "QualityIssueSeverity": ("polisyos.ir.world.quality", "QualityIssueSeverity"),
    "QualityReport": ("polisyos.ir.world.quality", "QualityReport"),
    "QualityScope": ("polisyos.ir.world.quality", "QualityScope"),
    "RESERVED_WORLD_PREFIXES_V1": (
        "polisyos.ir.world.abi",
        "RESERVED_WORLD_PREFIXES_V1",
    ),
    "TrustAssessment": ("polisyos.ir.world.trust", "TrustAssessment"),
    "TrustTier": ("polisyos.ir.world.trust", "TrustTier"),
    "WORLD_ARTIFACT_ID": ("polisyos.ir.world.predicates", "WORLD_ARTIFACT_ID"),
    "WORLD_KIND": ("polisyos.ir.world.predicates", "WORLD_KIND"),
    "WORLD_LABEL": ("polisyos.ir.world.predicates", "WORLD_LABEL"),
    "WORLD_PROPS_REF": ("polisyos.ir.world.predicates", "WORLD_PROPS_REF"),
    "WORLD_REL_PREFIX": ("polisyos.ir.world.predicates", "WORLD_REL_PREFIX"),
    "WorldEvent": ("polisyos.ir.world.event", "WorldEvent"),
    "WorldObjectRef": ("polisyos.ir.world.event", "WorldObjectRef"),
    "artifact_id_to_world_id": (
        "polisyos.ir.world.ids",
        "artifact_id_to_world_id",
    ),
    "claim_id_from_payload": ("polisyos.ir.world.ids", "claim_id_from_payload"),
    "conflict_set_id_from_key": (
        "polisyos.ir.world.ids",
        "conflict_set_id_from_key",
    ),
    "doc_fragment_id": ("polisyos.ir.world.ids", "doc_fragment_id"),
    "doc_source_id": ("polisyos.ir.world.ids", "doc_source_id"),
    "doc_version_id_from_raw_artifact": (
        "polisyos.ir.world.ids",
        "doc_version_id_from_raw_artifact",
    ),
    "quality_report_id_from_payload": (
        "polisyos.ir.world.ids",
        "quality_report_id_from_payload",
    ),
    "rel": ("polisyos.ir.world.predicates", "rel"),
    "sha256_hex_from_artifact_id": (
        "polisyos.ir.world.ids",
        "sha256_hex_from_artifact_id",
    ),
    "stable_world_id_from_canon": (
        "polisyos.ir.world.ids",
        "stable_world_id_from_canon",
    ),
    "to_prov_o_activity": ("polisyos.ir.world.prov_o", "to_prov_o_activity"),
    "to_prov_o_agent": ("polisyos.ir.world.prov_o", "to_prov_o_agent"),
    "to_prov_o_entity": ("polisyos.ir.world.prov_o", "to_prov_o_entity"),
    "to_prov_o_world_event": ("polisyos.ir.world.prov_o", "to_prov_o_world_event"),
    "trust_assessment_id_from_payload": (
        "polisyos.ir.world.ids",
        "trust_assessment_id_from_payload",
    ),
    "world_event_id_from_payload": (
        "polisyos.ir.world.ids",
        "world_event_id_from_payload",
    ),
}

LOADING_FACADE_EXPORTS: dict[str, tuple[str, str]] = {
    "MAX_PORTFOLIO_POLICIES": ("polisyos.ir.loading.portfolio", "MAX_PORTFOLIO_POLICIES"),
    "DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET": (
        "polisyos.ir.loading.portfolio",
        "DEFAULT_RESOURCE_ARITHMETIC_DIGIT_BUDGET",
    ),
    "InteractionMode": ("polisyos.ir.loading.portfolio", "InteractionMode"),
    "PolicyPortfolio": ("polisyos.ir.loading.portfolio", "PolicyPortfolio"),
    "PortfolioBenefitValidationError": (
        "polisyos.ir.loading.portfolio",
        "PortfolioBenefitValidationError",
    ),
    "PortfolioCombinationAssessment": (
        "polisyos.ir.loading.portfolio",
        "PortfolioCombinationAssessment",
    ),
    "PortfolioResourceCapacity": ("polisyos.ir.loading.portfolio", "PortfolioResourceCapacity"),
    "PortfolioResourceDemand": ("polisyos.ir.loading.portfolio", "PortfolioResourceDemand"),
    "PortfolioResourceDimension": ("polisyos.ir.loading.portfolio", "PortfolioResourceDimension"),
    "PortfolioResourcePlan": ("polisyos.ir.loading.portfolio", "PortfolioResourcePlan"),
    "PortfolioResourcePool": ("polisyos.ir.loading.portfolio", "PortfolioResourcePool"),
    "assess_portfolio_roster": ("polisyos.ir.loading.portfolio", "_assess_portfolio_roster"),
    "normalize_portfolio_benefits": (
        "polisyos.ir.loading.portfolio",
        "_normalize_portfolio_benefits",
    ),
    "resolve_resource_arithmetic_budget": (
        "polisyos.ir.loading.portfolio",
        "_resolve_resource_arithmetic_budget",
    ),
    "NormPack": ("polisyos.ir.loading.norm_pack", "NormPack"),
    "load_trinity": ("polisyos.ir.loading.loaders", "load_trinity"),
    "AnchorKind": ("polisyos.ir.loading.citations", "AnchorKind"),
    "CitationRef": ("polisyos.ir.loading.citations", "CitationRef"),
    "DocumentRef": ("polisyos.ir.loading.citations", "DocumentRef"),
    "Fact": ("polisyos.ir.loading.fact_log", "Fact"),
    "FactBatch": ("polisyos.ir.loading.fact_log", "FactBatch"),
    "FactLegal": ("polisyos.ir.loading.fact_log", "FactLegal"),
    "FactPIIEntity": ("polisyos.ir.loading.fact_log", "FactPIIEntity"),
    "FactProvenance": ("polisyos.ir.loading.fact_log", "FactProvenance"),
    "FactSegmentManifest": ("polisyos.ir.loading.fact_log", "FactSegmentManifest"),
    "FactTrust": ("polisyos.ir.loading.fact_log", "FactTrust"),
    "FragmentLocator": ("polisyos.ir.loading.citations", "FragmentLocator"),
    "build_fact_id": ("polisyos.ir.loading.fact_log", "build_fact_id"),
}

REGISTRY_FACADE_EXPORTS: dict[str, tuple[str, str]] = {
    "ABMAlignmentReportRef": ("polisyos.ir.registry.refs", "ABMAlignmentReportRef"),
    "ABMResultRef": ("polisyos.ir.registry.refs", "ABMResultRef"),
    "AbstractionCertificateRef": ("polisyos.ir.registry.refs", "AbstractionCertificateRef"),
    "AlignmentReportRef": ("polisyos.ir.registry.refs", "AlignmentReportRef"),
    "ArtifactRefModel": ("polisyos.ir.registry.refs", "ArtifactRefModel"),
    "BacktestReportRef": ("polisyos.ir.registry.refs", "BacktestReportRef"),
    "BoundsBundleRef": ("polisyos.ir.registry.refs", "BoundsBundleRef"),
    "BoundsTighteningLogRef": ("polisyos.ir.registry.refs", "BoundsTighteningLogRef"),
    "BridgePlausibilityReportRef": ("polisyos.ir.registry.refs", "BridgePlausibilityReportRef"),
    "CausalAssumptionCardRef": ("polisyos.ir.registry.refs", "CausalAssumptionCardRef"),
    "CausalBlockBridgeRef": ("polisyos.ir.registry.refs", "CausalBlockBridgeRef"),
    "CausalCapabilityContractRef": ("polisyos.ir.registry.refs", "CausalCapabilityContractRef"),
    "CausalDiscoveryReportRef": ("polisyos.ir.registry.refs", "CausalDiscoveryReportRef"),
    "CausalEffectReportRef": ("polisyos.ir.registry.refs", "CausalEffectReportRef"),
    "CausalExecutionBundleRef": ("polisyos.ir.registry.refs", "CausalExecutionBundleRef"),
    "CausalGraphModelRef": ("polisyos.ir.registry.refs", "CausalGraphModelRef"),
    "CausalModelEnsembleRef": ("polisyos.ir.registry.refs", "CausalModelEnsembleRef"),
    "CausalQueryResultRef": ("polisyos.ir.registry.refs", "CausalQueryResultRef"),
    "CausalReadinessBundleRef": ("polisyos.ir.registry.refs", "CausalReadinessBundleRef"),
    "CausalSensitivityResultRef": ("polisyos.ir.registry.refs", "CausalSensitivityResultRef"),
    "ChannelDecompositionArtifactRef": (
        "polisyos.ir.registry.refs",
        "ChannelDecompositionArtifactRef",
    ),
    "CompositionCertificateRef": ("polisyos.ir.registry.refs", "CompositionCertificateRef"),
    "CompositionFailureCardBundleRef": (
        "polisyos.ir.registry.refs",
        "CompositionFailureCardBundleRef",
    ),
    "ContextAdaptiveParameterBundleRef": (
        "polisyos.ir.registry.refs",
        "ContextAdaptiveParameterBundleRef",
    ),
    "ContinuousTimeQueryRef": ("polisyos.ir.registry.refs", "ContinuousTimeQueryRef"),
    "CounterfactualResultRef": ("polisyos.ir.registry.refs", "CounterfactualResultRef"),
    "CrossGraphEvidenceProfileRef": ("polisyos.ir.registry.refs", "CrossGraphEvidenceProfileRef"),
    "DPRobustnessCertificateRef": ("polisyos.ir.registry.refs", "DPRobustnessCertificateRef"),
    "DataReadinessReportRef": ("polisyos.ir.registry.refs", "DataReadinessReportRef"),
    "DependenceStructureRef": ("polisyos.ir.registry.refs", "DependenceStructureRef"),
    "DistributionalBoundsBundleRef": ("polisyos.ir.registry.refs", "DistributionalBoundsBundleRef"),
    "DistributionalDualCertificateRef": (
        "polisyos.ir.registry.refs",
        "DistributionalDualCertificateRef",
    ),
    "DistributionalEffectBundleRef": ("polisyos.ir.registry.refs", "DistributionalEffectBundleRef"),
    "DistributionalProofArtifactRef": (
        "polisyos.ir.registry.refs",
        "DistributionalProofArtifactRef",
    ),
    "DistributionalReportRef": ("polisyos.ir.registry.refs", "DistributionalReportRef"),
    "DriftReadinessRef": ("polisyos.ir.registry.refs", "DriftReadinessRef"),
    "DualCertificateRef": ("polisyos.ir.registry.refs", "DualCertificateRef"),
    "DynamicMicrosimValidationReportRef": (
        "polisyos.ir.registry.refs",
        "DynamicMicrosimValidationReportRef",
    ),
    "DynamicTreatmentRegimeRef": ("polisyos.ir.registry.refs", "DynamicTreatmentRegimeRef"),
    "EffectTrajectoryBundleRef": ("polisyos.ir.registry.refs", "EffectTrajectoryBundleRef"),
    "EndogenousGroupInequalityDecompositionRef": (
        "polisyos.ir.registry.refs",
        "EndogenousGroupInequalityDecompositionRef",
    ),
    "EstimandASTRef": ("polisyos.ir.registry.refs", "EstimandASTRef"),
    "EvidenceBundleRef": ("polisyos.ir.registry.refs", "EvidenceBundleRef"),
    "ExplanationBundleRef": ("polisyos.ir.registry.refs", "ExplanationBundleRef"),
    "FairnessAuditReportRef": ("polisyos.ir.registry.refs", "FairnessAuditReportRef"),
    "FiniteStateAbstractionMapRef": ("polisyos.ir.registry.refs", "FiniteStateAbstractionMapRef"),
    "FiscalFeedbackLinkRef": ("polisyos.ir.registry.refs", "FiscalFeedbackLinkRef"),
    "ForecastInterventionCertificateRef": (
        "polisyos.ir.registry.refs",
        "ForecastInterventionCertificateRef",
    ),
    "ForecastInterventionQueryRef": ("polisyos.ir.registry.refs", "ForecastInterventionQueryRef"),
    "ForecastingUncertaintyBundleRef": (
        "polisyos.ir.registry.refs",
        "ForecastingUncertaintyBundleRef",
    ),
    "FrontierSketchRef": ("polisyos.ir.registry.refs", "FrontierSketchRef"),
    "GEUncertaintyBundleRef": ("polisyos.ir.registry.refs", "GEUncertaintyBundleRef"),
    "ATEInferenceBasisRef": ("polisyos.ir.registry.refs", "ATEInferenceBasisRef"),
    "HTEInputSourceRef": ("polisyos.ir.registry.refs", "HTEInputSourceRef"),
    "HTEOutcomeRef": ("polisyos.ir.registry.refs", "HTEOutcomeRef"),
    "HTEPhysicalSourceMaterializationBindingRef": (
        "polisyos.ir.registry.refs",
        "HTEPhysicalSourceMaterializationBindingRef",
    ),
    "HTEPointResultRef": ("polisyos.ir.registry.refs", "HTEPointResultRef"),
    "HTEResourcePolicyRef": ("polisyos.ir.registry.refs", "HTEResourcePolicyRef"),
    "HTEResultEvidenceRef": ("polisyos.ir.registry.refs", "HTEResultEvidenceRef"),
    "HTERefusalDiagnosticRef": (
        "polisyos.ir.registry.refs",
        "HTERefusalDiagnosticRef",
    ),
    "SearchUncertaintyTaskBindingRef": (
        "polisyos.ir.registry.refs",
        "SearchUncertaintyTaskBindingRef",
    ),
    "MethodExecutionEvidenceRef": (
        "polisyos.ir.registry.refs",
        "MethodExecutionEvidenceRef",
    ),
    "MethodResultEvidenceRef": (
        "polisyos.ir.registry.refs",
        "MethodResultEvidenceRef",
    ),
    "OwnedAttemptAnchorRef": (
        "polisyos.ir.registry.refs",
        "OwnedAttemptAnchorRef",
    ),
    "HTEResultRef": ("polisyos.ir.registry.refs", "HTEResultRef"),
    "IncentiveCompatibilityCertificateRef": (
        "polisyos.ir.registry.refs",
        "IncentiveCompatibilityCertificateRef",
    ),
    "InteractionComplexRef": ("polisyos.ir.registry.refs", "InteractionComplexRef"),
    "InterfaceMappingRef": ("polisyos.ir.registry.refs", "InterfaceMappingRef"),
    "InterferenceCertificateRef": ("polisyos.ir.registry.refs", "InterferenceCertificateRef"),
    "InterventionCertificateRef": ("polisyos.ir.registry.refs", "InterventionCertificateRef"),
    "InterventionCostManifoldRef": ("polisyos.ir.registry.refs", "InterventionCostManifoldRef"),
    "InterventionQueryRef": ("polisyos.ir.registry.refs", "InterventionQueryRef"),
    "JointDecisionCertificateRef": ("polisyos.ir.registry.refs", "JointDecisionCertificateRef"),
    "JudgeVerdictRef": ("polisyos.ir.registry.refs", "JudgeVerdictRef"),
    "KernelEstimatorSpecRef": ("polisyos.ir.registry.refs", "KernelEstimatorSpecRef"),
    "LatentBridgeHypothesisRef": ("polisyos.ir.registry.refs", "LatentBridgeHypothesisRef"),
    "LiteratureCausalPriorRef": ("polisyos.ir.registry.refs", "LiteratureCausalPriorRef"),
    "LocalIndependenceWeightingCertificateRef": (
        "polisyos.ir.registry.refs",
        "LocalIndependenceWeightingCertificateRef",
    ),
    "MAUPInvarianceCertificateRef": ("polisyos.ir.registry.refs", "MAUPInvarianceCertificateRef"),
    "MeanFieldEquilibriumCertificateRef": (
        "polisyos.ir.registry.refs",
        "MeanFieldEquilibriumCertificateRef",
    ),
    "MeanFieldMacroSimulationConfigRef": (
        "polisyos.ir.registry.refs",
        "MeanFieldMacroSimulationConfigRef",
    ),
    "MeanFieldPerturbationSpecRef": ("polisyos.ir.registry.refs", "MeanFieldPerturbationSpecRef"),
    "MechanismFamilySpecRef": ("polisyos.ir.registry.refs", "MechanismFamilySpecRef"),
    "MechanismWelfareLossBoundRef": ("polisyos.ir.registry.refs", "MechanismWelfareLossBoundRef"),
    "MetricValidationReportRef": ("polisyos.ir.registry.refs", "MetricValidationReportRef"),
    "MicrosimCalibrationReportRef": ("polisyos.ir.registry.refs", "MicrosimCalibrationReportRef"),
    "MobilityReportRef": ("polisyos.ir.registry.refs", "MobilityReportRef"),
    "NCMSpecRef": ("polisyos.ir.registry.refs", "NCMSpecRef"),
    "NegativeCertificateRef": ("polisyos.ir.registry.refs", "NegativeCertificateRef"),
    "NormativeArbitrationResultRef": ("polisyos.ir.registry.refs", "NormativeArbitrationResultRef"),
    "OperatorEffectBundleRef": ("polisyos.ir.registry.refs", "OperatorEffectBundleRef"),
    "OptimalRecourseInterventionBundleRef": (
        "polisyos.ir.registry.refs",
        "OptimalRecourseInterventionBundleRef",
    ),
    "OptimalRecourseInterventionQueryRef": (
        "polisyos.ir.registry.refs",
        "OptimalRecourseInterventionQueryRef",
    ),
    "OptimizationAmbiguityCertificateRef": (
        "polisyos.ir.registry.refs",
        "OptimizationAmbiguityCertificateRef",
    ),
    "OrdinalPovertyReportRef": ("polisyos.ir.registry.refs", "OrdinalPovertyReportRef"),
    "PolicyRecommendationRef": ("polisyos.ir.registry.refs", "PolicyRecommendationRef"),
    "PrivacyAwareTransportCertificateRef": (
        "polisyos.ir.registry.refs",
        "PrivacyAwareTransportCertificateRef",
    ),
    "ProofBundleRef": ("polisyos.ir.registry.refs", "ProofBundleRef"),
    "ProofComposabilityCertificateRef": (
        "polisyos.ir.registry.refs",
        "ProofComposabilityCertificateRef",
    ),
    "ProofWitnessIndexRef": ("polisyos.ir.registry.refs", "ProofWitnessIndexRef"),
    "ProximalIdentificationCertificateRef": (
        "polisyos.ir.registry.refs",
        "ProximalIdentificationCertificateRef",
    ),
    "RecourseFeasibilityCertificateRef": (
        "polisyos.ir.registry.refs",
        "RecourseFeasibilityCertificateRef",
    ),
    "RecourseProofBundleRef": ("polisyos.ir.registry.refs", "RecourseProofBundleRef"),
    "RecoverabilityCertificateRef": ("polisyos.ir.registry.refs", "RecoverabilityCertificateRef"),
    "RegimeShiftForecastBundleRef": ("polisyos.ir.registry.refs", "RegimeShiftForecastBundleRef"),
    "RegimeShiftIdentificationCertificateRef": (
        "polisyos.ir.registry.refs",
        "RegimeShiftIdentificationCertificateRef",
    ),
    "RoughPathInterventionCertificateRef": (
        "polisyos.ir.registry.refs",
        "RoughPathInterventionCertificateRef",
    ),
    "SCMFragmentRef": ("polisyos.ir.registry.refs", "SCMFragmentRef"),
    "SensitivityAnalysisBundleRef": ("polisyos.ir.registry.refs", "SensitivityAnalysisBundleRef"),
    "ShiftDiagnosticReportRef": ("polisyos.ir.registry.refs", "ShiftDiagnosticReportRef"),
    "SimulationCalibrationReceiptRef": (
        "polisyos.ir.registry.refs",
        "SimulationCalibrationReceiptRef",
    ),
    "SimulationProofBridgeRef": ("polisyos.ir.registry.refs", "SimulationProofBridgeRef"),
    "SocialWeightManifestRef": ("polisyos.ir.registry.refs", "SocialWeightManifestRef"),
    "SpaceTimeCausalCertificateRef": ("polisyos.ir.registry.refs", "SpaceTimeCausalCertificateRef"),
    "SpatialHodgeDiagnosticsRef": ("polisyos.ir.registry.refs", "SpatialHodgeDiagnosticsRef"),
    "StrategicPayoffTableRef": ("polisyos.ir.registry.refs", "StrategicPayoffTableRef"),
    "StrategicResponseBundleRef": ("polisyos.ir.registry.refs", "StrategicResponseBundleRef"),
    "StrategicSCMRef": ("polisyos.ir.registry.refs", "StrategicSCMRef"),
    "StructuralCausalModelSpecRef": ("polisyos.ir.registry.refs", "StructuralCausalModelSpecRef"),
    "SurveyQualityCertificateRef": ("polisyos.ir.registry.refs", "SurveyQualityCertificateRef"),
    "TemporalGraphCausalCertificateRef": (
        "polisyos.ir.registry.refs",
        "TemporalGraphCausalCertificateRef",
    ),
    "TemporalIdentificationCertificateRef": (
        "polisyos.ir.registry.refs",
        "TemporalIdentificationCertificateRef",
    ),
    "TemporalInterventionTrajectoryRef": (
        "polisyos.ir.registry.refs",
        "TemporalInterventionTrajectoryRef",
    ),
    "TransportabilityResultRef": ("polisyos.ir.registry.refs", "TransportabilityResultRef"),
    "TwinNetworkResultRef": ("polisyos.ir.registry.refs", "TwinNetworkResultRef"),
    "UncertaintyEnvelopeRef": ("polisyos.ir.registry.refs", "UncertaintyEnvelopeRef"),
    "ValidationReportRef": ("polisyos.ir.registry.refs", "ValidationReportRef"),
    "VariableAlignmentCertificateRef": (
        "polisyos.ir.registry.refs",
        "VariableAlignmentCertificateRef",
    ),
    "WelfareBundleRef": ("polisyos.ir.registry.refs", "WelfareBundleRef"),
    "WelfareSampleBundleRef": ("polisyos.ir.registry.refs", "WelfareSampleBundleRef"),
}

MODEL_LAYER_FACADE_EXPORTS: dict[str, tuple[str, str]] = {
    "EntityType": ("polisyos.ir.model_layer.types", "EntityType"),
    "OptimizationDirection": ("polisyos.ir.model_layer.types", "OptimizationDirection"),
    "SelectorOperator": ("polisyos.ir.model_layer.types", "SelectorOperator"),
    "TimeFrequency": ("polisyos.ir.model_layer.types", "TimeFrequency"),
    "TimeUnit": ("polisyos.ir.model_layer.types", "TimeUnit"),
    "TranslatableString": ("polisyos.ir.model_layer.types", "TranslatableString"),
}

PACKAGE_FACADE_EXPORTS: dict[str, dict[str, tuple[str, str]]] = {
    "analytics": ANALYTICS_FACADE_EXPORTS,
    "kernel": KERNEL_FACADE_EXPORTS,
    "loading": LOADING_FACADE_EXPORTS,
    "model_layer": MODEL_LAYER_FACADE_EXPORTS,
    "registry": REGISTRY_FACADE_EXPORTS,
    "world": WORLD_FACADE_EXPORTS,
}

PACKAGE_FACADE_IMPORT_POLICY: dict[str, str] = {
    "analytics": "curated lazy facade",
    "kernel": "full lazy facade",
    "loading": "owner-curated lazy facade",
    "model_layer": "owner-curated lazy facade",
    "registry": "full typed-reference lazy facade",
    "world": "full lazy facade",
}


def facade_export_names(package: str) -> list[str]:
    """Return the sorted export list for one documented package facade."""
    return sorted(PACKAGE_FACADE_EXPORTS[package])


__all__ = [
    "ANALYTICS_FACADE_EXPORTS",
    "IR_NAMING_CONVENTIONS",
    "KERNEL_FACADE_EXPORTS",
    "LOADING_FACADE_EXPORTS",
    "MODEL_LAYER_FACADE_EXPORTS",
    "PACKAGE_FACADE_EXPORTS",
    "PACKAGE_FACADE_IMPORT_POLICY",
    "REGISTRY_FACADE_EXPORTS",
    "WORLD_FACADE_EXPORTS",
    "LazyExportMap",
    "RegistryItemId",
    "facade_export_names",
    "lazy_dir",
    "resolve_lazy_export",
]
