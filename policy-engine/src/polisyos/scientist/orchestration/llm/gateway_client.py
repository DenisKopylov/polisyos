"""OpenAI-compatible gateway client for runtime LLM calls."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import aiohttp

from polisyos.common.logger import get_logger
from polisyos.common.producer_request import (
    capture_producer_payload as _capture_payload,
)
from polisyos.common.producer_request import (
    derive_producer_payload as _derive_payload,
)
from polisyos.common.producer_request import (
    producer_payload as _producer_payload,
)
from polisyos.common.producer_request import (
    validate_prepared_producer_payload as _validate_prepared_payload,
)
from polisyos.core.llm import LLMSettlementOwnershipError, normalize_llm_cost_evidence
from polisyos.core.llm import parse_llm_usage_quantity as _usage_quantity
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path

from .prepared_request import (
    PreparedLLMRequest,
    PreparedLLMResult,
    freeze_wire_object,
    thaw_wire_object,
)

logger = get_logger(__name__)

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from aiohttp.abc import AbstractStreamWriter

    from polisyos.common.producer_request import PreparedProducerEmission as _PreparedEmission
    from polisyos.core.llm import LLMProducerOperationBinding

    from .dispatch_budget import GatewayRouteBudget
    from .fallback_router import GatewayDispatch
    from .streaming import StreamChunk


@dataclass(slots=True)
class GatewayUsage:
    """Gateway usage public type."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    cost_status: Literal["known", "missing", "invalid"] | None = None
    usage_status: Literal["known", "missing", "invalid"] | None = None

    def __post_init__(self) -> None:
        """Infer status for synthetic callers while keeping an empty default missing."""
        if self.cost_status is None:
            if self.cost_usd is None:
                self.cost_status = "missing"
            else:
                _, self.cost_status = normalize_llm_cost_evidence({}, {"cost_usd": self.cost_usd})
        if self.usage_status is not None:
            return
        parsed_prompt = _parse_nonnegative_integral_int(self.prompt_tokens)
        parsed_completion = _parse_nonnegative_integral_int(self.completion_tokens)
        if parsed_prompt is None or parsed_completion is None:
            self.usage_status = "invalid"
        elif parsed_prompt == 0 and parsed_completion == 0:
            self.usage_status = "missing"
        else:
            self.usage_status = "known"


@dataclass(slots=True)
class GatewayToolCall:
    """A single tool call from an LLM response."""

    id: str
    name: str
    arguments: dict[str, Any]
    error_envelope: dict[str, Any] | None = None


class _CurrentBody(aiohttp.payload.BytesPayload):
    """Recheck at the body write after connection setup, outside the response wait."""

    def __init__(self, data: bytes, fence: AbstractContextManager[None]) -> None:
        super().__init__(data, content_type="application/json")
        self._fence = fence
        self.refusal: LLMSettlementOwnershipError | None = None

    async def write(self, writer: AbstractStreamWriter) -> None:
        await self.write_with_length(writer, None)

    async def write_with_length(
        self, writer: AbstractStreamWriter, content_length: int | None
    ) -> None:
        try:
            with self._fence:
                await super().write_with_length(writer, content_length)
        except LLMSettlementOwnershipError as exc:
            # aiohttp wraps writer errors in a connection failure. Preserve
            # the refusal so the router cannot treat it as a retryable outage.
            self.refusal = exc
            raise


@dataclass(slots=True)
class GatewayLLMResponse:
    """Normalized completion payload with usage, headers, and parsed tool calls."""

    content: str
    usage: GatewayUsage = field(default_factory=GatewayUsage)
    model: str = "unknown"
    provider: str | None = None
    request_id: str | None = None
    response_headers: dict[str, str] | None = None
    raw: dict[str, Any] | None = None
    tool_calls: list[GatewayToolCall] | None = None
    producer_event_id: str | None = None
    producer_settlement: Any | None = None
    physical_attempt_id: str | None = None
    physical_payload_sha256: str | None = None


class _HTTPError(RuntimeError):
    """Gateway HTTP error with status code for intelligent retry."""

    def __init__(
        self,
        message: str,
        status: int,
        *,
        error_code: str | None = None,
        error_body: str | None = None,
        retry_after_s: float | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.error_body = error_body
        self.retry_after_s = retry_after_s
        self.request_id = request_id


_NON_RETRYABLE_ERROR_CODES = {
    "insufficient_quota",
    "invalid_api_key",
    "invalid_request_error",
    "model_not_found",
    "permission_denied",
}

_RETRYABLE_ERROR_CODES = {
    "rate_limit_exceeded",
    "transfer_agent_capacity_reached",
    "server_error",
    "timeout",
    "upstream_timeout",
    "service_unavailable",
}

_TRANSPORT_ERRORS = (
    aiohttp.ClientError,
    asyncio.TimeoutError,
    OSError,
)


def _read_response_header(headers: Any, name: str) -> str | None:
    """Read a response header without relying on mapping key casing."""
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name)
        if value is not None:
            return str(value)
    items = getattr(headers, "items", None)
    if callable(items):
        normalized_name = name.casefold()
        for key, value in items():
            if str(key).casefold() == normalized_name:
                return str(value)
    return None


