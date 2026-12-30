"""Production-facing Scientist v2 orchestration facade."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.protocol import ArtifactStore
from polisyos.ir.trinity import TrinityBundle
from polisyos.scholar.search.models import (
    SearchBudgetControls,
    SearchConstraints,
    WebEvidenceBundle,
)
from polisyos.scholar.search.service import ScholarDeepSearchService
from polisyos.scientist.agent.knowledge_tools import KnowledgeToolkit
from polisyos.scientist.agent.persistent_memory import PersistentMemoryStore
from polisyos.scientist.agent.protocols import (
    CritiqueCategory,
    CritiqueIssue,
    CritiqueReport,
    CritiqueSeverity,
    DraftResult,
    ProblemFrame,
    UnresolvedDraftCheck,
)
from polisyos.scientist.agent.reflexion import ReflexionConfig, ReflexionOrchestrator
from polisyos.scientist.agent.reflexion_evaluator import (
    ReflexionScorecard,
    RubricReflexionEvaluator,
)
from polisyos.scientist.agent.supervisor import (
    ScientistSupervisorAgent,
    ScientistSupervisorConfig,
    SupervisorRunResult,
    SupervisorSynthesisMode,
)
from polisyos.scientist.agent.tools.scholar_search_tools import build_scholar_search_tool_registry
from polisyos.scientist.agent.tools.tool_loop import (
    ToolLoopCompactionConfig,
    ToolLoopResult,
    run_tool_loop,
)
from polisyos.scientist.agent.workers import (
    WorkerBudgetHints,
    WorkerSourcePolicy,
    build_critic_worker_handler,
    build_drafter_worker_handler,
    build_reflexion_evaluator_worker_handler,
    build_scholar_search_worker_handler,
    build_sectioned_worker_envelopes,
    build_worker_tool_registry,
    critique_from_payload,
    draft_from_payload,
)
from polisyos.scientist.orchestration.llm.provider_verification import (
    is_model_profile_capability_verified,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from polisyos.core.llm import LLMProducerOperationBinding
    from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteBudget
    from polisyos.scientist.orchestration.llm.fallback_router import LLMOperationRetryBudget

__all__ = [
    "ScientistAgentFabric",
    "ScientistAgentFabricConfig",
    "ScientistAgentFabricRequest",
    "ScientistAgentFabricResponse",
]


def _as_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ScientistAgentFabricConfig:
    """Feature flags and runtime knobs for Scientist v2 orchestration."""

    enabled: bool = False
    shadow_mode: bool = False
    web_search_enabled: bool = False
    swarm_enabled: bool = False
    reflexion_enabled: bool = False
    max_tool_loop_iterations: int = 4
    max_reflexion_iterations: int = 3
    max_swarm_workers: int = 8
    max_parallel_workers: int = 3
    max_swarm_budget_usd: Decimal = Decimal("0.03")
    drafter_self_moa_replicas: int = 3
    critic_vote_workers: int = 3
    tool_discovery_threshold: int = 24
    tool_discovery_max_tools: int = 12
    memory_index_path: Path = Path(".polisyos/scientist/reflexion_memory_index.txt")

    def __post_init__(self) -> None:
        cap = self.max_swarm_budget_usd
        if not isinstance(cap, Decimal) or not cap.is_finite() or cap < 0:
            raise ValueError("invalid_swarm_budget")

    @classmethod
    def from_env(cls) -> ScientistAgentFabricConfig:
        return cls(
            enabled=_as_bool(os.getenv("POLISYOS_SCIENTIST_V2_ENABLED"), default=False),
            shadow_mode=_as_bool(os.getenv("POLISYOS_SCIENTIST_SHADOW_MODE"), default=False),
            web_search_enabled=_as_bool(
                os.getenv("POLISYOS_SCIENTIST_WEB_SEARCH_ENABLED"),
                default=False,
            ),
            swarm_enabled=_as_bool(
                os.getenv("POLISYOS_SCIENTIST_SWARM_ENABLED"),
                default=False,
            ),
            reflexion_enabled=_as_bool(
                os.getenv("POLISYOS_SCIENTIST_REFLEXION_ENABLED"),
                default=False,
            ),
            max_tool_loop_iterations=max(
                1,
                int(os.getenv("POLISYOS_SCIENTIST_TOOL_LOOP_MAX_ITERS", "4")),
            ),
            max_reflexion_iterations=max(
                1,
                int(os.getenv("POLISYOS_SCIENTIST_REFLEXION_MAX_ITERS", "3")),
            ),
            max_swarm_workers=max(
                1,
                int(os.getenv("POLISYOS_SCIENTIST_SWARM_MAX_WORKERS", "8")),
            ),
            max_parallel_workers=max(
                1,
                int(os.getenv("POLISYOS_SCIENTIST_SWARM_MAX_PARALLEL", "3")),
            ),
            max_swarm_budget_usd=Decimal(
                os.getenv("POLISYOS_SCIENTIST_SWARM_MAX_BUDGET_USD", "0.03")
            ),
            drafter_self_moa_replicas=max(
                1,
                int(os.getenv("POLISYOS_SCIENTIST_DRAFTER_SELF_MOA_REPLICAS", "3")),
            ),
            critic_vote_workers=max(
                1,
                int(os.getenv("POLISYOS_SCIENTIST_CRITIC_VOTE_WORKERS", "3")),
            ),
            tool_discovery_threshold=max(
                1,
                int(os.getenv("POLISYOS_SCIENTIST_TOOL_DISCOVERY_THRESHOLD", "24")),
            ),
            tool_discovery_max_tools=max(
                1,
                int(os.getenv("POLISYOS_SCIENTIST_TOOL_DISCOVERY_MAX_TOOLS", "12")),
            ),
            memory_index_path=Path(
                os.getenv(
                    "POLISYOS_SCIENTIST_REFLEXION_MEMORY_INDEX_PATH",
                    ".polisyos/scientist/reflexion_memory_index.txt",
                )
            ),
        )


@dataclass(frozen=True)
class ScientistAgentFabricRequest:
    """One v2 orchestration request over already-resolved retrieval context."""

    run_id: str
    variant_id: str
    model_name: str | None
    llm_client: Any | None
    problem_frame: ProblemFrame
    data_context: dict[str, Any]
    drafter: Any
    formalizer: Any
    critic: Any
    artifact_store: ArtifactStore
    max_iterations: int
    search_service: ScholarDeepSearchService | None = None
    search_constraints: SearchConstraints | None = None
    search_budgets: SearchBudgetControls | None = None
    tool_calling_route_budget: GatewayRouteBudget | None = None
    tool_calling_operation_binding: LLMProducerOperationBinding | None = None
    on_program_review: Callable[[DraftResult], Awaitable[None]] | None = None


async def _formalize_fabric_draft(
    request: ScientistAgentFabricRequest, draft: DraftResult
) -> TrinityBundle:
    """Hand unresolved compositions back to the owner of the verbatim request."""
    if draft.composition_proposal is not None:
        if request.on_program_review is not None:
            await request.on_program_review(draft)
        raise ValueError("nl_program_review_required")
    return await request.formalizer.formalize(draft)


@dataclass
class ScientistAgentFabricResponse:
    """Unified v2 result contract used by the HTTP control path."""

    draft: DraftResult
    trinity_bundle: TrinityBundle
    critique: Any
    result: dict[str, Any]
    traces: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    shadow: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class _FabricRunState:
    problem_frame: ProblemFrame
    data_context: dict[str, Any]
    memory_store: PersistentMemoryStore
    evaluator: RubricReflexionEvaluator
    reflexion: ReflexionOrchestrator
    traces: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    web_bundle: WebEvidenceBundle | None = None
    tool_loop_result: ToolLoopResult | None = None
    supervisor_payload: dict[str, Any] | None = None
    supervisor: ScientistSupervisorAgent | None = None


@dataclass(frozen=True)
class _ScopedDrafter:
    """Bind each worker and direct draft to the open gap before formalization."""

    delegate: Any
    bundle: WebEvidenceBundle

    async def draft_policy(self, problem_frame: ProblemFrame, **kwargs: Any) -> DraftResult:
        """Keep proposed policy text while taking evidence links only from retrieval."""
        draft = await self.delegate.draft_policy(problem_frame, **kwargs)
        return replace(
            draft,
            citations=[],
            claim_supports=[link.model_dump(mode="json") for link in self.bundle.claim_supports],
            grounding_notes=[
                "Candidate discovery does not establish claim support; the scoped gap remains open."
            ],
        )


class _SupervisedRunFailure(ValueError):
    """Report held reservations through the existing structured variant failure."""

    def __init__(
        self,
        reason: str,
        reservations: dict[str, Any],
        *,
        drafting_trace: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.failure = {"reason": reason, "worker_reservations": reservations}
        if drafting_trace is not None:
            self.failure["drafting_trace"] = drafting_trace


class ScientistAgentFabric:
    """Single entrypoint for web grounding, swarm, and Reflexion orchestration."""

    def __init__(
        self,
        *,
        config: ScientistAgentFabricConfig | None = None,
    ) -> None:
        self._config = config or ScientistAgentFabricConfig.from_env()

    @property
    def config(self) -> ScientistAgentFabricConfig:
        return self._config

    async def run(self, request: ScientistAgentFabricRequest) -> ScientistAgentFabricResponse:
        search_service = request.search_service or _default_search_service(request.artifact_store)
        state = self._initialize_run_state(request)
        supervisor_handlers = self._search_supervisor_handlers(search_service, state.evaluator)

        await self._apply_grounding(
            request=request,
            state=state,
            search_service=search_service,
        )

        if self._config.swarm_enabled and state.web_bundle is not None:
            state.supervisor = self._make_supervisor(supervisor_handlers)
            await self._run_search_swarm(
                request=request,
                state=state,
            )
        elif self._config.swarm_enabled:
            state.supervisor = self._make_supervisor(supervisor_handlers)

        if state.web_bundle is not None and state.web_bundle.is_scoped_discovery:
            validated = WebEvidenceBundle.model_validate(state.web_bundle.model_dump(mode="python"))
            request = replace(request, drafter=_ScopedDrafter(request.drafter, validated))
        hint_lines = self._collect_memory_hints(state)
        try:
            draft, trinity_bundle, critique, scorecard = await self._run_draft_cycle(
                request=request,
                state=state,
                hint_lines=hint_lines,
            )
        except ValueError as exc:
            snapshot = state.supervisor.reservation_snapshot() if state.supervisor else None
            if snapshot is None or not str(exc).startswith("supervised_"):
                raise
            drafting_trace = state.traces.get("supervisor", {}).get("drafting")
            raise _SupervisedRunFailure(
                str(exc),
                snapshot,
                drafting_trace=(
                    drafting_trace
                    if str(exc) == "supervised_drafting_contested"
                    and isinstance(drafting_trace, dict)
                    else None
                ),
            ) from exc
        if state.supervisor is not None:
            state.traces["worker_reservations"] = state.supervisor.reservation_snapshot()

        self._persist_reflexion_memory(
            request=request,
            state=state,
            critique=critique,
            scorecard=scorecard,
        )

        result = {
            "verdict": critique.verdict,
            "issue_count": len(critique.issues),
            "draft_confidence": draft.confidence,
            "web_evidence_bundle_id": (
                state.web_bundle.bundle_id if state.web_bundle is not None else None
            ),
            "tool_loop_used": state.tool_loop_result is not None,
            "swarm_used": state.supervisor is not None,
            "grounding": _grounding_contract(
                draft,
                scoped_discovery=(
                    state.web_bundle is not None and state.web_bundle.is_scoped_discovery
                ),
            ),
        }
        state.metrics["citation_coverage"] = _citation_coverage(
            draft,
            scoped_discovery=(
                state.web_bundle is not None and state.web_bundle.is_scoped_discovery
            ),
        )
        return ScientistAgentFabricResponse(
            draft=draft,
            trinity_bundle=trinity_bundle,
            critique=critique,
            result=result,
            traces=state.traces,
            metrics=state.metrics,
            notes=state.notes,
        )

    def _initialize_run_state(self, request: ScientistAgentFabricRequest) -> _FabricRunState:
        memory_store = self._build_memory_store(request.artifact_store)
        evaluator = RubricReflexionEvaluator()
        reflexion = ReflexionOrchestrator(
            config=ReflexionConfig(max_iterations=self._config.max_reflexion_iterations),
            persistent_memory=memory_store if self._config.reflexion_enabled else None,
            evaluator=evaluator,
        )
        return _FabricRunState(
            problem_frame=request.problem_frame,
            data_context=dict(request.data_context or {}),
            memory_store=memory_store,
            evaluator=evaluator,
            reflexion=reflexion,
        )

    def _search_supervisor_handlers(
        self,
        search_service: ScholarDeepSearchService,
        evaluator: RubricReflexionEvaluator,
    ) -> dict[str, Any]:
        return {
            "scholar_search_worker": build_scholar_search_worker_handler(search_service),
            "reflexion_evaluator_worker": build_reflexion_evaluator_worker_handler(evaluator),
        }

    async def _apply_grounding(
        self,
        *,
        request: ScientistAgentFabricRequest,
        state: _FabricRunState,
        search_service: ScholarDeepSearchService,
    ) -> None:
        constraints = request.search_constraints or SearchConstraints(locale="en-US")
        scoped_query = constraints.scoped_query
        if not self._config.web_search_enabled:
            if scoped_query is not None:
                raise ValueError("scoped_search_disabled")
            return
        if (
            scoped_query is not None
            and scoped_query.original_question != state.problem_frame.problem_statement
        ):
            raise ValueError("scoped_search_question_mismatch")
        claim_texts = (
            [scoped_query.original_question]
            if scoped_query is not None
            else [
                state.problem_frame.problem_statement,
                *list(state.problem_frame.goals),
            ]
        )
        state.web_bundle = await search_service.deep_search(
            question=state.problem_frame.problem_statement,
            claim_texts=claim_texts,
            constraints=constraints,
            budgets=request.search_budgets
            or SearchBudgetControls(
                max_search_queries=8,
                max_parallel_queries=3,
                max_fetch_pages=12,
                max_parallel_fetches=6,
                max_depth=2,
            ),
        )
        if scoped_query is not None and (
            not state.web_bundle.is_scoped_discovery
            or state.web_bundle.brief.scoped_query != scoped_query
            or state.web_bundle.brief.question != scoped_query.original_question
        ):
            raise ValueError("scoped_search_response_mismatch")
        if scoped_query is None and state.web_bundle.is_scoped_discovery:
            raise ValueError("scoped_search_requires_explicit_fabric_request")
        web_context = KnowledgeToolkit().format_web_evidence_context(state.web_bundle)
        state.problem_frame = _with_problem_context(
            state.problem_frame,
            web_evidence=state.web_bundle.model_dump(mode="json", exclude_none=True),
            web_evidence_context=web_context,
        )
        state.data_context["web_evidence_bundle_id"] = state.web_bundle.bundle_id
        state.data_context["web_evidence_partial"] = state.web_bundle.partial
        scoped_discovery = None
        if state.web_bundle.is_scoped_discovery:
            scoped_query = state.web_bundle.brief.scoped_query
            scoped_discovery = (
                state.web_bundle.claim_supports[0].metadata.get("scoped_discovery")
                if len(state.web_bundle.claim_supports) == 1
                else None
            )
            if scoped_query is None or not isinstance(scoped_discovery, dict):
                raise ValueError("scoped_search_discovery_incomplete")
            state.data_context["scoped_discovery_context"] = {
                "bundle_id": state.web_bundle.bundle_id,
                "corpus_artifact_id": str(scoped_query.corpus_ref.artifact_id),
                "claim_id": scoped_query.claim_id,
                "rule_version": scoped_query.rule_version,
                "authority_purpose": scoped_discovery["authority_purpose"],
                "candidate_count": len(scoped_discovery["candidates"]),
                "gap": scoped_query.gap,
                "reason": (
                    "Candidate discovery only; claim support remains unsupported "
                    "and the gap remains open."
                ),
            }
        state.traces["web_evidence"] = {
            "bundle_id": state.web_bundle.bundle_id,
            "sources": len(state.web_bundle.sources),
            "snippets": len(state.web_bundle.snippets),
            "claim_supports": 0
            if state.web_bundle.is_scoped_discovery
            else len(state.web_bundle.claim_supports),
            "partial": state.web_bundle.partial,
            **(
                {
                    "scoped_search_request": state.web_bundle.brief.scoped_query.model_dump(
                        mode="json"
                    ),
                    "scoped_discovery": scoped_discovery,
                    "candidate_snippet_count": len(state.web_bundle.snippets),
                    "claim_gap_remains_open": True,
                }
                if state.web_bundle.is_scoped_discovery
                else {}
            ),
        }
        state.metrics["citation_count"] = (
            0 if state.web_bundle.is_scoped_discovery else len(state.web_bundle.snippets)
        )
        if state.web_bundle.is_scoped_discovery:
            state.metrics["candidate_snippet_count"] = len(state.web_bundle.snippets)
            state.traces["tool_loop"] = {
                "used": False,
                "reason": "scoped_candidate_discovery_requires_explicit_corpus",
            }
            return

        tool_registry = build_scholar_search_tool_registry(search_service)
        tool_schema_sha256 = _selected_scholar_tool_schema_sha256(
            tool_registry,
            user=state.problem_frame.problem_statement,
            discovery_threshold=self._config.tool_discovery_threshold,
            max_tools=self._config.tool_discovery_max_tools,
        )
        denial_reason = _tool_calling_denial_reason(
            client=request.llm_client,
            model_name=request.model_name,
            route_budget=request.tool_calling_route_budget,
            operation_binding=request.tool_calling_operation_binding,
            tools_sha256=tool_schema_sha256,
        )
        if denial_reason is not None:
            state.traces["tool_loop"] = {"used": False, "reason": denial_reason}
            return

        retry_budget = _tool_loop_operation_retry_budget(
            request.llm_client,
            max_iterations=self._config.max_tool_loop_iterations,
        )
        state.tool_loop_result = await run_tool_loop(
            client=request.llm_client,
            system=(
                "You are a research planner. Use the web search tools to collect "
                "fresh factual evidence and answer with a concise cited research memo."
            ),
            user=state.problem_frame.problem_statement,
            tool_registry=tool_registry,
            max_iterations=self._config.max_tool_loop_iterations,
            operation_retry_budget=retry_budget,
            require_complete_tool_call_response=(
                request.tool_calling_operation_binding is not None
            ),
            persistent_memory=state.memory_store if self._config.reflexion_enabled else None,
            reflexion_evaluator=state.evaluator if self._config.reflexion_enabled else None,
            compaction_config=ToolLoopCompactionConfig(),
            tool_discovery_threshold=self._config.tool_discovery_threshold,
            tool_discovery_max_tools=self._config.tool_discovery_max_tools,
            run_id=request.run_id,
            result_store=request.artifact_store,
        )
        state.traces["tool_loop"] = {
            "iterations": state.tool_loop_result.iterations,
            "tool_calls": len(state.tool_loop_result.tool_calls_made),
            "physical_attempts_used": retry_budget.attempts_used,
            "physical_attempt_limit": retry_budget.max_physical_attempts,
            "deadline_remaining_s": retry_budget.remaining_s,
            "execution_refs": [
                {
                    "tool_name": result.tool_name,
                    "status": result.result_status,
                    "persistence": result.persistence_status,
                    "call_ref": (
                        result.call_ref.model_dump(mode="json")
                        if result.call_ref is not None
                        else None
                    ),
                    "output_ref": (
                        result.output_ref.model_dump(mode="json")
                        if result.output_ref is not None
                        else None
                    ),
                }
                for result in state.tool_loop_result.tool_calls_made
            ],
            "final_score": state.tool_loop_result.final_score,
            "convergence_reason": state.tool_loop_result.convergence_reason,
            "retrieved_memories": len(state.tool_loop_result.retrieved_memories),
        }
        if state.tool_loop_result.content.strip():
            state.data_context["tool_research_summary"] = state.tool_loop_result.content

    async def _run_search_swarm(
        self,
        *,
        request: ScientistAgentFabricRequest,
        state: _FabricRunState,
    ) -> None:
        if state.supervisor is None or state.web_bundle is None:
            return
        scoped_query = (
            state.web_bundle.brief.scoped_query if state.web_bundle.is_scoped_discovery else None
        )
        if state.web_bundle.is_scoped_discovery and (
            scoped_query is None
            or scoped_query.original_question != state.problem_frame.problem_statement
        ):
            raise ValueError("scoped_search_swarm_question_mismatch")
        sections = (
            {"scoped_candidate_discovery": scoped_query.original_question}
            if scoped_query is not None
            else _build_research_sections(state.problem_frame, state.web_bundle)
        )
        envelopes = build_sectioned_worker_envelopes(
            worker_name="scholar_search_worker",
            objective=state.problem_frame.problem_statement,
            sections=sections,
            expected_output_schema={"type": "object"},
            source_policy=WorkerSourcePolicy(
                require_citations=True,
                require_snippets=True,
                min_citations=1,
                allowed_domains=[
                    source.domain for source in state.web_bundle.sources[:16] if source.domain
                ],
                locale=(state.web_bundle.brief.locale if scoped_query is not None else "en-US"),
                scoped_query=scoped_query,
            ),
            budget_hints=WorkerBudgetHints(
                max_cost_usd=Decimal("0.003"),
                max_tokens=8192,
                timeout_s=45.0,
                model_id=request.model_name,
            ),
        )
        supervisor_result = await state.supervisor.run(
            envelopes,
            objective=state.problem_frame.problem_statement,
            mode=SupervisorSynthesisMode.SECTIONING,
            run_id=f"{request.run_id}.{request.variant_id}.swarm",
        )
        state.supervisor_payload = supervisor_result.model_dump(mode="json")
        state.traces["supervisor"] = {"search": state.supervisor_payload}
        state.data_context["swarm_research_summary"] = (
            (
                "SCOPED CANDIDATE DISCOVERY ONLY; no claim support is established. "
                f"The gap remains open: {scoped_query.gap}\n"
            )
            if scoped_query is not None
            else ""
        ) + supervisor_result.synthesized_text
        state.metrics["swarm_worker_count"] = len(supervisor_result.worker_results)

    def _collect_memory_hints(self, state: _FabricRunState) -> list[str]:
        hint_lines: list[str] = []
        if not self._config.reflexion_enabled:
            return hint_lines
        recalled = state.memory_store.recall_reflexion_memories(
            problem_statement=state.problem_frame.problem_statement,
            max_results=3,
        )
        if recalled:
            state.traces["memory_recall"] = {
                "count": len(recalled),
                "preview": [entry.content[:160] for entry in recalled],
            }
            hint_lines.append(state.memory_store.format_for_prompt(recalled, max_chars=1200))
        return hint_lines

    async def _run_draft_cycle(
        self,
        *,
        request: ScientistAgentFabricRequest,
        state: _FabricRunState,
        hint_lines: list[str],
    ) -> tuple[DraftResult, TrinityBundle, Any, ReflexionScorecard | None]:
        prior_drafts: list[DraftResult] = []
        critique = None
        scorecard: ReflexionScorecard | None = None

        draft = await self._draft_policy(
            request=request,
            supervisor=state.supervisor,
            problem_frame=state.problem_frame,
            data_context=state.data_context,
            hint_lines=hint_lines,
            traces=state.traces,
        )
        trinity_bundle = await _formalize_fabric_draft(request, draft)
        effective_iteration_limit = max(
            1,
            min(self._config.max_reflexion_iterations, request.max_iterations),
        )

        for iteration in range(effective_iteration_limit):
            critique = await self._critique_policy(
                request=request,
                supervisor=state.supervisor,
                problem_frame=state.problem_frame,
                trinity_bundle=trinity_bundle,
                traces=state.traces,
                iteration=iteration,
            )
            _validate_critique_reviewed_subject(
                critique,
                problem_frame=state.problem_frame,
                trinity_bundle=trinity_bundle,
            )
            narrative_review = any(
                check.reason == "narrative_equivalence_unverified"
                for check in draft.unresolved_checks
            )
            if narrative_review:
                # Agreement on execution admits a candidate. The formalizer also
                # reads prose, so its interpretation still needs reconciliation.
                critique = replace(
                    critique,
                    verdict="REJECT" if critique.verdict == "REJECT" else "NEEDS_REVISION",
                    issues=[
                        *critique.issues,
                        CritiqueIssue(
                            issue_id="draft_narrative_equivalence_unverified",
                            category=CritiqueCategory.ALIGNMENT,
                            severity=CritiqueSeverity.WARNING,
                            location="policy_spec.interventions",
                            message="Review the distinct source narratives for the selected program.",
                        ),
                    ],
                )
            scorecard = await self._evaluate_iteration(
                supervisor=state.supervisor,
                evaluator=state.evaluator,
                objective=state.problem_frame.problem_statement,
                draft=draft,
                critique=critique,
                traces=state.traces,
                iteration=iteration,
                reflexion=state.reflexion,
                run_id=f"{request.run_id}.{request.variant_id}.evaluation.{iteration + 1}",
            )
            should_stop, stop_reason = state.reflexion.should_stop_optimization(scorecard)
            iteration_limit_reached = iteration + 1 >= effective_iteration_limit
            terminal_stop_reason = stop_reason
            if not terminal_stop_reason:
                if critique.verdict == "APPROVE":
                    terminal_stop_reason = "critic_approved"
                elif narrative_review:
                    terminal_stop_reason = "narrative_review_required"
                elif should_stop:
                    terminal_stop_reason = "reflexion_stop"
                elif iteration_limit_reached:
                    terminal_stop_reason = "iteration_limit_reached"
            state.traces.setdefault("reflexion", []).append(
                {
                    "iteration": iteration + 1,
                    "draft_id": draft.draft_id,
                    "problem_frame_ref": critique.problem_frame_ref,
                    "reviewed_ir_ref": critique.ir_ref,
                    "effective_iteration_limit": effective_iteration_limit,
                    "scorecard": scorecard.model_dump(mode="json"),
                    "verdict": critique.verdict,
                    "stop_reason": terminal_stop_reason,
                }
            )
            if (
                critique.verdict == "APPROVE"
                or narrative_review
                or should_stop
                or iteration_limit_reached
            ):
                state.metrics["final_score"] = scorecard.overall_score
                break

            prior_drafts.append(draft)
            refinement_hints = [critique.reflexion_hint] if critique.reflexion_hint else []
            if scorecard.retry_advice:
                refinement_hints.append(scorecard.retry_advice)
            draft = await self._draft_policy(
                request=request,
                supervisor=state.supervisor,
                problem_frame=state.problem_frame,
                data_context=state.data_context,
                hint_lines=refinement_hints,
                traces=state.traces,
                prior_drafts=prior_drafts,
                iteration=iteration + 1,
            )
            trinity_bundle = await _formalize_fabric_draft(request, draft)

        if critique is None:
            critique = await self._critique_policy(
                request=request,
                supervisor=state.supervisor,
                problem_frame=state.problem_frame,
                trinity_bundle=trinity_bundle,
                traces=state.traces,
                iteration=0,
            )
        _validate_critique_reviewed_subject(
            critique,
            problem_frame=state.problem_frame,
            trinity_bundle=trinity_bundle,
        )
        return draft, trinity_bundle, critique, scorecard

    def _persist_reflexion_memory(
        self,
        *,
        request: ScientistAgentFabricRequest,
        state: _FabricRunState,
        critique: Any,
        scorecard: ReflexionScorecard | None,
    ) -> None:
        if not self._config.reflexion_enabled or scorecard is None:
            return
        state.memory_store.store_reflexion_memory(
            problem_statement=state.problem_frame.problem_statement,
            reflection=scorecard.retry_advice or "fabric evaluation complete",
            trajectory_summary=(
                f"verdict={critique.verdict}; "
                f"issues={len(critique.issues)}; "
                f"score={scorecard.overall_score:.3f}"
            ),
            source_run_id=request.run_id,
            tool_error_patterns=scorecard.tool_error_patterns,
            confidence=max(0.1, min(1.0, scorecard.overall_score)),
        )
        memory_ref = state.memory_store.save_index()
        _write_memory_index_ref(
            self._config.memory_index_path,
            str(memory_ref.artifact_id),
        )
        state.traces["memory_index_ref"] = str(memory_ref.artifact_id)

    def _build_memory_store(self, artifact_store: ArtifactStore) -> PersistentMemoryStore:
        store = PersistentMemoryStore(artifact_store)
        ref_text = _read_memory_index_ref(self._config.memory_index_path)
        if ref_text:
            try:
                store.load_index(
                    ArtifactRef(
                        artifact_id=ArtifactID.model_validate(ref_text),
                        kind="scientist.memory_index",
                        media_type="application/json",
                    )
                )
            except Exception:
                pass
        return store

    def _make_supervisor(self, handlers: dict[str, Any]) -> ScientistSupervisorAgent:
        return ScientistSupervisorAgent(
            build_worker_tool_registry(handlers),
            config=self._supervisor_config(),
            share_worker_budget=True,
        )

    async def _draft_policy(
        self,
        *,
        request: ScientistAgentFabricRequest,
        supervisor: ScientistSupervisorAgent | None,
        problem_frame: ProblemFrame,
        data_context: dict[str, Any],
        hint_lines: list[str],
        traces: dict[str, Any],
        prior_drafts: list[DraftResult] | None = None,
        iteration: int = 0,
    ) -> DraftResult:
        if supervisor is None:
            return await request.drafter.draft_policy(
                problem_frame,
                data_context=data_context or None,
                hints=hint_lines or None,
                prior_drafts=prior_drafts or None,
            )

        local_supervisor = supervisor.with_worker_registry(
            build_worker_tool_registry(
                {
                    "drafter_worker": build_drafter_worker_handler(
                        request.drafter,
                        problem_frame=problem_frame,
                        data_context=data_context,
                        prior_drafts=prior_drafts or [],
                    )
                }
            )
        )
        require_citations = bool(problem_frame.context.get("web_evidence")) and not isinstance(
            request.drafter, _ScopedDrafter
        )
        envelope = build_sectioned_worker_envelopes(
            worker_name="drafter_worker",
            objective=problem_frame.problem_statement,
            sections={"draft": problem_frame.problem_statement},
            shared_constraints=hint_lines,
            expected_output_schema={"type": "object", "required": ["draft"]},
            source_policy=WorkerSourcePolicy(
                require_citations=require_citations,
                require_snippets=False,
                min_citations=int(require_citations),
            ),
            budget_hints=WorkerBudgetHints(
                max_cost_usd=Decimal("0.003"),
                timeout_s=45.0,
                model_id=request.model_name,
            ),
            shared_input_payload={"hints": hint_lines},
        )[0]
        result = await local_supervisor.run(
            [envelope],
            objective=problem_frame.problem_statement,
            mode=SupervisorSynthesisMode.SELF_MOA,
            run_id=f"{request.run_id}.{request.variant_id}.draft.{iteration + 1}",
            self_moa_replicas=self._config.drafter_self_moa_replicas,
        )
        semantic_contest = _annotate_draft_semantic_election(result)
        traces.setdefault("supervisor", {})["drafting"] = result.model_dump(mode="json")
        if semantic_contest:
            raise ValueError("supervised_drafting_contested")
        payload = _selected_worker_output(result, "drafting").get("draft")
        if not isinstance(payload, dict):
            raise ValueError("missing_worker_draft")
        draft = draft_from_payload(payload)
        if "supervised_drafting_unverified_narratives" in result.warnings:
            draft = replace(
                draft,
                confidence_status="not_established",
                unresolved_checks=[
                    *draft.unresolved_checks,
                    UnresolvedDraftCheck(
                        stage="consolidation", reason="narrative_equivalence_unverified"
                    ),
                ],
            )
        if draft.problem_frame_ref != problem_frame.frame_id:
            raise ValueError("inconsistent_worker_draft")
        return draft

    async def _critique_policy(
        self,
        *,
        request: ScientistAgentFabricRequest,
        supervisor: ScientistSupervisorAgent | None,
        problem_frame: ProblemFrame,
        trinity_bundle: TrinityBundle,
        traces: dict[str, Any],
        iteration: int,
    ) -> Any:
        if supervisor is None:
            return await request.critic.critique(trinity_bundle, problem_frame)

        local_supervisor = supervisor.with_worker_registry(
            build_worker_tool_registry(
                {
                    "critic_worker": build_critic_worker_handler(
                        request.critic,
                        problem_frame=problem_frame,
                        trinity_bundle=trinity_bundle,
                    )
                }
            )
        )
        envelopes = [
            build_sectioned_worker_envelopes(
                worker_name="critic_worker",
                objective=problem_frame.problem_statement,
                sections={f"critique_{index + 1}": problem_frame.problem_statement},
                expected_output_schema={"type": "object", "required": ["critique", "verdict"]},
                source_policy=WorkerSourcePolicy(),
                budget_hints=WorkerBudgetHints(
                    max_cost_usd=Decimal("0.002"),
                    timeout_s=45.0,
                    model_id=request.model_name,
                ),
                shared_input_payload={"depth": "standard"},
            )[0].model_copy(
                update={
                    "task_id": f"critic_worker_vote_{index + 1}",
                    "vote_group_id": "critic_vote",
                }
            )
            for index in range(self._config.critic_vote_workers)
        ]
        result = await local_supervisor.run(
            envelopes,
            objective=problem_frame.problem_statement,
            mode=SupervisorSynthesisMode.VOTING,
            run_id=f"{request.run_id}.{request.variant_id}.critique.{iteration + 1}",
        )
        traces.setdefault("supervisor", {})["critique"] = result.model_dump(mode="json")
        return _read_worker_critique(
            _selected_worker_output(result, "critique"), problem_frame, trinity_bundle
        )

    async def _evaluate_iteration(
        self,
        *,
        supervisor: ScientistSupervisorAgent | None,
        evaluator: RubricReflexionEvaluator,
        objective: str,
        draft: DraftResult,
        critique: CritiqueReport,
        traces: dict[str, Any],
        iteration: int,
        reflexion: ReflexionOrchestrator,
        run_id: str | None = None,
    ) -> ReflexionScorecard:
        payload: dict[str, Any] = {
            "objective": objective,
            "output_text": draft.narrative,
            "output_data": {
                "claim_supports": list(draft.claim_supports),
                "citations": list(draft.citations),
                "verdict": critique.verdict,
                "issues": [issue.message for issue in critique.issues],
            },
            "citations": list(draft.citations),
            "expected_output_schema": {
                "type": "object",
                "required": ["claim_supports", "citations", "verdict", "issues"],
            },
        }
        if supervisor is None:
            return reflexion.evaluate_candidate(**payload)

        (task,) = build_sectioned_worker_envelopes(
            worker_name="reflexion_evaluator_worker",
            objective=objective,
            sections={"evaluation": objective},
            expected_output_schema={
                "type": "object",
                "required": ["scorecard"],
                "properties": {"scorecard": {"type": "object"}},
            },
            source_policy=WorkerSourcePolicy(),
            budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.001")),
            shared_input_payload=payload,
        )
        worker_result = await supervisor.delegate_worker(
            task.model_copy(
                update={
                    "task_id": f"reflexion_eval_{iteration + 1}",
                    "metadata": {
                        **task.metadata,
                        "draft_id": draft.draft_id,
                        "problem_frame_ref": critique.problem_frame_ref,
                        "reviewed_ir_ref": critique.ir_ref,
                        "critique_report_id": critique.report_id,
                    },
                }
            ),
            run_id=run_id,
        )
        traces.setdefault("supervisor", {})["evaluation"] = traces.setdefault("supervisor", {}).get(
            "evaluation",
            [],
        ) + [worker_result.model_dump(mode="json")]
        if worker_result.error_type == "worker_skipped":
            raise ValueError("supervised_evaluation_skipped")
        score_payload = worker_result.output_data.get("scorecard")
        if worker_result.success and isinstance(score_payload, dict):
            return ReflexionScorecard.model_validate(score_payload)
        return evaluator.evaluate_candidate(**payload)

    def _supervisor_config(self) -> ScientistSupervisorConfig:
        return ScientistSupervisorConfig(
            max_total_workers=self._config.max_swarm_workers,
            max_parallel_workers=self._config.max_parallel_workers,
            max_total_budget_usd=self._config.max_swarm_budget_usd,
            default_worker_budget_usd=Decimal("0.003"),
        )


def _selected_worker_output(result: SupervisorRunResult, stage: str) -> dict[str, Any]:
    """Use the supervisor's single elected output without issuing a new attempt."""
    if not result.winner_task_ids:
        reason = "skipped" if result.skipped_task_ids and not result.worker_results else "failed"
        raise ValueError(f"supervised_{stage}_{reason}")
    # The vote list can also contain a separate diagnostic row for failed tasks.
    votes = [
        row
        for row in result.synthesized_data.get("votes", [])
        if isinstance(row, dict) and "winner_task_ids" in row
    ]
    if len(votes) != 1 or votes[0]["winner_task_ids"] != result.winner_task_ids:
        raise ValueError(f"supervised_{stage}_inconsistent_vote")
    selected = votes[0].get("output_data")
    for worker in result.worker_results:
        if (
            worker.success
            and worker.task_id in result.winner_task_ids
            and worker.output_data == selected
        ):
            return worker.output_data
    raise ValueError(f"supervised_{stage}_missing_representative")


