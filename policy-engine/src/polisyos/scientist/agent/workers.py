"""Worker task envelopes, result contracts, and worker-as-tool adapters."""

from __future__ import annotations

import hashlib
import inspect
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, fields
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.scholar.search import ScopedSearchRequest
from polisyos.scholar.search.models import SearchBudgetControls, SearchConstraints
from polisyos.scientist.agent.protocols import (
    CritiqueReport,
    DraftResult,
    ProblemFrame,
)
from polisyos.scientist.agent.reflexion_evaluator import RubricReflexionEvaluator
from polisyos.scientist.agent.tools.registry import ToolRegistry
from polisyos.scientist.agent.tools.schema import ToolDefinition

if TYPE_CHECKING:
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.scholar.search.service import ScholarDeepSearchService

__all__ = [
    "WorkerBudgetHints",
    "WorkerCitation",
    "WorkerExecutionMode",
    "WorkerResultPayload",
    "WorkerSourcePolicy",
    "WorkerTaskEnvelope",
    "WorkerTaskResult",
    "build_critic_worker_handler",
    "build_drafter_worker_handler",
    "build_reflexion_evaluator_worker_handler",
    "build_scholar_search_worker_handler",
    "build_sectioned_worker_envelopes",
    "build_self_moa_worker_envelopes",
    "build_worker_tool_registry",
    "critique_from_payload",
    "draft_from_payload",
    "register_worker_tool",
]

_DRAFT_VOTE_EXPLICIT_FIELDS = frozenset(
    {
        "problem_frame_ref",
        "interventions",
        "rationale",
        "claim_supports",
        "citations",
        "domain_references",
        "alternatives_considered",
        "grounding_notes",
        "unresolved_checks",
        "confidence_status",
        "confidence_request_ref",
        "confidence_observation",
        "convergence_state",
    }
)
_DRAFT_VOTE_IGNORED_FIELDS = frozenset(
    {"draft_id", "created_at", "confidence", "narrative", "raw_llm_response"}
)


class WorkerExecutionMode(StrEnum):
    """Supervisor execution mode attached to a worker task envelope."""

    SECTIONING = "sectioning"
    VOTING = "voting"
    SELF_MOA = "self_moa"


class WorkerSourcePolicy(BaseModel):
    """Source and citation policy expected from one worker task."""

    model_config = ConfigDict(extra="forbid")

    require_citations: bool = False
    require_snippets: bool = False
    min_citations: int = Field(default=0, ge=0, le=128)
    max_citations: int = Field(default=16, ge=1, le=256)
    allowed_domains: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(default_factory=list)
    source_types: list[str] = Field(default_factory=list)
    recency_days: int | None = Field(default=None, ge=1, le=3650)
    locale: str = "en-US"
    user_location: str | None = None
    allow_private_networks: bool = False
    scoped_query: ScopedSearchRequest | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @field_validator("allowed_domains", "blocked_domains", "source_types")
    @classmethod
    def _normalize_text_list(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip().lower() for value in values if value and value.strip()]
        return sorted(dict.fromkeys(cleaned))


class WorkerBudgetHints(BaseModel):
    """Budget and timeout hints for one worker invocation."""

    model_config = ConfigDict(extra="forbid")

    max_cost_usd: Decimal | None = Field(default=None, ge=Decimal("0"))
    max_tokens: int | None = Field(default=None, ge=1)
    timeout_s: float | None = Field(default=None, ge=1.0, le=3600.0)
    model_id: str | None = None

    @property
    def reserved_cost_usd(self) -> Decimal:
        """Return an explicit per-task cost reservation."""
        return self.max_cost_usd or Decimal("0")


_TASK_ID_MAX_LENGTH = 128