def _gateway_degraded(
    *,
    operation: str,
    reason: str,
    exc: BaseException,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return emit_degraded_path(
        component="llm.gateway_client",
        operation=operation,
        reason=reason,
        exc=exc,
        details=details,
        log=logger,
    )


def _is_retryable_status(status: int, error_code: str | None = None) -> bool:
    """Return True for transport/provider failures that warrant a retry."""
    if error_code in _NON_RETRYABLE_ERROR_CODES:
        return False
    if error_code in _RETRYABLE_ERROR_CODES:
        return True
    return status == 429 or status >= 500


def _should_retry_without_response_format(
    status: int,
    error_code: str | None,
    raw_text: str,
    payload: dict[str, Any],
) -> bool:
    """Handle gateways where JSON mode is temporarily unavailable.

    Some OpenAI-compatible gateways still accept prompt-instructed JSON but
    reject the `response_format` control flag. Retrying without the flag keeps
    the same model/prompt path alive while preserving downstream JSON parsing.
    """
    if "response_format" not in payload:
        return False
    if status not in {400, 422}:
        return False
    normalized_error = (error_code or "").lower()
    normalized_body = raw_text.lower()
    if normalized_error and normalized_error not in {
        "invalid_request",
        "invalid_request_error",
        "bad_request",
    }:
        return False
    return "json_object" in normalized_body or "response_format" in normalized_body


def _dispatch_identity(transport_bytes: bytes, payload_bytes: bytes) -> bytes:
    transport = thaw_wire_object(transport_bytes)
    headers = dict(transport["headers"])
    if transport["generated_retry_nonce"]:
        # Only the owner-generated transport retry nonce is neutral. Explicit
        # caller headers and every caller payload field remain in identity.
        headers = {
            key: value for key, value in headers.items() if key.lower() != "x-idempotency-key"
        }
    projection = freeze_wire_object(
        {
            "url": transport["url"],
            "headers": headers,
            "timeout_s": transport["timeout_s"],
            "max_retries": transport["max_retries"],
            "payload": thaw_wire_object(payload_bytes),
            "decode_model": transport.get("decode_model"),
            "provider_hint": transport.get("provider_hint"),
        }
    )

    # Public descriptors and result reprs never expose credential/header bytes.
    return freeze_wire_object({"request_sha256": hashlib.sha256(projection).hexdigest()})


def _plain_json_payload(previous: dict[str, Any]) -> dict[str, Any]:
    """The sole source-owned fallback relation: omit unsupported JSON mode only."""
    if "response_format" not in previous:
        raise ValueError("gateway_plain_json_projection_without_response_format")
    return {key: value for key, value in previous.items() if key != "response_format"}


def _is_complete_tool_finish(
    finish_reason: str | None,
    *,
    provider: str,
    base_url: str,
    model: str,
    tool_choice: object,
    content: str,
    expected_name: str,
) -> bool:
    """Check the non-streaming terminator without rewriting the provider's evidence.

    A forced, named function on the observed Gonka route can end with stop.
    This exception never applies to automatic selection or a mixed text response.
    The caller must separately verify the complete call, arguments and identity.
    """
    if finish_reason == "tool_calls":
        return True
    return (
        finish_reason == "stop"
        and provider == "gonka"
        and base_url == "https://proxy.gonka.gg/v1"
        and model == "deepseek-ai/DeepSeek-V4-Flash-0731"
        and isinstance(content, str)
        and not content.strip()
        and bool(expected_name)
        and tool_choice == {"type": "function", "function": {"name": expected_name}}
    )


def _is_explicit_loopback_stream_route(base_url: str) -> bool:
    """Return whether a streaming rehearsal targets an explicit loopback IP."""
    try:
        parsed = urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or "%" in parsed.hostname
        ):
            return False
        _ = parsed.port  # Access validates malformed or out-of-range ports.
        return ipaddress.ip_address(parsed.hostname).is_loopback
    except (TypeError, ValueError):
        return False


