"""Multi-endpoint fallback router for LLM gateway calls."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace
from enum import Enum
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path

from .gateway_client import GatewayLLMClient, GatewayLLMResponse
from .prepared_request import (
    PreparedLLMRequest,
    PreparedLLMResult,
    freeze_wire_object,
    thaw_wire_object,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from polisyos.core.llm import LLMProducerOperationBinding

_FALLBACK_ROUTER_RUNTIME_ERRORS = (
    OSError,
    RuntimeError,
    TimeoutError,
    TypeError,
    ValueError,
)


class EndpointHealth(str, Enum):
    """Endpoint health public type."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


@dataclass(frozen=True)
class EndpointConfig:
    """Configuration for a single LLM gateway endpoint."""

    url: str
    api_key: str = ""
    model: str = ""
    provider_hint: str | None = None
    priority: int = 0  # lower = higher priority
    timeout_s: float = 60.0
    max_retries: int = 1
    preset: str | None = None
    default_plugins: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class GatewayDispatch:
    """Physical endpoint and required request capabilities at the POST boundary."""

    url: str
    provider: str | None
    model: str
    primary: bool
    timeout_s: float
    requires_tools: bool
    requires_response_format: bool
    attempt_id: str
    payload_sha256: str
    request_size_bytes: int
    max_completion_tokens: int | None
    operation_binding: LLMProducerOperationBinding | None = None
    estimated_prompt_tokens: int | None = None
    requires_json_schema: bool = False
    format_sha256: str | None = None
    tools_sha256: str | None = None


class GatewayRouteUnavailable(LLMSettlementOwnershipError):
    """One route is ineligible before dispatch, so another needs its own admission."""


def _require_selected_payload(wire: dict[str, Any], config: EndpointConfig, model: str) -> None:
    # The compatibility client accepts arbitrary provider extensions. A scoped
    # tariff and capability proof cover one completion at one named recipient.
    allowed = {
        "model",
        "messages",
        "response_format",
        "tools",
        "tool_choice",
        "stream",
        "temperature",
        "max_tokens",
        "seed",
        "metadata",
        "preset",
        "plugins",
    }
    output_format = wire.get("response_format")
    schema = output_format.get("json_schema") if isinstance(output_format, dict) else None
    strict_schema = (
        isinstance(schema, dict)
        and set(output_format) == {"type", "json_schema"}
        and output_format["type"] == "json_schema"
        and schema.get("strict") is True
        and isinstance(schema.get("schema"), dict)
        and bool(schema["schema"])
    )
    if (
        wire.keys() - allowed
        or wire.get("model") != config.model
        or model != config.model
        or wire.get("stream", False) is not False
        or wire.get("preset") != config.preset
        or wire.get("plugins", []) != list(config.default_plugins)
        or (wire.get("tool_choice") is not None and not wire.get("tools"))
        or (
            output_format is not None
            and output_format != {"type": "json_object"}
            and not strict_schema
        )
        or any(
            not isinstance(message, dict)
            or not isinstance(message.get("content", ""), (str, type(None)))
            for message in wire["messages"]
        )
    ):
        raise LLMSettlementOwnershipError("gateway_operation_payload_route_mismatch")


@dataclass
class _EndpointState:
    """Mutable health state for an endpoint."""

    config: EndpointConfig
    health: EndpointHealth = EndpointHealth.HEALTHY
    consecutive_failures: int = 0
    last_failure_time: float = 0.0
    failure_threshold: int = 3
    recovery_timeout_s: float = 60.0

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.health = EndpointHealth.HEALTHY

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        self.last_failure_time = time.monotonic()
        if self.consecutive_failures >= self.failure_threshold:
            self.health = EndpointHealth.UNHEALTHY

    def is_available(self, now: float | None = None) -> bool:
        """Return availability without mutating health state."""
        if self.health == EndpointHealth.HEALTHY:
            return True
        if self.health == EndpointHealth.UNHEALTHY:
            elapsed = (now if now is not None else time.monotonic()) - self.last_failure_time
            return elapsed >= self.recovery_timeout_s
        # DEGRADED — allow one probe request
        return True