def _annotate_draft_semantic_election(result: SupervisorRunResult) -> bool:
    """Retain all draft bases and refuse a new-version semantic tie.

    Returns ``True`` when the Fabric must stop with a controlled contested
    result. Historical and non-drafting vote records keep their text rule.
    """
    candidates = [
        worker
        for worker in result.worker_results
        if worker.success and worker.worker_name == "drafter_worker"
    ]
    versioned = [
        worker
        for worker in candidates
        if worker.metadata.get("draft_semantic_vote_version") == "v1"
    ]
    if not versioned:
        return False

    votes = [
        row
        for row in result.synthesized_data.get("votes", [])
        if isinstance(row, dict) and "winner_task_ids" in row
    ]
    if len(votes) != 1:
        raise ValueError("supervised_drafting_semantic_vote_inconsistent")

    groups: dict[str, list[Any]] = {}
    for worker in candidates:
        groups.setdefault(worker.normalized_vote_key, []).append(worker)
    alternatives = [
        {
            "vote_key": key,
            "basis": members[0].metadata.get("draft_semantic_vote_basis", "unresolved_vote_basis"),
            "task_ids": sorted(worker.task_id for worker in members),
            "support_count": len(members),
        }
        for key, members in sorted(groups.items())
    ]
    vote = votes[0]
    vote["semantic_alternatives"] = alternatives
    vote["semantic_vote_version"] = "v1"

    mixed_versions = len(versioned) != len(candidates)
    unresolved_equivalence = any(
        item["basis"] != "typed_intervention_program" for item in alternatives
    )
    counts = [item["support_count"] for item in alternatives]
    tied = len(counts) > 1 and max(counts) == sorted(counts, reverse=True)[1]
    contested = mixed_versions or (len(alternatives) > 1 and (tied or unresolved_equivalence))
    if not contested:
        elected = groups.get(vote.get("winner_label"), [])
        texts = {worker.output_data["draft"]["narrative"] for worker in elected}
        if len(texts) > 1:
            # Task IDs point to the full variants in the retained worker records.
            vote["narrative_resolution"] = "review_required"
            vote["narrative_task_ids"] = sorted(worker.task_id for worker in elected)
            result.warnings.append("supervised_drafting_unverified_narratives")
        vote["semantic_resolution"] = (
            "candidate_content_only" if unresolved_equivalence else "candidate_only"
        )
        vote["semantic_resolution_reason"] = (
            "equivalence_not_established"
            if unresolved_equivalence
            else "self_consistency_candidate_election"
        )
        return False

    vote["semantic_resolution"] = "contested"
    vote["semantic_resolution_reason"] = (
        "mixed_vote_versions"
        if mixed_versions
        else (
            "unresolved_candidate_equivalence"
            if unresolved_equivalence
            else "equal_support_for_distinct_programs"
        )
    )
    vote["winner_label"] = "contested"
    vote["winner_task_ids"] = []
    vote["output_data"] = None
    result.winner_task_ids = []
    result.synthesized_text = ""
    result.status = "contested"
    result.warnings.append("supervised_drafting_semantic_contest")
    return True


