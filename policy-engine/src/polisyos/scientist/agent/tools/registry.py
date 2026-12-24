"""Tool registry: register, look up, and execute tools."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.logger import get_logger
from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
)
from polisyos.core.canon import CanonSpec

from .schema import ToolDefinition

if TYPE_CHECKING:
    from .tool_circuit_breaker import ToolCircuitBreakerRegistry

logger = get_logger(__name__)


class ToolCallResult(BaseModel):
    """Result of a single tool invocation."""

    model_config = ConfigDict(extra="forbid")

    tool_name: str
    arguments: dict[str, Any]
    result: Any = None
    error: str | None = None
    error_type: str | None = None
    error_details: dict[str, Any] | None = None
    duration_ms: int = 0
    call_id: str | None = None
    call_ref: ArtifactRef | None = None
    output_ref: ArtifactRef | None = None
    definition_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    result_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    result_status: Literal["available", "empty", "unavailable", "not_established"] = (
        "not_established"
    )
    persistence_status: Literal["persisted", "failed", "not_configured"] = "not_configured"


class ToolExecutionArtifact(BaseModel):
    """Persisted, content-bound result or refusal for one registered tool call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.scientist.tool_execution.v1"] = (
        "polisyos.scientist.tool_execution.v1"
    )
    run_id: str = Field(min_length=1)
    call_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    definition_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    arguments_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["completed", "empty", "blocked", "failed"]
    result: Any = None
    result_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    error_type: str | None = None
    duration_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_result_binding(self) -> ToolExecutionArtifact:
        if self.status in {"completed", "empty"}:
            if self.error_type is not None or self.result_sha256 is None:
                raise ValueError("successful tool execution requires a result digest")
            if _json_sha256(self.result) != self.result_sha256:
                raise ValueError("tool result digest mismatch")
            if _is_empty_tool_result(self.result) != (self.status == "empty"):
                raise ValueError("tool empty-result status mismatch")
        elif (
            self.result is not None
            or self.error_type is None
            or self.result_sha256 is not None
        ):
            raise ValueError("failed tool execution requires no result and only an error type")
        return self


def load_tool_execution_artifact(store: Any, ref: ArtifactRef) -> ToolExecutionArtifact:
    """Load and validate the persisted result of one tool invocation."""
    from polisyos.core.artifacts import load_core_json_artifact

    return ToolExecutionArtifact.model_validate(load_core_json_artifact(store, ref))


def _json_sha256(value: Any) -> str:
    raw = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_empty_tool_result(value: Any) -> bool:
    return (
        value is None
        or (isinstance(value, str) and not value.strip())
        or (isinstance(value, (dict, list, tuple)) and not value)
    )


def _tool_status(result: ToolCallResult) -> Literal["completed", "empty", "blocked", "failed"]:
    if result.error is not None:
        if result.error_type in {
            "unknown_tool",
            "invalid_arguments",
            "circuit_breaker_open",
            "unmet_dependency",
            "tool_not_admitted",
            "invalid_call_identity",
        }:
            return "blocked"
        return "failed"
    return "empty" if _is_empty_tool_result(result.result) else "completed"


def _tool_definition_sha256(definition: ToolDefinition) -> str:
    return _json_sha256(definition.model_dump(mode="json"))