class WorkerTaskEnvelope(BaseModel):
    """Supervisor → worker task envelope."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(..., min_length=1, max_length=_TASK_ID_MAX_LENGTH)
    worker_name: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    objective: str = Field(..., min_length=1)
    constraints: list[str] = Field(default_factory=list)
    expected_output_schema: dict[str, Any] = Field(default_factory=dict)
    source_policy: WorkerSourcePolicy = Field(default_factory=WorkerSourcePolicy)
    budget_hints: WorkerBudgetHints = Field(default_factory=WorkerBudgetHints)
    input_payload: dict[str, Any] = Field(default_factory=dict)
    mode: WorkerExecutionMode = WorkerExecutionMode.SECTIONING
    section_id: str | None = None
    vote_group_id: str | None = None
    depends_on_task_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkerCitation(BaseModel):
    """Citation payload returned by worker tools."""

    model_config = ConfigDict(extra="forbid")

    url: str
    title: str = ""
    snippet: str = ""
    source_id: str = ""
    start_char: int | None = Field(default=None, ge=0)
    end_char: int | None = Field(default=None, ge=0)
    score: float = 0.0

    @property
    def domain(self) -> str:
        """Extract a lower-cased domain for source-policy checks."""
        return (urllib.parse.urlparse(self.url).hostname or "").lower()


class WorkerResultPayload(BaseModel):
    """Structured output content produced by one worker."""

    model_config = ConfigDict(extra="allow")

    text: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


class WorkerTaskResult(BaseModel):
    """Normalized result of one worker tool invocation."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    worker_name: str
    success: bool = True
    output_text: str = ""
    output_data: dict[str, Any] = Field(default_factory=dict)
    citations: list[WorkerCitation] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    duration_ms: int = Field(default=0, ge=0)
    cost_usd: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    token_usage: dict[str, int] = Field(default_factory=dict)
    section_id: str | None = None
    vote_group_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    error_type: str | None = None

    def bound_to(self, task: WorkerTaskEnvelope) -> WorkerTaskResult:
        """Verify identity, routing and the same output contract for every registry."""
        if self.task_id != task.task_id or self.worker_name != task.worker_name:
            raise ValueError("worker_result_identity_mismatch")
        if (self.section_id is not None and self.section_id != task.section_id) or (
            self.vote_group_id is not None and self.vote_group_id != task.vote_group_id
        ):
            raise ValueError("worker_result_route_mismatch")
        if self.success and (self.error is not None or self.error_type is not None):
            raise ValueError("inconsistent_worker_result")
        bound = self.model_copy(
            update={
                "section_id": task.section_id,
                "vote_group_id": task.vote_group_id,
                "warnings": list(self.warnings),
            }
        )
        if not bound.success and not (bound.error or bound.error_type):
            bound.error_type = "worker_failure_unexplained"
            bound.error = "worker reported failure without a reason"
        return _enforce_worker_contract(task, bound)

    @property
    def normalized_vote_key(self) -> str:
        """Return the versioned vote identity for this worker result."""
        if (
            self.worker_name == "drafter_worker"
            and self.metadata.get("draft_semantic_vote_version") == "v1"
        ):
            _basis, key = _draft_semantic_vote_identity(self.output_data)
            return key
        text = self.output_text.strip().lower()
        return " ".join(text.split())


def _draft_semantic_vote_identity(output_data: Mapping[str, Any]) -> tuple[str, str]:
    """Bind a new draft vote to its typed action program when it is complete.

    A typed key ignores prose spelling while retaining executable intervention
    fields. If those fields cannot be resolved, a content key keeps different
    proposals apart without claiming that their programs are equivalent.
    """
    draft = output_data.get("draft")
    draft_payload = dict(draft) if isinstance(draft, Mapping) else {}
    raw_actions = draft_payload.get("interventions")
    try:
        actions = _canonical_draft_interventions(raw_actions)
    except (TypeError, ValueError, KeyError, ValidationError):
        actions = None

    if actions is not None:
        identity = {
            "version": "draft-program-v1",
            "problem_frame_ref": draft_payload.get("problem_frame_ref"),
            "interventions": actions,
            "rationale": draft_payload.get("rationale", ""),
            "claim_supports": draft_payload.get("claim_supports", []),
            "reported_claim_supports": output_data.get("claim_supports", []),
            "draft_grounding_notes": draft_payload.get("grounding_notes", []),
            "citations": draft_payload.get("citations", []),
            "domain_references": draft_payload.get("domain_references", []),
            "alternatives_considered": draft_payload.get("alternatives_considered", []),
            "grounding_notes": output_data.get("grounding_notes", []),
            "unresolved_checks": draft_payload.get("unresolved_checks", []),
            "confidence_status": draft_payload.get("confidence_status", "not_established"),
            "confidence_request_ref": draft_payload.get("confidence_request_ref"),
            "confidence_observation": draft_payload.get("confidence_observation"),
            "convergence_state": draft_payload.get("convergence_state"),
            "unmodeled_draft_fields": {
                field_name: value
                for field_name, value in draft_payload.items()
                if field_name not in _DRAFT_VOTE_EXPLICIT_FIELDS | _DRAFT_VOTE_IGNORED_FIELDS
            },
            "unmodeled_output_fields": {
                field_name: value
                for field_name, value in output_data.items()
                if field_name not in {"draft", "claim_supports", "grounding_notes"}
            },
        }
        basis = "typed_intervention_program"
        prefix = "draft-program-v1"
    else:
        candidate = dict(output_data)
        normalized_draft = dict(draft_payload)
        for field_name in ("draft_id", "created_at", "confidence"):
            normalized_draft.pop(field_name, None)
        candidate["draft"] = normalized_draft
        identity = {"version": "draft-candidate-v1", "candidate": candidate}
        basis = "unresolved_candidate_content"
        prefix = "draft-candidate-v1"

    digest = hashlib.sha256(
        to_canonical_bytes(identity, CanonSpec(forbid_floats=False))
    ).hexdigest()
    return basis, f"{prefix}:sha256:{digest}"