def _read_worker_critique(
    output_data: dict[str, Any], problem_frame: ProblemFrame, trinity_bundle: TrinityBundle
) -> CritiqueReport:
    """Verify the selected review against its envelope and the actual subject."""
    payload = output_data.get("critique")
    if not isinstance(payload, dict) or "issues" not in payload:
        raise ValueError("missing_worker_critique")
    report = critique_from_payload(payload)
    count = output_data.get("issue_count")
    if (
        type(count) is not int
        or count != len(report.issues)
        or output_data.get("verdict") != report.verdict
    ):
        raise ValueError("inconsistent_worker_critique")
    _validate_critique_reviewed_subject(
        report,
        problem_frame=problem_frame,
        trinity_bundle=trinity_bundle,
    )
    return report


def _validate_critique_reviewed_subject(
    report: CritiqueReport,
    *,
    problem_frame: ProblemFrame,
    trinity_bundle: TrinityBundle,
) -> None:
    """Require a critique to name the exact frame and Trinity bundle it reviewed."""
    from polisyos.scientist.agent.critic import _check_structure, _reviewed_bundle_ref

    if (
        report.problem_frame_ref != problem_frame.frame_id
        or report.ir_ref != _reviewed_bundle_ref(trinity_bundle)
        or (report.verdict == "APPROVE" and _check_structure(trinity_bundle))
    ):
        raise ValueError("inconsistent_worker_critique")


