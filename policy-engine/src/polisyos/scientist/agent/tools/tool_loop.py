"""Tool-use execution loop: LLM -> tool calls -> results -> LLM -> ..."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from polisyos.common.logger import get_logger
from polisyos.scientist.agent.reflexion_evaluator import (
    ReflexionScorecard,
    RubricReflexionEvaluator,
    build_reflexion_summary_text,
)
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path

from .registry import (
    ToolCallResult,
    ToolRegistry,
    _json_sha256,
    _tool_status,
    load_tool_execution_artifact,
)

if TYPE_CHECKING:
    from polisyos.scientist.orchestration.engine.convergence import ConvergenceConfig
    from polisyos.scientist.orchestration.llm.fallback_router import LLMOperationRetryBudget

    from .dependency_graph import ToolDependencyGraph

logger = get_logger(__name__)

_COMPACTION_NOTICE_MARKER = "TOOL TRANSCRIPT COMPACTION NOTICE"


@dataclass
class ToolLoopResult:
    """Final result of a tool-use loop."""

    content: str
    tool_calls_made: list[ToolCallResult] = field(default_factory=list)
    iterations: int = 0
    total_tokens: int = 0
    converged: bool = False
    convergence_reason: str = ""
    final_score: float = 0.0
    evaluation_history: list[dict[str, Any]] = field(default_factory=list)
    retrieved_memories: list[str] = field(default_factory=list)
    degraded_events: list[dict[str, Any]] = field(default_factory=list)
    stop_kind: Literal["none", "resource_limit", "heuristic_stability"] = "none"
    scientific_converged: Literal[False] = False


def project_tool_loop_result_to_research_dag(
    result: ToolLoopResult,
    *,
    run_id: str,
    workflow_id: str = "tool_loop",
) -> Any:
    """Adapter-only bridge from tool-loop results to the Phase 1.2 research DAG."""

    from polisyos.scientist.methods.research_dag.projections import (
        project_tool_loop_result_to_research_dag as _project,
    )

    return _project(result, run_id=run_id, workflow_id=workflow_id)


@dataclass
class ParsedToolCall:
    """A single tool call extracted from an LLM response."""

    id: str
    name: str
    arguments: dict[str, Any]


def _tool_call_id(value: Any) -> str:
    """Return a model-supplied string call ID, preserving missing values as invalid."""
    return value if isinstance(value, str) else ""


def _tool_call_identity_issues(calls: list[ParsedToolCall]) -> dict[int, str]:
    """Find empty and colliding model call IDs before the batch can execute."""
    issues: dict[int, str] = {}
    first_index_by_id: dict[str, int] = {}
    for index, call in enumerate(calls):
        if not call.id.strip():
            issues[index] = "empty_call_id"
            continue
        first_index = first_index_by_id.get(call.id)
        if first_index is not None:
            issues[first_index] = "duplicate_call_id"
            issues[index] = "duplicate_call_id"
            continue
        first_index_by_id[call.id] = index
    return issues


def _is_operation_bound_settled_response(response: Any) -> bool:
    """Return whether a provider response carries an exact producer binding."""
    from polisyos.core.llm import LLMSettledResponse

    return (
        isinstance(response, LLMSettledResponse)
        and response.settlement.event.operation_binding is not None
    )


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object while rejecting duplicate member names at every depth."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object member")
        result[key] = value
    return result


def _reject_nonfinite_json_constant(value: str) -> None:
    """Reject nonstandard JSON constants accepted by Python's default decoder."""
    raise ValueError(f"non-finite JSON constant: {value}")


def _has_nonfinite_number(value: Any) -> bool:
    """Find overflowed or explicit non-finite numbers anywhere in decoded JSON."""
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_has_nonfinite_number(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_nonfinite_number(item) for item in value)
    return False