def _canonical_draft_interventions(
    raw_actions: Any,
) -> list[dict[str, Any]] | None:
    """Normalize complete action structures for candidate-only equivalence."""
    if not isinstance(raw_actions, list) or not raw_actions:
        return None
    if any(not isinstance(item, Mapping) for item in raw_actions):
        return None
    if any("target" not in item or "schedule" not in item for item in raw_actions):
        return None

    from polisyos.ir.governance import InterventionSpec

    raw_ids = [
        str(item.get("intervention_id") or item.get("name") or f"intervention_{index + 1}")
        for index, item in enumerate(raw_actions)
    ]
    if len(set(raw_ids)) != len(raw_ids):
        return None
    stable_ids = {raw_id: f"action_{index + 1}" for index, raw_id in enumerate(raw_ids)}
    normalized: list[dict[str, Any]] = []
    for raw, raw_id in zip(raw_actions, raw_ids, strict=True):
        kind = raw.get("kind") or raw.get("mechanism_type")
        params = raw.get("params", raw.get("parameters", {}))
        if (
            not isinstance(kind, str)
            or not kind.strip()
            or not isinstance(params, Mapping)
            or ("kind" in raw and "mechanism_type" in raw and raw["kind"] != raw["mechanism_type"])
            or (
                "params" in raw
                and "parameters" in raw
                and to_canonical_bytes(raw["params"], CanonSpec(forbid_floats=False))
                != to_canonical_bytes(raw["parameters"], CanonSpec(forbid_floats=False))
            )
        ):
            return None
        prerequisites = raw.get("execution_prerequisites", [])
        if not isinstance(prerequisites, list) or any(
            not isinstance(reference, str) or reference not in stable_ids
            for reference in prerequisites
        ):
            return None
        fields = {
            field_name: raw[field_name]
            for field_name in InterventionSpec.model_fields
            if field_name in raw and field_name != "intervention_id"
        }
        fields["intervention_id"] = stable_ids[raw_id]
        fields["kind"] = kind
        fields["params"] = dict(params)
        fields["execution_prerequisites"] = [stable_ids[reference] for reference in prerequisites]
        spec = InterventionSpec.model_validate(fields)
        action = spec.model_dump(mode="json", exclude_none=True)
        action.pop("intervention_id", None)
        normalized.append(
            {
                "typed_action": action,
                "unmodeled_fields": {
                    field_name: value
                    for field_name, value in raw.items()
                    if field_name
                    not in {
                        *InterventionSpec.model_fields,
                        "name",
                        "mechanism_type",
                        "parameters",
                    }
                },
            }
        )
    return normalized


WorkerToolHandler = Callable[
    [WorkerTaskEnvelope],
    WorkerTaskResult | Mapping[str, Any] | Awaitable[WorkerTaskResult | Mapping[str, Any]],
]


_WORKER_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["envelope"],
    "additionalProperties": False,
    "properties": {
        "envelope": {
            "type": "object",
            "required": ["task_id", "worker_name", "objective"],
        }
    },
}


def register_worker_tool(
    registry: ToolRegistry,
    worker_name: str,
    handler: WorkerToolHandler,
    *,
    description: str | None = None,
    timeout_s: float = 60.0,
    domain: str = "swarm",
) -> None:
    """Register one worker callback as a tool that accepts a `WorkerTaskEnvelope`."""

    async def _invoke_worker(envelope: dict[str, Any]) -> WorkerTaskResult:
        started = time.perf_counter()
        task = WorkerTaskEnvelope.model_validate(envelope)
        if task.worker_name != worker_name:
            raise ValueError(
                f"worker_name mismatch: expected {worker_name}, got {task.worker_name}"
            )

        raw = handler(task)
        if inspect.isawaitable(raw):
            raw = await raw
        result = _coerce_worker_result(raw, task)
        if result.duration_ms <= 0:
            result.duration_ms = int((time.perf_counter() - started) * 1000)
        return result

    registry.register(
        ToolDefinition(
            name=worker_name,
            description=description or f"Swarm worker tool: {worker_name}",
            parameters=_WORKER_TOOL_SCHEMA,
            domain=domain,
            timeout_s=timeout_s,
        ),
        _invoke_worker,
    )


