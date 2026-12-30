"""
Scientist Agent Layer
=====================

Exports protocol interfaces, mock implementations, and legacy helpers.
"""

from __future__ import annotations

import importlib as _importlib
from types import MappingProxyType as _MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Optional exports (loaded lazily at runtime to avoid circular imports).
    from polisyos.scientist.agent._drafter_orchestrator import (
        ManagedN4InvocationError,
        ManagedN4ResponseInvalidError,
    )
    from polisyos.scientist.agent.base import BaseAgent, MockAgent
    from polisyos.scientist.agent.code_verifier import CodeVerificationSandbox, SandboxConfig
    from polisyos.scientist.agent.constitution import (
        ConstitutionGenerator,
        KnownPitfall,
        PolicyConstitution,
    )
    from polisyos.scientist.agent.critic import (
        LLMCriticAgent,
        MockCriticAgent,
        create_critic_agent,
    )
    from polisyos.scientist.agent.data_need_extractor import (
        LLMDataNeedExtractorAgent,
        MockDataNeedExtractorAgent,
    )
    from polisyos.scientist.agent.drafter import (
        LLMDrafterAgent,
        MockDrafterAgent,
        MockLLM,
        MultiPassConfig,
        MultiPassLLMDrafter,
        create_drafter_agent,
    )
    from polisyos.scientist.agent.fabric import (
        ScientistAgentFabric,
        ScientistAgentFabricConfig,
        ScientistAgentFabricRequest,
        ScientistAgentFabricResponse,
    )
    from polisyos.scientist.agent.failure_index import FailurePatternIndex
    from polisyos.scientist.agent.feasibility import (
        FeasibilityProbe,
        NullFeasibilityProbe,
        StateSnapshotFeasibilityProbe,
    )
    from polisyos.scientist.agent.feasibility_duckdb import DuckDBFeasibilityProbe
    from polisyos.scientist.agent.formalizer import LLMFormalizerAgent, MockFormalizerAgent
    from polisyos.scientist.agent.informed_critic import InformedCriticAgent, InformedCriticConfig
    from polisyos.scientist.agent.knowledge_base import CriticKnowledgeBase
    from polisyos.scientist.agent.memory import ShortTermMemory, TurnRole
    from polisyos.scientist.agent.norm_loader import (
        CASNormPackLoader,
        NormPackLoader,
        StaticNormPackLoader,
    )
    from polisyos.scientist.agent.pi import LLMPIAgent, MockPIAgent, PIDomainResolutionError
    from polisyos.scientist.agent.protocols import (
        AGENT_PROTOCOLS,
        AgentRole,
        AgentRouter,
        CriticAgent,
        CritiqueCategory,
        CritiqueIssue,
        CritiqueReport,
        CritiqueSeverity,
        DataNeedExtractionResult,
        DataNeedExtractorAgent,
        DataNeedExtractorWithCoverageAgent,
        DataNeedRegistryCoverage,
        DataNeedSpec,
        DelegationResult,
        DrafterAgent,
        DraftResult,
        FormalizerAgent,
        PIAgent,
        ProblemFrame,
        RoutingState,
        SubTask,
        TaskPriority,
        TaskStatus,
        get_protocol_for_role,
        is_valid_agent,
    )
    from polisyos.scientist.agent.rag import CASRAGIndex, RAGConfig
    from polisyos.scientist.agent.reasoning import (
        LATSAgentSearch,
        LATSConfig,
        ReasoningAction,
        ReasoningNode,
        ReasoningPolicyGate,
        ReasoningSearchReport,
        ReasoningStatus,
        TreeOfThoughtConfig,
        TreeOfThoughtPlanner,
    )
    from polisyos.scientist.agent.reflexion import (
        ReflexionConfig,
        ReflexionDecision,
        ReflexionOrchestrator,
    )
    from polisyos.scientist.agent.reflexion_evaluator import (
        ReflexionEvaluatorConfig,
        ReflexionReplayCase,
        ReflexionReplayEvaluation,
        ReflexionScorecard,
        ReflexionTrajectoryStep,
        RubricReflexionEvaluator,
        evaluate_reflexion_replay_cases,
    )
    from polisyos.scientist.agent.supervisor import (
        ScientistSupervisorAgent,
        ScientistSupervisorConfig,
        SupervisorRunResult,
        SupervisorSynthesisMode,
    )
    from polisyos.scientist.agent.workers import (
        WorkerBudgetHints,
        WorkerCitation,
        WorkerExecutionMode,
        WorkerResultPayload,
        WorkerSourcePolicy,
        WorkerTaskEnvelope,
        WorkerTaskResult,
        build_reflexion_evaluator_worker_handler,
        build_scholar_search_worker_handler,
        build_sectioned_worker_envelopes,
        build_self_moa_worker_envelopes,
        build_worker_tool_registry,
        register_worker_tool,
    )