def _record_tool_execution(
    result: ToolCallResult,
    *,
    definition: ToolDefinition | None,
    store: Any | None,
    run_id: str | None,
    call_id: str | None,
) -> ToolCallResult:
    status = _tool_status(result)
    result_digest = _json_sha256(result.result) if result.error is None else None
    updated = result.model_copy(
        update={
            "call_id": call_id,
            "result": result.result if result.error is None else None,
            "definition_sha256": (
                _tool_definition_sha256(definition) if definition is not None else None
            ),
            "result_status": ("empty" if status == "empty" else "available")
            if result.error is None
            else "unavailable",
            "result_sha256": result_digest,
            "persistence_status": "not_configured",
        }
    )
    if store is None:
        return updated
    if not run_id or not call_id:
        return updated.model_copy(
            update={
                "error": "Persisted tool execution requires run and call identities.",
                "error_type": "artifact_identity_missing",
                "error_details": {"original_error_type": result.error_type},
                "result": None,
                "result_sha256": None,
                "result_status": "unavailable",
                "persistence_status": "failed",
            }
        )
    definition_digest = _tool_definition_sha256(definition) if definition is not None else None
    try:
        artifact = ToolExecutionArtifact(
            run_id=run_id,
            call_id=call_id,
            tool_name=result.tool_name,
            definition_sha256=definition_digest,
            arguments_sha256=_json_sha256(result.arguments),
            status=status,
            result=result.result if result.error is None else None,
            result_sha256=result_digest,
            error_type=result.error_type,
            duration_ms=result.duration_ms,
        )
        ref = store.put_json(
            artifact,
            PutOptions(
                kind="scientist.tool_execution",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.agent.tools.ToolExecutionArtifact",
                    version="1",
                ),
                producer=ProducerInfo(
                    component="polisyos.scientist.agent.tools.registry",
                    version="1",
                ),
                governance=ArtifactGovernanceInfo(classification="internal"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    except Exception as exc:
        return updated.model_copy(
            update={
                "error": "Tool execution could not be persisted.",
                "error_type": "artifact_persistence_failed",
                "error_details": {"exception_type": type(exc).__name__},
                "result": None,
                "result_sha256": None,
                "result_status": "unavailable",
                "persistence_status": "failed",
            }
        )
    return updated.model_copy(
        update={
            "call_ref": ref,
            "output_ref": ref if result.error is None else None,
            "persistence_status": "persisted",
        }
    )


@dataclass(frozen=True, slots=True)
class _ToolValidationIssue:
    path: str
    message: str
    expected: Any = None
    actual: Any = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": self.path,
            "message": self.message,
        }
        if self.expected is not None:
            payload["expected"] = self.expected
        if self.actual is not None:
            payload["actual"] = self.actual
        return payload


class ToolRegistry:
    """Registry mapping tool names to definitions and handlers.

    Thread-safe for reads; registration should happen at startup.
    """

    def __init__(
        self,
        circuit_breakers: ToolCircuitBreakerRegistry | None = None,
    ) -> None:
        self._tools: dict[str, tuple[ToolDefinition, Callable[..., Any]]] = {}
        self._circuit_breakers = circuit_breakers

    def register(self, definition: ToolDefinition, handler: Callable[..., Any]) -> None:
        """Register a tool definition with its handler function."""
        self._tools[definition.name] = (definition.model_copy(deep=True), handler)

    def get(self, name: str) -> tuple[ToolDefinition, Callable[..., Any]]:
        """Look up a tool by name.  Raises ``KeyError`` if not found."""
        definition, handler = self._tools[name]
        return definition.model_copy(deep=True), handler

    def record_refusal(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        error_type: str,
        result_store: Any | None = None,
        run_id: str | None = None,
        call_id: str | None = None,
        expected_definition_sha256: str | None = None,
    ) -> ToolCallResult:
        """Record a tool call refused before its handler ran."""
        definition_and_handler = self._tools.get(name)
        definition = definition_and_handler[0] if definition_and_handler is not None else None
        if (
            definition is not None
            and expected_definition_sha256 is not None
            and _tool_definition_sha256(definition) != expected_definition_sha256
        ):
            error_type = "tool_contract_changed"
        return _record_tool_execution(
            ToolCallResult(
                tool_name=name,
                arguments=arguments if isinstance(arguments, dict) else {},
                error=(
                    f"unknown tool: {name}"
                    if error_type == "unknown_tool"
                    else f"tool call refused: {error_type}"
                ),
                error_type=error_type,
                error_details={"tool_name": name},
            ),
            definition=definition,
            store=result_store,
            run_id=run_id,
            call_id=call_id,
        )

    def list_definitions(self) -> list[ToolDefinition]:
        """Return all registered tool definitions."""
        return [defn.model_copy(deep=True) for defn, _ in self._tools.values()]

    def definition_fingerprint(self, name: str) -> str | None:
        """Return the current registered contract digest for a tool name."""
        entry = self._tools.get(name)
        return None if entry is None else self.fingerprint_definition(entry[0])

    @staticmethod
    def fingerprint_definition(definition: ToolDefinition) -> str:
        """Fingerprint one selected immutable snapshot of a tool contract."""
        return _tool_definition_sha256(definition)

    def select_definitions(
        self,
        *,
        query_text: str | None = None,
        max_tools: int | None = None,
    ) -> list[ToolDefinition]:
        """Return all or the top-ranked tool definitions for a query."""
        definitions = self.list_definitions()
        if max_tools is None or max_tools <= 0 or len(definitions) <= max_tools:
            return definitions
        if not query_text or not query_text.strip():
            return definitions[:max_tools]

        query_tokens = _tokenize_tool_text(query_text)
        ranked = sorted(
            definitions,
            key=lambda definition: (
                -_tool_definition_score(definition, query_tokens),
                definition.name,
            ),
        )
        return ranked[:max_tools]

    def to_openai_tools(
        self,
        *,
        query_text: str | None = None,
        max_tools: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return selected tools in OpenAI function-calling format."""
        return [
            defn.to_openai_tool()
            for defn in self.select_definitions(
                query_text=query_text,
                max_tools=max_tools,
            )
        ]

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        result_store: Any | None = None,
        run_id: str | None = None,
        call_id: str | None = None,
        expected_definition_sha256: str | None = None,
    ) -> ToolCallResult:
        """Execute a tool synchronously."""
        t0 = time.perf_counter()
        try:
            defn, handler = self._tools[name]
        except KeyError:
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments if isinstance(arguments, dict) else {},
                    error=f"unknown tool: {name}",
                    error_type="unknown_tool",
                    error_details={"tool_name": name},
                ),
                definition=None,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )

        if (
            expected_definition_sha256 is not None
            and _tool_definition_sha256(defn) != expected_definition_sha256
        ):
            return self.record_refusal(
                name,
                arguments,
                error_type="tool_contract_changed",
                result_store=result_store,
                run_id=run_id,
                call_id=call_id,
                expected_definition_sha256=expected_definition_sha256,
            )

        validation_error = _validate_arguments(defn.parameters, arguments)
        if validation_error is not None:
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments if isinstance(arguments, dict) else {},
                    error=validation_error["message"],
                    error_type="invalid_arguments",
                    error_details=validation_error,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                ),
                definition=defn,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )

        # Circuit breaker check
        if self._circuit_breakers is not None:
            if not self._circuit_breakers.allow_request(name):
                return _record_tool_execution(
                    ToolCallResult(
                        tool_name=name,
                        arguments=arguments,
                        error=f"circuit_breaker_open: {name}",
                        error_type="circuit_breaker_open",
                        error_details={"tool_name": name},
                    ),
                    definition=defn,
                    store=result_store,
                    run_id=run_id,
                    call_id=call_id,
                )

        try:
            result = handler(**arguments)
            duration_ms = int((time.perf_counter() - t0) * 1000)
            if self._circuit_breakers is not None:
                self._circuit_breakers.record_success(name)
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments,
                    result=_render_tool_result(result, defn),
                    duration_ms=duration_ms,
                ),
                definition=defn,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )
        except Exception as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            logger.debug("Tool %s execution failed: %s", name, exc)
            if self._circuit_breakers is not None:
                self._circuit_breakers.record_failure(name)
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments,
                    error=str(exc),
                    error_type="handler_error",
                    error_details={"exception_type": type(exc).__name__},
                    duration_ms=duration_ms,
                ),
                definition=defn,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )

    async def aexecute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        result_store: Any | None = None,
        run_id: str | None = None,
        call_id: str | None = None,
        expected_definition_sha256: str | None = None,
    ) -> ToolCallResult:
        """Execute a tool, awaiting if the handler is async.

        Respects per-tool ``timeout_s`` and optional circuit breaker.
        """
        t0 = time.perf_counter()
        try:
            defn, handler = self._tools[name]
        except KeyError:
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments if isinstance(arguments, dict) else {},
                    error=f"unknown tool: {name}",
                    error_type="unknown_tool",
                    error_details={"tool_name": name},
                ),
                definition=None,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )

        if (
            expected_definition_sha256 is not None
            and _tool_definition_sha256(defn) != expected_definition_sha256
        ):
            return self.record_refusal(
                name,
                arguments,
                error_type="tool_contract_changed",
                result_store=result_store,
                run_id=run_id,
                call_id=call_id,
                expected_definition_sha256=expected_definition_sha256,
            )

        validation_error = _validate_arguments(defn.parameters, arguments)
        if validation_error is not None:
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments if isinstance(arguments, dict) else {},
                    error=validation_error["message"],
                    error_type="invalid_arguments",
                    error_details=validation_error,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                ),
                definition=defn,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )

        # Circuit breaker check
        if self._circuit_breakers is not None:
            if not self._circuit_breakers.allow_request(name):
                return _record_tool_execution(
                    ToolCallResult(
                        tool_name=name,
                        arguments=arguments,
                        error=f"circuit_breaker_open: {name}",
                        error_type="circuit_breaker_open",
                        error_details={"tool_name": name},
                    ),
                    definition=defn,
                    store=result_store,
                    run_id=run_id,
                    call_id=call_id,
                )

        timeout = defn.timeout_s
        try:
            if inspect.iscoroutinefunction(handler):
                coro = handler(**arguments)
            else:
                coro = asyncio.get_event_loop().run_in_executor(None, lambda: handler(**arguments))
            result = await asyncio.wait_for(coro, timeout=timeout)
            duration_ms = int((time.perf_counter() - t0) * 1000)
            if self._circuit_breakers is not None:
                self._circuit_breakers.record_success(name)
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments,
                    result=_render_tool_result(result, defn),
                    duration_ms=duration_ms,
                ),
                definition=defn,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )
        except TimeoutError:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            logger.debug("Tool %s timed out after %.1fs", name, timeout)
            if self._circuit_breakers is not None:
                self._circuit_breakers.record_failure(name)
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments,
                    error=f"timeout after {timeout}s",
                    error_type="timeout",
                    error_details={"timeout_s": timeout},
                    duration_ms=duration_ms,
                ),
                definition=defn,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )
        except Exception as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            logger.debug("Tool %s async execution failed: %s", name, exc)
            if self._circuit_breakers is not None:
                self._circuit_breakers.record_failure(name)
            return _record_tool_execution(
                ToolCallResult(
                    tool_name=name,
                    arguments=arguments,
                    error=str(exc),
                    error_type="handler_error",
                    error_details={"exception_type": type(exc).__name__},
                    duration_ms=duration_ms,
                ),
                definition=defn,
                store=result_store,
                run_id=run_id,
                call_id=call_id,
            )


def _serialize_result(result: Any) -> Any:
    """Best-effort serialization for tool results."""
    if result is None:
        return None
    if isinstance(result, (str, int, float, bool)):
        return result
    if isinstance(result, (list, tuple)):
        return [_serialize_result(item) for item in result]
    if isinstance(result, dict):
        return {k: _serialize_result(v) for k, v in result.items()}
    if hasattr(result, "model_dump"):
        return result.model_dump(mode="json", exclude_none=True)
    return str(result)


def _render_tool_result(result: Any, definition: ToolDefinition) -> Any:
    """Serialize and compact a tool result according to tool response settings."""
    serialized = _serialize_result(result)
    if definition.response_verbosity == "concise":
        serialized = _concise_tool_result(serialized)
    if definition.response_max_chars is not None:
        serialized = _truncate_tool_result(serialized, definition.response_max_chars)
    return serialized


def _concise_tool_result(value: Any) -> Any:
    if isinstance(value, dict):
        compacted: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, list):
                compacted[key] = _concise_list(item)
            elif isinstance(item, dict):
                compacted[key] = _concise_mapping(item)
            elif isinstance(item, str):
                compacted[key] = _truncate_text(item, 600)
            else:
                compacted[key] = item
        return compacted
    if isinstance(value, list):
        return _concise_list(value)
    if isinstance(value, str):
        return _truncate_text(value, 600)
    return value


def _concise_list(items: list[Any]) -> list[Any] | dict[str, Any]:
    if len(items) <= 8:
        return [_concise_tool_result(item) for item in items]
    head = [_concise_tool_result(item) for item in items[:8]]
    return {
        "items": head,
        "omitted_count": len(items) - len(head),
        "total_count": len(items),
    }


def _concise_mapping(value: dict[str, Any]) -> dict[str, Any]:
    compacted: dict[str, Any] = {}
    for index, (key, item) in enumerate(value.items()):
        if index >= 16:
            compacted["__omitted_keys__"] = len(value) - index
            break
        if isinstance(item, str):
            compacted[key] = _truncate_text(item, 600)
        elif isinstance(item, (dict, list)):
            compacted[key] = _concise_tool_result(item)
        else:
            compacted[key] = item
    return compacted


def _truncate_tool_result(value: Any, max_chars: int) -> Any:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, default=str)
    if len(encoded) <= max_chars:
        return value
    if isinstance(value, str):
        return _truncate_text(value, max_chars)
    return {
        "truncated": True,
        "original_chars": len(encoded),
        "preview": _truncate_text(encoded, max_chars),
    }


def _truncate_text(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    if max_chars <= 3:
        return value[:max_chars]
    return value[: max_chars - 3] + "..."


def _validate_arguments(
    parameters_schema: dict[str, Any],
    arguments: dict[str, Any],
) -> dict[str, Any] | None:
    """Validate runtime tool arguments against a minimal JSON Schema subset."""
    if not isinstance(arguments, dict):
        return {
            "message": "$ must be object",
            "violations": [
                _ToolValidationIssue(
                    path="$",
                    message="$ must be object",
                    expected="object",
                    actual=type(arguments).__name__,
                ).to_dict()
            ],
        }
    issues = _validate_schema_value(
        arguments,
        parameters_schema if isinstance(parameters_schema, dict) else {},
        path="$",
    )
    if not issues:
        return None
    return {
        "message": "; ".join(issue.message for issue in issues),
        "violations": [issue.to_dict() for issue in issues],
    }


def _validate_schema_value(
    value: Any,
    schema: dict[str, Any],
    *,
    path: str,
) -> list[_ToolValidationIssue]:
    if not isinstance(schema, dict) or not schema:
        return []

    issues: list[_ToolValidationIssue] = []
    expected_type = schema.get("type")
    if expected_type is not None and not _matches_schema_type(value, expected_type):
        issues.append(
            _ToolValidationIssue(
                path=path,
                message=f"{path} must be {expected_type}",
                expected=expected_type,
                actual=type(value).__name__,
            )
        )
        return issues

    enum_values = schema.get("enum")
    if isinstance(enum_values, list) and value not in enum_values:
        issues.append(
            _ToolValidationIssue(
                path=path,
                message=f"{path} must be one of {enum_values}",
                expected=enum_values,
                actual=value,
            )
        )

    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if isinstance(key, str) and key not in value:
                    issues.append(
                        _ToolValidationIssue(
                            path=f"{path}.{key}",
                            message=f"{path}.{key} is required",
                            expected="present",
                        )
                    )

        properties = schema.get("properties")
        known_properties = properties if isinstance(properties, dict) else {}
        for key, nested_value in value.items():
            nested_schema = known_properties.get(key)
            if isinstance(nested_schema, dict):
                issues.extend(
                    _validate_schema_value(
                        nested_value,
                        nested_schema,
                        path=f"{path}.{key}",
                    )
                )
            elif schema.get("additionalProperties") is False:
                issues.append(
                    _ToolValidationIssue(
                        path=f"{path}.{key}",
                        message=f"{path}.{key} is not allowed",
                        expected="no additional properties",
                        actual=nested_value,
                    )
                )

    if isinstance(value, list):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            issues.append(
                _ToolValidationIssue(
                    path=path,
                    message=f"{path} must contain at least {min_items} items",
                    expected=f">={min_items}",
                    actual=len(value),
                )
            )
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            issues.append(
                _ToolValidationIssue(
                    path=path,
                    message=f"{path} must contain at most {max_items} items",
                    expected=f"<={max_items}",
                    actual=len(value),
                )
            )
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                issues.extend(
                    _validate_schema_value(
                        item,
                        item_schema,
                        path=f"{path}[{index}]",
                    )
                )

    if isinstance(value, str):
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            issues.append(
                _ToolValidationIssue(
                    path=path,
                    message=f"{path} must be at least {min_length} characters",
                    expected=f">={min_length}",
                    actual=len(value),
                )
            )
        max_length = schema.get("maxLength")
        if isinstance(max_length, int) and len(value) > max_length:
            issues.append(
                _ToolValidationIssue(
                    path=path,
                    message=f"{path} must be at most {max_length} characters",
                    expected=f"<={max_length}",
                    actual=len(value),
                )
            )

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, int | float) and value < minimum:
            issues.append(
                _ToolValidationIssue(
                    path=path,
                    message=f"{path} must be >= {minimum}",
                    expected=f">={minimum}",
                    actual=value,
                )
            )
        maximum = schema.get("maximum")
        if isinstance(maximum, int | float) and value > maximum:
            issues.append(
                _ToolValidationIssue(
                    path=path,
                    message=f"{path} must be <= {maximum}",
                    expected=f"<={maximum}",
                    actual=value,
                )
            )

    return issues


def _matches_schema_type(value: Any, expected_type: Any) -> bool:
    if isinstance(expected_type, list):
        return any(_matches_schema_type(value, item) for item in expected_type)
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "null":
        return value is None
    return True


def _tokenize_tool_text(text: str) -> set[str]:
    normalized = text.lower().replace("_", " ").replace("-", " ")
    return {
        token.strip(".,:;!?()[]{}\"'")
        for token in normalized.split()
        if len(token.strip(".,:;!?()[]{}\"'")) >= 3
    }


def _tool_definition_score(
    definition: ToolDefinition,
    query_tokens: set[str],
) -> float:
    name_tokens = _tokenize_tool_text(definition.name)
    description_tokens = _tokenize_tool_text(definition.description)
    domain_tokens = _tokenize_tool_text(definition.domain)
    score = 0.0
    score += 4.0 * len(query_tokens & name_tokens)
    score += 1.5 * len(query_tokens & description_tokens)
    score += 2.0 * len(query_tokens & domain_tokens)
    return score