def build_worker_tool_registry(
    handlers: Mapping[str, WorkerToolHandler],
    *,
    descriptions: Mapping[str, str] | None = None,
    timeout_s: float = 60.0,
) -> ToolRegistry:
    """Build a worker tool registry from a mapping of worker names to handlers."""
    registry = ToolRegistry()
    for worker_name, handler in handlers.items():
        register_worker_tool(
            registry,
            worker_name,
            handler,
            description=(descriptions or {}).get(worker_name),
            timeout_s=timeout_s,
        )
    return registry


def build_scholar_search_worker_handler(
    search_service: ScholarDeepSearchService,
) -> WorkerToolHandler:
    """Adapt `ScholarDeepSearchService.deep_search()` to a generic worker tool."""

    async def _handler(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        scoped_query = task.source_policy.scoped_query
        if scoped_query is not None and scoped_query.original_question != task.objective:
            raise ValueError("scoped_search_question_mismatch")
        claim_texts = (
            [scoped_query.original_question]
            if scoped_query is not None
            else [task.objective, *task.constraints]
        )
        bundle = await search_service.deep_search(
            question=task.objective,
            claim_texts=claim_texts,
            constraints=SearchConstraints(
                allowed_domains=list(task.source_policy.allowed_domains),
                blocked_domains=list(task.source_policy.blocked_domains),
                source_types=list(task.source_policy.source_types),
                recency_days=task.source_policy.recency_days,
                locale=task.source_policy.locale,
                scoped_query=scoped_query,
                user_location=task.source_policy.user_location,
                allow_private_networks=task.source_policy.allow_private_networks,
            ),
            budgets=_search_budgets_from_hints(task.budget_hints),
        )
        if scoped_query is not None:
            if (
                not bundle.is_scoped_discovery
                or bundle.brief.scoped_query != scoped_query
                or bundle.brief.question != scoped_query.original_question
            ):
                raise ValueError("scoped_search_response_mismatch")
        elif bundle.is_scoped_discovery:
            raise ValueError("scoped_search_requires_explicit_worker_request")
        # Persist the Scholar result before the worker adds its own safety observations.
        result_ref = None
        stored = ()
        if scoped_query is not None:
            result_ref = search_service.persist_bundle(bundle)
            reopened, stored = search_service.load_scoped_result(result_ref, request=scoped_query)
            if reopened != bundle:
                raise ValueError("scoped_search_result_changed")
            bundle = reopened
        from polisyos.scientist.evidence.safe_fetch import detect_prompt_injection
        from polisyos.scientist.evidence.source_quality import score_web_evidence_bundle_sources

        source_quality_signals = score_web_evidence_bundle_sources(bundle)
        fetch_safety_events = list(bundle.fetch_safety_events)
        for snippet in bundle.snippets:
            fetch_safety_events.extend(detect_prompt_injection(snippet.text, url=str(snippet.url)))
        bundle = bundle.model_copy(
            update={
                "source_quality_signals": source_quality_signals,
                "fetch_safety_events": fetch_safety_events,
            }
        )
        title_by_source_id = {
            source.source_id: source.title for source in bundle.sources if source.title
        }
        if scoped_query is not None:
            from polisyos.scientist.agent.knowledge_tools import (
                KnowledgeToolkit,
                _validated_scoped_discovery_candidates,
            )

            if result_ref is None:
                raise ValueError("scoped_search_result_missing")
            scoped_candidates = _validated_scoped_discovery_candidates(bundle)
            if [
                (c.source.source_id, c.snippet.snippet_id, c.scope_id) for c in scoped_candidates
            ] != [(c.source_id, c.snippet_id, c.entity.scope_id) for c in stored]:
                raise ValueError("scoped_search_candidate_mismatch")
            citations = [
                WorkerCitation(
                    url=str(candidate.source.url),
                    title=candidate.source.title or candidate.source.source_id,
                    snippet=candidate.snippet.text,
                    source_id=candidate.source.source_id,
                    start_char=candidate.snippet.start_char,
                    end_char=candidate.snippet.end_char,
                    score=0.0,
                )
                for candidate in scoped_candidates[: task.source_policy.max_citations]
            ]
            support = bundle.claim_supports[0]
            scoped_discovery = support.metadata.get("scoped_discovery")
            output_text = KnowledgeToolkit().format_web_evidence_context(
                bundle,
                max_snippets=task.source_policy.max_citations,
            )
            return WorkerTaskResult(
                task_id=task.task_id,
                worker_name=task.worker_name,
                success=True,
                output_text=output_text,
                output_data={
                    "bundle_id": bundle.bundle_id,
                    "query_traces": [
                        trace.model_dump(mode="json") for trace in bundle.query_traces
                    ],
                    "claim_supports": [
                        link.model_dump(mode="json") for link in bundle.claim_supports
                    ],
                    "sources": [source.model_dump(mode="json") for source in bundle.sources],
                    "source_quality_signals": [
                        signal.model_dump(mode="json") for signal in bundle.source_quality_signals
                    ],
                    "fetch_safety_events": [
                        event.model_dump(mode="json") for event in bundle.fetch_safety_events
                    ],
                    "uncertainty_notes": list(bundle.uncertainty_notes),
                    "partial": bundle.partial,
                    "scoped_search_request": scoped_query.model_dump(mode="json"),
                    "scoped_discovery": scoped_discovery,
                    "scoped_result_ref": result_ref.model_dump(mode="json"),
                    "candidate_snippet_refs": [
                        {
                            "source_id": candidate.source.source_id,
                            "snippet_id": candidate.snippet.snippet_id,
                            "scope_id": candidate.scope_id,
                            "query": candidate.query,
                            "query_locale": candidate.query_locale,
                            "quote_locale": candidate.quote_locale,
                            "provenance_ref": candidate.provenance_ref,
                            "start_char": candidate.snippet.start_char,
                            "end_char": candidate.snippet.end_char,
                        }
                        for candidate in scoped_candidates[: task.source_policy.max_citations]
                    ],
                },
                citations=citations,
                confidence=0.0,
                section_id=task.section_id,
                vote_group_id=task.vote_group_id,
                metadata={
                    **task.metadata,
                    "mode": task.mode.value,
                    "scoped_search_request": scoped_query.model_dump(mode="json"),
                },
                warnings=[
                    "scoped_candidate_discovery_only",
                    "claim_gap_remains_open",
                ],
            )
        citations = [
            WorkerCitation(
                url=str(snippet.url),
                title=title_by_source_id.get(snippet.source_id, snippet.source_id),
                snippet=snippet.text,
                source_id=snippet.source_id,
                start_char=snippet.start_char,
                end_char=snippet.end_char,
                score=snippet.relevance_score,
            )
            for snippet in bundle.snippets[: task.source_policy.max_citations]
        ]
        summary_lines = [
            f"[{citation.source_id}] {citation.snippet}".strip()
            for citation in citations
            if citation.snippet.strip()
        ]
        uncertainty_notes = "; ".join(bundle.uncertainty_notes)
        if uncertainty_notes:
            summary_lines.append(f"Uncertainty: {uncertainty_notes}")
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            success=True,
            output_text="\n".join(summary_lines).strip(),
            output_data={
                "bundle_id": bundle.bundle_id,
                "query_traces": [trace.model_dump(mode="json") for trace in bundle.query_traces],
                "claim_supports": [link.model_dump(mode="json") for link in bundle.claim_supports],
                "sources": [source.model_dump(mode="json") for source in bundle.sources],
                "source_quality_signals": [
                    signal.model_dump(mode="json") for signal in bundle.source_quality_signals
                ],
                "fetch_safety_events": [
                    event.model_dump(mode="json") for event in bundle.fetch_safety_events
                ],
                "uncertainty_notes": list(bundle.uncertainty_notes),
                "partial": bundle.partial,
            },
            citations=citations,
            confidence=max(
                (support.support_score for support in bundle.claim_supports),
                default=0.0,
            ),
            section_id=task.section_id,
            vote_group_id=task.vote_group_id,
            metadata={"mode": task.mode.value, **task.metadata},
        )

    return _handler


