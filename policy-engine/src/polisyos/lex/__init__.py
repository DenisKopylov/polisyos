"""Stable Lex facade for runtime legal evaluation, NormPack assembly, and interventions.

The root package keeps imports lazy so lightweight consumers can inspect Lex contracts without
eagerly importing DuckDB, Foundry, or Scientist dependencies. Treat symbols exported through
``__all__`` as the stable public runtime surface. Offline legal preprocessing lives under
``polisyos.data_forge.domains.legal``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

__all__ = [
    "ActiveVersionResult",
    "ActiveVersionStrategy",
    "AffectedKPI",
    "ChangeProposalRef",
    "ComplianceDelta",
    "ComplianceTransition",
    "ConstraintSeverity",
    "HierarchicalPolicySearchPlan",
    "InterventionKnobDictionaryEntry",
    "InterventionKnobSpec",
    "LegalConstraint",
    "LegalConstraintBridge",
    "LegalConstraintSet",
    "LegalCorpusRead",
    "LegalCorpusReviewRequest",
    "LegalCorpusTrust",
    "LegalEditionCase",
    "LegalEditionComparisonRead",
    "LegalEditionComparisonRequest",
    "LegalEvaluationRequest",
    "LegalKnowledgeGraph",
    "LegalReportRef",
    "LegalSourceRelationRefusal",
    "LegalSourceRelationVerificationMissingError",
    "LegalToDAGMapping",
    "LegalToDAGMappingType",
    "LexBenchmarkOutcome",
    "LexError",
    "LexFabricEvidencePath",
    "LexIndexError",
    "LexIngestError",
    "LexInterventionCompiler",
    "LexInterventionMapEntry",
    "LexNotReadyError",
    "LexPolicyBundleInput",
    "LexProvisionDirective",
    "LexProvisionMappingRegistry",
    "LexStructureError",
    "LexValidationError",
    "LexVersioningError",
    "MutationIntent",
    "NormChange",
    "NormChangeType",
    "NormDiff",
    "NormImpactAnalyzer",
    "NormImpactReport",
    "NormPackBudgets",
    "NormPackBuildRequest",
    "NormPackBuildResult",
    "NormPackMutator",
    "ProvisionProgramCrosswalkEntry",
    "StrategicResponseRegistryEntry",
    "StrategicResponseSpecRegistry",
    "TemporalInterventionSequencer",
    "TemporalInterventionStepInput",
    "applies_to_context",
    "assemble_norm_pack",
    "build_legal_authority_report",
    "build_legal_authority_requirement_artifact",
    "build_normative_applicability_report",
    "build_runtime_normative_applicability_report",
    "compare_legal_editions",
    "diff_norm_packs",
    "evaluate_legal_edition_case",
    "evaluate_legality",
    "evaluate_transport_constraints",
    "execute_legal_corpus_review",
    "is_transport_blocked",
    "lex_evidence_from_fabric_decision_data",
    "project_claim_norm_rule",
    "propose_changes",
    "read_legal_corpus_review",
    "read_legal_edition_comparison",
    "resolve_active_version",
    "run_legal_benchmark",
]

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "applies_to_context": ("polisyos.lex.normpack.applicability", "applies_to_context"),
    # selected legal review
    "LegalCorpusRead": ("polisyos.lex.normpack.corpus_review", "LegalCorpusRead"),
    "LegalCorpusReviewRequest": ("polisyos.lex.normpack.corpus_review", "LegalCorpusReviewRequest"),
    "LegalCorpusTrust": ("polisyos.lex.normpack.corpus_review", "LegalCorpusTrust"),
    "execute_legal_corpus_review": (
        "polisyos.lex.normpack.corpus_review",
        "execute_legal_corpus_review",
    ),
    "read_legal_corpus_review": ("polisyos.lex.normpack.corpus_review", "read_legal_corpus_review"),
    "LegalEditionCase": ("polisyos.lex.legal_evaluation.edition_comparison", "LegalEditionCase"),
    "LegalEditionComparisonRead": (
        "polisyos.lex.legal_evaluation.edition_comparison",
        "LegalEditionComparisonRead",
    ),
    "LegalEditionComparisonRequest": (
        "polisyos.lex.legal_evaluation.edition_comparison",
        "LegalEditionComparisonRequest",
    ),
    "compare_legal_editions": (
        "polisyos.lex.legal_evaluation.edition_comparison",
        "compare_legal_editions",
    ),
    "evaluate_legal_edition_case": (
        "polisyos.lex.legal_evaluation.edition_comparison",
        "evaluate_legal_edition_case",
    ),
    "read_legal_edition_comparison": (
        "polisyos.lex.legal_evaluation.edition_comparison",
        "read_legal_edition_comparison",
    ),
    # contracts
    "ChangeProposalRef": ("polisyos.core.contracts.lex", "ChangeProposalRef"),
    "LegalEvaluationRequest": ("polisyos.core.contracts.lex", "LegalEvaluationRequest"),
    "LegalReportRef": ("polisyos.core.contracts.lex", "LegalReportRef"),
    "ConstraintSeverity": (
        "polisyos.lex.legal_evaluation.transport_constraints",
        "ConstraintSeverity",
    ),
    "LegalConstraint": (
        "polisyos.lex.legal_evaluation.transport_constraints",
        "LegalConstraint",
    ),
    "LegalConstraintBridge": (
        "polisyos.lex.legal_evaluation.transport_constraints",
        "LegalConstraintBridge",
    ),
    "LegalConstraintSet": (
        "polisyos.lex.legal_evaluation.transport_constraints",
        "LegalConstraintSet",
    ),
    "LegalToDAGMapping": (
        "polisyos.lex.legal_evaluation.transport_constraints",
        "LegalToDAGMapping",
    ),
    "LegalToDAGMappingType": (
        "polisyos.lex.legal_evaluation.transport_constraints",
        "LegalToDAGMappingType",
    ),
    "LegalSourceRelationRefusal": (
        "polisyos.data_forge.read_api.legal",
        "LegalSourceRelationRefusal",
    ),
    "LegalSourceRelationVerificationMissingError": (
        "polisyos.data_forge.read_api.legal",
        "LegalSourceRelationVerificationMissingError",
    ),
    "is_transport_blocked": (
        "polisyos.lex.legal_evaluation.transport_constraints",
        "is_transport_blocked",
    ),
    # api
    "assemble_norm_pack": ("polisyos.lex.api", "assemble_norm_pack"),
    "build_legal_authority_report": (
        "polisyos.lex.normpack.legal_authority",
        "build_legal_authority_report",
    ),
    "build_legal_authority_requirement_artifact": (
        "polisyos.lex.normpack",
        "build_legal_authority_requirement_artifact",
    ),
    "build_normative_applicability_report": (
        "polisyos.lex.normpack.applicability_report",
        "build_normative_applicability_report",
    ),
    "build_runtime_normative_applicability_report": (
        "polisyos.lex.normpack.applicability_report",
        "build_runtime_normative_applicability_report",
    ),
    "evaluate_legality": ("polisyos.lex.api", "evaluate_legality"),
    "evaluate_transport_constraints": (
        "polisyos.lex.api",
        "evaluate_transport_constraints",
    ),
    "project_claim_norm_rule": (
        "polisyos.lex.normpack.assemble_pack",
        "project_claim_norm_rule",
    ),
    "propose_changes": ("polisyos.lex.api", "propose_changes"),
    "resolve_active_version": ("polisyos.lex.api", "resolve_active_version"),
    "LexBenchmarkOutcome": (
        "polisyos.lex.knowledge.benchmark",
        "LexBenchmarkOutcome",
    ),
    "run_legal_benchmark": (
        "polisyos.lex.knowledge.benchmark",
        "run_legal_benchmark",
    ),
    # errors
    "LexError": ("polisyos.lex.exception_taxonomy", "LexError"),
    "LexIndexError": ("polisyos.lex.exception_taxonomy", "LexIndexError"),
    "LexIngestError": ("polisyos.lex.exception_taxonomy", "LexIngestError"),
    "LexNotReadyError": ("polisyos.lex.exception_taxonomy", "LexNotReadyError"),
    "LexStructureError": ("polisyos.lex.exception_taxonomy", "LexStructureError"),
    "LexValidationError": ("polisyos.lex.exception_taxonomy", "LexValidationError"),
    "LexVersioningError": ("polisyos.lex.exception_taxonomy", "LexVersioningError"),
    "LexFabricEvidencePath": ("polisyos.lex.provenance", "LexFabricEvidencePath"),
    "lex_evidence_from_fabric_decision_data": (
        "polisyos.lex.provenance",
        "lex_evidence_from_fabric_decision_data",
    ),
    # types
    "ActiveVersionResult": ("polisyos.lex.normpack.types", "ActiveVersionResult"),
    "ActiveVersionStrategy": ("polisyos.lex.normpack.types", "ActiveVersionStrategy"),
    "NormPackBudgets": ("polisyos.lex.normpack.types", "NormPackBudgets"),
    "NormPackBuildRequest": ("polisyos.lex.normpack.types", "NormPackBuildRequest"),
    "NormPackBuildResult": ("polisyos.lex.normpack.types", "NormPackBuildResult"),
    # knowledge
    "LegalKnowledgeGraph": ("polisyos.lex.knowledge.search", "LegalKnowledgeGraph"),
    # interventions
    "HierarchicalPolicySearchPlan": (
        "polisyos.lex.interventions.strategic_response",
        "HierarchicalPolicySearchPlan",
    ),
    "InterventionKnobDictionaryEntry": (
        "polisyos.lex.interventions.artifacts",
        "InterventionKnobDictionaryEntry",
    ),
    "InterventionKnobSpec": ("polisyos.lex.interventions", "InterventionKnobSpec"),
    "LexInterventionMapEntry": (
        "polisyos.lex.interventions.artifacts",
        "LexInterventionMapEntry",
    ),
    "LexInterventionCompiler": (
        "polisyos.lex.interventions",
        "LexInterventionCompiler",
    ),
    "LexPolicyBundleInput": (
        "polisyos.lex.interventions.artifacts",
        "LexPolicyBundleInput",
    ),
    "LexProvisionDirective": ("polisyos.lex.interventions", "LexProvisionDirective"),
    "LexProvisionMappingRegistry": (
        "polisyos.lex.interventions.artifacts",
        "LexProvisionMappingRegistry",
    ),
    "ProvisionProgramCrosswalkEntry": (
        "polisyos.lex.interventions.artifacts",
        "ProvisionProgramCrosswalkEntry",
    ),
    "StrategicResponseRegistryEntry": (
        "polisyos.lex.interventions",
        "StrategicResponseRegistryEntry",
    ),
    "StrategicResponseSpecRegistry": (
        "polisyos.lex.interventions",
        "StrategicResponseSpecRegistry",
    ),
    "TemporalInterventionSequencer": (
        "polisyos.lex.interventions.sequencing",
        "TemporalInterventionSequencer",
    ),
    "TemporalInterventionStepInput": (
        "polisyos.lex.interventions",
        "TemporalInterventionStepInput",
    ),
    # simulator
    "AffectedKPI": ("polisyos.lex.simulator", "AffectedKPI"),
    "ComplianceDelta": ("polisyos.lex.simulator", "ComplianceDelta"),
    "ComplianceTransition": ("polisyos.lex.simulator", "ComplianceTransition"),
    "MutationIntent": ("polisyos.lex.simulator", "MutationIntent"),
    "NormChange": ("polisyos.lex.simulator", "NormChange"),
    "NormChangeType": ("polisyos.lex.simulator", "NormChangeType"),
    "NormDiff": ("polisyos.lex.simulator", "NormDiff"),
    "NormImpactAnalyzer": ("polisyos.lex.simulator", "NormImpactAnalyzer"),
    "NormImpactReport": ("polisyos.lex.simulator", "NormImpactReport"),
    "NormPackMutator": ("polisyos.lex.simulator", "NormPackMutator"),
    "diff_norm_packs": ("polisyos.lex.simulator", "diff_norm_packs"),
}


if TYPE_CHECKING:
    from polisyos.core.contracts import (
        ChangeProposalRef as ChangeProposalRef,
    )
    from polisyos.core.contracts import (
        LegalEvaluationRequest as LegalEvaluationRequest,
    )
    from polisyos.core.contracts import (
        LegalReportRef as LegalReportRef,
    )
    from polisyos.data_forge.read_api.legal import (
        LegalSourceRelationRefusal as LegalSourceRelationRefusal,
    )
    from polisyos.data_forge.read_api.legal import (
        LegalSourceRelationVerificationMissingError as LegalSourceRelationVerificationMissingError,
    )
    from polisyos.lex.api import (
        assemble_norm_pack as assemble_norm_pack,
    )
    from polisyos.lex.api import (
        evaluate_legality as evaluate_legality,
    )
    from polisyos.lex.api import (
        evaluate_transport_constraints as evaluate_transport_constraints,
    )
    from polisyos.lex.api import (
        propose_changes as propose_changes,
    )
    from polisyos.lex.api import (
        resolve_active_version as resolve_active_version,
    )
    from polisyos.lex.exception_taxonomy import (
        LexError as LexError,
    )
    from polisyos.lex.exception_taxonomy import (
        LexIndexError as LexIndexError,
    )
    from polisyos.lex.exception_taxonomy import (
        LexIngestError as LexIngestError,
    )
    from polisyos.lex.exception_taxonomy import (
        LexNotReadyError as LexNotReadyError,
    )
    from polisyos.lex.exception_taxonomy import (
        LexStructureError as LexStructureError,
    )
    from polisyos.lex.exception_taxonomy import (
        LexValidationError as LexValidationError,
    )
    from polisyos.lex.exception_taxonomy import (
        LexVersioningError as LexVersioningError,
    )
    from polisyos.lex.interventions import (
        HierarchicalPolicySearchPlan as HierarchicalPolicySearchPlan,
    )
    from polisyos.lex.interventions import (
        InterventionKnobSpec as InterventionKnobSpec,
    )
    from polisyos.lex.interventions import (
        LexInterventionCompiler as LexInterventionCompiler,
    )
    from polisyos.lex.interventions import (
        LexProvisionDirective as LexProvisionDirective,
    )
    from polisyos.lex.interventions import (
        StrategicResponseRegistryEntry as StrategicResponseRegistryEntry,
    )
    from polisyos.lex.interventions import (
        StrategicResponseSpecRegistry as StrategicResponseSpecRegistry,
    )
    from polisyos.lex.interventions import (
        TemporalInterventionSequencer as TemporalInterventionSequencer,
    )
    from polisyos.lex.interventions import (
        TemporalInterventionStepInput as TemporalInterventionStepInput,
    )
    from polisyos.lex.interventions.artifacts import (
        InterventionKnobDictionaryEntry as InterventionKnobDictionaryEntry,
    )
    from polisyos.lex.interventions.artifacts import (
        LexInterventionMapEntry as LexInterventionMapEntry,
    )
    from polisyos.lex.interventions.artifacts import (
        LexPolicyBundleInput as LexPolicyBundleInput,
    )
    from polisyos.lex.interventions.artifacts import (
        LexProvisionMappingRegistry as LexProvisionMappingRegistry,
    )
    from polisyos.lex.interventions.artifacts import (
        ProvisionProgramCrosswalkEntry as ProvisionProgramCrosswalkEntry,
    )
    from polisyos.lex.knowledge.benchmark import (
        LexBenchmarkOutcome as LexBenchmarkOutcome,
    )
    from polisyos.lex.knowledge.benchmark import (
        run_legal_benchmark as run_legal_benchmark,
    )
    from polisyos.lex.knowledge.search import (
        LegalKnowledgeGraph as LegalKnowledgeGraph,
    )
    from polisyos.lex.legal_evaluation.edition_comparison import (
        LegalEditionCase as LegalEditionCase,
    )
    from polisyos.lex.legal_evaluation.edition_comparison import (
        LegalEditionComparisonRead as LegalEditionComparisonRead,
    )
    from polisyos.lex.legal_evaluation.edition_comparison import (
        LegalEditionComparisonRequest as LegalEditionComparisonRequest,
    )
    from polisyos.lex.legal_evaluation.edition_comparison import (
        compare_legal_editions as compare_legal_editions,
    )
    from polisyos.lex.legal_evaluation.edition_comparison import (
        evaluate_legal_edition_case as evaluate_legal_edition_case,
    )
    from polisyos.lex.legal_evaluation.edition_comparison import (
        read_legal_edition_comparison as read_legal_edition_comparison,
    )
    from polisyos.lex.legal_evaluation.transport_constraints import (
        ConstraintSeverity as ConstraintSeverity,
    )
    from polisyos.lex.legal_evaluation.transport_constraints import (
        LegalConstraint as LegalConstraint,
    )
    from polisyos.lex.legal_evaluation.transport_constraints import (
        LegalConstraintBridge as LegalConstraintBridge,
    )
    from polisyos.lex.legal_evaluation.transport_constraints import (
        LegalConstraintSet as LegalConstraintSet,
    )
    from polisyos.lex.legal_evaluation.transport_constraints import (
        LegalToDAGMapping as LegalToDAGMapping,
    )
    from polisyos.lex.legal_evaluation.transport_constraints import (
        LegalToDAGMappingType as LegalToDAGMappingType,
    )
    from polisyos.lex.legal_evaluation.transport_constraints import (
        is_transport_blocked as is_transport_blocked,
    )
    from polisyos.lex.normpack import (
        build_legal_authority_report as build_legal_authority_report,
    )
    from polisyos.lex.normpack import (
        build_legal_authority_requirement_artifact as build_legal_authority_requirement_artifact,
    )
    from polisyos.lex.normpack.applicability import applies_to_context as applies_to_context
    from polisyos.lex.normpack.applicability_report import (
        build_normative_applicability_report as build_normative_applicability_report,
    )
    from polisyos.lex.normpack.applicability_report import (
        build_runtime_normative_applicability_report as build_runtime_normative_applicability_report,
    )
    from polisyos.lex.normpack.assemble_pack import (
        project_claim_norm_rule as project_claim_norm_rule,
    )
    from polisyos.lex.normpack.corpus_review import LegalCorpusRead as LegalCorpusRead
    from polisyos.lex.normpack.corpus_review import (
        LegalCorpusReviewRequest as LegalCorpusReviewRequest,
    )
    from polisyos.lex.normpack.corpus_review import LegalCorpusTrust as LegalCorpusTrust
    from polisyos.lex.normpack.corpus_review import (
        execute_legal_corpus_review as execute_legal_corpus_review,
    )
    from polisyos.lex.normpack.corpus_review import (
        read_legal_corpus_review as read_legal_corpus_review,
    )
    from polisyos.lex.normpack.types import (
        ActiveVersionResult as ActiveVersionResult,
    )
    from polisyos.lex.normpack.types import (
        ActiveVersionStrategy as ActiveVersionStrategy,
    )
    from polisyos.lex.normpack.types import (
        NormPackBudgets as NormPackBudgets,
    )
    from polisyos.lex.normpack.types import (
        NormPackBuildRequest as NormPackBuildRequest,
    )
    from polisyos.lex.normpack.types import (
        NormPackBuildResult as NormPackBuildResult,
    )
    from polisyos.lex.provenance import (
        LexFabricEvidencePath as LexFabricEvidencePath,
    )
    from polisyos.lex.provenance import (
        lex_evidence_from_fabric_decision_data as lex_evidence_from_fabric_decision_data,
    )
    from polisyos.lex.simulator import (
        AffectedKPI as AffectedKPI,
    )
    from polisyos.lex.simulator import (
        ComplianceDelta as ComplianceDelta,
    )
    from polisyos.lex.simulator import (
        ComplianceTransition as ComplianceTransition,
    )
    from polisyos.lex.simulator import (
        MutationIntent as MutationIntent,
    )
    from polisyos.lex.simulator import (
        NormChange as NormChange,
    )
    from polisyos.lex.simulator import (
        NormChangeType as NormChangeType,
    )
    from polisyos.lex.simulator import (
        NormDiff as NormDiff,
    )
    from polisyos.lex.simulator import (
        NormImpactAnalyzer as NormImpactAnalyzer,
    )
    from polisyos.lex.simulator import (
        NormImpactReport as NormImpactReport,
    )
    from polisyos.lex.simulator import (
        NormPackMutator as NormPackMutator,
    )
    from polisyos.lex.simulator import (
        diff_norm_packs as diff_norm_packs,
    )


def __getattr__(name: str) -> object:
    """Load a public Lex symbol on first access.

    Args:
        name: Export name listed in ``__all__``.

    Returns:
        Imported symbol cached in this module's globals.

    Raises:
        AttributeError: If ``name`` is not part of the supported Lex facade.
    """
    if name not in _LAZY_IMPORTS:
        raise AttributeError(f"module 'polisyos.lex' has no attribute '{name}'")
    module_name, attr_name = _LAZY_IMPORTS[name]
    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return eager globals plus lazy Lex exports for introspection tooling."""
    return sorted(list(globals().keys()) + list(_LAZY_IMPORTS.keys()))
