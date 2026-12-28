"""Multi-endpoint fallback router for LLM gateway calls."""

from __future__ import annotations

import asyncio
import contextlib
import math
import random
import threading
import time
import weakref
from collections import deque
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from enum import Enum
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal

from polisyos.core.llm import LLMSettlementOwnershipError, TracedLLMClient
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path

from .gateway_client import GatewayLLMClient, GatewayLLMResponse
from .prepared_request import (
    PreparedLLMRequest,
    PreparedLLMResult,
    freeze_wire_object,
    thaw_wire_object,
)

if TYPE_CHECKING:
    from asyncio import AbstractEventLoop, Future
    from collections.abc import AsyncIterator, Callable, Iterator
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


class FallbackDispatchUnrun(LLMSettlementOwnershipError):
    """A bounded local admission denied a request before its provider POST."""

    status: Literal["unrun"] = "unrun"
    reason: str
    retry_after_s: float | None

    def __init__(self, reason: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(f"llm_dispatch_unrun:{reason}")
        self.reason = reason
        self.retry_after_s = retry_after_s


class FallbackDispatchOutcomeUnknown(LLMSettlementOwnershipError):
    """A dispatched POST lost its response, so the router must not repeat it."""

    status: Literal["unknown"] = "unknown"
    reason: str

    def __init__(self, reason: str) -> None:
        super().__init__(f"llm_dispatch_outcome_unknown:{reason}")
        self.reason = reason


class LLMOperationRetryBudget:
    """Share one physical-attempt ceiling and monotonic deadline across LLM calls.

    A scope is opt-in. Nesting a different budget inside an active scope is
    refused so a tool loop or fallback profile cannot reset its parent's cap.
    The budget counts admitted physical sends, including sends with unknown
    outcomes, and never refunds a send after the transport boundary.
    """

    def __init__(
        self,
        *,
        max_physical_attempts: int,
        timeout_s: float,
        retry_base_s: float = 0.05,
        retry_max_s: float = 1.0,
        jitter_fraction: float = 0.25,
    ) -> None:
        if type(max_physical_attempts) is not int or max_physical_attempts < 1:
            raise ValueError("llm_retry_budget_attempt_limit_invalid")
        if (
            not all(math.isfinite(value) for value in (timeout_s, retry_base_s, retry_max_s))
            or timeout_s <= 0
            or retry_base_s < 0
            or retry_max_s < retry_base_s
        ):
            raise ValueError("llm_retry_budget_time_bounds_invalid")
        if not 0 <= jitter_fraction <= 1:
            raise ValueError("llm_retry_budget_jitter_invalid")
        self.max_physical_attempts = max_physical_attempts
        self.deadline_monotonic = time.monotonic() + timeout_s
        self.retry_base_s = retry_base_s
        self.retry_max_s = retry_max_s
        self.jitter_fraction = jitter_fraction
        self._used = 0
        self._reserved = 0
        self._lock = threading.Lock()

    @property
    def attempts_used(self) -> int:
        """Return admitted physical sends, including ambiguous outcomes."""
        with self._lock:
            return self._used

    @property
    def remaining_s(self) -> float:
        """Return the nonnegative time left in this logical operation."""
        return max(0.0, self.deadline_monotonic - time.monotonic())

    @contextlib.contextmanager
    def scope(self) -> Iterator[LLMOperationRetryBudget]:
        """Bind this budget through awaits and nested router/model calls."""
        token = self._bind()
        try:
            yield self
        finally:
            _CURRENT_OPERATION_RETRY_BUDGET.reset(token)

    @contextlib.asynccontextmanager
    async def async_scope(self) -> AsyncIterator[LLMOperationRetryBudget]:
        """Bind the budget and enforce its deadline across an async logical operation."""
        token = self._bind()
        try:
            async with asyncio.timeout(self.remaining_s):
                yield self
        finally:
            _CURRENT_OPERATION_RETRY_BUDGET.reset(token)

    def _bind(self) -> Token[LLMOperationRetryBudget | None]:
        """Bind the active task context without allowing a nested cap reset."""
        current = _CURRENT_OPERATION_RETRY_BUDGET.get()
        if current is not None and current is not self:
            raise ValueError("llm_retry_budget_scope_replacement_refused")
        return _CURRENT_OPERATION_RETRY_BUDGET.set(self)

    def assert_attempt_available(self) -> None:
        """Fail before waiting when the logical operation has no send left."""
        with self._lock:
            if time.monotonic() >= self.deadline_monotonic:
                raise FallbackDispatchUnrun("operation_deadline")
            if self._used + self._reserved >= self.max_physical_attempts:
                raise FallbackDispatchUnrun("physical_attempt_limit")

    def reserve_attempt(self) -> _PhysicalAttemptReservation:
        """Reserve one attempt atomically before route admission is evaluated."""
        with self._lock:
            if time.monotonic() >= self.deadline_monotonic:
                raise FallbackDispatchUnrun("operation_deadline")
            if self._used + self._reserved >= self.max_physical_attempts:
                raise FallbackDispatchUnrun("physical_attempt_limit")
            self._reserved += 1
        return _PhysicalAttemptReservation(self)

    def _commit_attempt(self) -> None:
        with self._lock:
            self._reserved -= 1
            self._used += 1

    def _rollback_attempt(self) -> None:
        with self._lock:
            self._reserved -= 1

    async def wait_before_retry(self, retry_after_s: float | None) -> None:
        """Wait under the shared deadline, respecting server delay and jitter."""
        self.assert_attempt_available()
        used = self.attempts_used
        doublings = max(used - 1, 0)
        if self.retry_base_s == 0:
            exponential = 0.0
        else:
            _, base_exponent = math.frexp(self.retry_base_s)
            _, max_exponent = math.frexp(self.retry_max_s)
            exponential = (
                self.retry_max_s
                if doublings > max_exponent - base_exponent
                else min(self.retry_max_s, math.ldexp(self.retry_base_s, doublings))
            )
        delay_floor = max(0.0, retry_after_s or 0.0, exponential)
        jitter_max = min(delay_floor, self.retry_max_s) * self.jitter_fraction
        delay = delay_floor + random.uniform(0.0, jitter_max)
        remaining = self.remaining_s
        if remaining <= delay:
            raise FallbackDispatchUnrun(
                "operation_deadline_before_retry",
                retry_after_s=delay,
            )
        if delay:
            await asyncio.sleep(delay)
        if self.remaining_s <= 0:
            raise FallbackDispatchUnrun("operation_deadline")


class _PhysicalAttemptReservation:
    """A pre-send attempt reservation that can roll back only before admission."""

    def __init__(self, budget: LLMOperationRetryBudget) -> None:
        self._budget = budget
        self._finished = False

    def commit(self) -> None:
        if self._finished:
            raise RuntimeError("llm_attempt_reservation_already_finished")
        self._finished = True
        self._budget._commit_attempt()

    def rollback(self) -> None:
        if not self._finished:
            self._finished = True
            self._budget._rollback_attempt()


_CURRENT_OPERATION_RETRY_BUDGET: ContextVar[LLMOperationRetryBudget | None] = ContextVar(
    "polisyos_llm_operation_retry_budget",
    default=None,
)


@dataclass
class _RecipientConcurrencyState:
    """One event-loop-local state for an exact profile and endpoint recipient."""

    loop_ref: weakref.ReferenceType[AbstractEventLoop]
    limit: int
    active: int
    last_adjustment: float
    successes: int = 0
    waiters: deque[Future[bool]] = field(default_factory=deque)


class AdaptiveRecipientController:
    """Bound one process's per-profile, per-endpoint concurrency and wait queue.

    Values are local controls, not cluster capacity or provider SLO claims. A
    shared controller must be used by routers in the same async event loop.
    """

    def __init__(
        self,
        *,
        min_concurrency: int = 1,
        max_concurrency: int = 8,
        max_queue: int = 32,
        queue_timeout_s: float = 5.0,
        success_window: int = 8,
        stabilization_s: float = 10.0,
        decrease_factor: float = 0.5,
    ) -> None:
        if (
            type(min_concurrency) is not int
            or type(max_concurrency) is not int
            or min_concurrency < 1
            or max_concurrency < min_concurrency
        ):
            raise ValueError("llm_recipient_concurrency_bounds_invalid")
        if type(max_queue) is not int or max_queue < 0:
            raise ValueError("llm_recipient_queue_bound_invalid")
        if queue_timeout_s <= 0 or stabilization_s < 0:
            raise ValueError("llm_recipient_time_bounds_invalid")
        if type(success_window) is not int or success_window < 1:
            raise ValueError("llm_recipient_success_window_invalid")
        if not 0 < decrease_factor < 1:
            raise ValueError("llm_recipient_decrease_factor_invalid")
        self.min_concurrency = min_concurrency
        self.max_concurrency = max_concurrency
        self.max_queue = max_queue
        self.queue_timeout_s = queue_timeout_s
        self.success_window = success_window
        self.stabilization_s = stabilization_s
        self.decrease_factor = decrease_factor
        self._states: dict[tuple[str, str], _RecipientConcurrencyState] = {}

    async def acquire(
        self,
        *,
        profile_id: str,
        endpoint_fingerprint: str,
        deadline_monotonic: float | None = None,
    ) -> _RecipientConcurrencyLease:
        """Acquire a slot, or reject a full/expired queue before provider POST."""
        if not profile_id.strip() or not endpoint_fingerprint:
            raise ValueError("llm_recipient_identity_missing")
        loop = asyncio.get_running_loop()
        key = (profile_id, endpoint_fingerprint)
        state = self._states.get(key)
        now = time.monotonic()
        if state is None:
            state = _RecipientConcurrencyState(
                loop_ref=weakref.ref(loop),
                limit=self.min_concurrency,
                active=0,
                last_adjustment=now,
            )
            self._states[key] = state
        elif state.loop_ref() is not loop:
            raise RuntimeError("llm_recipient_controller_event_loop_mismatch")

        waiters = state.waiters
        if state.active < state.limit and not waiters:
            state.active += 1
            return _RecipientConcurrencyLease(self, key, state)
        if len(waiters) >= self.max_queue:
            raise FallbackDispatchUnrun(
                "recipient_queue_full",
                retry_after_s=self.queue_timeout_s,
            )

        future: Future[bool] = loop.create_future()
        waiters.append(future)
        timeout = self.queue_timeout_s
        if deadline_monotonic is not None:
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                waiters.remove(future)
                raise FallbackDispatchUnrun("operation_deadline")
            timeout = min(timeout, remaining)
        try:
            await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
            return _RecipientConcurrencyLease(self, key, state)
        except TimeoutError as exc:
            if future.done() and not future.cancelled() and future.result():
                return _RecipientConcurrencyLease(self, key, state)
            if future in waiters:
                waiters.remove(future)
            reason = (
                "operation_deadline"
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic
                else "recipient_queue_timeout"
            )
            raise FallbackDispatchUnrun(
                reason,
                retry_after_s=self.queue_timeout_s,
            ) from exc
        except asyncio.CancelledError:
            if future in waiters:
                waiters.remove(future)
            elif future.done() and not future.cancelled() and future.result():
                state.active -= 1
                self._wake_waiters(state)
            raise

    def snapshot(self, *, profile_id: str, endpoint_fingerprint: str) -> dict[str, int]:
        """Return the current local slot/queue state for semantic tests and diagnostics."""
        state = self._states.get((profile_id, endpoint_fingerprint))
        if state is None:
            return {"limit": self.min_concurrency, "active": 0, "queued": 0}
        return {
            "limit": state.limit,
            "active": state.active,
            "queued": len(state.waiters),
        }

    def _finish(
        self,
        state: _RecipientConcurrencyState,
        *,
        success: bool | None,
    ) -> None:
        if success is True:
            state.successes += 1
            now = time.monotonic()
            if (
                state.limit < self.max_concurrency
                and state.successes >= self.success_window
                and now - state.last_adjustment >= self.stabilization_s
            ):
                state.limit += 1
                state.successes = 0
                state.last_adjustment = now
        elif success is False:
            state.limit = max(
                self.min_concurrency,
                int(state.limit * self.decrease_factor),
            )
            state.successes = 0
            state.last_adjustment = time.monotonic()
        state.active -= 1
        if state.active < 0:  # pragma: no cover - lease guards double release
            raise RuntimeError("llm_recipient_active_slot_underflow")
        self._wake_waiters(state)

    @staticmethod
    def _wake_waiters(state: _RecipientConcurrencyState) -> None:
        waiters = state.waiters
        while state.active < state.limit and waiters:
            future = waiters.popleft()
            if future.cancelled() or future.done():
                continue
            state.active += 1
            future.set_result(True)


class _RecipientConcurrencyLease:
    """Release one adaptive slot and update AIMD from a completed route result."""

    def __init__(
        self,
        controller: AdaptiveRecipientController,
        key: tuple[str, str],
        state: _RecipientConcurrencyState,
    ) -> None:
        self._controller = controller
        self._key = key
        self._state = state
        self._finished = False

    async def finish(self, success: bool | None) -> None:
        if self._finished:
            return
        self._finished = True
        self._controller._finish(self._state, success=success)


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
    blocked_until_monotonic: float = 0.0
    failure_threshold: int = 3
    recovery_timeout_s: float = 60.0

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.health = EndpointHealth.HEALTHY

    def record_failure(self, *, retry_after_s: float | None = None) -> None:
        self.consecutive_failures += 1
        self.last_failure_time = time.monotonic()
        if retry_after_s is not None:
            self.blocked_until_monotonic = max(
                self.blocked_until_monotonic,
                self.last_failure_time + min(max(retry_after_s, 0.0), 3600.0),
            )
        if self.consecutive_failures >= self.failure_threshold:
            self.health = EndpointHealth.UNHEALTHY

    def is_available(self, now: float | None = None) -> bool:
        """Return availability without mutating health state."""
        current = now if now is not None else time.monotonic()
        if current < self.blocked_until_monotonic:
            return False
        if self.health == EndpointHealth.HEALTHY:
            return True
        if self.health == EndpointHealth.UNHEALTHY:
            elapsed = current - self.last_failure_time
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
        operation_retry_budget: LLMOperationRetryBudget | None = None,
        profile_id: str | None = None,
        recipient_controller: AdaptiveRecipientController | None = None,
    ) -> None:
        if not endpoints:
            raise ValueError("At least one endpoint must be provided")
        if operation_binding is not None and (len(endpoints) != 1 or dispatch_admission is None):
            raise LLMSettlementOwnershipError("gateway_exact_operation_route_required")
        if (
            operation_binding is not None
            and profile_id is not None
            and profile_id != operation_binding.profile_id
        ):
            raise LLMSettlementOwnershipError("llm_recipient_profile_binding_mismatch")
        resolved_profile_id = (
            operation_binding.profile_id if operation_binding is not None else profile_id
        )
        if recipient_controller is not None and (
            not isinstance(resolved_profile_id, str) or not resolved_profile_id.strip()
        ):
            raise ValueError("llm_recipient_profile_id_required")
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
        if operation_retry_budget is not None and type(operation_retry_budget) is not (
            LLMOperationRetryBudget
        ):
            raise TypeError("llm_retry_budget_untyped")
        self._operation_retry_budget = operation_retry_budget
        self._profile_id = resolved_profile_id
        self._recipient_controller = recipient_controller
        self._lock = threading.Lock()

    def prepare_cache_request(
        self, *, model_override: str | None = None, **kwargs: Any
    ) -> PreparedLLMRequest:
        """Freeze the current ordered dispatch candidates; alternate success is not reused."""
        caller = thaw_wire_object(freeze_wire_object(kwargs))
        operation_budget = _CURRENT_OPERATION_RETRY_BUDGET.get() or self._operation_retry_budget
        candidates: list[tuple[_EndpointState, GatewayLLMClient, PreparedLLMRequest]] = []
        for state in self._available_endpoints():
            cfg = state.config
            model = model_override or cfg.model or caller.get("model", "default")
            single_dispatch = self._dispatch_admission is not None or operation_budget is not None
            client = GatewayLLMClient(
                base_url=cfg.url,
                api_key=cfg.api_key,
                model=model,
                timeout_s=cfg.timeout_s,
                max_retries=cfg.max_retries if not single_dispatch else 0,
                provider_hint=cfg.provider_hint,
                extra_headers=self._extra_headers,
                preset=cfg.preset,
                default_plugins=[dict(plugin) for plugin in cfg.default_plugins],
            )
            if not single_dispatch:
                request = client.prepare_cache_request(**caller)
            else:
                request = self._prepare_managed_request(
                    client,
                    state,
                    caller,
                    self._dispatch_admission,
                    operation_budget=operation_budget,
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
            retry_delay_s: float | None = None
            should_wait_before_retry = False
            recipient_controller = self._recipient_controller
            recipient_profile_id = self._profile_id
            if self._operation_binding is not None:
                recipient_profile_id = self._operation_binding.profile_id
                if recipient_controller is None:
                    recipient_controller = _current_recipient_controller()
            if not candidates and (
                operation_budget is not None or recipient_controller is not None
            ):
                raise FallbackDispatchUnrun("no_available_recipient")
            for index, (state, client, request) in enumerate(candidates):
                if operation_budget is not None and index and should_wait_before_retry:
                    await operation_budget.wait_before_retry(retry_delay_s)
                    should_wait_before_retry = False
                    retry_delay_s = None
                lease: _RecipientConcurrencyLease | None = None
                outcome: bool | None = None
                try:
                    if recipient_controller is not None:
                        if recipient_profile_id is None:  # pragma: no cover - constructor invariant
                            raise RuntimeError("llm_recipient_profile_id_missing")
                        lease = await recipient_controller.acquire(
                            profile_id=recipient_profile_id,
                            endpoint_fingerprint=_recipient_endpoint_fingerprint(
                                state.config, client.model
                            )
                            if self._operation_binding is None
                            else self._operation_binding.endpoint_fingerprint,
                            deadline_monotonic=(
                                operation_budget.deadline_monotonic
                                if operation_budget is not None
                                else None
                            ),
                        )
                    result = await request.execute()
                    outcome = True
                    with self._lock:
                        state.record_success()
                    # A later endpoint or negotiated gateway payload cannot be
                    # promoted to the originally selected request's cache origin.
                    effective = (
                        identity if reusable and index == 0 and request.admits(result) else b""
                    )
                    return PreparedLLMResult(result.response, effective)
                except FallbackDispatchOutcomeUnknown:
                    outcome = False
                    raise
                except FallbackDispatchUnrun:
                    raise
                except GatewayRouteUnavailable as exc:
                    last_error = exc
                except LLMSettlementOwnershipError:
                    # A source, role or route refusal is not an endpoint outage.
                    raise
                except _FALLBACK_ROUTER_RUNTIME_ERRORS as exc:
                    last_error = exc
                    outcome = False if _is_congestion_failure(exc) else None
                    should_wait_before_retry = _is_retryable_route_failure(exc)
                    retry_delay_s = _retry_after_seconds(exc)
                    with self._lock:
                        state.record_failure(
                            retry_after_s=(
                                retry_delay_s
                                if operation_budget is not None
                                or self._recipient_controller is not None
                                else None
                            )
                        )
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
                    if lease is not None:
                        await lease.finish(outcome)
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
        admit: Callable[[GatewayDispatch], AbstractContextManager[None] | None] | None,
        *,
        operation_budget: LLMOperationRetryBudget | None,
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
            if (
                self._operation_binding is not None
                and self._operation_binding.input_sha256 != f"sha256:{dispatch.payload_sha256}"
            ):
                # The operation binding is a one-body admission. A later tool
                # turn needs a new owner that pins its changed transcript before
                # any budget reservation or route admission can occur.
                raise LLMSettlementOwnershipError("gateway_operation_payload_binding_mismatch")
            reservation = (
                operation_budget.reserve_attempt() if operation_budget is not None else None
            )
            try:
                fence = admit(dispatch) if admit is not None else None
                # Admission may wait on a durable account lock.  Its earlier
                # time check does not authorize a POST after the shared
                # operation deadline has elapsed during that wait.
                if operation_budget is not None and operation_budget.remaining_s <= 0:
                    raise FallbackDispatchUnrun("operation_deadline")
            except BaseException:
                if reservation is not None:
                    reservation.rollback()
                raise
            if reservation is not None:
                reservation.commit()
            dispatched = dispatch
            return fence

        request = client._prepare_completion_request(caller, before_dispatch=before_dispatch)

        async def execute() -> PreparedLLMResult:
            try:
                if operation_budget is None:
                    result = await request.execute()
                else:
                    remaining = operation_budget.remaining_s
                    if remaining <= 0:
                        raise FallbackDispatchUnrun("operation_deadline")
                    try:
                        result = await asyncio.wait_for(request.execute(), timeout=remaining)
                    except TimeoutError as exc:
                        if dispatched is None:
                            raise FallbackDispatchUnrun("operation_deadline") from exc
                        raise
                if (
                    dispatched is None
                    or not isinstance(result.response, GatewayLLMResponse)
                    or (result.response.raw or {}).get("model") != client.model
                ):
                    raise RuntimeError("gateway_managed_response_model_mismatch")
                if self._operation_binding is not None:
                    # A context-candidate consumer can preserve the exact provider
                    # observation and decide whether its content is usable. Generic
                    # bound operations still reject an empty result here.
                    context_candidate_observation = (
                        self._operation_binding.operation_ref.kind
                        == "runtime.model_context.operation_binding.operation"
                    )
                    if (
                        not result.response.content.strip()
                        and not result.response.tool_calls
                        and not context_candidate_observation
                    ):
                        raise RuntimeError("gateway_operation_response_empty")
                    if result.response.tool_calls and (
                        not dispatched.requires_tools
                        or any(
                            call.error_envelope is not None or not call.id or not call.name
                            for call in result.response.tool_calls
                        )
                    ):
                        raise RuntimeError("gateway_operation_tool_call_not_admitted")
                else:
                    TracedLLMClient.record_managed_dispatch(
                        dispatched.attempt_id,
                        dispatched.payload_sha256,
                    )
                return replace(
                    result,
                    response=replace(
                        result.response,
                        physical_attempt_id=dispatched.attempt_id,
                        physical_payload_sha256=dispatched.payload_sha256,
                    ),
                )
            except BaseException as exc:
                if dispatched is not None and self._dispatch_unknown is not None:
                    self._dispatch_unknown(dispatched)
                # A route's own admission is sufficient to make a missing
                # response ambiguous, even outside a logical retry scope.
                if dispatched is not None and _is_ambiguous_dispatch_failure(exc):
                    raise FallbackDispatchOutcomeUnknown("provider_post_response_missing") from exc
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


_RECIPIENT_CONTROLLER_BY_LOOP: weakref.WeakKeyDictionary[
    AbstractEventLoop, AdaptiveRecipientController
] = weakref.WeakKeyDictionary()
_RECIPIENT_CONTROLLER_LOCK = threading.Lock()


def _current_recipient_controller() -> AdaptiveRecipientController:
    """Return a shared, weakly loop-owned controller for exact bound operations."""
    loop = asyncio.get_running_loop()
    with _RECIPIENT_CONTROLLER_LOCK:
        controller = _RECIPIENT_CONTROLLER_BY_LOOP.get(loop)
        if controller is None:
            controller = AdaptiveRecipientController()
            _RECIPIENT_CONTROLLER_BY_LOOP[loop] = controller
        return controller


def _recipient_endpoint_fingerprint(config: EndpointConfig, model: str) -> str:
    """Fingerprint route identity without incorporating endpoint credentials."""
    identity = {
        "url": config.url.rstrip("/"),
        "provider": config.provider_hint,
        "model": model,
    }
    return sha256(freeze_wire_object(identity)).hexdigest()


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Return an acyclic exception cause chain for transport classification."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _http_status(exc: BaseException) -> int | None:
    for item in _exception_chain(exc):
        status = getattr(item, "status", None)
        if type(status) is int:
            return status
    return None


def _retry_after_seconds(exc: BaseException) -> float | None:
    for item in _exception_chain(exc):
        value = getattr(item, "retry_after_s", None)
        if isinstance(value, (int, float)) and value >= 0:
            return min(float(value), 3600.0)
    return None


def _is_retryable_route_failure(exc: BaseException) -> bool:
    status = _http_status(exc)
    if status is not None:
        return status == 429 or status >= 500
    return any(
        isinstance(item, (OSError, TimeoutError, RuntimeError)) for item in _exception_chain(exc)
    )


def _is_congestion_failure(exc: BaseException) -> bool:
    status = _http_status(exc)
    if status is not None:
        return status == 429 or status >= 500
    return any(
        isinstance(item, (OSError, TimeoutError, RuntimeError)) for item in _exception_chain(exc)
    )


def _is_ambiguous_dispatch_failure(exc: BaseException) -> bool:
    status = _http_status(exc)
    if status is not None:
        return status in {408, 504, 522}
    if isinstance(exc, asyncio.CancelledError):
        return False
    return any(isinstance(item, (OSError, TimeoutError)) for item in _exception_chain(exc))


__all__ = [
    "EndpointConfig",
    "EndpointHealth",
    "FallbackRouter",
    "GatewayDispatch",
    "GatewayRouteUnavailable",
]