def _default_search_service(artifact_store: ArtifactStore) -> ScholarDeepSearchService:
    if hasattr(artifact_store, "get_bytes") and hasattr(artifact_store, "put_json"):
        return ScholarDeepSearchService(cas=artifact_store)
    return ScholarDeepSearchService()


def _with_problem_context(problem_frame: ProblemFrame, **updates: Any) -> ProblemFrame:
    merged_context = dict(problem_frame.context)
    merged_context.update({key: value for key, value in updates.items() if value})
    return ProblemFrame(
        frame_id=problem_frame.frame_id,
        domain=problem_frame.domain,
        problem_statement=problem_frame.problem_statement,
        actors=problem_frame.actors,
        goals=problem_frame.goals,
        constraints=problem_frame.constraints,
        success_criteria=problem_frame.success_criteria,
        assumptions=problem_frame.assumptions,
        context=merged_context,
        created_at=problem_frame.created_at,
    )


def _build_research_sections(
    problem_frame: ProblemFrame,
    bundle: WebEvidenceBundle,
) -> dict[str, str]:
    perspectives = list(bundle.brief.perspectives or [])
    if not perspectives:
        perspectives = [
            "policy impact evidence",
            "implementation risks",
            "counterarguments and uncertainty",
        ]
    return {
        f"facet_{index + 1}": f"{problem_frame.problem_statement} :: {perspective}"
        for index, perspective in enumerate(perspectives[:4])
    }


