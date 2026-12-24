"""SSE (Server-Sent Events) stream parser for OpenAI-compatible streaming responses."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from polisyos.common.logger import get_logger
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path

logger = get_logger(__name__)

_MAX_SSE_LINE_BYTES = 1_048_576
_SUPPORTED_FINISH_REASONS = frozenset({"stop", "length", "tool_calls", "content_filter"})


@dataclass(frozen=True, slots=True)
class StreamToolCallDelta:
    """One indexed fragment of a tool call received from a provider."""

    index: int | None
    id: str | None = None
    name: str | None = None
    arguments: str | None = None


@dataclass(frozen=True, slots=True)
class StreamToolCall:
    """A complete, syntactically valid tool call from a terminated stream."""

    index: int
    id: str
    name: str
    raw_arguments: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class StreamResult:
    """Final accumulated result with tool calls gated by stream verification."""

    content: str
    finish_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    completed_tool_calls: tuple[StreamToolCall, ...] | None
    verified_complete: bool
    limitations: tuple[str, ...]


@dataclass(slots=True)
class StreamChunk:
    """A single content, tool-call, usage, or terminal event from a stream."""

    delta_content: str = ""
    finish_reason: str | None = None
    tool_call_index: int | None = None
    tool_call_id: str | None = None
    tool_call_name: str | None = None
    tool_call_arguments: str | None = None
    usage_delta: dict[str, int] | None = None
    error_envelope: dict[str, Any] | None = None
    tool_call_deltas: tuple[StreamToolCallDelta, ...] = ()
    model: str | None = None
    stream_terminal: bool = False
    interruption_reason: str | None = None
    final_result: StreamResult | None = None


@dataclass(slots=True)
class _ToolCallAssembly:
    index: int
    call_id: str | None = None
    name_parts: list[str] = field(default_factory=list)
    argument_parts: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return "".join(self.name_parts)

    @property
    def raw_arguments(self) -> str:
        return "".join(self.argument_parts)


@dataclass(slots=True)
class StreamAccumulator:
    """Accumulate text and expose tool calls only after a valid terminal event.

    Tool-call fragments are joined by their provider index. ``completed_tool_calls``
    returns ``None`` when the stream or any call is incomplete or ambiguous, and an
    empty tuple when a complete response contains no tool calls. The accumulator
    never executes tools.
    """

    content_parts: list[str] = field(default_factory=list)
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    finish_reason: str | None = None
    expected_model: str | None = None
    model: str | None = None
    terminal_event_seen: bool = False
    interruption_reason: str | None = None
    usage_seen: bool = False
    _tool_call_assemblies: dict[int, _ToolCallAssembly] = field(default_factory=dict)
    _limitations: list[str] = field(default_factory=list)

    def feed(self, chunk: StreamChunk) -> None:
        """Add a stream event while preserving any incomplete or conflicting state."""
        if self.terminal_event_seen and not chunk.stream_terminal:
            self._add_limitation("event_after_terminal")
            return

        if chunk.stream_terminal:
            if self.terminal_event_seen:
                self._add_limitation("duplicate_terminal_event")
            self.terminal_event_seen = True
            return

        if chunk.interruption_reason:
            self.mark_interrupted(chunk.interruption_reason)

        if chunk.error_envelope is not None:
            reason = chunk.error_envelope.get("reason")
            self._add_limitation(f"stream_parse_error:{reason or 'unspecified'}")

        if chunk.model is not None:
            if self.model is None:
                self.model = chunk.model
            elif self.model != chunk.model:
                self._add_limitation("conflicting_response_model")
            if self.expected_model is not None and chunk.model != self.expected_model:
                self._add_limitation("response_model_mismatch")

        deltas = chunk.tool_call_deltas
        if not deltas and any(
            value is not None
            for value in (
                chunk.tool_call_index,
                chunk.tool_call_id,
                chunk.tool_call_name,
                chunk.tool_call_arguments,
            )
        ):
            deltas = (
                StreamToolCallDelta(
                    index=chunk.tool_call_index,
                    id=chunk.tool_call_id,
                    name=chunk.tool_call_name,
                    arguments=chunk.tool_call_arguments,
                ),
            )

        if self.finish_reason is not None and (chunk.delta_content or deltas):
            self._add_limitation("content_after_finish_reason")
            return

        if chunk.delta_content:
            self.content_parts.append(chunk.delta_content)

        if chunk.finish_reason:
            if self.finish_reason is not None and self.finish_reason != chunk.finish_reason:
                self._add_limitation("conflicting_finish_reason")
            else:
                self.finish_reason = chunk.finish_reason

        if chunk.usage_delta:
            if self.usage_seen:
                self._add_limitation("duplicate_usage")
            else:
                self.usage_seen = True
                for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    value = chunk.usage_delta.get(name)
                    if value is None:
                        continue
                    if type(value) is not int or value < 0:
                        self._add_limitation(f"invalid_usage:{name}")
                        continue
                    setattr(self, name, value)

        for delta in deltas:
            self._feed_tool_call_delta(delta)

    def mark_interrupted(self, reason: str) -> None:
        """Mark a stream as cancelled or interrupted before provider completion."""
        normalized_reason = reason.strip() or "unknown"
        if self.interruption_reason is not None and self.interruption_reason != normalized_reason:
            self._add_limitation("conflicting_interruption_reason")
            return
        self.interruption_reason = normalized_reason
        self._add_limitation(f"stream_interrupted:{normalized_reason}")

    @property
    def content(self) -> str:
        """Return accumulated assistant text, including text from incomplete streams."""
        return "".join(self.content_parts)

    @property
    def is_complete(self) -> bool:
        """Return whether the provider sent its terminal marker without interruption."""
        return self.terminal_event_seen and self.interruption_reason is None

    @property
    def tool_call_limitations(self) -> tuple[str, ...]:
        """Return readable reasons that prevent exposing complete tool calls."""
        limitations = list(self._limitations)
        if not self.terminal_event_seen:
            limitations.append("terminal_event_missing")
        if self._tool_call_assemblies and self.finish_reason != "tool_calls":
            limitations.append("tool_call_finish_reason_missing_or_mismatched")
        if self.terminal_event_seen:
            if self.finish_reason is None:
                limitations.append("finish_reason_missing")
            elif self.finish_reason not in _SUPPORTED_FINISH_REASONS:
                limitations.append("finish_reason_unsupported")
        if self.finish_reason == "tool_calls" and not self._tool_call_assemblies:
            limitations.append("tool_call_fragments_missing")
        indexes = sorted(self._tool_call_assemblies)
        if indexes and indexes != list(range(len(indexes))):
            limitations.append("tool_call_indexes_non_contiguous")

        seen_ids: dict[str, int] = {}
        for index, assembly in sorted(self._tool_call_assemblies.items()):
            if not assembly.call_id:
                limitations.append(f"tool_call_id_missing:{index}")
            elif assembly.call_id in seen_ids and seen_ids[assembly.call_id] != index:
                limitations.append(f"tool_call_id_ambiguous:{assembly.call_id}")
            else:
                seen_ids[assembly.call_id] = index

            if not assembly.name:
                limitations.append(f"tool_call_name_missing:{index}")

            raw_arguments = assembly.raw_arguments
            if not raw_arguments:
                limitations.append(f"tool_call_arguments_missing:{index}")
                continue
            parsed_arguments, parse_error = _parse_tool_arguments(raw_arguments)
            if parse_error == "invalid_json":
                limitations.append(f"tool_call_arguments_invalid_json:{index}")
                continue
            if parse_error == "not_object":
                limitations.append(f"tool_call_arguments_not_object:{index}")

        return tuple(dict.fromkeys(limitations))

    @property
    def completed_tool_calls(self) -> tuple[StreamToolCall, ...] | None:
        """Return validated calls only after completion, or ``None`` with limitations."""
        if self.tool_call_limitations:
            return None

        completed: list[StreamToolCall] = []
        for index, assembly in sorted(self._tool_call_assemblies.items()):
            parsed_arguments, parse_error = _parse_tool_arguments(assembly.raw_arguments)
            if parsed_arguments is None or parse_error is not None:
                return None
            completed.append(
                StreamToolCall(
                    index=index,
                    id=assembly.call_id or "",
                    name=assembly.name,
                    raw_arguments=assembly.raw_arguments,
                    arguments=parsed_arguments,
                )
            )
        return tuple(completed)

    @property
    def verified_complete(self) -> bool:
        """Return whether terminal, finish reason, payloads, and tools agree."""
        return self.is_complete and not self.tool_call_limitations

    def to_result(self) -> StreamResult:
        """Build a stable final view without promoting partial tool fragments."""
        limitations = self.tool_call_limitations
        verified = self.is_complete and not limitations
        return StreamResult(
            content=self.content,
            finish_reason=self.finish_reason,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            total_tokens=self.total_tokens,
            completed_tool_calls=self.completed_tool_calls if verified else None,
            verified_complete=verified,
            limitations=limitations,
        )

    def _feed_tool_call_delta(self, delta: StreamToolCallDelta) -> None:
        index = delta.index
        if type(index) is not int or index < 0:
            self._add_limitation("tool_call_index_missing_or_invalid")
            return

        assembly = self._tool_call_assemblies.setdefault(index, _ToolCallAssembly(index=index))

        if delta.id is not None:
            if not isinstance(delta.id, str) or not delta.id:
                self._add_limitation(f"tool_call_id_invalid:{index}")
            elif assembly.call_id is None:
                assembly.call_id = delta.id
            elif assembly.call_id != delta.id:
                self._add_limitation(f"tool_call_id_conflict:{index}")

        if delta.name is not None:
            if not isinstance(delta.name, str):
                self._add_limitation(f"tool_call_name_invalid:{index}")
            else:
                assembly.name_parts.append(delta.name)

        if delta.arguments is not None:
            if not isinstance(delta.arguments, str):
                self._add_limitation(f"tool_call_arguments_invalid_fragment:{index}")
            else:
                assembly.argument_parts.append(delta.arguments)

    def _add_limitation(self, limitation: str) -> None:
        if limitation not in self._limitations:
            self._limitations.append(limitation)


async def parse_sse_stream(
    response: aiohttp.ClientResponse,
) -> AsyncIterator[StreamChunk]:
    """Parse SSE payloads and emit an explicit terminal or interruption event.

    Malformed payloads are surfaced as degraded chunks. Provider tool-call fragments
    retain their indexes for ``StreamAccumulator``; natural EOF without ``[DONE]``
    emits an interruption marker so a partial tool call cannot appear complete.
    """
    buffer = b""
    async for raw_bytes, _end_of_http_chunk in response.content.iter_chunks():
        buffer += raw_bytes
        while b"\n" in buffer:
            line_bytes, buffer = buffer.split(b"\n", 1)
            if len(line_bytes) > _MAX_SSE_LINE_BYTES:
                yield _invalid_payload_chunk("sse_line_too_large", {"line_bytes": len(line_bytes)})
                yield StreamChunk(interruption_reason="sse_line_too_large")
                return
            chunk = _decode_sse_line(line_bytes)
            if chunk is None:
                continue
            yield chunk
            if chunk.stream_terminal:
                return
        if len(buffer) > _MAX_SSE_LINE_BYTES:
            yield _invalid_payload_chunk("sse_line_too_large", {"line_bytes": len(buffer)})
            yield StreamChunk(interruption_reason="sse_line_too_large")
            return

    if buffer:
        chunk = _decode_sse_line(buffer)
        if chunk is not None:
            yield chunk
            if chunk.stream_terminal:
                return

    yield StreamChunk(interruption_reason="terminal_event_missing")


def _decode_sse_line(line_bytes: bytes) -> StreamChunk | None:
    try:
        line = line_bytes.decode("utf-8", errors="strict").rstrip("\r")
    except UnicodeDecodeError as exc:
        return _invalid_payload_chunk("invalid_utf8", {"byte_offset": exc.start})
    return _parse_sse_line(line)


def _parse_sse_line(line: str) -> StreamChunk | None:
    if not line.startswith("data:"):
        return None

    data_str = line[len("data:") :].strip()
    if not data_str:
        return None
    if data_str == "[DONE]":
        return StreamChunk(stream_terminal=True)

    try:
        payload = json.loads(
            data_str,
            object_pairs_hook=_reject_duplicate_object_keys,
            parse_constant=_reject_json_constant,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        reason = (
            "duplicate_json_key"
            if str(exc) == "duplicate JSON object key"
            else ("json_decode_error")
        )
        return StreamChunk(
            error_envelope=emit_degraded_path(
                component="llm.streaming",
                operation="parse_sse_stream",
                reason=reason,
                exc=exc,
                details={"payload_preview": data_str[:200]},
                log=logger,
            )
        )

    if not isinstance(payload, dict):
        return _invalid_payload_chunk(
            "payload_not_object", {"payload_type": type(payload).__name__}
        )
    return _parse_sse_payload(payload)


def _parse_sse_payload(payload: dict[str, Any]) -> StreamChunk | None:
    """Extract content, all indexed tool fragments, and usage from one payload."""
    model = payload.get("model")
    if "model" in payload and (not isinstance(model, str) or not model.strip()):
        return _invalid_payload_chunk("model_invalid", {})
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        if "usage" in payload:
            usage = payload["usage"]
            if not isinstance(usage, dict):
                return _invalid_payload_chunk("usage_not_object", {})
            usage_delta = _parse_usage(usage)
            if usage_delta is None:
                return _invalid_payload_chunk("usage_invalid", {})
            return StreamChunk(usage_delta=usage_delta, model=model)
        return _invalid_payload_chunk("choices_missing_or_empty", {})

    if len(choices) != 1:
        return _invalid_payload_chunk("ambiguous_choice_count", {"choice_count": len(choices)})

    choice = choices[0]
    if not isinstance(choice, dict):
        return _invalid_payload_chunk("choice_not_object", {})

    delta = choice.get("delta", {})
    if not isinstance(delta, dict):
        return _invalid_payload_chunk("choice_delta_not_object", {})

    finish_reason = choice.get("finish_reason")
    if finish_reason is not None and not isinstance(finish_reason, str):
        return _invalid_payload_chunk("finish_reason_invalid", {})

    if "usage" in payload and "usage" in choice:
        return _invalid_payload_chunk("usage_duplicated_in_payload", {})

    parsed_deltas: list[StreamToolCallDelta] = []
    raw_tool_calls = delta.get("tool_calls")
    if raw_tool_calls is not None:
        if not isinstance(raw_tool_calls, list):
            return _invalid_payload_chunk("tool_calls_not_list", {})
        seen_indexes: set[int] = set()
        for raw_tool_call in raw_tool_calls:
            if not isinstance(raw_tool_call, dict):
                return _invalid_payload_chunk("tool_call_not_object", {})
            index = raw_tool_call.get("index")
            if type(index) is not int or index < 0:
                return _invalid_payload_chunk("tool_call_index_invalid", {})
            if index in seen_indexes:
                return _invalid_payload_chunk("tool_call_index_duplicated_in_payload", {})
            seen_indexes.add(index)
            function = raw_tool_call.get("function", {})
            if not isinstance(function, dict):
                return _invalid_payload_chunk("tool_call_function_not_object", {})

            call_id = raw_tool_call.get("id")
            name = function.get("name")
            arguments = function.get("arguments")
            if call_id is not None and not isinstance(call_id, str):
                return _invalid_payload_chunk("tool_call_id_invalid", {})
            if name is not None and not isinstance(name, str):
                return _invalid_payload_chunk("tool_call_name_invalid", {})
            if arguments is not None and not isinstance(arguments, str):
                return _invalid_payload_chunk("tool_call_arguments_invalid", {})

            parsed_deltas.append(
                StreamToolCallDelta(
                    index=index,
                    id=call_id,
                    name=name,
                    arguments=arguments,
                )
            )

    usage_present = "usage" in payload or "usage" in choice
    usage = payload.get("usage") if "usage" in payload else choice.get("usage")
    usage_delta = None
    if usage_present:
        if not isinstance(usage, dict):
            return _invalid_payload_chunk("usage_not_object", {})
        usage_delta = _parse_usage(usage)
        if usage_delta is None:
            return _invalid_payload_chunk("usage_invalid", {})

    content = delta.get("content", "")
    if content is not None and not isinstance(content, str):
        return _invalid_payload_chunk("content_invalid", {})

    chunk = StreamChunk(
        delta_content=content or "",
        finish_reason=finish_reason,
        usage_delta=usage_delta,
        tool_call_deltas=tuple(parsed_deltas),
        model=model,
    )

    if len(parsed_deltas) == 1:
        tool_call = parsed_deltas[0]
        chunk.tool_call_index = tool_call.index
        chunk.tool_call_id = tool_call.id
        chunk.tool_call_name = tool_call.name
        chunk.tool_call_arguments = tool_call.arguments

    return chunk


def _parse_usage(usage: dict[str, Any]) -> dict[str, int] | None:
    parsed: dict[str, int] = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if name not in usage:
            continue
        value = usage[name]
        if type(value) is not int or value < 0:
            return None
        parsed[name] = value
    return parsed or None


def _parse_tool_arguments(raw_arguments: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        parsed_arguments = json.loads(
            raw_arguments,
            object_pairs_hook=_reject_duplicate_object_keys,
            parse_constant=_reject_json_constant,
        )
        if not isinstance(parsed_arguments, dict):
            return None, "not_object"
        from .prepared_request import freeze_wire_object

        # Exponents such as 1e999 overflow without calling parse_constant.
        freeze_wire_object(parsed_arguments)
    except (ValueError, TypeError, RecursionError):
        return None, "invalid_json"
    return parsed_arguments, None


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-standard JSON numeric constant: {value}")


def _reject_duplicate_object_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _invalid_payload_chunk(reason: str, details: dict[str, Any]) -> StreamChunk:
    return StreamChunk(
        error_envelope=emit_degraded_path(
            component="llm.streaming",
            operation="parse_sse_stream",
            reason=reason,
            exc=ValueError(reason),
            details=details,
            log=logger,
        )
    )


__all__ = [
    "StreamAccumulator",
    "StreamChunk",
    "StreamResult",
    "StreamToolCall",
    "StreamToolCallDelta",
    "parse_sse_stream",
]