class GatewayLLMClient:
    """Small async client for OpenAI-compatible /chat/completions gateways.

    Supports connection pooling (shared ``aiohttp.ClientSession``),
    intelligent retry (429/5xx retryable, 4xx fatal), and SSE streaming.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float = 60.0,
        max_retries: int = 1,
        provider_hint: str | None = None,
        extra_headers: dict[str, str] | None = None,
        preset: str | None = None,
        default_plugins: list[dict[str, Any]] | None = None,
    ) -> None:
        normalized_base = base_url.rstrip("/")
        if not normalized_base:
            raise ValueError("LLM gateway base_url must not be empty")
        if not model.strip():
            raise ValueError("LLM model must not be empty")
        self.base_url = normalized_base
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.timeout_s = max(float(timeout_s), 1.0)
        self.max_retries = max(int(max_retries), 0)
        self.provider_hint = provider_hint
        self.extra_headers = dict(extra_headers or {})
        self.preset = preset.strip() if isinstance(preset, str) and preset.strip() else None
        self.default_plugins = [
            dict(plugin) for plugin in (default_plugins or []) if isinstance(plugin, dict)
        ]
        self._session: aiohttp.ClientSession | None = None
        self._response_format_unsupported = False

    async def _ensure_session(self, timeout_s: float) -> aiohttp.ClientSession:
        """Return the shared session, creating it lazily if needed."""
        del timeout_s
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None),
            )
        return self._session

    def _request_timeout(self, timeout_s: float) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(total=max(float(timeout_s), 1.0))

    async def aclose(self) -> None:
        """Close the underlying HTTP session."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    @_producer_payload
    def completion_request_payload(
        self,
        *,
        system: str | None = None,
        user: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        stream: bool | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        seed: int | None = None,
        metadata: dict[str, Any] | None = None,
        preset: str | None = None,
        plugins: list[dict[str, Any]] | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Build the exact completion payload used by the gateway transport."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._build_messages(
                system=system,
                user=user,
                messages=messages,
            ),
        }
        if response_format is not None and not self._response_format_unsupported:
            payload["response_format"] = response_format
        if tools is not None:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if stream is not None:
            payload["stream"] = bool(stream)
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if seed is not None:
            payload["seed"] = int(seed)
        if metadata is not None:
            payload["metadata"] = metadata
        effective_preset = _resolve_preset(preset, self.preset)
        if effective_preset is not None:
            payload["preset"] = effective_preset
        merged_plugins = _merge_plugins(self.default_plugins, plugins)
        if merged_plugins:
            payload["plugins"] = merged_plugins
        # Preserve forward-compatibility with additional OpenAI-compatible fields.
        for key, value in kwargs.items():
            if value is not None:
                payload[key] = value

        return payload

    def prepare_cache_request(self, **kwargs: Any) -> PreparedLLMRequest:
        """Freeze payload and transport once; compare the actual successful dispatch."""
        return self._prepare_completion_request(kwargs)

    def _prepare_completion_request(
        self,
        kwargs: dict[str, Any],
        *,
        before_dispatch: Callable[[], AbstractContextManager[None] | None] | None = None,
    ) -> PreparedLLMRequest:
        caller = thaw_wire_object(freeze_wire_object(kwargs))
        if before_dispatch is not None and (
            self.max_retries != 0
            or (self._response_format_unsupported and caller.get("response_format") is not None)
        ):
            raise ValueError("gateway_owned_direct_dispatch_not_single")
        with _capture_payload(_plain_json_payload) as capture:
            payload = self.completion_request_payload(**caller)
            producer_emission = capture.finish(payload)
        generated_nonce = not any(
            key.lower() == "x-idempotency-key" and str(value).strip()
            for key, value in self.extra_headers.items()
        )
        timeout = caller.get("timeout")
        request_headers = self._build_request_headers(idempotency_key=uuid.uuid4().hex)
        transport = freeze_wire_object(
            {
                "url": f"{self.base_url}/chat/completions",
                "headers": request_headers,
                "generated_retry_nonce": generated_nonce,
                "timeout_s": float(timeout) if timeout is not None else self.timeout_s,
                "max_retries": self.max_retries,
                "decode_model": self.model,
                "provider_hint": self.provider_hint,
            }
        )
        payload_bytes = freeze_wire_object(payload)
        identity = _dispatch_identity(transport, payload_bytes)

        async def execute() -> PreparedLLMResult:
            successful: list[bytes] = []
            raw = await self._post_json(
                endpoint="/chat/completions",
                payload=thaw_wire_object(payload_bytes),
                timeout_s=thaw_wire_object(transport)["timeout_s"],
                _prepared_transport=transport,
                _on_success=successful.append,
                _producer_emission=producer_emission,
                **({"_before_dispatch": before_dispatch} if before_dispatch is not None else {}),
            )
            return PreparedLLMResult(
                self._parse_completion_payload(
                    raw,
                    _prepared_config=(
                        thaw_wire_object(transport)["decode_model"],
                        thaw_wire_object(transport)["provider_hint"],
                    ),
                ),
                successful[-1] if successful else b"",
            )

        return PreparedLLMRequest(
            identity,
            execute,
            wire_payload=payload_bytes,
            dispatch_id=next(
                (
                    value
                    for key, value in request_headers.items()
                    if key.lower() == "x-idempotency-key"
                ),
                None,
            ),
        )

    async def _generate_single_dispatch(
        self,
        kwargs: dict[str, Any],
        *,
        before_dispatch: Callable[[], AbstractContextManager[None] | None],
    ) -> GatewayLLMResponse:
        """Execute one immutable provider request under the actual owner's live fence."""
        prepared = self._prepare_completion_request(kwargs, before_dispatch=before_dispatch)
        return (await prepared.execute()).response

    def cache_request_identity(self, **kwargs: Any) -> dict[str, Any]:
        """Expose the same detached model request descriptor used by preparation."""
        return thaw_wire_object(self.prepare_cache_request(**kwargs).identity)

    async def generate(
        self,
        *,
        system: str | None = None,
        user: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        stream: bool | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        seed: int | None = None,
        metadata: dict[str, Any] | None = None,
        preset: str | None = None,
        plugins: list[dict[str, Any]] | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> GatewayLLMResponse:
        prepared = self.prepare_cache_request(
            system=system,
            user=user,
            messages=messages,
            response_format=response_format,
            tools=tools,
            tool_choice=tool_choice,
            stream=stream,
            temperature=temperature,
            max_tokens=max_tokens,
            seed=seed,
            metadata=metadata,
            preset=preset,
            plugins=plugins,
            timeout=timeout,
            **kwargs,
        )
        return (await prepared.execute()).response

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        """Fetch live model IDs from ``/v1/models``."""
        url = f"{self.base_url}/models"
        headers = {
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        session = await self._ensure_session(
            float(timeout) if timeout is not None else self.timeout_s,
        )
        async with session.get(
            url,
            headers=headers,
            allow_redirects=False,
            timeout=self._request_timeout(
                float(timeout) if timeout is not None else self.timeout_s,
            ),
        ) as response:
            raw_text = await response.text()
            if not 200 <= response.status < 300:
                raise RuntimeError(f"Gateway model catalog request failed ({response.status})")
            if not raw_text:
                return []
            try:
                decoded = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                _gateway_degraded(
                    operation="list_model_ids",
                    reason="model_catalog_parse_failed",
                    exc=exc,
                    details={"payload_preview": raw_text[:200]},
                )
                return []
            if not isinstance(decoded, dict):
                _gateway_degraded(
                    operation="list_model_ids",
                    reason="model_catalog_shape_invalid",
                    exc=TypeError("model catalog payload must be a JSON object"),
                    details={"payload_type": type(decoded).__name__},
                )
                return []
            raw_models = decoded.get("data")
            if not isinstance(raw_models, list):
                return []
            return [
                model_id
                for item in raw_models
                if isinstance(item, dict)
                if (model_id := _as_str(item.get("id"))) is not None
            ]

    async def generate_stream(
        self,
        *,
        system: str | None = None,
        user: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        seed: int | None = None,
        metadata: dict[str, Any] | None = None,
        preset: str | None = None,
        plugins: list[dict[str, Any]] | None = None,
        timeout: float | None = None,
        operation_binding: LLMProducerOperationBinding | None = None,
        route_budget: GatewayRouteBudget | None = None,
        dispatch_admission: Callable[[GatewayDispatch], AbstractContextManager[None] | None]
        | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        """Run a loopback-only synthetic streaming rehearsal.

        This method does not establish production streaming capability. It requires
        an exact operation, matching per-route budget, and a live dispatch fence;
        the selected route must be an explicit loopback IP literal. Tool fragments
        stay private until a clean terminal stream is verified.
        """
        from polisyos.core.llm import (
            LLMProducerOperationBinding,
            producer_operation_binding_digest,
        )

        from .dispatch_budget import GatewayRouteBudget
        from .fallback_router import GatewayDispatch
        from .streaming import StreamAccumulator, StreamChunk, parse_sse_stream

        if type(operation_binding) is not LLMProducerOperationBinding:
            raise LLMSettlementOwnershipError("gateway_stream_operation_binding_required")
        if type(route_budget) is not GatewayRouteBudget or (
            route_budget.operation_binding != operation_binding
        ):
            raise LLMSettlementOwnershipError("gateway_stream_route_budget_scope_mismatch")
        selected_route = self.base_url
        selected_model = self.model
        if not _is_explicit_loopback_stream_route(selected_route):
            raise LLMSettlementOwnershipError("gateway_stream_synthetic_loopback_only")
        if (
            route_budget.tariff.provider_route != selected_route
            or route_budget.tariff.model != selected_model
        ):
            raise LLMSettlementOwnershipError("gateway_stream_route_budget_scope_mismatch")
        if dispatch_admission is None:
            raise LLMSettlementOwnershipError("gateway_stream_dispatch_admission_required")
        if max_tokens is None or type(max_tokens) is not int or max_tokens < 1:
            raise LLMSettlementOwnershipError("gateway_stream_completion_ceiling_required")
        if any(key in kwargs for key in ("model", "messages", "stream")):
            raise LLMSettlementOwnershipError("gateway_stream_reserved_payload_field")

        payload = self.completion_request_payload(
            system=system,
            user=user,
            messages=messages,
            response_format=response_format,
            tools=tools,
            tool_choice=tool_choice,
            stream=True,
            temperature=temperature,
            max_tokens=max_tokens,
            seed=seed,
            metadata=metadata,
            preset=preset,
            plugins=plugins,
            timeout=timeout,
            **kwargs,
        )
        if payload.get("model") != self.model or payload.get("stream") is not True:
            raise LLMSettlementOwnershipError("gateway_stream_payload_identity_mismatch")
        _validate_prepared_payload(payload, None)

        payload_bytes = freeze_wire_object(payload)
        attempt_id = uuid.uuid4().hex
        payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
        if operation_binding.input_sha256 != f"sha256:{payload_sha256}":
            raise LLMSettlementOwnershipError("gateway_stream_operation_input_mismatch")
        binding_digest = producer_operation_binding_digest(operation_binding)
        tariff_digest = route_budget._profile()
        effective_timeout = float(timeout) if timeout is not None else self.timeout_s
        url = f"{selected_route}/chat/completions"
        dispatch = GatewayDispatch(
            url=selected_route,
            provider=self.provider_hint,
            model=selected_model,
            primary=True,
            timeout_s=effective_timeout,
            requires_tools=bool(payload.get("tools")),
            requires_response_format=bool(payload.get("response_format")),
            attempt_id=attempt_id,
            payload_sha256=payload_sha256,
            request_size_bytes=len(payload_bytes),
            max_completion_tokens=max_tokens,
            operation_binding=operation_binding,
            requires_json_schema=(
                isinstance(payload.get("response_format"), dict)
                and payload["response_format"].get("type") == "json_schema"
            ),
        )

        headers = self._build_request_headers(idempotency_key=attempt_id)
        for name in tuple(headers):
            if name.casefold() in {"accept", "x-idempotency-key"}:
                headers.pop(name)
        headers["Accept"] = "text/event-stream"
        headers["x-idempotency-key"] = attempt_id

        session = await self._ensure_session(effective_timeout)
        if (
            self.base_url != selected_route
            or self.model != selected_model
            or route_budget.tariff.provider_route != selected_route
            or route_budget.tariff.model != selected_model
            or route_budget._profile() != tariff_digest
            or producer_operation_binding_digest(operation_binding) != binding_digest
            or route_budget._operation_binding_digest() != binding_digest
        ):
            raise LLMSettlementOwnershipError("gateway_stream_scope_changed_during_setup")
        response: aiohttp.ClientResponse | None = None
        admitted = False
        unknown_marked = False

        def mark_unknown() -> None:
            nonlocal unknown_marked
            if admitted and not unknown_marked:
                route_budget.mark_unknown(dispatch)
                unknown_marked = True

        def release_response() -> None:
            nonlocal response
            if response is not None:
                response.release()
                response = None

        try:
            fence = dispatch_admission(dispatch)
            if fence is None or not all(
                callable(getattr(fence, method, None)) for method in ("__enter__", "__exit__")
            ):
                raise LLMSettlementOwnershipError("gateway_stream_live_fence_missing")
            route_budget.admit(dispatch)
            admitted = True
            body = _CurrentBody(payload_bytes, fence)
            try:
                response = await session.post(
                    url,
                    data=body,
                    headers=headers,
                    timeout=self._request_timeout(effective_timeout),
                    allow_redirects=False,
                )
            except _TRANSPORT_ERRORS as exc:
                if body.refusal is not None:
                    raise body.refusal from exc
                raise
            if response.status != 200:
                text = await response.text()
                raise _HTTPError(
                    f"Gateway stream request failed ({response.status}): {text[:400]}",
                    status=response.status,
                )
            content_type = _read_response_header(response.headers, "content-type")
            if not content_type or content_type.split(";", 1)[0].strip().casefold() != (
                "text/event-stream"
            ):
                raise RuntimeError("Gateway stream response content type is not text/event-stream")

            accumulator = StreamAccumulator(expected_model=self.model)
            async for chunk in parse_sse_stream(response):
                accumulator.feed(chunk)
                if chunk.stream_terminal:
                    mark_unknown()
                    release_response()
                    yield StreamChunk(
                        stream_terminal=True,
                        final_result=accumulator.to_result(),
                    )
                    return
                # Provider fragments are internal until one complete call is verified.
                yield StreamChunk(
                    delta_content=chunk.delta_content,
                    finish_reason=chunk.finish_reason,
                    usage_delta=chunk.usage_delta,
                    error_envelope=chunk.error_envelope,
                    interruption_reason=chunk.interruption_reason,
                )

            mark_unknown()
            release_response()
            yield StreamChunk(final_result=accumulator.to_result())
        finally:
            release_response()
            try:
                mark_unknown()
            except Exception as exc:
                _gateway_degraded(
                    operation="generate_stream",
                    reason="stream_unknown_reservation_write_failed",
                    exc=exc,
                    details={"attempt_id": attempt_id},
                )

    def _build_messages(
        self,
        *,
        system: str | None,
        user: str | None,
        messages: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if messages is not None:
            copied = [dict(item) for item in messages if isinstance(item, dict)]
            return copied or [{"role": "user", "content": ""}]

        built_messages: list[dict[str, Any]] = []
        if system:
            built_messages.append({"role": "system", "content": system})
        if user:
            built_messages.append({"role": "user", "content": user})
        if not built_messages:
            built_messages.append({"role": "user", "content": ""})
        return built_messages

    async def _post_json(
        self,
        *,
        endpoint: str,
        payload: dict[str, Any],
        timeout_s: float,
        _prepared_transport: bytes | None = None,
        _on_success: Callable[[bytes], None] | None = None,
        _producer_emission: _PreparedEmission | None = None,
        _before_dispatch: Callable[[], AbstractContextManager[None] | None] | None = None,
    ) -> dict[str, Any]:
        if _prepared_transport is None:
            generated_nonce = not any(
                key.lower() == "x-idempotency-key" and str(value).strip()
                for key, value in self.extra_headers.items()
            )
            _prepared_transport = freeze_wire_object(
                {
                    "url": f"{self.base_url}{endpoint}",
                    "headers": self._build_request_headers(idempotency_key=uuid.uuid4().hex),
                    "generated_retry_nonce": generated_nonce,
                    "timeout_s": timeout_s,
                    "max_retries": self.max_retries,
                    "decode_model": self.model,
                    "provider_hint": self.provider_hint,
                }
            )
        transport = thaw_wire_object(_prepared_transport)
        url, headers = transport["url"], transport["headers"]
        timeout_s = transport["timeout_s"]
        _validate_prepared_payload(payload, _producer_emission)
        payload_bytes = freeze_wire_object(payload)
        payload = thaw_wire_object(payload_bytes)
        max_retries = transport["max_retries"]
        forbid_redirects = _before_dispatch is not None or _is_explicit_loopback_stream_route(
            self.base_url
        )
        if _before_dispatch is not None and max_retries != 0:
            raise ValueError("gateway_owned_direct_dispatch_not_single")

        last_error: Exception | None = None
        for attempt in range(max_retries + 1):
            body = None
            try:
                session = await self._ensure_session(timeout_s)
                fence = _before_dispatch() if _before_dispatch is not None else None
                if fence is not None:
                    body = _CurrentBody(payload_bytes, fence)
                async with session.post(
                    url,
                    data=body if body is not None else payload_bytes,
                    headers=headers,
                    timeout=self._request_timeout(timeout_s),
                    **({"allow_redirects": False} if forbid_redirects else {}),
                ) as response:
                    raw_text = await response.text()
                    if response.status >= (300 if forbid_redirects else 400):
                        response_headers = getattr(response, "headers", {}) or {}
                        error_code = _extract_error_code(raw_text)
                        retry_after_s = _parse_retry_after_seconds(
                            _read_response_header(response_headers, "Retry-After"),
                        )
                        request_id = _read_response_header(response_headers, "x-request-id")
                        if request_id:
                            logger.warning(
                                "Gateway request failed status={} code={} request_id={}",
                                response.status,
                                error_code,
                                request_id,
                            )
                        err = _HTTPError(
                            f"Gateway request failed ({response.status}): {raw_text[:400]}",
                            status=response.status,
                            error_code=error_code,
                            error_body=raw_text[:1000],
                            retry_after_s=retry_after_s,
                            request_id=request_id,
                        )
                        if _before_dispatch is None and _should_retry_without_response_format(
                            response.status,
                            error_code,
                            raw_text,
                            payload,
                        ):
                            self._response_format_unsupported = True
                            if _producer_emission is None:
                                fallback_payload = _plain_json_payload(payload)
                                fallback_emission = None
                            else:
                                fallback_payload, fallback_emission = _derive_payload(
                                    _producer_emission, payload
                                )
                            degraded_event = _gateway_degraded(
                                operation="chat_completion",
                                reason="response_format_unsupported_retry_plain_json",
                                exc=err,
                                details={
                                    "status": response.status,
                                    "error_code": error_code,
                                    "request_id": request_id,
                                    "model": self.model,
                                },
                            )
                            fallback_response = await self._post_json(
                                endpoint=endpoint,
                                payload=fallback_payload,
                                timeout_s=timeout_s,
                                _prepared_transport=_prepared_transport,
                                _on_success=_on_success,
                                _producer_emission=fallback_emission,
                            )
                            events = fallback_response.setdefault("_gateway_degraded_events", [])
                            if isinstance(events, list):
                                events.insert(0, degraded_event)
                            return fallback_response
                        if not _is_retryable_status(response.status, error_code):
                            raise err
                        raise err
                    if _on_success is not None:
                        _on_success(_dispatch_identity(_prepared_transport, payload_bytes))
                    if not raw_text:
                        return {}
                    from .streaming import _reject_duplicate_object_keys, _reject_json_constant

                    decoded = json.loads(
                        raw_text,
                        parse_float=_parse_json_float,
                        object_pairs_hook=_reject_duplicate_object_keys,
                        parse_constant=_reject_json_constant,
                    )
                    if isinstance(decoded, dict):
                        response_headers = {
                            str(key): str(value)
                            for key, value in (getattr(response, "headers", {}) or {}).items()
                        }
                        decoded["_gateway_request_id"] = _read_response_header(
                            response_headers, "x-request-id"
                        )
                        decoded["_gateway_response_headers"] = response_headers
                        return decoded
                    return {}
            except LLMSettlementOwnershipError:
                # A bound request may refuse before the body is constructed.
                # Keep that typed admission decision out of transport retries.
                raise
            except _HTTPError as exc:
                last_error = exc
                if not _is_retryable_status(exc.status, exc.error_code):
                    # 4xx (except 429): fail immediately, do not retry
                    await self.aclose()
                    raise RuntimeError(str(exc)) from exc
                if attempt >= max_retries:
                    break
                retry_delay = (
                    exc.retry_after_s
                    if exc.retry_after_s is not None
                    else min(0.5 * (attempt + 1), 2.0)
                )
                await asyncio.sleep(retry_delay)
            except _TRANSPORT_ERRORS as exc:  # pragma: no cover - network errors depend on env
                if body is not None and body.refusal is not None:
                    raise body.refusal from exc
                last_error = exc
                if attempt >= max_retries:
                    break
                await asyncio.sleep(min(0.5 * (attempt + 1), 2.0))
        await self.aclose()
        raise RuntimeError(f"Failed LLM gateway call to {url}") from last_error

    def _build_request_headers(
        self,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if not any(
            key.lower() == "x-idempotency-key" and str(value).strip()
            for key, value in headers.items()
        ):
            headers["x-idempotency-key"] = (idempotency_key or uuid.uuid4().hex).strip()
        return headers

    def _parse_completion_payload(
        self,
        payload: dict[str, Any],
        *,
        _prepared_config: tuple[str, str | None] | None = None,
    ) -> GatewayLLMResponse:
        configured_model, configured_provider = _prepared_config or (self.model, self.provider_hint)
        choices = payload.get("choices")
        first_choice = choices[0] if isinstance(choices, list) and choices else {}
        message = first_choice.get("message") if isinstance(first_choice, dict) else {}
        raw_content = message.get("content") if isinstance(message, dict) else None
        content = self._normalize_content(raw_content)

        usage_payload = payload.get("usage")
        cost_usd, cost_status = normalize_llm_cost_evidence(usage_payload, payload)
        quantity = _usage_quantity(usage_payload, payload)
        usage = GatewayUsage(
            prompt_tokens=quantity.prompt_tokens or 0,
            completion_tokens=quantity.completion_tokens or 0,
            total_tokens=quantity.total_tokens or 0,
            cost_usd=cost_usd,
            cost_status=cost_status,
            usage_status=quantity.status,
        )

        # Parse tool calls if present
        tool_calls: list[GatewayToolCall] | None = None
        raw_tool_calls = message.get("tool_calls") if isinstance(message, dict) else None
        if isinstance(raw_tool_calls, list) and raw_tool_calls:
            tool_calls = []
            for tc in raw_tool_calls:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                args_str = fn.get("arguments")
                error_envelope = None
                try:
                    if isinstance(args_str, str):
                        from .streaming import _parse_tool_arguments

                        args, error = _parse_tool_arguments(args_str)
                        if args is None:
                            raise ValueError(error)
                    elif isinstance(args_str, dict):
                        # Providers may return a decoded object instead of a JSON
                        # string. Neither path may carry a nonfinite number.
                        freeze_wire_object(args_str)
                        args = args_str
                    else:
                        raise ValueError("tool_arguments_not_object")
                except (ValueError, TypeError, RecursionError) as exc:
                    args = {}
                    error_envelope = _gateway_degraded(
                        operation="parse_tool_call_arguments",
                        reason="tool_call_arguments_parse_error",
                        exc=exc,
                        details={
                            "tool_call_id": str(tc.get("id", "")),
                            "tool_name": str(fn.get("name", "")),
                            "arguments_preview": (
                                args_str[:200]
                                if isinstance(args_str, str)
                                else str(type(args_str).__name__)
                            ),
                        },
                    )
                tool_calls.append(
                    GatewayToolCall(
                        id=str(tc.get("id", "")),
                        name=str(fn.get("name", "")),
                        arguments=args,
                        error_envelope=error_envelope,
                    )
                )

        return GatewayLLMResponse(
            content=content,
            usage=usage,
            model=str(payload.get("model") or configured_model),
            provider=_as_str(payload.get("provider")) or configured_provider,
            request_id=_as_str(payload.get("_gateway_request_id")),
            response_headers=(
                dict(payload.get("_gateway_response_headers"))
                if isinstance(payload.get("_gateway_response_headers"), dict)
                else None
            ),
            raw=payload,
            tool_calls=tool_calls,
        )

    def _normalize_content(self, value: Any) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts: list[str] = []
            for item in value:
                if isinstance(item, str):
                    parts.append(item)
                    continue
                if isinstance(item, dict):
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
            return "\n".join(parts)
        return ""


def _extract_usage_value(payload: Any, key: str) -> Any:
    if isinstance(payload, dict):
        return payload.get(key)
    return getattr(payload, key, None)


def _extract_present_usage_value(payload: Any, key: str) -> Any:
    """Return a present value, preserving explicit null separately from absence."""
    if isinstance(payload, dict):
        return payload.get(key, _NO_COST)
    if payload is not None and hasattr(payload, key):
        return getattr(payload, key)
    return _NO_COST


def _as_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(parsed, 0)


def _parse_gateway_token_value(
    payload: Any,
    key: str,
    alias: str | None = None,
) -> tuple[int | None, Literal["known", "missing", "invalid"]]:
    """Parse one present provider token count without truncating or zero-imputing."""
    raw = _extract_present_usage_value(payload, key)
    if raw is _NO_COST and alias is not None:
        raw = _extract_present_usage_value(payload, alias)
    if raw is _NO_COST:
        return None, "missing"
    parsed = _parse_nonnegative_integral_int(raw)
    return (parsed, "known") if parsed is not None else (None, "invalid")


def _parse_nonnegative_integral_int(value: Any) -> int | None:
    """Return an exact finite nonnegative integer from an accepted JSON primitive."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        return None
    try:
        exact = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, OverflowError, TypeError, ValueError):
        return None
    if not exact.is_finite() or exact < 0 or exact != exact.to_integral_value():
        return None
    try:
        return int(exact)
    except (OverflowError, ValueError):
        return None


def _parse_json_float(value: str) -> float | Decimal:
    """Preserve a nonzero JSON number when conversion to float underflows."""
    parsed = float(value)
    if parsed == 0.0:
        try:
            exact = Decimal(value)
        except InvalidOperation:
            return parsed
        if exact != 0:
            return exact
    return parsed


_NO_COST = object()


def _as_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _extract_error_code(raw_text: str) -> str | None:
    if not raw_text:
        return None
    try:
        decoded = json.loads(raw_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(decoded, dict):
        return None
    err = decoded.get("error")
    if isinstance(err, dict):
        code = _as_str(err.get("code") or err.get("type"))
        if code:
            return code
    return _as_str(decoded.get("code"))


def _parse_retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    delta = parsed - datetime.now(tz=UTC)
    return max(0.0, delta.total_seconds())


def _resolve_preset(
    request_preset: str | None,
    default_preset: str | None,
) -> str | None:
    for candidate in (request_preset, default_preset):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _merge_plugins(
    default_plugins: list[dict[str, Any]],
    request_plugins: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for source in (default_plugins, request_plugins or []):
        for plugin in source:
            if not isinstance(plugin, dict):
                continue
            plugin_id = _as_str(plugin.get("id")) or json.dumps(
                plugin,
                sort_keys=True,
                ensure_ascii=True,
                default=str,
            )
            if plugin_id in seen_ids:
                continue
            seen_ids.add(plugin_id)
            merged.append(dict(plugin))
    return merged


__all__ = [
    "GatewayLLMClient",
    "GatewayLLMResponse",
    "GatewayToolCall",
    "GatewayUsage",
]