def _grounding_contract(
    draft: DraftResult,
    *,
    scoped_discovery: bool = False,
) -> dict[str, Any]:
    claim_links: list[dict[str, Any]] = []
    citations_by_source_id = {
        str(item.get("source_id") or ""): dict(item)
        for item in draft.citations
        if isinstance(item, dict)
    }
    for support in draft.claim_supports:
        if not isinstance(support, dict):
            continue
        source_ids = [
            str(source_id)
            for source_id in support.get("source_ids") or []
            if isinstance(source_id, str) and source_id.strip()
        ]
        support_score = float(support.get("support_score") or 0.0)
        conflict_score = float(support.get("conflict_score") or 0.0)
        support_state = "insufficient"
        if not scoped_discovery:
            if conflict_score >= 0.35:
                support_state = "conflict"
            elif support_score > 0:
                support_state = "supported"
        claim_links.append(
            {
                "claim_id": str(support.get("claim_id") or ""),
                "claim_text": str(support.get("claim_text") or ""),
                "source_ids": source_ids,
                "source_urls": [
                    str(citations_by_source_id.get(source_id, {}).get("url") or "")
                    for source_id in source_ids
                ],
                "snippet_span": {
                    "snippet_ids": list(support.get("snippet_ids") or []),
                },
                "support_state": support_state,
                "uncertainty_note": str(support.get("uncertainty_note") or ""),
            }
        )
    return {
        "citations": list(draft.citations),
        "claim_links": claim_links,
        "grounding_notes": list(draft.grounding_notes),
        **(
            {
                "unresolved_checks": [
                    item.model_dump(mode="json") for item in draft.unresolved_checks
                ]
            }
            if draft.unresolved_checks
            else {}
        ),
    }