__all__ = [
    "AGENT_PROTOCOLS",
    "AgentRole",
    "AgentRouter",
    "BaseAgent",
    "CASNormPackLoader",
    "CASRAGIndex",
    "CodeVerificationSandbox",
    "ConstitutionGenerator",
    "CriticAgent",
    "CriticKnowledgeBase",
    "CritiqueCategory",
    "CritiqueIssue",
    "CritiqueReport",
    "CritiqueSeverity",
    "DataNeedExtractionResult",
    "DataNeedExtractorAgent",
    "DataNeedExtractorWithCoverageAgent",
    "DataNeedRegistryCoverage",
    "DataNeedSpec",
    "DelegationResult",
    "DraftResult",
    "DrafterAgent",
    "DuckDBFeasibilityProbe",
    "FailurePatternIndex",
    "FeasibilityProbe",
    "FormalizerAgent",
    "InformedCriticAgent",
    "InformedCriticConfig",
    "KnownPitfall",
    "LATSAgentSearch",
    "LATSConfig",
    "LLMCriticAgent",
    "LLMDataNeedExtractorAgent",
    "LLMDrafterAgent",
    "LLMFormalizerAgent",
    "LLMPIAgent",
    "ManagedN4InvocationError",
    "ManagedN4ResponseInvalidError",
    "MockAgent",
    "MockCriticAgent",
    "MockDataNeedExtractorAgent",
    "MockDrafterAgent",
    "MockFormalizerAgent",
    "MockLLM",
    "MockPIAgent",
    "MultiPassConfig",
    "MultiPassLLMDrafter",
    "NormPackLoader",
    "NullFeasibilityProbe",
    "PIAgent",
    "PIDomainResolutionError",
    "PolicyConstitution",
    "ProblemFrame",
    "RAGConfig",
    "ReasoningAction",
    "ReasoningNode",
    "ReasoningPolicyGate",
    "ReasoningSearchReport",
    "ReasoningStatus",
    "ReflexionConfig",
    "ReflexionDecision",
    "ReflexionEvaluatorConfig",
    "ReflexionOrchestrator",
    "ReflexionReplayCase",
    "ReflexionReplayEvaluation",
    "ReflexionScorecard",
    "ReflexionTrajectoryStep",
    "RoutingState",
    "RubricReflexionEvaluator",
    "SandboxConfig",
    "ScientistAgentFabric",
    "ScientistAgentFabricConfig",
    "ScientistAgentFabricRequest",
    "ScientistAgentFabricResponse",
    "ScientistSupervisorAgent",
    "ScientistSupervisorConfig",
    "ShortTermMemory",
    "StateSnapshotFeasibilityProbe",
    "StaticNormPackLoader",
    "SubTask",
    "SupervisorRunResult",
    "SupervisorSynthesisMode",
    "TaskPriority",
    "TaskStatus",
    "TreeOfThoughtConfig",
    "TreeOfThoughtPlanner",
    "TurnRole",
    "WorkerBudgetHints",
    "WorkerCitation",
    "WorkerExecutionMode",
    "WorkerResultPayload",
    "WorkerSourcePolicy",
    "WorkerTaskEnvelope",
    "WorkerTaskResult",
    "build_reflexion_evaluator_worker_handler",
    "build_scholar_search_worker_handler",
    "build_sectioned_worker_envelopes",
    "build_self_moa_worker_envelopes",
    "build_worker_tool_registry",
    "create_critic_agent",
    "create_drafter_agent",
    "create_mock_draft",
    "create_mock_problem_frame",
    "drafter_node",
    "evaluate_reflexion_replay_cases",
    "get_protocol_for_role",
    "is_valid_agent",
    "register_worker_tool",
]

__version__ = "2.0.0"

