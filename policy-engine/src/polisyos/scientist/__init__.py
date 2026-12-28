"""Stable Scientist package facade for workflow execution and run observability.

The root package intentionally exports a small contract surface:
`run_experiment()` for orchestration, `ExperimentState` as the boundary model
passed across DAG nodes, and the shared observability factories used by tests
and embedding runtimes. Imports are resolved lazily so importing
`polisyos.scientist` does not eagerly initialize optional workflow adapters,
Foundry/Fabric bridges, or governance registries.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from polisyos.scientist.evidence.claims.head_index import PacketBoundClaimLedgerSnapshot
    from polisyos.scientist.feedback.core import DecisionFeedbackService, compare_observed_metric
    from polisyos.scientist.feedback.exploratory import (
        ExploratoryFamilyReading,
        evaluate_exploratory_family,
    )
    from polisyos.scientist.governance.report import (
        GOVERNANCE_REPORT_OWNER_PROFILE,
        load_governance_report_artifact,
    )
    from polisyos.scientist.methods.autotune.methodjob_provider import LocalMethodJobProvider
    from polisyos.scientist.methods.autotune.models import (
        BenchmarkEvaluation,
        BenchmarkEvaluationAttempt,
        BenchmarkExecutionAccounting,
        BenchmarkSplit,
        BenchmarkSplitManifest,
        BenchmarkSuite,
        read_benchmark_evaluation,
    )
    from polisyos.scientist.methods.autotune.paid_methodjob import (
        PaidMethodJobExecutor,
        PaidMethodJobOutcome,
        PaidMethodJobUnresolvedError,
    )
    from polisyos.scientist.methods.search import (
        LessonRegistry,
        TransferContext,
        TransferTenantScopeStatus,
        load_lesson_card,
    )
    from polisyos.scientist.methods.search.blueprint_profile import (
        BlueprintHTEProfile,
        match_blueprint_hte_profile,
        prepare_blueprint_hte_context,
    )
    from polisyos.scientist.methods.search.portfolio import (
        PortfolioCombination,
        PortfolioEvaluationResult,
        PortfolioSearchCursor,
        PortfolioSearchSpace,
        PortfolioSweep,
        PortfolioSweepConfig,
        PortfolioSweepReport,
        read_portfolio_sweep_page,
        save_portfolio_sweep_page,
    )
    from polisyos.scientist.methods.search.transfer_context import (
        TransferScopeRefusedError,
        anonymize_tenant_id,
    )
    from polisyos.scientist.methods.search.voi_scheduler import (
        SchedulingDecision as SchedulingDecision,
    )
    from polisyos.scientist.nodes.builtins import (
        DistributionalIncomeUnit,
        DistributionalMeasurementBasis,
        resolve_distributional_income_unit,
    )
    from polisyos.scientist.nodes.builtins.causal.transport_resolution_inputs import (
        resolve_transport_attempt_selection,
    )
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerComputeReservation,
        BudgetLedgerPhysicalAttemptPolicy,
    )
    from polisyos.scientist.orchestration.llm.dispatch_budget import SignedGatewayProviderReceipt
    from polisyos.scientist.orchestration.llm.gateway_client import (
        GatewayLLMResponse,
        GatewayToolCall,
    )
    from polisyos.scientist.orchestration.llm.profiles import ModelProfile, ModelProfileRegistry
    from polisyos.scientist.orchestration.llm.request_profile import (
        ModelRequestIdentity,
        RequestProfileRefused,
        RequestProfileResolution,
        RequestWireFacts,
    )
    from polisyos.scientist.orchestration.llm.token_estimator import estimate_scoped_prompt_tokens
    from polisyos.scientist.orchestration.memory import (
        BalancedMemoryAuthorityBoundary,
        BalancedMemoryDecayPolicy,
        BalancedMemoryKind,
        BalancedMemoryRecord,
        BalancedMemoryScope,
        MemoryInfluenceMode,
        MemorySourceKind,
        MemorySourceStatus,
        MemoryVisibility,
        assert_reusable_memory_clean,
        balanced_memory_to_lesson_card,
    )
    from polisyos.scientist.orchestration.memory.authority import (
        AuthorizedNLAdvisoryMemoryRequest,
        prepare_verified_memory_advisory,
        select_nl_advisory_memory,
        verify_memory_advisory_source,
    )
    from polisyos.scientist.orchestration.workflows.selection import resolve_workflow_id

__all__ = [
    "ModelProfile",
    "ModelProfileRegistry",
    "BenchmarkSplit",
    "BenchmarkSplitManifest",
    "BenchmarkSuite",
    "read_benchmark_evaluation",
    "create_n4_producer_binding",
    "n4_producer_request_scope",
    "consume_n4_producer_request_context",
    "validate_n4_producer_context",
    "decision_packet_invocation_input_refs",
    "require_canonical_decision_packet_invocation",
    "DECISION_PACKET_INVOCATION_KIND",
    "DecisionPacketInvocationRecord",
    "CanonicalDecisionPacketInvocation",
    "CompletedDecisionPacketExecution",
    "EpochCertificateIssuanceNonReceipt",
    "EpochCertificateIssuanceOwner",
    "PersistedEpochCertificateIssuancePreparation",
    "require_canonical_decision_packet_execution",
    "DecisionValidityService",
    "EpochIndexScanRequest",
    "scan_epoch_owner_index",
    "GOVERNANCE_MONITOR_EVENT_KIND",
    "resolve_governance_monitor_event",
    "BlueprintHTEProfile",
    "BudgetState",
    "CritiqueReport",
    "DraftCompositionProposal",
    "DraftResult",
    "formalize_draft_composition",
    "persist_program_review",
    "read_program_review",
    "DistributionalIncomeUnit",
    "DistributionalMeasurementBasis",
    "ClaimLedgerCurrentHeadProjection",
    "ClaimLedgerOwnerPort",
    "PacketBoundClaimLedgerSnapshot",
    "ClaimLifecycleBridgeAdvanced",
    "EpochClaimLifecycleBridgeService",
    "ExperimentState",
    "KnowledgeToolkit",
    "LocalMethodJobProvider",
    "PaidMethodJobExecutor",
    "PaidMethodJobOutcome",
    "PaidMethodJobUnresolvedError",
    "ScientistLegalBenchmarkRunner",
    "ScientistRetrievalBenchmarkOutcome",
    "SchedulingDecision",
    "ToolContractSummary",
    "ToolDefinition",
    "ToolLoopResult",
    "ToolRegistry",
    "build_governance_pipeline",
    "build_default_claim_ledger_owner",
    "build_epoch_claim_lifecycle_bridge",
    "build_knowledge_tool_registry",
    "compare_observed_metric",
    "evaluate_exploratory_family",
    "ExploratoryFamilyReading",
    "create_traced_gateway_client",
    "GatewayDispatch",
    "GatewayLLMConfig",
    "DecisionFeedbackService",
    "GatewayLLMResponse",
    "GatewayToolCall",
    "GatewayRouteBudget",
    "GatewayRouteTariff",
    "BudgetLedgerComputeReservation",
    "BudgetLedgerPhysicalAttemptPolicy",
    "SignedGatewayProviderReceipt",
    "ModelRequestIdentity",
    "RequestProfileRefused",
    "RequestProfileResolution",
    "RequestWireFacts",
    "estimate_scoped_prompt_tokens",
    "PortfolioCombination",
    "PortfolioEvaluationResult",
    "PortfolioSearchCursor",
    "PortfolioSearchSpace",
    "PortfolioSweep",
    "PortfolioSweepConfig",
    "PortfolioSweepReport",
    "read_portfolio_sweep_page",
    "save_portfolio_sweep_page",
    "freeze_wire_object",
    "SimulatedGatewayLLMClient",
    "gateway_cache_reuse_scope",
    "is_llm_simulation_mode_enabled",
    "normalize_provider_endpoint",
    "provider_endpoint_fingerprint",
    "discover_scientist_nodes",
    "get_metrics",
    "get_tracer",
    "GOVERNANCE_REPORT_OWNER_PROFILE",
    "load_governance_passes",
    "load_governance_report_artifact",
    "match_blueprint_hte_profile",
    "prepare_blueprint_hte_context",
    "resolve_workflow_id",
    "resolve_distributional_income_unit",
    "resolve_transport_attempt_selection",
    "run_experiment",
    "run_tool_loop",
    "summarize_tool_contracts",
    "tool_contract_default_blockers",
]

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "ModelProfile": ("polisyos.scientist.orchestration.llm.profiles", "ModelProfile"),
    "ModelProfileRegistry": (
        "polisyos.scientist.orchestration.llm.profiles",
        "ModelProfileRegistry",
    ),
    "BenchmarkSplit": ("polisyos.scientist.methods.autotune.models", "BenchmarkSplit"),
    "BenchmarkSplitManifest": (
        "polisyos.scientist.methods.autotune.models",
        "BenchmarkSplitManifest",
    ),
    "BenchmarkSuite": ("polisyos.scientist.methods.autotune.models", "BenchmarkSuite"),
    "read_benchmark_evaluation": (
        "polisyos.scientist.methods.autotune.models",
        "read_benchmark_evaluation",
    ),
    "evaluate_exploratory_family": (
        "polisyos.scientist.feedback.exploratory",
        "evaluate_exploratory_family",
    ),
    "ExploratoryFamilyReading": (
        "polisyos.scientist.feedback.exploratory",
        "ExploratoryFamilyReading",
    ),
    "compare_observed_metric": (
        "polisyos.scientist.feedback.core",
        "compare_observed_metric",
    ),
    "create_n4_producer_binding": (
        "polisyos.scientist.orchestration.llm._n4_request",
        "_n4_binding",
    ),
    "n4_producer_request_scope": (
        "polisyos.scientist.orchestration.llm._n4_request",
        "_binding_scope",
    ),
    "consume_n4_producer_request_context": (
        "polisyos.scientist.orchestration.llm._n4_request",
        "_call_context",
    ),
    "validate_n4_producer_context": (
        "polisyos.scientist.orchestration.llm._n4_request",
        "_check_n4_context",
    ),
    "decision_packet_invocation_input_refs": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "decision_packet_invocation_input_refs",
    ),
    "require_canonical_decision_packet_invocation": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "require_canonical_decision_packet_invocation",
    ),
    "DECISION_PACKET_INVOCATION_KIND": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "DECISION_PACKET_INVOCATION_KIND",
    ),
    "DecisionPacketInvocationRecord": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "DecisionPacketInvocationRecord",
    ),
    "CanonicalDecisionPacketInvocation": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "CanonicalDecisionPacketInvocation",
    ),
    "CompletedDecisionPacketExecution": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "CompletedDecisionPacketExecution",
    ),
    "EpochCertificateIssuanceNonReceipt": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "EpochCertificateIssuanceNonReceipt",
    ),
    "EpochCertificateIssuanceOwner": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "EpochCertificateIssuanceOwner",
    ),
    "PersistedEpochCertificateIssuancePreparation": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "PersistedEpochCertificateIssuancePreparation",
    ),
    "require_canonical_decision_packet_execution": (
        "polisyos.scientist.validation.epoch_certificate_issuance",
        "require_canonical_decision_packet_execution",
    ),
    "EpochIndexScanRequest": (
        "polisyos.scientist.validation._epoch_index_scan",
        "EpochIndexScanRequest",
    ),
    "scan_epoch_owner_index": (
        "polisyos.scientist.validation._epoch_index_scan",
        "scan_epoch_owner_index",
    ),
    "DecisionValidityService": (
        "polisyos.scientist.validation.decision_validity",
        "DecisionValidityService",
    ),
    "GOVERNANCE_MONITOR_EVENT_KIND": (
        "polisyos.scientist.governance.continuous.monitors",
        "GOVERNANCE_MONITOR_EVENT_KIND",
    ),
    "resolve_governance_monitor_event": (
        "polisyos.scientist.governance.continuous.monitors",
        "resolve_governance_monitor_event",
    ),
    "BlueprintHTEProfile": (
        "polisyos.scientist.methods.search.blueprint_profile",
        "BlueprintHTEProfile",
    ),
    "match_blueprint_hte_profile": (
        "polisyos.scientist.methods.search.blueprint_profile",
        "match_blueprint_hte_profile",
    ),
    "DistributionalIncomeUnit": (
        "polisyos.scientist.nodes.builtins",
        "DistributionalIncomeUnit",
    ),
    "DistributionalMeasurementBasis": (
        "polisyos.scientist.nodes.builtins",
        "DistributionalMeasurementBasis",
    ),
    "resolve_distributional_income_unit": (
        "polisyos.scientist.nodes.builtins",
        "resolve_distributional_income_unit",
    ),
    "prepare_blueprint_hte_context": (
        "polisyos.scientist.methods.search.blueprint_profile",
        "prepare_blueprint_hte_context",
    ),
    "BudgetState": ("polisyos.scientist.orchestration.engine.budget", "BudgetState"),
    "LocalMethodJobProvider": (
        "polisyos.scientist.methods.autotune.methodjob_provider",
        "LocalMethodJobProvider",
    ),
    "PaidMethodJobExecutor": (
        "polisyos.scientist.methods.autotune.paid_methodjob",
        "PaidMethodJobExecutor",
    ),
    "PaidMethodJobOutcome": (
        "polisyos.scientist.methods.autotune.paid_methodjob",
        "PaidMethodJobOutcome",
    ),
    "PaidMethodJobUnresolvedError": (
        "polisyos.scientist.methods.autotune.paid_methodjob",
        "PaidMethodJobUnresolvedError",
    ),
    "SchedulingDecision": (
        "polisyos.scientist.methods.search.voi_scheduler",
        "SchedulingDecision",
    ),
    "CritiqueReport": ("polisyos.scientist.agent.protocols", "CritiqueReport"),
    "DraftCompositionProposal": ("polisyos.scientist.agent.protocols", "DraftCompositionProposal"),
    "DraftResult": ("polisyos.scientist.agent.protocols", "DraftResult"),
    "formalize_draft_composition": (
        "polisyos.scientist.agent.formalizer_composition",
        "formalize_draft_composition",
    ),
    "persist_program_review": (
        "polisyos.scientist.policy_design.program_groups",
        "persist_program_review",
    ),
    "read_program_review": (
        "polisyos.scientist.policy_design.program_groups",
        "read_program_review",
    ),
    "ClaimLedgerCurrentHeadProjection": (
        "polisyos.scientist.evidence.claims.head_index",
        "ClaimLedgerCurrentHeadProjection",
    ),
    "PacketBoundClaimLedgerSnapshot": (
        "polisyos.scientist.evidence.claims.head_index",
        "PacketBoundClaimLedgerSnapshot",
    ),
    "ClaimLedgerOwnerPort": (
        "polisyos.scientist.evidence.claims.head_index",
        "ClaimLedgerOwnerPort",
    ),
    "ClaimLifecycleBridgeAdvanced": (
        "polisyos.scientist.evidence.claims.head_index",
        "ClaimLifecycleBridgeAdvanced",
    ),
    "EpochClaimLifecycleBridgeService": (
        "polisyos.scientist.governance.continuous.lifecycle_bridge",
        "EpochClaimLifecycleBridgeService",
    ),
    "ExperimentState": (
        "polisyos.scientist.orchestration.engine.state",
        "ExperimentState",
    ),
    "KnowledgeToolkit": (
        "polisyos.scientist.agent.knowledge_tools",
        "KnowledgeToolkit",
    ),
    "ScientistLegalBenchmarkRunner": (
        "polisyos.scientist.agent.knowledge_benchmark",
        "ScientistLegalBenchmarkRunner",
    ),
    "ScientistRetrievalBenchmarkOutcome": (
        "polisyos.scientist.agent.knowledge_benchmark",
        "ScientistRetrievalBenchmarkOutcome",
    ),
    "ToolContractSummary": (
        "polisyos.scientist.agent.tool_contracts",
        "ToolContractSummary",
    ),
    "ToolDefinition": ("polisyos.scientist.agent.tools.schema", "ToolDefinition"),
    "ToolLoopResult": ("polisyos.scientist.agent.tools.tool_loop", "ToolLoopResult"),
    "ToolRegistry": ("polisyos.scientist.agent.tools.registry", "ToolRegistry"),
    "build_governance_pipeline": (
        "polisyos.scientist.api",
        "build_governance_pipeline",
    ),
    "build_default_claim_ledger_owner": (
        "polisyos.scientist.evidence.claims.head_index",
        "build_default_claim_ledger_owner",
    ),
    "build_epoch_claim_lifecycle_bridge": (
        "polisyos.scientist.governance.continuous.lifecycle_bridge",
        "build_epoch_claim_lifecycle_bridge",
    ),
    "build_knowledge_tool_registry": (
        "polisyos.scientist.agent.tools.knowledge_tools_adapter",
        "build_knowledge_tool_registry",
    ),
    "create_traced_gateway_client": (
        "polisyos.scientist.orchestration.llm.factory",
        "create_traced_gateway_client",
    ),
    "GatewayDispatch": (
        "polisyos.scientist.orchestration.llm.fallback_router",
        "GatewayDispatch",
    ),
    "GatewayLLMConfig": ("polisyos.scientist.orchestration.llm.factory", "GatewayLLMConfig"),
    "DecisionFeedbackService": ("polisyos.scientist.feedback.core", "DecisionFeedbackService"),
    "GatewayToolCall": ("polisyos.scientist.orchestration.llm.gateway_client", "GatewayToolCall"),
    "GatewayLLMResponse": (
        "polisyos.scientist.orchestration.llm.gateway_client",
        "GatewayLLMResponse",
    ),
    "GatewayRouteBudget": (
        "polisyos.scientist.orchestration.llm.dispatch_budget",
        "GatewayRouteBudget",
    ),
    "GatewayRouteTariff": (
        "polisyos.scientist.orchestration.llm.dispatch_budget",
        "GatewayRouteTariff",
    ),
    "BudgetLedgerComputeReservation": (
        "polisyos.scientist.orchestration.engine.budget_ledger",
        "BudgetLedgerComputeReservation",
    ),
    "BudgetLedgerPhysicalAttemptPolicy": (
        "polisyos.scientist.orchestration.engine.budget_ledger",
        "BudgetLedgerPhysicalAttemptPolicy",
    ),
    "SignedGatewayProviderReceipt": (
        "polisyos.scientist.orchestration.llm.dispatch_budget",
        "SignedGatewayProviderReceipt",
    ),
    "ModelRequestIdentity": (
        "polisyos.scientist.orchestration.llm.request_profile",
        "ModelRequestIdentity",
    ),
    "RequestProfileRefused": (
        "polisyos.scientist.orchestration.llm.request_profile",
        "RequestProfileRefused",
    ),
    "RequestProfileResolution": (
        "polisyos.scientist.orchestration.llm.request_profile",
        "RequestProfileResolution",
    ),
    "RequestWireFacts": (
        "polisyos.scientist.orchestration.llm.request_profile",
        "RequestWireFacts",
    ),
    "estimate_scoped_prompt_tokens": (
        "polisyos.scientist.orchestration.llm.token_estimator",
        "estimate_scoped_prompt_tokens",
    ),
    "PortfolioCombination": (
        "polisyos.scientist.methods.search.portfolio",
        "PortfolioCombination",
    ),
    "PortfolioEvaluationResult": (
        "polisyos.scientist.methods.search.portfolio",
        "PortfolioEvaluationResult",
    ),
    "PortfolioSearchCursor": (
        "polisyos.scientist.methods.search.portfolio",
        "PortfolioSearchCursor",
    ),
    "PortfolioSearchSpace": (
        "polisyos.scientist.methods.search.portfolio",
        "PortfolioSearchSpace",
    ),
    "PortfolioSweep": ("polisyos.scientist.methods.search.portfolio", "PortfolioSweep"),
    "PortfolioSweepConfig": (
        "polisyos.scientist.methods.search.portfolio",
        "PortfolioSweepConfig",
    ),
    "PortfolioSweepReport": (
        "polisyos.scientist.methods.search.portfolio",
        "PortfolioSweepReport",
    ),
    "read_portfolio_sweep_page": (
        "polisyos.scientist.methods.search.portfolio",
        "read_portfolio_sweep_page",
    ),
    "save_portfolio_sweep_page": (
        "polisyos.scientist.methods.search.portfolio",
        "save_portfolio_sweep_page",
    ),
    "freeze_wire_object": (
        "polisyos.scientist.orchestration.llm.prepared_request",
        "freeze_wire_object",
    ),
    "SimulatedGatewayLLMClient": (
        "polisyos.scientist.orchestration.llm.simulated_gateway",
        "SimulatedGatewayLLMClient",
    ),
    "gateway_cache_reuse_scope": (
        "polisyos.scientist.orchestration.llm.factory",
        "gateway_cache_reuse_scope",
    ),
    "is_llm_simulation_mode_enabled": (
        "polisyos.scientist.orchestration.llm.factory",
        "is_llm_simulation_mode_enabled",
    ),
    "normalize_provider_endpoint": (
        "polisyos.scientist.orchestration.llm.provider_verification",
        "normalize_provider_endpoint",
    ),
    "provider_endpoint_fingerprint": (
        "polisyos.scientist.orchestration.llm.provider_verification",
        "provider_endpoint_fingerprint",
    ),
    "discover_scientist_nodes": ("polisyos.scientist.api", "discover_scientist_nodes"),
    "get_metrics": ("polisyos.core.observability", "get_metrics"),
    "get_tracer": ("polisyos.core.observability", "get_tracer"),
    "GOVERNANCE_REPORT_OWNER_PROFILE": (
        "polisyos.scientist.governance.report",
        "GOVERNANCE_REPORT_OWNER_PROFILE",
    ),
    "load_governance_passes": ("polisyos.scientist.api", "load_governance_passes"),
    "load_governance_report_artifact": (
        "polisyos.scientist.governance.report",
        "load_governance_report_artifact",
    ),
    "resolve_workflow_id": (
        "polisyos.scientist.orchestration.workflows.selection",
        "resolve_workflow_id",
    ),
    "resolve_transport_attempt_selection": (
        "polisyos.scientist.nodes.builtins.causal.transport_resolution_inputs",
        "resolve_transport_attempt_selection",
    ),
    "run_experiment": ("polisyos.scientist.api", "run_experiment"),
    "run_tool_loop": ("polisyos.scientist.agent.tools.tool_loop", "run_tool_loop"),
    "summarize_tool_contracts": (
        "polisyos.scientist.agent.tool_contracts",
        "summarize_tool_contracts",
    ),
    "tool_contract_default_blockers": (
        "polisyos.scientist.agent.tool_contracts",
        "tool_contract_default_blockers",
    ),
    # First-party Runtime bindings; intentionally excluded from public __all__.
    "BenchmarkEvaluation": ("polisyos.scientist.methods.autotune.models", "BenchmarkEvaluation"),
    "BenchmarkEvaluationAttempt": (
        "polisyos.scientist.methods.autotune.models",
        "BenchmarkEvaluationAttempt",
    ),
    "BenchmarkExecutionAccounting": (
        "polisyos.scientist.methods.autotune.models",
        "BenchmarkExecutionAccounting",
    ),
    "LessonRegistry": ("polisyos.scientist.methods.search", "LessonRegistry"),
    "load_lesson_card": ("polisyos.scientist.methods.search", "load_lesson_card"),
    "TransferContext": ("polisyos.scientist.methods.search", "TransferContext"),
    "TransferScopeRefusedError": (
        "polisyos.scientist.methods.search.transfer_context",
        "TransferScopeRefusedError",
    ),
    "TransferTenantScopeStatus": (
        "polisyos.scientist.methods.search",
        "TransferTenantScopeStatus",
    ),
    "anonymize_tenant_id": (
        "polisyos.scientist.methods.search.transfer_context",
        "anonymize_tenant_id",
    ),
    "BalancedMemoryAuthorityBoundary": (
        "polisyos.scientist.orchestration.memory",
        "BalancedMemoryAuthorityBoundary",
    ),
    "BalancedMemoryDecayPolicy": (
        "polisyos.scientist.orchestration.memory",
        "BalancedMemoryDecayPolicy",
    ),
    "BalancedMemoryKind": ("polisyos.scientist.orchestration.memory", "BalancedMemoryKind"),
    "BalancedMemoryRecord": (
        "polisyos.scientist.orchestration.memory",
        "BalancedMemoryRecord",
    ),
    "BalancedMemoryScope": ("polisyos.scientist.orchestration.memory", "BalancedMemoryScope"),
    "MemoryInfluenceMode": (
        "polisyos.scientist.orchestration.memory",
        "MemoryInfluenceMode",
    ),
    "MemorySourceKind": ("polisyos.scientist.orchestration.memory", "MemorySourceKind"),
    "MemorySourceStatus": ("polisyos.scientist.orchestration.memory", "MemorySourceStatus"),
    "MemoryVisibility": ("polisyos.scientist.orchestration.memory", "MemoryVisibility"),
    "assert_reusable_memory_clean": (
        "polisyos.scientist.orchestration.memory",
        "assert_reusable_memory_clean",
    ),
    "balanced_memory_to_lesson_card": (
        "polisyos.scientist.orchestration.memory",
        "balanced_memory_to_lesson_card",
    ),
    "AuthorizedNLAdvisoryMemoryRequest": (
        "polisyos.scientist.orchestration.memory.authority",
        "AuthorizedNLAdvisoryMemoryRequest",
    ),
    "select_nl_advisory_memory": (
        "polisyos.scientist.orchestration.memory.authority",
        "select_nl_advisory_memory",
    ),
    "prepare_verified_memory_advisory": (
        "polisyos.scientist.orchestration.memory.authority",
        "prepare_verified_memory_advisory",
    ),
    "verify_memory_advisory_source": (
        "polisyos.scientist.orchestration.memory.authority",
        "verify_memory_advisory_source",
    ),
}


def __getattr__(name: str) -> Any:
    """Resolve one explicitly mapped lazy Scientist binding on first access.

    Args:
        name: A public facade symbol or first-party integration binding.

    Returns:
        Imported symbol cached in the module global namespace.

    Raises:
        AttributeError: If `name` is not present in the lazy binding map.
    """
    if name not in _LAZY_IMPORTS:
        raise AttributeError(f"module 'polisyos.scientist' has no attribute '{name}'")
    module_name, attr_name = _LAZY_IMPORTS[name]
    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return eager globals plus lazy facade and integration bindings."""
    return sorted(list(globals().keys()) + list(_LAZY_IMPORTS.keys()))