def _citation_coverage(
    draft: DraftResult,
    *,
    scoped_discovery: bool = False,
) -> float:
    if scoped_discovery:
        return 0.0
    supports = [item for item in draft.claim_supports if isinstance(item, dict)]
    if not supports:
        return 0.0
    covered = sum(1 for item in supports if item.get("source_ids") or item.get("snippet_ids"))
    return covered / len(supports)


def _tool_calling_denial_reason(
    *,
    client: Any | None,
    model_name: str | None,
    route_budget: GatewayRouteBudget | None,
    operation_binding: LLMProducerOperationBinding | None,
    tools_sha256: str,
) -> str | None:
    """Return why the live tool loop cannot start, or ``None`` when admitted.

    A configured model name or local verification file is not spend authority.
    Live admission requires the exact routed client, selected profile, typed
    operation binding, route budget, and a CAS/ledger-reconciled observation of
    this tool schema. The route boundary repeats admission for every physical
    request. Simulation remains local and requires the actual simulator client.
    """
    from polisyos.core.llm import LLMProducerOperationBinding, TracedLLMClient
    from polisyos.scientist.orchestration.llm.dispatch_budget import GatewayRouteBudget
    from polisyos.scientist.orchestration.llm.fallback_router import FallbackRouter
    from polisyos.scientist.orchestration.llm.profiles.models import ModelProfile
    from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry
    from polisyos.scientist.orchestration.llm.provider_verification import (
        normalize_provider_endpoint,
        provider_endpoint_fingerprint,
    )
    from polisyos.scientist.orchestration.llm.simulated_gateway import SimulatedGatewayLLMClient

    if client is None:
        return "llm_client_unavailable"

    simulation_mode = _as_bool(os.getenv("POLISYOS_LLM_SIMULATION_MODE"), default=False)
    if simulation_mode:
        if (
            type(client) is TracedLLMClient
            and type(client.unwrap()) is SimulatedGatewayLLMClient
            and type(model_name) is str
            and model_name == client._model_name == client.unwrap().model
            and route_budget is None
            and operation_binding is None
        ):
            return None
        return "simulation_mode_requires_exact_simulated_client"

    if type(client) is not TracedLLMClient:
        return "live_tool_calling_requires_traced_gateway_client"
    if type(model_name) is not str or not model_name.strip() or client._model_name != model_name:
        return "selected_model_mismatch"
    if type(route_budget) is not GatewayRouteBudget:
        return "selected_route_budget_missing_or_untyped"
    if type(operation_binding) is not LLMProducerOperationBinding:
        return "selected_operation_binding_missing_or_untyped"
    if (
        route_budget.operation_binding != operation_binding
        or route_budget.budget_key != operation_binding.spend_identity
    ):
        return "selected_route_budget_binding_mismatch"

    try:
        selected_profile = ModelProfileRegistry.get_instance().get(operation_binding.profile_id)
        if type(selected_profile) is not ModelProfile or not selected_profile.enabled:
            return "selected_profile_unavailable"
        if (
            selected_profile.model_id != model_name
            or client._provider_name != selected_profile.provider
            or operation_binding.profile_fingerprint != selected_profile.verification_fingerprint
            or operation_binding.endpoint_fingerprint
            != provider_endpoint_fingerprint(selected_profile.base_url)
        ):
            return "selected_profile_binding_mismatch"

        raw_client = client.unwrap()
        if type(raw_client) is not FallbackRouter:
            return "selected_route_not_budgeted_gateway"
        route_states = raw_client._states
        if (
            raw_client._operation_binding != operation_binding
            or type(route_states) is not list
            or len(route_states) != 1
        ):
            return "selected_route_binding_mismatch"
        endpoint = route_states[0].config
        selected_endpoint = normalize_provider_endpoint(selected_profile.base_url)
        if (
            normalize_provider_endpoint(endpoint.url) != selected_endpoint
            or endpoint.model != selected_profile.model_id
            or endpoint.provider_hint != selected_profile.provider
            or normalize_provider_endpoint(route_budget.tariff.provider_route) != selected_endpoint
            or route_budget.tariff.model != selected_profile.model_id
            or route_budget.tariff.tools_allowed is not True
            or provider_endpoint_fingerprint(route_budget.tariff.provider_route)
            != operation_binding.endpoint_fingerprint
        ):
            return "selected_route_profile_mismatch"
    except (AttributeError, TypeError, ValueError):
        return "selected_route_profile_unresolved"

    if (
        type(tools_sha256) is not str
        or len(tools_sha256) != 64
        or any(character not in "0123456789abcdef" for character in tools_sha256)
    ):
        return "tool_schema_fingerprint_invalid"

    def reconcile_observed_tools(verification: Any) -> bool:
        observations = [
            observation
            for observation in verification.successful_probe_observations
            if observation.capability == "tool_calling"
        ]
        if not observations or any(
            observation.tools_sha256 != tools_sha256
            or not observation.physical_attempt_id
            or not observation.producer_event_id
            for observation in observations
        ):
            return False
        try:
            return route_budget.reconcile_capability_observation(verification)
        except Exception:
            return False

    try:
        verified = is_model_profile_capability_verified(
            profile_id=selected_profile.profile_id,
            provider=selected_profile.provider,
            model_id=selected_profile.model_id,
            base_url=selected_profile.base_url,
            requested_capabilities=("tool_calling",),
            tools_sha256=tools_sha256,
            reconcile=reconcile_observed_tools,
        )
    except Exception:
        verified = False
    return None if verified else "tool_calling_observation_not_reconciled"