_LAZY_IMPORTS = _MappingProxyType(
    {
        # Avoid loading the planning graph in a fresh code-verification worker.
        "AGENT_PROTOCOLS": ("polisyos.scientist.agent.protocols", "AGENT_PROTOCOLS"),
        "AgentRole": ("polisyos.scientist.agent.protocols", "AgentRole"),
        "AgentRouter": ("polisyos.scientist.agent.protocols", "AgentRouter"),
        "CriticAgent": ("polisyos.scientist.agent.protocols", "CriticAgent"),
        "CritiqueCategory": ("polisyos.scientist.agent.protocols", "CritiqueCategory"),
        "CritiqueIssue": ("polisyos.scientist.agent.protocols", "CritiqueIssue"),
        "CritiqueReport": ("polisyos.scientist.agent.protocols", "CritiqueReport"),
        "CritiqueSeverity": ("polisyos.scientist.agent.protocols", "CritiqueSeverity"),
        "DataNeedExtractionResult": (
            "polisyos.scientist.agent.protocols",
            "DataNeedExtractionResult",
        ),
        "DataNeedExtractorAgent": ("polisyos.scientist.agent.protocols", "DataNeedExtractorAgent"),
        "DataNeedExtractorWithCoverageAgent": (
            "polisyos.scientist.agent.protocols",
            "DataNeedExtractorWithCoverageAgent",
        ),
        "DataNeedRegistryCoverage": (
            "polisyos.scientist.agent.protocols",
            "DataNeedRegistryCoverage",
        ),
        "DataNeedSpec": ("polisyos.scientist.agent.protocols", "DataNeedSpec"),
        "DelegationResult": ("polisyos.scientist.agent.protocols", "DelegationResult"),
        "DrafterAgent": ("polisyos.scientist.agent.protocols", "DrafterAgent"),
        "DraftResult": ("polisyos.scientist.agent.protocols", "DraftResult"),
        "FormalizerAgent": ("polisyos.scientist.agent.protocols", "FormalizerAgent"),
        "PIAgent": ("polisyos.scientist.agent.protocols", "PIAgent"),
        "ProblemFrame": ("polisyos.scientist.agent.protocols", "ProblemFrame"),
        "RoutingState": ("polisyos.scientist.agent.protocols", "RoutingState"),
        "SubTask": ("polisyos.scientist.agent.protocols", "SubTask"),
        "TaskPriority": ("polisyos.scientist.agent.protocols", "TaskPriority"),
        "TaskStatus": ("polisyos.scientist.agent.protocols", "TaskStatus"),
        "get_protocol_for_role": ("polisyos.scientist.agent.protocols", "get_protocol_for_role"),
        "is_valid_agent": ("polisyos.scientist.agent.protocols", "is_valid_agent"),
        # critic
        "LLMCriticAgent": ("polisyos.scientist.agent.critic", "LLMCriticAgent"),
        "MockCriticAgent": ("polisyos.scientist.agent.critic", "MockCriticAgent"),
        "create_critic_agent": ("polisyos.scientist.agent.critic", "create_critic_agent"),
        "create_mock_problem_frame": (
            "polisyos.scientist.agent.critic",
            "create_mock_problem_frame",
        ),
        # drafter
        "ManagedN4InvocationError": (
            "polisyos.scientist.agent._drafter_orchestrator",
            "ManagedN4InvocationError",
        ),
        "ManagedN4ResponseInvalidError": (
            "polisyos.scientist.agent._drafter_orchestrator",
            "ManagedN4ResponseInvalidError",
        ),
        "LLMDrafterAgent": ("polisyos.scientist.agent.drafter", "LLMDrafterAgent"),
        "MockDrafterAgent": ("polisyos.scientist.agent.drafter", "MockDrafterAgent"),
        "MockLLM": ("polisyos.scientist.agent.drafter", "MockLLM"),
        "MultiPassLLMDrafter": ("polisyos.scientist.agent.drafter", "MultiPassLLMDrafter"),
        "MultiPassConfig": ("polisyos.scientist.agent.drafter", "MultiPassConfig"),
        "create_drafter_agent": ("polisyos.scientist.agent.drafter", "create_drafter_agent"),
        "drafter_node": ("polisyos.scientist.agent.drafter", "drafter_node"),
        # constitution
        "ConstitutionGenerator": (
            "polisyos.scientist.agent.constitution",
            "ConstitutionGenerator",
        ),
        "PolicyConstitution": ("polisyos.scientist.agent.constitution", "PolicyConstitution"),
        "KnownPitfall": ("polisyos.scientist.agent.constitution", "KnownPitfall"),
        # informed critic
        "InformedCriticAgent": (
            "polisyos.scientist.agent.informed_critic",
            "InformedCriticAgent",
        ),
        "InformedCriticConfig": (
            "polisyos.scientist.agent.informed_critic",
            "InformedCriticConfig",
        ),
        "FeasibilityProbe": ("polisyos.scientist.agent.feasibility", "FeasibilityProbe"),
        "NullFeasibilityProbe": (
            "polisyos.scientist.agent.feasibility",
            "NullFeasibilityProbe",
        ),
        "StateSnapshotFeasibilityProbe": (
            "polisyos.scientist.agent.feasibility",
            "StateSnapshotFeasibilityProbe",
        ),
        "DuckDBFeasibilityProbe": (
            "polisyos.scientist.agent.feasibility_duckdb",
            "DuckDBFeasibilityProbe",
        ),
        "NormPackLoader": ("polisyos.scientist.agent.norm_loader", "NormPackLoader"),
        "StaticNormPackLoader": ("polisyos.scientist.agent.norm_loader", "StaticNormPackLoader"),
        "CASNormPackLoader": ("polisyos.scientist.agent.norm_loader", "CASNormPackLoader"),
        "CriticKnowledgeBase": ("polisyos.scientist.agent.knowledge_base", "CriticKnowledgeBase"),
        "FailurePatternIndex": ("polisyos.scientist.agent.failure_index", "FailurePatternIndex"),
        "CASRAGIndex": ("polisyos.scientist.agent.rag", "CASRAGIndex"),
        "RAGConfig": ("polisyos.scientist.agent.rag", "RAGConfig"),
        "CodeVerificationSandbox": (
            "polisyos.scientist.agent.code_verifier",
            "CodeVerificationSandbox",
        ),
        "SandboxConfig": ("polisyos.scientist.agent.code_verifier", "SandboxConfig"),
        # formalizer
        "LLMFormalizerAgent": ("polisyos.scientist.agent.formalizer", "LLMFormalizerAgent"),
        "MockFormalizerAgent": ("polisyos.scientist.agent.formalizer", "MockFormalizerAgent"),
        "create_mock_draft": ("polisyos.scientist.agent.formalizer", "create_mock_draft"),
        # memory
        "ShortTermMemory": ("polisyos.scientist.agent.memory", "ShortTermMemory"),
        "TurnRole": ("polisyos.scientist.agent.memory", "TurnRole"),
        # pi
        "LLMPIAgent": ("polisyos.scientist.agent.pi", "LLMPIAgent"),
        "MockPIAgent": ("polisyos.scientist.agent.pi", "MockPIAgent"),
        "PIDomainResolutionError": (
            "polisyos.scientist.agent.pi",
            "PIDomainResolutionError",
        ),
        # reflexion
        "ReflexionConfig": ("polisyos.scientist.agent.reflexion", "ReflexionConfig"),
        "ReflexionDecision": ("polisyos.scientist.agent.reflexion", "ReflexionDecision"),
        "ReflexionOrchestrator": (
            "polisyos.scientist.agent.reflexion",
            "ReflexionOrchestrator",
        ),
        "ReflexionEvaluatorConfig": (
            "polisyos.scientist.agent.reflexion_evaluator",
            "ReflexionEvaluatorConfig",
        ),
        "ReflexionReplayCase": (
            "polisyos.scientist.agent.reflexion_evaluator",
            "ReflexionReplayCase",
        ),
        "ReflexionReplayEvaluation": (
            "polisyos.scientist.agent.reflexion_evaluator",
            "ReflexionReplayEvaluation",
        ),
        "ReflexionScorecard": (
            "polisyos.scientist.agent.reflexion_evaluator",
            "ReflexionScorecard",
        ),
        "ReflexionTrajectoryStep": (
            "polisyos.scientist.agent.reflexion_evaluator",
            "ReflexionTrajectoryStep",
        ),
        "RubricReflexionEvaluator": (
            "polisyos.scientist.agent.reflexion_evaluator",
            "RubricReflexionEvaluator",
        ),
        "evaluate_reflexion_replay_cases": (
            "polisyos.scientist.agent.reflexion_evaluator",
            "evaluate_reflexion_replay_cases",
        ),
        # tree reasoning
        "LATSAgentSearch": ("polisyos.scientist.agent.reasoning", "LATSAgentSearch"),
        "LATSConfig": ("polisyos.scientist.agent.reasoning", "LATSConfig"),
        "ReasoningAction": ("polisyos.scientist.agent.reasoning", "ReasoningAction"),
        "ReasoningNode": ("polisyos.scientist.agent.reasoning", "ReasoningNode"),
        "ReasoningPolicyGate": (
            "polisyos.scientist.agent.reasoning",
            "ReasoningPolicyGate",
        ),
        "ReasoningSearchReport": (
            "polisyos.scientist.agent.reasoning",
            "ReasoningSearchReport",
        ),
        "ReasoningStatus": ("polisyos.scientist.agent.reasoning", "ReasoningStatus"),
        "TreeOfThoughtConfig": (
            "polisyos.scientist.agent.reasoning",
            "TreeOfThoughtConfig",
        ),
        "TreeOfThoughtPlanner": (
            "polisyos.scientist.agent.reasoning",
            "TreeOfThoughtPlanner",
        ),
        # data need extractor
        "LLMDataNeedExtractorAgent": (
            "polisyos.scientist.agent.data_need_extractor",
            "LLMDataNeedExtractorAgent",
        ),
        "MockDataNeedExtractorAgent": (
            "polisyos.scientist.agent.data_need_extractor",
            "MockDataNeedExtractorAgent",
        ),
        # base
        "BaseAgent": ("polisyos.scientist.agent.base", "BaseAgent"),
        "MockAgent": ("polisyos.scientist.agent.base", "MockAgent"),
        # swarm runtime
        "ScientistSupervisorAgent": (
            "polisyos.scientist.agent.supervisor",
            "ScientistSupervisorAgent",
        ),
        "ScientistSupervisorConfig": (
            "polisyos.scientist.agent.supervisor",
            "ScientistSupervisorConfig",
        ),
        "SupervisorRunResult": (
            "polisyos.scientist.agent.supervisor",
            "SupervisorRunResult",
        ),
        "SupervisorSynthesisMode": (
            "polisyos.scientist.agent.supervisor",
            "SupervisorSynthesisMode",
        ),
        "ScientistAgentFabric": (
            "polisyos.scientist.agent.fabric",
            "ScientistAgentFabric",
        ),
        "ScientistAgentFabricConfig": (
            "polisyos.scientist.agent.fabric",
            "ScientistAgentFabricConfig",
        ),
        "ScientistAgentFabricRequest": (
            "polisyos.scientist.agent.fabric",
            "ScientistAgentFabricRequest",
        ),
        "ScientistAgentFabricResponse": (
            "polisyos.scientist.agent.fabric",
            "ScientistAgentFabricResponse",
        ),
        "WorkerBudgetHints": ("polisyos.scientist.agent.workers", "WorkerBudgetHints"),
        "WorkerCitation": ("polisyos.scientist.agent.workers", "WorkerCitation"),
        "WorkerExecutionMode": ("polisyos.scientist.agent.workers", "WorkerExecutionMode"),
        "WorkerResultPayload": ("polisyos.scientist.agent.workers", "WorkerResultPayload"),
        "WorkerSourcePolicy": ("polisyos.scientist.agent.workers", "WorkerSourcePolicy"),
        "WorkerTaskEnvelope": ("polisyos.scientist.agent.workers", "WorkerTaskEnvelope"),
        "WorkerTaskResult": ("polisyos.scientist.agent.workers", "WorkerTaskResult"),
        "build_reflexion_evaluator_worker_handler": (
            "polisyos.scientist.agent.workers",
            "build_reflexion_evaluator_worker_handler",
        ),
        "build_scholar_search_worker_handler": (
            "polisyos.scientist.agent.workers",
            "build_scholar_search_worker_handler",
        ),
        "build_sectioned_worker_envelopes": (
            "polisyos.scientist.agent.workers",
            "build_sectioned_worker_envelopes",
        ),
        "build_self_moa_worker_envelopes": (
            "polisyos.scientist.agent.workers",
            "build_self_moa_worker_envelopes",
        ),
        "build_worker_tool_registry": (
            "polisyos.scientist.agent.workers",
            "build_worker_tool_registry",
        ),
        "register_worker_tool": (
            "polisyos.scientist.agent.workers",
            "register_worker_tool",
        ),
        # router
        "FixedPipelineRouter": ("polisyos.scientist.agent.router", "FixedPipelineRouter"),
        "AdaptiveRouter": ("polisyos.scientist.agent.router", "AdaptiveRouter"),
        "AgentFallbackChain": ("polisyos.scientist.agent.router", "AgentFallbackChain"),
        "ParallelAgentRunner": ("polisyos.scientist.agent.router", "ParallelAgentRunner"),
    }
)


def __getattr__(name: str) -> object:
    """
    Lazy export resolver.

    This package historically re-exported many implementations (LLM agents, mocks, legacy nodes).
    Importing them eagerly creates circular imports with orchestrator/state. We resolve them on
    demand instead.
    """
    if name in _LAZY_IMPORTS:
        module_name, attr = _LAZY_IMPORTS[name]
        module = _importlib.import_module(module_name)
        value = getattr(module, attr)
        globals()[name] = value
        return value
    raise AttributeError(name)