class FallbackRouter:
    """Routes LLM calls through ordered endpoints with health tracking.

    Endpoints are tried in priority order (lower ``priority`` value first).
    When an endpoint fails, the router marks it unhealthy and falls through
    to the next one.  Unhealthy endpoints recover after ``recovery_timeout_s``.
    """

    def __init__(
        self,
        endpoints: list[EndpointConfig],
        *,
        failure_threshold: int = 3,
        recovery_timeout_s: float = 60.0,
        extra_headers: dict[str, str] | None = None,
        dispatch_admission: Callable[[GatewayDispatch], AbstractContextManager[None] | None]
        | None = None,
        dispatch_unknown: Callable[[GatewayDispatch], None] | None = None,
        operation_binding: LLMProducerOperationBinding | None = None,
    ) -> None:
        if not endpoints:
            raise ValueError("At least one endpoint must be provided")
        if operation_binding is not None and (len(endpoints) != 1 or dispatch_admission is None):
            raise LLMSettlementOwnershipError("gateway_exact_operation_route_required")
        sorted_eps = sorted(endpoints, key=lambda e: e.priority)
        self._states: list[_EndpointState] = [
            _EndpointState(
                config=ep,
                failure_threshold=failure_threshold,
                recovery_timeout_s=recovery_timeout_s,
            )
            for ep in sorted_eps
        ]
        self._extra_headers = dict(extra_headers or {})
        self._dispatch_admission = dispatch_admission
        self._dispatch_unknown = dispatch_unknown
        self._operation_binding = operation_binding
        self._lock = threading.Lock()

    def prepare_cache_request(
        self, *, model_override: str | None = None, **kwargs: Any
    ) -> PreparedLLMRequest:
        """Freeze the current ordered dispatch candidates; alternate success is not reused."""
        caller = thaw_wire_object(freeze_wire_object(kwargs))
        candidates: list[tuple[_EndpointState, GatewayLLMClient, PreparedLLMRequest]] = []
        for state in self._available_endpoints():
            cfg = state.config
            model = model_override or cfg.model or caller.get("model", "default")
            client = GatewayLLMClient(
                base_url=cfg.url,
                api_key=cfg.api_key,
                model=model,
                timeout_s=cfg.timeout_s,
                max_retries=cfg.max_retries if self._dispatch_admission is None else 0,
                provider_hint=cfg.provider_hint,
                extra_headers=self._extra_headers,
                preset=cfg.preset,
                default_plugins=[dict(plugin) for plugin in cfg.default_plugins],
            )
            if self._dispatch_admission is None:
                request = client.prepare_cache_request(**caller)
            else:
                request = self._prepare_managed_request(
                    client, state, caller, self._dispatch_admission
                )
            candidates.append((state, client, request))
        reusable = bool(candidates) and (
            self._dispatch_admission is None or candidates[0][0] is self._states[0]
        )
        identity = (
            candidates[0][2].identity
            if candidates
            else freeze_wire_object({"no_available_endpoint": True})
        )

        async def execute() -> PreparedLLMResult:
            last_error: Exception | None = None
            for index, (state, client, request) in enumerate(candidates):
                try:
                    result = await request.execute()
                    with self._lock:
                        state.record_success()
                    # A later endpoint or negotiated gateway payload cannot be
                    # promoted to the originally selected request's cache origin.
                    effective = (
                        identity if reusable and index == 0 and request.admits(result) else b""
                    )
                    return PreparedLLMResult(result.response, effective)
                except GatewayRouteUnavailable as exc:
                    last_error = exc
                except LLMSettlementOwnershipError:
                    # A source, role or route refusal is not an endpoint outage.
                    raise
                except _FALLBACK_ROUTER_RUNTIME_ERRORS as exc:
                    last_error = exc
                    with self._lock:
                        state.record_failure()
                    emit_degraded_path(
                        component="scientist.llm.fallback_router",
                        operation="generate",
                        reason="endpoint_request_failed",
                        exc=exc,
                        details={
                            "endpoint_url": state.config.url,
                            "provider_hint": state.config.provider_hint,
                            "priority": state.config.priority,
                        },
                    )
                finally:
                    await client.aclose()
            if isinstance(last_error, GatewayRouteUnavailable):
                raise GatewayRouteUnavailable("gateway_no_admitted_model_route") from last_error
            raise RuntimeError("All LLM endpoints exhausted") from last_error

        return PreparedLLMRequest(identity, execute, reusable)

    def _prepare_managed_request(
        self,
        client: GatewayLLMClient,
        state: _EndpointState,
        caller: dict[str, Any],
        admit: Callable[[GatewayDispatch], AbstractContextManager[None] | None],
    ) -> PreparedLLMRequest:
        cfg = state.config
        dispatched: GatewayDispatch | None = None

        def before_dispatch() -> AbstractContextManager[None] | None:
            nonlocal dispatched
            if request.wire_payload is None or request.dispatch_id is None:
                raise LLMSettlementOwnershipError("gateway_managed_wire_identity_missing")
            wire = thaw_wire_object(request.wire_payload)
            estimate = None
            if self._operation_binding is not None:
                from .token_estimator import estimate_scoped_prompt_tokens

                _require_selected_payload(wire, cfg, client.model)
                estimate = estimate_scoped_prompt_tokens(wire)
            timeout = caller.get("timeout")
            dispatch = GatewayDispatch(
                url=cfg.url,
                provider=cfg.provider_hint,
                model=client.model,
                primary=state is self._states[0],
                timeout_s=max(cfg.timeout_s if timeout is None else float(timeout), 1.0),
                requires_tools=bool(wire.get("tools")),
                requires_response_format=bool(wire.get("response_format")),
                attempt_id=request.dispatch_id,
                payload_sha256=sha256(request.wire_payload).hexdigest(),
                request_size_bytes=len(request.wire_payload),
                max_completion_tokens=wire.get("max_tokens"),
                operation_binding=self._operation_binding,
                estimated_prompt_tokens=estimate,
                format_sha256=(
                    sha256(freeze_wire_object(wire["response_format"])).hexdigest()
                    if self._operation_binding and wire.get("response_format")
                    else None
                ),
                tools_sha256=(
                    sha256(
                        freeze_wire_object(
                            {"tools": wire["tools"], "tool_choice": wire.get("tool_choice")}
                        )
                    ).hexdigest()
                    if self._operation_binding and wire.get("tools")
                    else None
                ),
                requires_json_schema=(
                    isinstance(wire.get("response_format"), dict)
                    and wire["response_format"].get("type") == "json_schema"
                ),
            )
            fence = admit(dispatch)
            dispatched = dispatch
            return fence

        request = client._prepare_completion_request(caller, before_dispatch=before_dispatch)

        async def execute() -> PreparedLLMResult:
            try:
                result = await request.execute()
                if (
                    dispatched is None
                    or not isinstance(result.response, GatewayLLMResponse)
                    or (result.response.raw or {}).get("model") != client.model
                ):
                    raise RuntimeError("gateway_managed_response_model_mismatch")
                if self._operation_binding is not None:
                    if not result.response.content.strip() and not result.response.tool_calls:
                        raise RuntimeError("gateway_operation_response_empty")
                    if result.response.tool_calls and (
                        not dispatched.requires_tools
                        or any(
                            call.error_envelope is not None or not call.id or not call.name
                            for call in result.response.tool_calls
                        )
                    ):
                        raise RuntimeError("gateway_operation_tool_call_not_admitted")
                return replace(
                    result,
                    response=replace(
                        result.response,
                        physical_attempt_id=dispatched.attempt_id,
                        physical_payload_sha256=dispatched.payload_sha256,
                    ),
                )
            except BaseException:
                if dispatched is not None and self._dispatch_unknown is not None:
                    self._dispatch_unknown(dispatched)
                raise

        return replace(request, execute=execute)

    def cache_request_identity(self, **kwargs: Any) -> dict[str, Any]:
        """Return the actual selected head request, including current availability."""
        return thaw_wire_object(self.prepare_cache_request(**kwargs).identity)

    async def generate(
        self, *, model_override: str | None = None, **kwargs: Any
    ) -> GatewayLLMResponse:
        """Execute the frozen current dispatch plan through its actual endpoints."""
        return (
            await self.prepare_cache_request(model_override=model_override, **kwargs).execute()
        ).response

    async def aclose(self) -> None:
        """No-op close hook for TracedLLMClient compatibility."""
        return None

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        """Fetch model IDs from the first available endpoint for preflight checks."""
        if self._operation_binding is not None:
            raise LLMSettlementOwnershipError("gateway_operation_discovery_not_admitted")

        last_error: Exception | None = None
        for state in self._available_endpoints():
            cfg = state.config
            client = GatewayLLMClient(
                base_url=cfg.url,
                api_key=cfg.api_key,
                model=cfg.model or "default",
                timeout_s=cfg.timeout_s,
                max_retries=cfg.max_retries,
                provider_hint=cfg.provider_hint,
                extra_headers=self._extra_headers,
                preset=cfg.preset,
                default_plugins=[dict(plugin) for plugin in cfg.default_plugins],
            )
            try:
                model_ids = await client.list_model_ids(timeout=timeout)
                with self._lock:
                    state.record_success()
                return model_ids
            except _FALLBACK_ROUTER_RUNTIME_ERRORS as exc:
                last_error = exc
                with self._lock:
                    state.record_failure()
                emit_degraded_path(
                    component="scientist.llm.fallback_router",
                    operation="list_model_ids",
                    reason="endpoint_model_catalog_failed",
                    exc=exc,
                    details={
                        "endpoint_url": cfg.url,
                        "provider_hint": cfg.provider_hint,
                        "priority": cfg.priority,
                    },
                )
            finally:
                await client.aclose()

        raise RuntimeError("All LLM endpoints exhausted for model catalog") from last_error

    def _available_endpoints(self) -> list[_EndpointState]:
        with self._lock:
            now = time.monotonic()
            available: list[_EndpointState] = []
            for state in self._states:
                if state.health == EndpointHealth.UNHEALTHY and state.is_available(now):
                    state.health = EndpointHealth.DEGRADED
                if state.is_available(now):
                    available.append(state)
            return available

    def endpoint_health(self) -> list[dict[str, Any]]:
        """Return current health status of all endpoints."""
        with self._lock:
            return [
                {
                    "url": s.config.url,
                    "health": s.health.value,
                    "consecutive_failures": s.consecutive_failures,
                    "priority": s.config.priority,
                }
                for s in self._states
            ]


__all__ = [
    "EndpointConfig",
    "EndpointHealth",
    "FallbackRouter",
    "GatewayDispatch",
    "GatewayRouteUnavailable",
]