def build_reflexion_evaluator_worker_handler(
    evaluator: RubricReflexionEvaluator | None = None,
) -> WorkerToolHandler:
    """Adapt `RubricReflexionEvaluator` to a worker tool handler."""
    active_evaluator = evaluator or RubricReflexionEvaluator()

    async def _handler(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        payload = dict(task.input_payload)
        output_data = payload.get("output_data")
        citations = payload.get("citations")
        tool_results = payload.get("tool_results")
        scorecard = active_evaluator.evaluate_candidate(
            objective=str(payload.get("objective") or task.objective),
            output_text=str(payload.get("output_text") or ""),
            output_data=output_data if isinstance(output_data, dict) else {},
            citations=citations if isinstance(citations, list) else [],
            tool_results=tool_results if isinstance(tool_results, list) else [],
            expected_output_schema=(
                payload.get("expected_output_schema")
                if isinstance(payload.get("expected_output_schema"), dict)
                else task.expected_output_schema
            ),
        )
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            success=True,
            output_text=scorecard.retry_advice,
            output_data={"scorecard": scorecard.model_dump(mode="json")},
            confidence=scorecard.overall_score,
            section_id=task.section_id,
            vote_group_id=task.vote_group_id,
            metadata={"mode": task.mode.value, **task.metadata},
        )

    return _handler