def _tool_loop_operation_retry_budget(
    client: Any, *, max_iterations: int
) -> LLMOperationRetryBudget:
    """Create one finite physical-send budget for the complete Scholar tool loop."""
    from polisyos.core.llm import TracedLLMClient
    from polisyos.scientist.orchestration.llm.fallback_router import (
        FallbackRouter,
        LLMOperationRetryBudget,
    )

    endpoint_timeout_s = 60.0
    routed_client = client.unwrap() if type(client) is TracedLLMClient else client
    if type(routed_client) is FallbackRouter:
        route_states = routed_client._states
        if type(route_states) is list and route_states:
            endpoint_timeout_s = max(
                max(1.0, float(state.config.timeout_s)) for state in route_states
            )
    physical_attempt_limit = max(1, int(max_iterations))
    return LLMOperationRetryBudget(
        max_physical_attempts=physical_attempt_limit,
        timeout_s=endpoint_timeout_s * physical_attempt_limit,
    )


def _tool_calling_allowed(
    model_name: str | None,
    *,
    client: Any | None = None,
    route_budget: GatewayRouteBudget | None = None,
    operation_binding: LLMProducerOperationBinding | None = None,
    tools_sha256: str = "",
) -> bool:
    """Compatibility predicate; model names alone never authorize tool calls."""
    return (
        _tool_calling_denial_reason(
            client=client,
            model_name=model_name,
            route_budget=route_budget,
            operation_binding=operation_binding,
            tools_sha256=tools_sha256,
        )
        is None
    )


def _selected_scholar_tool_schema_sha256(
    tool_registry: Any,
    *,
    user: str,
    discovery_threshold: int,
    max_tools: int,
) -> str:
    """Fingerprint exactly the tool list the first tool-loop call will send."""
    from polisyos.scientist.orchestration.llm.prepared_request import freeze_wire_object

    definitions = tool_registry.list_definitions()
    selected = (
        tool_registry.select_definitions(query_text=user, max_tools=max(1, max_tools))
        if len(definitions) > max(0, discovery_threshold)
        else tool_registry.select_definitions()
    )
    tools = [definition.to_openai_tool() for definition in selected]
    return sha256(freeze_wire_object({"tools": tools, "tool_choice": None})).hexdigest()


def _read_memory_index_ref(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        value = path.read_text(encoding="utf-8").strip()
    except Exception:
        return None
    return value or None


def _write_memory_index_ref(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value.strip(), encoding="utf-8")
