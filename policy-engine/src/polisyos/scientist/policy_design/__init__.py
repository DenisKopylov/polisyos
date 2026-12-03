"""Policy design typed schema and objective stack.

This package intentionally uses lazy re-exports to avoid import cycles between
``policy_design.output`` and downstream consumers such as ``judge_stack``.
"""

from __future__ import annotations

from importlib import import_module

_SYMBOL_TO_MODULE = {
    "AdversarialScenarioBundle": "polisyos.scientist.policy_design.adversary",
    "AdversarialScenarioProposal": "polisyos.scientist.policy_design.adversary",
    "AdversaryExecutionResult": "polisyos.scientist.policy_design.adversary",
    "BudgetAllocationEntry": "polisyos.scientist.policy_design.schema",
    "BaselineComparisonCompiler": "polisyos.scientist.policy_design.baseline_compiler",
    "BaselineComparisonInput": "polisyos.scientist.policy_design.baseline_compiler",
    "ChampionPolicyDossier": "polisyos.scientist.policy_design.output",
    "ClaimDecompositionCompiler": "polisyos.scientist.policy_design.claim_decomposition",
    "ClaimDecompositionFacet": "polisyos.scientist.policy_design.claim_decomposition",
    "ClaimDecompositionInput": "polisyos.scientist.policy_design.claim_decomposition",
    "ClaimDecompositionNamedAlternative": "polisyos.scientist.policy_design.claim_decomposition",
    "ClaimDecompositionObligation": "polisyos.scientist.policy_design.claim_decomposition",
    "ConstraintStatus": "polisyos.scientist.policy_design.objectives",
    "ConstraintCritic": "polisyos.scientist.policy_design.critic",
    "ConstraintCriticInput": "polisyos.scientist.policy_design.critic",
    "ConstraintCritique": "polisyos.scientist.policy_design.critic",
    "ConstraintFinding": "polisyos.scientist.policy_design.critic",
    "ConstraintSatisfactionReport": "polisyos.scientist.policy_design.output",
    "ConstraintTrace": "polisyos.scientist.policy_design.critic",
    "CriticDiversitySummary": "polisyos.scientist.policy_design.critic_contracts",
    "CriticDiversityWarning": "polisyos.scientist.policy_design.critic_contracts",
    "CriticEnsembleReport": "polisyos.scientist.policy_design.critic_contracts",
    "CriticEnvelope": "polisyos.scientist.policy_design.critic_contracts",
    "CriticConsensusCandidate": "polisyos.scientist.policy_design.critic_contracts",
    "CriticConsensusReport": "polisyos.scientist.policy_design.critic_contracts",
    "CriticVerdict": "polisyos.scientist.policy_design.critic_contracts",
    "DeterministicPolicyTranslator": "polisyos.scientist.policy_design.translator",
    "FallbackVariant": "polisyos.scientist.policy_design.schema",
    "FormulatorCandidate": "polisyos.scientist.policy_design.formulator",
    "GovernanceGatePacket": "polisyos.scientist.policy_design.output",
    "HarmEnvelope": "polisyos.scientist.policy_design.schema",
    "HierarchicalSearchConfig": "polisyos.scientist.policy_design.search",
    "HierarchicalSearchCoordinator": "polisyos.scientist.policy_design.search",
    "HierarchicalSearchResult": "polisyos.scientist.policy_design.search",
    "HierarchicalSearchState": "polisyos.scientist.policy_design.search",
    "ImplementationPlan": "polisyos.scientist.policy_design.output",
    "InMemoryHypothesisLedger": "polisyos.scientist.policy_design.formulator",
    "LLMFormulator": "polisyos.scientist.policy_design.formulator",
    "LLMFormulatorInput": "polisyos.scientist.policy_design.formulator",
    "LLMFormulatorOutput": "polisyos.scientist.policy_design.formulator",
    "MonitoringSignalSpec": "polisyos.scientist.policy_design.schema",
    "MultiCriticEnsemble": "polisyos.scientist.policy_design.critic_ensemble",
    "NarrativeVariant": "polisyos.scientist.policy_design.search",
    "MethodMetricObservation": "polisyos.scientist.methods.search.objective",
    "MethodMetricPredicateEvidence": "polisyos.scientist.methods.search.objective",
    "MethodMetricSourceUnit": "polisyos.scientist.methods.search.objective",
    "SelectedMethodMetricArtifactRef": "polisyos.scientist.methods.search.objective",
    "ObjectiveChannelValue": "polisyos.scientist.policy_design.objectives",
    "ObjectiveDirection": "polisyos.scientist.policy_design.objectives",
    "ObjectiveKind": "polisyos.scientist.policy_design.objectives",
    "ObjectiveStack": "polisyos.scientist.policy_design.objectives",
    "ParameterScheduleEntry": "polisyos.scientist.policy_design.schema",
    "ParameterSearchSpec": "polisyos.scientist.policy_design.search",
    "PolicyAssumptionSpec": "polisyos.scientist.policy_design.schema",
    "PolicyArtifactBuildInput": "polisyos.scientist.policy_design.output",
    "PolicyArtifactBuilder": "polisyos.scientist.policy_design.output",
    "PolicyArtifactBundle": "polisyos.scientist.policy_design.output",
    "PolicyCandidateSchema": "polisyos.scientist.policy_design.schema",
    "PolicyEvaluationBundle": "polisyos.scientist.policy_design.objectives",
    "PolicyEvaluationVector": "polisyos.scientist.policy_design.objectives",
    "PolicyBrief": "polisyos.scientist.policy_design.output",
    "PolicyFrontierReport": "polisyos.scientist.policy_design.output",
    "PolicyParameterCodec": "polisyos.scientist.policy_design.search",
    "PolicyRiskNote": "polisyos.scientist.policy_design.translator",
    "PolicySearchLevel": "polisyos.scientist.policy_design.search",
    "PolicyTranslatorConfig": "polisyos.scientist.policy_design.translator",
    "PolicyTranslatorWorker": "polisyos.scientist.policy_design.translator",
    "RecommendedAction": "polisyos.scientist.policy_design.translator",
    "RejectedAlternativesSummary": "polisyos.scientist.policy_design.output",
    "ReplayableAuditBundle": "polisyos.scientist.policy_design.output",
    "RolloutStep": "polisyos.scientist.policy_design.schema",
    "ScenarioAdversaryConfig": "polisyos.scientist.policy_design.adversary",
    "ScenarioAdversaryWorker": "polisyos.scientist.policy_design.adversary",
    "ScenarioAttackSurface": "polisyos.scientist.policy_design.adversary",
    "SelectedFiniteStressScenarios": "polisyos.scientist.methods.doe.stress_report",
    "StructureCandidate": "polisyos.scientist.policy_design.search",
    "SubgroupImpactReport": "polisyos.scientist.policy_design.output",
    "TargetPopulationSpec": "polisyos.scientist.policy_design.schema",
    "TradeoffRow": "polisyos.scientist.policy_design.output",
    "TransportAssumptionSpec": "polisyos.scientist.policy_design.schema",
    "TransportabilityReport": "polisyos.scientist.policy_design.output",
    "TranslatorComplianceFinding": "polisyos.scientist.policy_design.translator",
    "TranslatorCompliancePass": "polisyos.scientist.policy_design.translator",
    "TranslatorComplianceResult": "polisyos.scientist.policy_design.translator",
    "TranslatorInputBundle": "polisyos.scientist.policy_design.translator",
    "TranslatorMaterialization": "polisyos.scientist.policy_design.translator",
    "UncertaintyReport": "polisyos.scientist.policy_design.output",
    "build_critic_candidate": "polisyos.scientist.policy_design.critic_contracts",
    "critic_consensus_to_obligation_candidates": (
        "polisyos.scientist.policy_design.critic_obligation_bridge"
    ),
    "critic_verdict": "polisyos.scientist.policy_design.critic_contracts",
    "derive_phase2_parameter_bounds": "polisyos.scientist.policy_design.search",
    "evaluate_runtime_stress_refutation": (
        "polisyos.scientist.methods.search.funnel.level5_refutation_governance"
    ),
    "materialize_translator_inputs": "polisyos.scientist.policy_design.translator",
    "project_critic_consensus": "polisyos.scientist.policy_design.critic_ensemble",
    "critique_to_failure_cards": "polisyos.scientist.policy_design.critic",
    "critique_to_lesson_cards": "polisyos.scientist.policy_design.critic",
    "compile_claim_decomposition": "polisyos.scientist.policy_design.claim_decomposition",
    "compile_baseline_comparisons": "polisyos.scientist.policy_design.baseline_compiler",
    "baseline_comparison_audit_surface": ("polisyos.scientist.policy_design.baseline_compiler"),
    "compile_participation_requirements_from_claim_ledger": (
        "polisyos.scientist.policy_design.claim_decomposition"
    ),
    "load_adversarial_scenario_bundle": "polisyos.scientist.policy_design.adversary",
    "load_policy_artifact_bundle": "polisyos.scientist.policy_design.output",
    "load_policy_brief": "polisyos.scientist.policy_design.output",
    "load_policy_candidate_schema": "polisyos.scientist.policy_design.schema",
    "persist_adversarial_scenario_bundle": "polisyos.scientist.policy_design.adversary",
    "persist_policy_artifact_bundle": "polisyos.scientist.policy_design.output",
    "persist_policy_brief": "polisyos.scientist.policy_design.output",
    "persist_policy_candidate_schema": "polisyos.scientist.policy_design.schema",
    "trace_to_mutation_hints": "polisyos.scientist.policy_design.critic",
    "CurrentPolicyComparisonRead": "polisyos.scientist.policy_design.current_policy",
    "CurrentPolicyComparisonRequest": "polisyos.scientist.policy_design.current_policy",
    "CurrentPolicyTrust": "polisyos.scientist.policy_design.current_policy_inputs",
    "PolicyDeliveryJournal": "polisyos.scientist.policy_design.current_policy_inputs",
    "PolicyMeasurement": "polisyos.scientist.policy_design.current_policy_inputs",
    "PolicyPopulation": "polisyos.scientist.policy_design.current_policy_inputs",
    "PolicyRuleEdition": "polisyos.scientist.policy_design.current_policy_inputs",
    "PolicySlice": "polisyos.scientist.policy_design.current_policy_inputs",
    "PolicyComparisonError": "polisyos.scientist.policy_design.current_policy_inputs",
    "compare_current_policy": "polisyos.scientist.policy_design.current_policy",
    "load_current_policy_catalog": "polisyos.scientist.policy_design.current_policy_inputs",
    "load_current_policy_rule": "polisyos.scientist.policy_design.current_policy_inputs",
    "load_policy_input": "polisyos.scientist.policy_design.current_policy_inputs",
    "read_current_policy_comparison": "polisyos.scientist.policy_design.current_policy",
    "select_current_policy_rule": "polisyos.scientist.policy_design.current_policy_inputs",
    "MeasuredBoundReading": "polisyos.scientist.methods.search.measured_decision",
    "MeasuredDecisionFramingVerifier": "polisyos.scientist.methods.search.measured_decision",
    "MeasuredDecisionReadback": "polisyos.scientist.methods.search.measured_decision",
    "MeasuredDecisionResult": "polisyos.scientist.methods.search.measured_decision",
    "MeasuredDecisionResultRef": "polisyos.scientist.methods.search.measured_decision",
    "MeasuredDecisionSelection": "polisyos.scientist.methods.search.measured_decision",
    "check_measured_hard_bound": "polisyos.scientist.methods.search.measured_decision",
    "materialize_measured_decision": "polisyos.scientist.methods.search.measured_decision",
    "read_measured_decision": "polisyos.scientist.methods.search.measured_decision",
    "MeasurementScope": "polisyos.scientist.methods.search.measurement_voi",
    "SignalDecision": "polisyos.scientist.methods.search.measurement_voi",
    "resolve_measurement_source_ancestry": "polisyos.scientist.methods.search.measurement_voi",
    "verify_selected_normative_decision": (
        "polisyos.scientist.governance.normative_decision_verification"
    ),
    "validate_selected_workflow_stress_intent": "polisyos.scientist.methods.doe.stress_report",
}

__all__ = sorted(_SYMBOL_TO_MODULE)


def __getattr__(name: str) -> object:
    """Resolve public exports lazily to keep package import cycle-free."""
    if name not in _SYMBOL_TO_MODULE:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(_SYMBOL_TO_MODULE[name])
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