def _worker_citations(
    citations: Sequence[object],
    *,
    max_citations: int,
) -> list[WorkerCitation]:
    """Normalize the shared citation shape at the worker boundary."""
    return [
        WorkerCitation(
            url=str(citation.get("url") or ""),
            title=str(citation.get("title") or ""),
            snippet=str(citation.get("snippet") or ""),
            source_id=str(citation.get("source_id") or ""),
            start_char=_coerce_optional_int(citation.get("start_char")),
            end_char=_coerce_optional_int(citation.get("end_char")),
            score=_coerce_float(citation.get("score")),
        )
        for citation in citations[:max_citations]
        if isinstance(citation, Mapping) and str(citation.get("url") or "").strip()
    ]


def build_drafter_worker_handler(
    drafter: object,
    *,
    problem_frame: ProblemFrame,
    data_context: Mapping[str, Any] | None = None,
    prior_drafts: Sequence[DraftResult] | None = None,
) -> WorkerToolHandler:
    """Adapt a Drafter agent to a worker tool handler."""
    shared_data_context = dict(data_context or {})
    shared_prior_drafts = list(prior_drafts or [])

    async def _handler(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        hints = [
            item
            for item in [*task.constraints, *list(task.input_payload.get("hints") or [])]
            if isinstance(item, str) and item.strip()
        ]
        draft = await drafter.draft_policy(
            problem_frame,
            data_context=shared_data_context or None,
            hints=hints or None,
            prior_drafts=shared_prior_drafts or None,
        )
        citations = _worker_citations(
            draft.citations,
            max_citations=task.source_policy.max_citations,
        )
        output_data = {
            "draft": _draft_to_payload(draft),
            "claim_supports": list(draft.claim_supports),
            "grounding_notes": list(draft.grounding_notes),
        }
        vote_basis, _vote_key = _draft_semantic_vote_identity(output_data)
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            success=True,
            output_text=draft.narrative,
            # Success here means a draft was produced, not that all reviews ran.
            warnings=[
                f"draft_review_unresolved:{check.stage}:{check.reason}"
                for check in draft.unresolved_checks
            ],
            output_data=output_data,
            citations=citations,
            confidence=max(0.0, min(1.0, float(draft.confidence))),
            section_id=task.section_id,
            vote_group_id=task.vote_group_id,
            metadata={
                "mode": task.mode.value,
                **task.metadata,
                "draft_semantic_vote_version": "v1",
                "draft_semantic_vote_basis": vote_basis,
            },
        )

    return _handler


def build_critic_worker_handler(
    critic: object,
    *,
    problem_frame: ProblemFrame,
    trinity_bundle: TrinityBundle,
) -> WorkerToolHandler:
    """Adapt a Critic agent to a worker tool handler."""

    async def _handler(task: WorkerTaskEnvelope) -> WorkerTaskResult:
        critique = await critic.critique(
            trinity_bundle,
            problem_frame,
            depth=str(task.input_payload.get("depth") or "standard"),
        )
        citations = _worker_citations(
            critique.citations,
            max_citations=task.source_policy.max_citations,
        )
        summary = [
            f"Verdict: {critique.verdict}",
            f"Issues: {len(critique.issues)}",
            critique.reflexion_hint.strip(),
        ]
        return WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            success=True,
            output_text="\n".join(item for item in summary if item).strip(),
            output_data={
                "critique": _critique_to_payload(critique),
                "verdict": critique.verdict,
                "issue_count": len(critique.issues),
            },
            citations=citations,
            confidence=max(0.0, min(1.0, float(critique.overall_quality))),
            section_id=task.section_id,
            vote_group_id=task.vote_group_id,
            metadata={"mode": task.mode.value, **task.metadata},
        )

    return _handler


def build_sectioned_worker_envelopes(
    *,
    worker_name: str,
    objective: str,
    sections: Mapping[str, str],
    shared_constraints: Sequence[str] = (),
    expected_output_schema: Mapping[str, Any] | None = None,
    source_policy: WorkerSourcePolicy | None = None,
    budget_hints: WorkerBudgetHints | None = None,
    shared_input_payload: Mapping[str, Any] | None = None,
) -> list[WorkerTaskEnvelope]:
    """Create one worker envelope per independent section/facet."""
    envelopes: list[WorkerTaskEnvelope] = []
    for index, (section_id, section_objective) in enumerate(sections.items(), start=1):
        envelopes.append(
            WorkerTaskEnvelope(
                task_id=f"{worker_name}_{section_id}_{index}",
                worker_name=worker_name,
                objective=section_objective,
                constraints=list(shared_constraints),
                expected_output_schema=dict(expected_output_schema or {}),
                source_policy=source_policy or WorkerSourcePolicy(),
                budget_hints=budget_hints or WorkerBudgetHints(),
                input_payload=dict(shared_input_payload or {}),
                mode=WorkerExecutionMode.SECTIONING,
                section_id=section_id,
                metadata={"parent_objective": objective, "section_order": index},
            )
        )
    return envelopes