def _json_values_match(left: Any, right: Any) -> bool:
    """Compare normalized JSON values without Python's bool/int equivalence."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _json_values_match(left[key], right[key]) for key in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_values_match(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    return left == right


@dataclass(frozen=True)
class ToolLoopCompactionConfig:
    """Transcript compaction policy for long-running tool loops."""

    max_messages: int = 48
    max_transcript_chars: int = 80_000
    keep_recent_tool_results: int = 6
    compacted_tool_result_chars: int = 1200
    compacted_assistant_chars: int = 800


def parse_tool_calls_from_response(
    response: Any,
    *,
    degraded_events: list[dict[str, Any]] | None = None,
    require_complete_finish_reason: bool = False,
) -> list[ParsedToolCall]:
    """Extract tool calls from an OpenAI-format gateway response.

    Managed responses are accepted only when one complete wire choice and its
    normalized tool-call view agree. Attribute-only doubles stay available on
    the unmanaged local path.
    """
    tool_calls_attr = getattr(response, "tool_calls", None)
    raw = getattr(response, "raw", None)
    choices = raw.get("choices") if isinstance(raw, dict) else None

    def reject(reason: str, message: str, call_count: int = 0) -> list[ParsedToolCall]:
        _tool_loop_degraded(
            operation="parse_tool_calls",
            reason=reason,
            exc=ValueError(message),
            degraded_events=degraded_events,
            details={"call_count": call_count},
        )
        return []

    raw_signal = False
    if isinstance(choices, list):
        raw_signal = any(
            isinstance(choice, dict)
            and (
                choice.get("finish_reason") == "tool_calls"
                or (
                    isinstance(choice.get("message"), dict)
                    and bool(choice["message"].get("tool_calls"))
                )
            )
            for choice in choices
        )
    attribute_signal = bool(tool_calls_attr)
    if not attribute_signal and not raw_signal:
        return []

    if require_complete_finish_reason:
        if not isinstance(choices, list) or len(choices) != 1:
            return reject(
                "tool_calls_choice_count_invalid",
                "managed tool calls require exactly one provider choice",
                len(tool_calls_attr) if isinstance(tool_calls_attr, list) else 0,
            )
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            return reject("tool_calls_wire_batch_invalid", "provider choice must be an object")
        finish_reason = first_choice.get("finish_reason")
        raw_message = first_choice.get("message")
        raw_tool_calls = raw_message.get("tool_calls") if isinstance(raw_message, dict) else None
        call_count = len(raw_tool_calls) if isinstance(raw_tool_calls, list) else 0
        if finish_reason != "tool_calls":
            return reject(
                "tool_calls_finish_reason_missing_or_incomplete",
                "managed automatic tool selection requires finish_reason=tool_calls",
                call_count,
            )
        if (
            not isinstance(raw_message, dict)
            or raw_message.get("role") != "assistant"
            or not isinstance(raw_tool_calls, list)
            or not raw_tool_calls
        ):
            return reject(
                "tool_calls_wire_message_invalid",
                "tool_calls completion requires an assistant message and non-empty wire batch",
                call_count,
            )
        if tool_calls_attr is not None and (
            not isinstance(tool_calls_attr, list) or len(tool_calls_attr) != len(raw_tool_calls)
        ):
            return reject(
                "tool_calls_response_view_mismatch",
                "normalized and wire tool-call batches must have the same size",
                call_count,
            )

        wire_calls: list[ParsedToolCall] = []
        for index, wire_call in enumerate(raw_tool_calls):
            if not isinstance(wire_call, dict):
                return reject(
                    "tool_calls_wire_batch_invalid",
                    "each provider tool call must be an object",
                    call_count,
                )
            function = wire_call.get("function")
            call_id = wire_call.get("id")
            name = function.get("name") if isinstance(function, dict) else None
            raw_arguments = function.get("arguments") if isinstance(function, dict) else None
            if (
                wire_call.get("type") != "function"
                or not isinstance(raw_arguments, str)
                or not isinstance(call_id, str)
                or not call_id.strip()
                or not isinstance(name, str)
                or not name.strip()
            ):
                return reject(
                    "tool_calls_wire_batch_invalid",
                    "provider function call identity and wire shape must be complete",
                    call_count,
                )
            try:
                arguments = json.loads(
                    raw_arguments,
                    object_pairs_hook=_unique_json_object,
                    parse_constant=_reject_nonfinite_json_constant,
                )
            except (json.JSONDecodeError, TypeError, ValueError):
                return reject(
                    "tool_calls_wire_arguments_invalid",
                    "provider tool-call arguments must be unambiguous finite JSON",
                    call_count,
                )
            if _has_nonfinite_number(arguments) or not isinstance(arguments, dict):
                return reject(
                    "tool_calls_wire_arguments_invalid",
                    "provider tool-call arguments must be an object of finite JSON values",
                    call_count,
                )
            normalized = ParsedToolCall(id=call_id, name=name, arguments=arguments)
            if tool_calls_attr is not None:
                observed = tool_calls_attr[index]
                if (
                    getattr(observed, "error_envelope", None) is not None
                    or _tool_call_id(getattr(observed, "id", None)) != normalized.id
                    or getattr(observed, "name", None) != normalized.name
                    or not _json_values_match(
                        getattr(observed, "arguments", None), normalized.arguments
                    )
                ):
                    return reject(
                        "tool_calls_response_view_mismatch",
                        "normalized tool calls must match the provider wire batch",
                        call_count,
                    )
            wire_calls.append(normalized)
        return wire_calls

    # Unmanaged local callers retain the historical attribute and raw parsing.
    if tool_calls_attr:
        return [
            ParsedToolCall(
                id=_tool_call_id(getattr(tc, "id", None)),
                name=getattr(tc, "name", ""),
                arguments=getattr(tc, "arguments", {}),
            )
            for tc in tool_calls_attr
        ]

    first_choice = choices[0] if isinstance(choices, list) and choices else None
    message = first_choice.get("message", {}) if isinstance(first_choice, dict) else {}
    raw_tool_calls = message.get("tool_calls", []) if isinstance(message, dict) else []
    if not isinstance(raw_tool_calls, list):
        return []

    results: list[ParsedToolCall] = []
    for tc in raw_tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function", {})
        args_str = fn.get("arguments", "{}") if isinstance(fn, dict) else "{}"
        try:
            args = json.loads(args_str) if isinstance(args_str, str) else args_str
        except (json.JSONDecodeError, TypeError) as exc:
            _tool_loop_degraded(
                operation="parse_tool_calls",
                reason="tool_arguments_parse_failed",
                exc=exc,
                degraded_events=degraded_events,
                details={
                    "tool_call_id": str(tc.get("id", "")),
                    "tool_name": str(fn.get("name", "")) if isinstance(fn, dict) else "",
                },
            )
            args = {}
        results.append(
            ParsedToolCall(
                id=_tool_call_id(tc.get("id")),
                name=fn.get("name", "") if isinstance(fn, dict) else "",
                arguments=args if isinstance(args, dict) else {},
            )
        )
    return results


# ---------------------------------------------------------------------------
# Backoff helper
# ---------------------------------------------------------------------------


def _tool_backoff_delay(consecutive_failures: int) -> float:
    """Exponential backoff with full jitter for transient tool failures."""
    base = min(1.0 * (2.0 ** (consecutive_failures - 1)), 30.0)
    return base * random.random()


def _tool_loop_degraded(
    *,
    operation: str,
    reason: str,
    exc: BaseException,
    degraded_events: list[dict[str, Any]] | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    envelope = emit_degraded_path(
        component="agent.tool_loop",
        operation=operation,
        reason=reason,
        exc=exc,
        details=details,
        log=logger,
    )
    if degraded_events is not None:
        degraded_events.append(envelope)
    return envelope


def _is_transient_tool_error(result: ToolCallResult) -> bool:
    return result.error is not None and result.error_type in {
        "timeout",
        "handler_error",
        "circuit_breaker_open",
    }


def _dependency_layers(
    parsed_calls: list[ParsedToolCall],
    tool_dependencies: ToolDependencyGraph | None,
) -> list[list[ParsedToolCall]]:
    if tool_dependencies is None:
        return [list(parsed_calls)] if parsed_calls else []

    ordered_names = tool_dependencies.execution_order([tc.name for tc in parsed_calls])
    name_to_calls: dict[str, list[ParsedToolCall]] = {}
    for tc in parsed_calls:
        name_to_calls.setdefault(tc.name, []).append(tc)

    ordered_calls: list[ParsedToolCall] = []
    for name in ordered_names:
        ordered_calls.extend(name_to_calls.get(name, []))

    requested_names = {tc.name for tc in ordered_calls}
    completed_names: set[str] = set()
    pending = list(ordered_calls)
    layers: list[list[ParsedToolCall]] = []

    while pending:
        layer: list[ParsedToolCall] = []
        remaining: list[ParsedToolCall] = []
        for tc in pending:
            dependencies = [
                dep for dep in tool_dependencies.edges.get(tc.name, []) if dep in requested_names
            ]
            if all(dep in completed_names for dep in dependencies):
                layer.append(tc)
            else:
                remaining.append(tc)
        if not layer:
            unresolved = ", ".join(tc.name for tc in remaining)
            raise ValueError(f"cyclic tool dependencies detected: {unresolved}")
        layers.append(layer)
        completed_names.update(tc.name for tc in layer)
        pending = remaining

    return layers


def _dependencies_satisfied(
    tool_name: str,
    *,
    completed_tools: set[str],
    requested_tools: set[str],
    tool_dependencies: ToolDependencyGraph | None,
) -> bool:
    if tool_dependencies is None:
        return True
    for dep in tool_dependencies.edges.get(tool_name, []):
        if dep in requested_tools and dep not in completed_tools:
            return False
    return True


def _readback_tool_execution_result(
    result: ToolCallResult,
    *,
    result_store: Any | None,
    run_id: str | None,
    call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> ToolCallResult:
    """Reconcile a persisted execution or refusal before its result is consumed."""
    if result_store is None or result.call_ref is None:
        return result
    try:
        artifact = load_tool_execution_artifact(result_store, result.call_ref)
        expected_status = _tool_status(result)
        if (
            artifact.run_id != run_id
            or artifact.call_id != call_id
            or artifact.tool_name != tool_name
            or artifact.definition_sha256 != result.definition_sha256
            or artifact.arguments_sha256 != _json_sha256(arguments)
        ):
            raise ValueError("tool_execution_readback_identity_mismatch")
        if result.error is None:
            if (
                result.output_ref != result.call_ref
                or artifact.status != expected_status
                or artifact.result_sha256 != result.result_sha256
            ):
                raise ValueError("tool_execution_output_ref_mismatch")
            return result.model_copy(update={"result": artifact.result})
        if (
            result.output_ref is not None
            or artifact.status != expected_status
            or artifact.error_type != result.error_type
            or artifact.result is not None
        ):
            raise ValueError("tool_execution_refusal_readback_mismatch")
    except Exception as exc:
        return result.model_copy(
            update={
                "error": "Tool execution artifact could not be verified.",
                "error_type": "artifact_readback_failed",
                "error_details": {"exception_type": type(exc).__name__},
                "result": None,
                "result_status": "unavailable",
                "output_ref": None,
            }
        )
    return result


async def _execute_tool_call(
    *,
    tool_registry: ToolRegistry,
    tool_call: ParsedToolCall,
    ready_at_by_tool: dict[str, float],
    result_store: Any | None,
    run_id: str | None,
    execution_id: str,
    expected_definition_sha256: str,
) -> ToolCallResult:
    ready_at = ready_at_by_tool.get(tool_call.name)
    if ready_at is not None:
        delay = ready_at - asyncio.get_running_loop().time()
        if delay > 0:
            await asyncio.sleep(delay)
    result = await tool_registry.aexecute(
        tool_call.name,
        tool_call.arguments,
        result_store=result_store,
        run_id=run_id,
        call_id=execution_id,
        expected_definition_sha256=expected_definition_sha256,
    )
    return _readback_tool_execution_result(
        result,
        result_store=result_store,
        run_id=run_id,
        call_id=execution_id,
        tool_name=tool_call.name,
        arguments=tool_call.arguments,
    )


def _build_initial_messages(system: str, user: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user})
    return messages


def _append_assistant_tool_call_message(
    *,
    messages: list[dict[str, Any]],
    content: str,
    parsed_calls: list[ParsedToolCall],
) -> None:
    messages.append(
        {
            "role": "assistant",
            "content": content or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, default=str),
                    },
                }
                for tc in parsed_calls
            ],
        }
    )


def _tool_error_payload(result: ToolCallResult) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": result.error}
    if result.error_type:
        payload["error_type"] = result.error_type
    if result.error_details is not None:
        payload["error_details"] = result.error_details
    return payload


def _score_loop_progress(
    *,
    content: str,
    tool_calls: list[ToolCallResult],
    reflexion_evaluator: RubricReflexionEvaluator | None,
    objective: str,
    previous_scorecard: ReflexionScorecard | None,
) -> tuple[float, ReflexionScorecard | None, bool, str]:
    """Score one loop state using rubric/evidence signals."""
    if reflexion_evaluator is None:
        success_count = sum(
            1 for item in tool_calls if item.error is None and item.result_status != "empty"
        )
        tool_success_ratio = success_count / max(len(tool_calls), 1)
        content_score = min(1.0, len((content or "").strip()) / 240.0)
        evidence_count = len(_extract_citations_from_tool_calls(tool_calls))
        evidence_score = min(1.0, evidence_count / 3.0)
        score = 0.45 * tool_success_ratio + 0.35 * content_score + 0.20 * evidence_score
        return score, None, False, ""

    scorecard = reflexion_evaluator.evaluate_candidate(
        objective=objective,
        output_text=content or "",
        output_data={},
        citations=_extract_citations_from_tool_calls(tool_calls),
        tool_results=tool_calls,
    )
    should_stop, reason = reflexion_evaluator.should_stop(scorecard, previous_scorecard)
    return scorecard.overall_score, scorecard, should_stop, reason


def _feedback_message_from_scorecard(scorecard: ReflexionScorecard) -> str:
    feedback = scorecard.retry_advice.strip()
    if not feedback:
        feedback = (
            "Revise the answer with stronger task coverage, source grounding, "
            "and schema correctness."
        )
    return (
        "REFLEXION EVALUATOR FEEDBACK\n"
        f"Overall score: {scorecard.overall_score:.3f}\n"
        f"Blocking issues: {', '.join(scorecard.blocking_issues) or 'none'}\n"
        f"Retry instruction: {feedback}"
    )


def _extract_citations_from_tool_calls(
    tool_calls: list[ToolCallResult],
) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    for item in tool_calls:
        if item.error is not None:
            continue
        citations.extend(_extract_citations_from_value(item.result))
    return citations


def _extract_citations_from_value(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        citations: list[dict[str, Any]] = []
        if "citations" in value and isinstance(value["citations"], list):
            for item in value["citations"]:
                if isinstance(item, dict):
                    citations.append(dict(item))
        if "snippets" in value and isinstance(value["snippets"], list):
            for item in value["snippets"]:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "")
                text = str(item.get("snippet") or item.get("text") or "")
                if url and text:
                    citations.append(
                        {
                            "url": url,
                            "snippet": text,
                            "source_id": str(item.get("source_id") or item.get("snippet_id") or ""),
                        }
                    )
        for nested in value.values():
            if isinstance(nested, (dict, list, tuple)):
                citations.extend(_extract_citations_from_value(nested))
        return citations
    if isinstance(value, (list, tuple)):
        citations = []
        for item in value:
            citations.extend(_extract_citations_from_value(item))
        return citations
    return []


async def run_tool_loop(
    *,
    client: Any,
    system: str,
    user: str,
    tool_registry: ToolRegistry,
    max_iterations: int = 10,
    budget_enforcer: Any | None = None,
    operation_retry_budget: LLMOperationRetryBudget | None = None,
    require_complete_tool_call_response: bool = False,
    audit_log: Any | None = None,
    convergence_config: ConvergenceConfig | None = None,
    persistent_memory: Any | None = None,
    tool_dependencies: ToolDependencyGraph | None = None,
    reflexion_evaluator: RubricReflexionEvaluator | None = None,
    compaction_config: ToolLoopCompactionConfig | None = None,
    tool_discovery_threshold: int = 24,
    tool_discovery_max_tools: int = 12,
    run_id: str | None = None,
    result_store: Any | None = None,
) -> ToolLoopResult:
    """Run an agentic tool-use loop.

    1. Call the LLM with tool definitions.
    2. If the response contains tool calls, execute them.
    3. Inject tool results back as ``role="tool"`` messages.
    4. Repeat until no tool calls or ``max_iterations`` reached.

    Enhancements over the basic loop:

    * **Adaptive max iterations** — when *budget_enforcer* is provided, the
      effective ceiling is reduced as the budget is consumed.
    * **Operation retry budget** — when provided, all model turns share one
      physical-send ceiling and monotonic deadline.
    * **Exponential backoff** — transient per-tool failures trigger increasing
      delays before the next attempt.
    * **Tool dependency ordering** — when *tool_dependencies* is provided,
      tool calls within an iteration are sorted topologically.
    """
    from polisyos.scientist.orchestration.engine.convergence import ConvergenceDetector

    if (result_store is None) != (run_id is None):
        raise ValueError("tool result persistence requires both result_store and run_id")

    registry_size = len(tool_registry.list_definitions())
    if registry_size > max(0, int(tool_discovery_threshold)):
        selected_definitions = tool_registry.select_definitions(
            query_text=user,
            max_tools=max(1, int(tool_discovery_max_tools)),
        )
    else:
        selected_definitions = tool_registry.select_definitions()
    tools = [definition.to_openai_tool() for definition in selected_definitions]
    selected_tool_fingerprints = {
        definition.name: ToolRegistry.fingerprint_definition(definition)
        for definition in selected_definitions
    }
    messages: list[dict[str, Any]] = []
    all_tool_calls: list[ToolCallResult] = []
    total_tokens = 0
    content = ""
    previous_scorecard: ReflexionScorecard | None = None
    evaluation_history: list[dict[str, Any]] = []
    retrieved_memories: list[str] = []
    degraded_events: list[dict[str, Any]] = []

    detector: ConvergenceDetector | None = None
    if convergence_config is not None:
        detector = ConvergenceDetector(convergence_config)

    # Per-tool consecutive failure tracking (for backoff)
    tool_failures: dict[str, int] = {}
    tool_retry_ready_at: dict[str, float] = {}
    completed_iterations = 0
    remaining_budget_fn = getattr(budget_enforcer, "remaining_budget", None)
    initial_remaining_budget: float | None = None
    if callable(remaining_budget_fn):
        try:
            raw_remaining = remaining_budget_fn()
            if asyncio.iscoroutine(raw_remaining):
                raw_remaining = await raw_remaining
        except Exception as exc:
            _tool_loop_degraded(
                operation="remaining_budget",
                reason="initial_budget_probe_failed",
                exc=exc,
                degraded_events=degraded_events,
            )
            raw_remaining = None
        if raw_remaining is not None:
            try:
                initial_remaining_budget = float(raw_remaining)
            except (TypeError, ValueError):
                initial_remaining_budget = None

    # Inject prior knowledge from persistent memory
    if persistent_memory is not None:
        try:
            from polisyos.scientist.agent.persistent_memory import MemoryQuery

            if hasattr(persistent_memory, "recall_reflexion_memories"):
                prior_entries = persistent_memory.recall_reflexion_memories(
                    problem_statement=user,
                    max_results=10,
                )
            else:
                prior_entries = persistent_memory.query(
                    MemoryQuery(query_text=user[:500], max_results=10),
                )
            if prior_entries:
                memory_block = persistent_memory.format_for_prompt(prior_entries)
                system = f"{system}\n\n{memory_block}"
                retrieved_memories = [entry.content for entry in prior_entries]
        except Exception as exc:
            _tool_loop_degraded(
                operation="persistent_memory_recall",
                reason="memory_injection_failed",
                exc=exc,
                degraded_events=degraded_events,
                details={"query_chars": len(user)},
            )

    messages = _build_initial_messages(system, user)

    for iteration in range(max_iterations):
        # Adaptive max iterations: shrink ceiling based on budget usage
        if iteration > 0 and initial_remaining_budget is not None and callable(remaining_budget_fn):
            try:
                remaining_value = remaining_budget_fn()
                if asyncio.iscoroutine(remaining_value):
                    remaining_value = await remaining_value
            except Exception as exc:
                _tool_loop_degraded(
                    operation="remaining_budget",
                    reason="adaptive_budget_probe_failed",
                    exc=exc,
                    degraded_events=degraded_events,
                    details={"iteration": iteration + 1},
                )
                remaining_value = None
            if remaining_value is not None:
                try:
                    current_remaining_budget = max(0.0, float(remaining_value))
                except (TypeError, ValueError):
                    current_remaining_budget = None
                if current_remaining_budget is not None:
                    consumed_budget = max(
                        0.0,
                        initial_remaining_budget - current_remaining_budget,
                    )
                    if consumed_budget > 0:
                        avg_budget_per_iter = consumed_budget / iteration
                        if current_remaining_budget < avg_budget_per_iter:
                            logger.debug(
                                "Adaptive iteration cap reached remaining_budget={:.6f} "
                                "avg_budget_per_iter={:.6f}",
                                current_remaining_budget,
                                avg_budget_per_iter,
                            )
                            break

        # Build generate kwargs
        generate_kwargs: dict[str, Any] = {
            "messages": copy.deepcopy(messages),
            "tools": tools,
        }

        # Call LLM (through budget enforcer if provided)
        if operation_retry_budget is None:
            if budget_enforcer is not None:
                response = await budget_enforcer.generate(**generate_kwargs)
            else:
                response = await client.generate(**generate_kwargs)
        else:
            # Rebind the same logical-operation budget around each freshly
            # prepared request. The router owns the new body and physical ID.
            with operation_retry_budget.scope():
                if budget_enforcer is not None:
                    response = await budget_enforcer.generate(**generate_kwargs)
                else:
                    response = await client.generate(**generate_kwargs)

        # Track tokens
        usage = getattr(response, "usage", None)
        if usage:
            total_tokens += getattr(usage, "total_tokens", 0)

        # Operation-bound settlement is the public signal that this response
        # belongs to a managed producer route. The automatic loop does not send
        # tool_choice, so such responses need the provider's complete batch marker.
        require_complete_finish_reason = (
            require_complete_tool_call_response or _is_operation_bound_settled_response(response)
        )

        # Parse tool calls
        parser_failure_count = len(degraded_events)
        parsed_calls = parse_tool_calls_from_response(
            response,
            degraded_events=degraded_events,
            require_complete_finish_reason=require_complete_finish_reason,
        )
        content = getattr(response, "content", "") or ""
        if require_complete_finish_reason and len(degraded_events) > parser_failure_count:
            return ToolLoopResult(
                content="",
                tool_calls_made=all_tool_calls,
                iterations=iteration + 1,
                total_tokens=total_tokens,
                convergence_reason="incomplete_tool_call_response",
                retrieved_memories=retrieved_memories,
                degraded_events=degraded_events,
            )

        if not parsed_calls:
            score, scorecard, should_stop, stop_reason = _score_loop_progress(
                content=content,
                tool_calls=all_tool_calls,
                reflexion_evaluator=reflexion_evaluator,
                objective=user,
                previous_scorecard=previous_scorecard,
            )
            if scorecard is not None:
                evaluation_history.append(scorecard.model_dump(mode="json"))
                if persistent_memory is not None and not scorecard.passed:
                    try:
                        persistent_memory.store_reflexion_memory(
                            problem_statement=user,
                            reflection=build_reflexion_summary_text(
                                objective=user,
                                scorecard=scorecard,
                                failure_summary="low-scoring no-tool-call answer",
                                remediation=scorecard.retry_advice,
                            ),
                            trajectory_summary=(
                                f"iteration={iteration + 1}; "
                                f"score={scorecard.overall_score:.3f}; "
                                f"content={content[:500]}"
                            ),
                            source_run_id="tool_loop",
                            source_node_alias="tool_loop",
                            tool_error_patterns=scorecard.tool_error_patterns,
                            confidence=max(0.1, min(1.0, scorecard.overall_score)),
                        )
                    except Exception as exc:
                        _tool_loop_degraded(
                            operation="persistent_memory_store",
                            reason="reflexion_memory_store_failed",
                            exc=exc,
                            degraded_events=degraded_events,
                            details={"iteration": iteration + 1},
                        )
                if (
                    reflexion_evaluator is not None
                    and not should_stop
                    and iteration + 1 < max_iterations
                ):
                    messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": _feedback_message_from_scorecard(scorecard),
                        }
                    )
                    previous_scorecard = scorecard
                    continue
                previous_scorecard = scorecard

            # No tool calls and stop policy allows exit.
            completed_iterations = iteration + 1
            return ToolLoopResult(
                content=content,
                tool_calls_made=all_tool_calls,
                iterations=completed_iterations,
                total_tokens=total_tokens,
                converged=should_stop,
                convergence_reason=stop_reason,
                final_score=score,
                evaluation_history=evaluation_history,
                retrieved_memories=retrieved_memories,
                degraded_events=degraded_events,
            )

        identity_issues = _tool_call_identity_issues(parsed_calls)
        if identity_issues:
            for call_index, tc in enumerate(parsed_calls):
                call_id = f"{iteration + 1}:invalid-tool-call-{call_index + 1}"
                refusal = tool_registry.record_refusal(
                    tc.name,
                    tc.arguments,
                    error_type="invalid_call_identity",
                    result_store=result_store,
                    run_id=run_id,
                    call_id=call_id,
                )
                refusal = _readback_tool_execution_result(
                    refusal,
                    result_store=result_store,
                    run_id=run_id,
                    call_id=call_id,
                    tool_name=tc.name,
                    arguments=tc.arguments,
                )
                all_tool_calls.append(
                    refusal.model_copy(
                        update={
                            "error_details": {
                                "batch_rejected": True,
                                "call_index": call_index,
                                "identity_issue": identity_issues.get(
                                    call_index, "sibling_invalid_call_identity"
                                ),
                            }
                        }
                    )
                )
            return ToolLoopResult(
                content=content,
                tool_calls_made=all_tool_calls,
                iterations=iteration + 1,
                total_tokens=total_tokens,
                retrieved_memories=retrieved_memories,
                degraded_events=degraded_events,
            )

        _append_assistant_tool_call_message(
            messages=messages,
            content=content,
            parsed_calls=parsed_calls,
        )

        # Execute tool calls
        completed_tools: set[str] = set()
        requested_tools = {tc.name for tc in parsed_calls}
        for layer in _dependency_layers(parsed_calls, tool_dependencies):
            immediate_results: dict[str, ToolCallResult] = {}
            executable_calls: list[ParsedToolCall] = []
            for tc in layer:
                if tc.name not in selected_tool_fingerprints:
                    immediate_results[tc.id] = tool_registry.record_refusal(
                        tc.name,
                        tc.arguments,
                        error_type=(
                            "tool_not_admitted"
                            if tool_registry.definition_fingerprint(tc.name) is not None
                            else "unknown_tool"
                        ),
                        result_store=result_store,
                        run_id=run_id,
                        call_id=f"{iteration + 1}:{tc.id}",
                    )
                    continue
                if not _dependencies_satisfied(
                    tc.name,
                    completed_tools=completed_tools,
                    requested_tools=requested_tools,
                    tool_dependencies=tool_dependencies,
                ):
                    immediate_results[tc.id] = tool_registry.record_refusal(
                        tc.name,
                        tc.arguments,
                        error_type="unmet_dependency",
                        result_store=result_store,
                        run_id=run_id,
                        call_id=f"{iteration + 1}:{tc.id}",
                    )
                    continue

                if audit_log:
                    audit_log.append(
                        run_id="",
                        actor="tool_loop",
                        action="TOOL_INVOKED",
                        metadata={"tool": tc.name, "arguments": tc.arguments},
                    )
                executable_calls.append(tc)

            executed_results = (
                await asyncio.gather(
                    *[
                        _execute_tool_call(
                            tool_registry=tool_registry,
                            tool_call=tc,
                            ready_at_by_tool=tool_retry_ready_at,
                            result_store=result_store,
                            run_id=run_id,
                            execution_id=f"{iteration + 1}:{tc.id}",
                            expected_definition_sha256=selected_tool_fingerprints[tc.name],
                        )
                        for tc in executable_calls
                    ],
                    return_exceptions=True,
                )
                if executable_calls
                else []
            )
            executed_by_id = {
                tc.id: (
                    result
                    if isinstance(result, ToolCallResult)
                    else tool_registry.record_refusal(
                        tc.name,
                        tc.arguments,
                        error_type="task_exception",
                        result_store=result_store,
                        run_id=run_id,
                        call_id=f"{iteration + 1}:{tc.id}",
                    )
                )
                for tc, result in zip(executable_calls, executed_results, strict=True)
            }

            for tc in layer:
                result = immediate_results.get(tc.id)
                if result is not None:
                    result = _readback_tool_execution_result(
                        result,
                        result_store=result_store,
                        run_id=run_id,
                        call_id=f"{iteration + 1}:{tc.id}",
                        tool_name=tc.name,
                        arguments=tc.arguments,
                    )
                else:
                    result = executed_by_id.get(tc.id)
                if result is None:
                    result = tool_registry.record_refusal(
                        tc.name,
                        tc.arguments,
                        error_type="missing_result",
                        result_store=result_store,
                        run_id=run_id,
                        call_id=f"{iteration + 1}:{tc.id}",
                    )
                    result = _readback_tool_execution_result(
                        result,
                        result_store=result_store,
                        run_id=run_id,
                        call_id=f"{iteration + 1}:{tc.id}",
                        tool_name=tc.name,
                        arguments=tc.arguments,
                    )
                all_tool_calls.append(result)

                if result.error is None and result.result_status != "empty":
                    tool_failures.pop(tc.name, None)
                    tool_retry_ready_at.pop(tc.name, None)
                    completed_tools.add(tc.name)
                elif _is_transient_tool_error(result):
                    fail_count = tool_failures.get(tc.name, 0) + 1
                    tool_failures[tc.name] = fail_count
                    if fail_count < 3:
                        tool_retry_ready_at[tc.name] = (
                            asyncio.get_running_loop().time() + _tool_backoff_delay(fail_count)
                        )
                else:
                    tool_failures.pop(tc.name, None)
                    tool_retry_ready_at.pop(tc.name, None)

                if audit_log:
                    action = (
                        "TOOL_FAILED"
                        if result.error is not None
                        else "TOOL_OUTPUT_EMPTY"
                        if result.result_status == "empty"
                        else "TOOL_COMPLETED"
                    )
                    audit_log.append(
                        run_id="",
                        actor="tool_loop",
                        action=action,
                        metadata={
                            "tool": tc.name,
                            "duration_ms": result.duration_ms,
                            "error": result.error,
                            "tool_call_ref": (
                                result.call_ref.model_dump(mode="json")
                                if result.call_ref is not None
                                else None
                            ),
                            "tool_output_ref": (
                                result.output_ref.model_dump(mode="json")
                                if result.output_ref is not None
                                else None
                            ),
                            "result_status": result.result_status,
                            "persistence_status": result.persistence_status,
                        },
                    )

                if result.error is not None:
                    message_payload = _tool_error_payload(result)
                elif result.result_status == "empty":
                    message_payload = {
                        "result_status": "empty",
                        "limitation": "The registered tool completed without returning content.",
                        "result": result.result,
                    }
                else:
                    message_payload = result.result
                result_content = json.dumps(message_payload, default=str)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_content,
                    }
                )

        completed_iterations = iteration + 1

        # Convergence check over score/evidence signals rather than raw tool-call count.
        if detector is not None:
            score, scorecard, should_stop, stop_reason = _score_loop_progress(
                content=content,
                tool_calls=all_tool_calls,
                reflexion_evaluator=reflexion_evaluator,
                objective=user,
                previous_scorecard=previous_scorecard,
            )
            if scorecard is not None:
                evaluation_history.append(scorecard.model_dump(mode="json"))
                previous_scorecard = scorecard
            conv_state = detector.check(score)
            if conv_state.should_stop:
                return ToolLoopResult(
                    content=content,
                    tool_calls_made=all_tool_calls,
                    iterations=completed_iterations,
                    total_tokens=total_tokens,
                    converged=conv_state.stop_kind == "heuristic_stability",
                    convergence_reason=(
                        conv_state.reason
                        if conv_state.stop_kind == "resource_limit"
                        else stop_reason or conv_state.reason
                    ),
                    stop_kind=conv_state.stop_kind,
                    scientific_converged=False,
                    final_score=score,
                    evaluation_history=evaluation_history,
                    retrieved_memories=retrieved_memories,
                    degraded_events=degraded_events,
                )
            if should_stop:
                return ToolLoopResult(
                    content=content,
                    tool_calls_made=all_tool_calls,
                    iterations=completed_iterations,
                    total_tokens=total_tokens,
                    converged=True,
                    convergence_reason=stop_reason,
                    final_score=score,
                    evaluation_history=evaluation_history,
                    retrieved_memories=retrieved_memories,
                    degraded_events=degraded_events,
                )
        elif reflexion_evaluator is not None:
            score, scorecard, should_stop, stop_reason = _score_loop_progress(
                content=content,
                tool_calls=all_tool_calls,
                reflexion_evaluator=reflexion_evaluator,
                objective=user,
                previous_scorecard=previous_scorecard,
            )
            if scorecard is not None:
                evaluation_history.append(scorecard.model_dump(mode="json"))
                previous_scorecard = scorecard
            if should_stop:
                return ToolLoopResult(
                    content=content,
                    tool_calls_made=all_tool_calls,
                    iterations=completed_iterations,
                    total_tokens=total_tokens,
                    converged=True,
                    convergence_reason=stop_reason,
                    final_score=score,
                    evaluation_history=evaluation_history,
                    retrieved_memories=retrieved_memories,
                    degraded_events=degraded_events,
                )

        if compaction_config is not None:
            _compact_tool_transcript(messages, compaction_config)

    # Max iterations reached
    return ToolLoopResult(
        content=content,
        tool_calls_made=all_tool_calls,
        iterations=completed_iterations,
        total_tokens=total_tokens,
        final_score=(previous_scorecard.overall_score if previous_scorecard is not None else 0.0),
        evaluation_history=evaluation_history,
        retrieved_memories=retrieved_memories,
        degraded_events=degraded_events,
    )


def _compact_tool_transcript(
    messages: list[dict[str, Any]],
    config: ToolLoopCompactionConfig,
) -> None:
    """Compact old assistant/tool messages in-place while preserving transcript shape."""
    if len(messages) <= 2:
        return
    total_chars = _transcript_chars(messages)
    if len(messages) <= config.max_messages and total_chars <= config.max_transcript_chars:
        return

    tool_indexes = [
        index for index, message in enumerate(messages) if message.get("role") == "tool"
    ]
    preserved_tool_indexes = set(tool_indexes[-config.keep_recent_tool_results :])
    compacted_rounds = 0
    scan_start = _compaction_prefix_length(messages)
    dropped_messages = 0

    for index, message in enumerate(messages[scan_start:], start=scan_start):
        role = message.get("role")
        if role == "tool" and index not in preserved_tool_indexes:
            raw_content = str(message.get("content") or "")
            if '"compacted_tool_result": true' not in raw_content:
                message["content"] = json.dumps(
                    {
                        "compacted_tool_result": True,
                        "original_chars": len(raw_content),
                        "preview": _truncate_text(
                            raw_content,
                            config.compacted_tool_result_chars,
                        ),
                    },
                    ensure_ascii=True,
                )
                compacted_rounds += 1
        elif role == "assistant" and "tool_calls" not in message:
            message["content"] = _truncate_text(
                str(message.get("content") or ""),
                config.compacted_assistant_chars,
            )

    summary_index = _compaction_summary_index(messages)
    summary_exists = (
        summary_index < len(messages)
        and messages[summary_index].get("role") == "system"
        and _COMPACTION_NOTICE_MARKER in str(messages[summary_index].get("content") or "")
    )

    reserve_summary_slots = 0 if summary_exists else 1
    if len(messages) + reserve_summary_slots > config.max_messages:
        tail_budget = max(
            2,
            config.max_messages - scan_start - reserve_summary_slots,
        )
        drop_until = max(scan_start, len(messages) - tail_budget)
        while drop_until < len(messages) and messages[drop_until].get("role") == "tool":
            drop_until += 1
        if drop_until > scan_start:
            dropped_messages = drop_until - scan_start
            del messages[scan_start:drop_until]

    if compacted_rounds <= 0 and dropped_messages <= 0:
        return
    summary_parts = [
        _COMPACTION_NOTICE_MARKER,
        (f"Older tool outputs were compacted in-place across {compacted_rounds} tool message(s)."),
    ]
    if dropped_messages > 0:
        summary_parts.append(
            f"Dropped {dropped_messages} stale transcript message(s) beyond the tail window."
        )
    summary_parts.append("Recent tool outputs and all retained tool_call IDs were kept.")
    summary = {
        "role": "system",
        "content": "\n".join(summary_parts),
    }
    if (
        len(messages) > summary_index
        and messages[summary_index].get("role") == "system"
        and _COMPACTION_NOTICE_MARKER in str(messages[summary_index].get("content") or "")
    ):
        messages[summary_index] = summary
    else:
        messages.insert(summary_index, summary)


def _transcript_chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        total += len(str(message.get("content") or ""))
        for tc in message.get("tool_calls") or []:
            if isinstance(tc, dict):
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                total += len(str(fn.get("arguments") or ""))
                total += len(str(fn.get("name") or ""))
    return total


def _truncate_text(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    if max_chars <= 3:
        return value[:max_chars]
    return value[: max_chars - 3] + "..."


def _compaction_prefix_length(messages: list[dict[str, Any]]) -> int:
    """Return the protected prompt/notice prefix length."""
    index = 0
    if (
        index < len(messages)
        and messages[index].get("role") == "system"
        and _COMPACTION_NOTICE_MARKER not in str(messages[index].get("content") or "")
    ):
        index += 1
    if (
        index < len(messages)
        and messages[index].get("role") == "system"
        and _COMPACTION_NOTICE_MARKER in str(messages[index].get("content") or "")
    ):
        index += 1
    if index < len(messages) and messages[index].get("role") == "user":
        index += 1
    return max(1, index)


def _compaction_summary_index(messages: list[dict[str, Any]]) -> int:
    """Return the insertion/replacement index for the compaction notice."""
    if (
        messages
        and messages[0].get("role") == "system"
        and _COMPACTION_NOTICE_MARKER in str(messages[0].get("content") or "")
    ):
        return 0
    if messages and messages[0].get("role") == "system":
        return 1
    return 0