def _replica_id(task_id: str, index: int) -> str:
    candidate = f"{task_id}__replica_{index}"
    if len(candidate) <= _TASK_ID_MAX_LENGTH:
        return candidate
    return "replica_" + hashlib.sha256(candidate.encode("utf-8")).hexdigest()


def build_self_moa_worker_envelopes(
    base_envelope: WorkerTaskEnvelope,
    *,
    replicas: int,
    vote_group_id: str | None = None,
) -> list[WorkerTaskEnvelope]:
    """Create same-model Self-MoA replicas for one base task envelope."""
    replica_count = max(1, replicas)
    group_id = vote_group_id or base_envelope.vote_group_id or f"vote_{base_envelope.task_id}"
    return [
        base_envelope.model_copy(
            deep=True,
            update={
                "task_id": _replica_id(base_envelope.task_id, index),
                "mode": WorkerExecutionMode.SELF_MOA,
                "vote_group_id": group_id,
                "metadata": {
                    **base_envelope.metadata,
                    "self_moa_parent_task_id": base_envelope.task_id,
                    "self_moa_replica_index": index,
                    "self_moa_replicas": replica_count,
                },
            },
        )
        for index in range(replica_count)
    ]


def _search_budgets_from_hints(hints: WorkerBudgetHints) -> SearchBudgetControls:
    """Map worker budget hints to Scholar search budgets."""
    max_search_queries = 12
    max_fetch_pages = 24
    if hints.max_tokens is not None:
        max_search_queries = max(2, min(64, hints.max_tokens // 2048))
        max_fetch_pages = max(4, min(256, hints.max_tokens // 1024))
    return SearchBudgetControls(
        max_search_queries=max_search_queries,
        max_fetch_pages=max_fetch_pages,
        max_parallel_queries=3,
        max_parallel_fetches=8,
        max_depth=2,
        max_wall_time_s=hints.timeout_s or 60.0,
    )


def _coerce_worker_result(
    raw: WorkerTaskResult | Mapping[str, Any],
    task: WorkerTaskEnvelope,
) -> WorkerTaskResult:
    """Normalize raw worker payloads to `WorkerTaskResult`."""
    if isinstance(raw, WorkerTaskResult):
        result = raw
    elif isinstance(raw, Mapping):
        result = WorkerTaskResult.model_validate(dict(raw))
    else:
        result = WorkerTaskResult(
            task_id=task.task_id,
            worker_name=task.worker_name,
            success=True,
            output_text=str(raw),
            section_id=task.section_id,
            vote_group_id=task.vote_group_id,
        )

    return result.bound_to(task)


def _enforce_worker_contract(
    task: WorkerTaskEnvelope,
    result: WorkerTaskResult,
) -> WorkerTaskResult:
    """Validate worker output schema and source policy."""
    if result.success:
        schema_error = _validate_expected_output(result.output_data, task.expected_output_schema)
        if schema_error is not None:
            result.success = False
            result.error = schema_error
            result.error_type = "invalid_worker_output"

    if result.success:
        policy_error = _validate_source_policy(result.citations, task.source_policy)
        if policy_error is not None:
            result.success = False
            result.error = policy_error
            result.error_type = "source_policy_violation"

    if len(result.citations) > task.source_policy.max_citations:
        if (
            result.success
            and task.source_policy.require_citations
            and (task.source_policy.min_citations > task.source_policy.max_citations)
        ):
            result.success = False
            result.error = "minimum citations exceeds retained citation capacity"
            result.error_type = "source_policy_violation"
        result.citations = result.citations[: task.source_policy.max_citations]
        result.warnings.append(
            f"citations truncated to max_citations={task.source_policy.max_citations}"
        )
    return result


def _validate_source_policy(
    citations: Sequence[WorkerCitation],
    policy: WorkerSourcePolicy,
) -> str | None:
    """Check that worker citations satisfy source-policy constraints."""
    if policy.require_citations and len(citations) < max(1, policy.min_citations):
        return f"expected at least {max(1, policy.min_citations)} citation(s), got {len(citations)}"
    if policy.require_snippets and any(not citation.snippet.strip() for citation in citations):
        return "all citations must include non-empty snippets"

    allowed_domains = set(policy.allowed_domains)
    blocked_domains = set(policy.blocked_domains)
    for citation in citations:
        domain = citation.domain
        if blocked_domains and any(_domain_matches(domain, item) for item in blocked_domains):
            return f"blocked citation domain: {domain}"
        if allowed_domains and not any(_domain_matches(domain, item) for item in allowed_domains):
            return f"citation domain not allowed: {domain}"
    return None


def _validate_expected_output(
    output_data: Mapping[str, Any],
    expected_schema: Mapping[str, Any],
) -> str | None:
    """Validate worker `output_data` against a tiny JSON-schema subset."""
    if not expected_schema:
        return None
    try:
        schema = dict(expected_schema)
    except Exception:
        return "expected_output_schema must be a JSON object"
    if schema.get("type") == "object" and not isinstance(output_data, Mapping):
        return "output_data must be object"

    required = schema.get("required")
    if isinstance(required, list):
        missing = [key for key in required if isinstance(key, str) and key not in output_data]
        if missing:
            return f"output_data missing required keys: {', '.join(missing)}"

    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return None
    for key, nested_schema in properties.items():
        if key not in output_data or not isinstance(nested_schema, Mapping):
            continue
        nested_type = nested_schema.get("type")
        if nested_type and not _matches_schema_type(output_data[key], nested_type):
            return f"output_data.{key} must be {nested_type}"
    return None


def _matches_schema_type(value: object, expected_type: object) -> bool:
    if isinstance(expected_type, list):
        return any(_matches_schema_type(value, item) for item in expected_type)
    return {
        "object": lambda candidate: isinstance(candidate, Mapping),
        "array": lambda candidate: isinstance(candidate, list),
        "string": lambda candidate: isinstance(candidate, str),
        "integer": lambda candidate: isinstance(candidate, int) and not isinstance(candidate, bool),
        "number": lambda candidate: isinstance(candidate, int | float | Decimal)
        and not isinstance(candidate, bool),
        "boolean": lambda candidate: isinstance(candidate, bool),
        "null": lambda candidate: candidate is None,
    }.get(expected_type, lambda _candidate: True)(value)


def _domain_matches(domain: str, rule: str) -> bool:
    """Match `domain` against exact or parent-domain policy rules."""
    needle = rule.strip().lower()
    if not domain or not needle:
        return False
    return domain == needle or domain.endswith(f".{needle}")


def _draft_to_payload(draft: DraftResult) -> dict[str, Any]:
    """Project nested current observations through their typed wire serializers."""
    payload = TypeAdapter(DraftResult).dump_python(draft, mode="python")
    if not isinstance(payload, dict):
        raise TypeError("draft_worker_serializer_must_return_object")
    return payload


def _critique_to_payload(report: CritiqueReport) -> dict[str, Any]:
    return asdict(report)


def draft_from_payload(payload: Mapping[str, Any]) -> DraftResult:
    """Rehydrate ``DraftResult`` from a worker payload."""
    normalized = dict(payload)
    unexpected = set(normalized).difference(field.name for field in fields(DraftResult))
    if unexpected:
        raise TypeError(f"unexpected draft fields: {sorted(unexpected)}")
    if "created_at" in normalized:
        normalized["created_at"] = _coerce_datetime(normalized["created_at"])
    return TypeAdapter(DraftResult).validate_python(normalized)


def critique_from_payload(payload: Mapping[str, Any]) -> CritiqueReport:
    """Rehydrate ``CritiqueReport`` from a worker payload."""
    from polisyos.scientist.agent.critic import _normalized_critic_verdict, _review_score

    normalized = dict(payload)
    if "issues" in normalized and not isinstance(normalized["issues"], list):
        raise ValueError("invalid_critique_issues")
    if "created_at" in normalized:
        normalized["created_at"] = _coerce_datetime(normalized["created_at"])
    for name in ("alignment_score", "completeness_score", "overall_quality"):
        if name in normalized:
            _review_score(normalized, name)
    report = TypeAdapter(CritiqueReport).validate_python(normalized, extra="forbid")
    if not report.report_id.strip():
        raise ValueError("invalid_critique_report_id")
    if report.verdict not in {"REJECT", "NEEDS_REVISION", "APPROVE"}:
        raise ValueError("invalid_critique_verdict")
    if report.verdict == "APPROVE" and (
        "issues" not in normalized
        or "degraded_reason" in report.metadata
        or _normalized_critic_verdict(
            raw_verdict=report.metadata.get("raw_verdict", report.verdict),
            issues=report.issues,
            alignment_score=report.alignment_score,
        )
        != "APPROVE"
    ):
        raise ValueError("inconsistent_critique_approval")
    return report


def _coerce_optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return max(parsed, 0)


def _coerce_float(value: object) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, parsed)


def _coerce_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise TypeError("created_at must be a datetime or ISO-8601 string")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("created_at must be a valid ISO-8601 datetime") from exc
