"""Factory helpers for creating traced gateway-backed LLM clients."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from polisyos.core.llm import LLMProducerIntent, LLMSettlementOwnershipError
from polisyos.core.llm.cache_settlement import session_for_cache_client
from polisyos.core.llm.sanitization import PromptSanitizer
from polisyos.core.llm.traced_client import (
    TracedLLMClient,
    _ManagedDirectDispatchRefusalError,
    _ManagedDirectProducerTransport,
)

from .fallback_router import (
    EndpointConfig,
    FallbackDispatchOutcomeUnknown,
    FallbackRouter,
    GatewayDispatch,
)
from .gateway_client import GatewayLLMClient, _is_complete_tool_finish
from .prompt_cache import (
    CacheReusePrincipal,
    CachingLLMClient,
    InMemoryPromptCache,
    PromptCacheProtocol,
)
from .simulated_gateway import DEFAULT_SIMULATED_MODEL_IDS, SimulatedGatewayLLMClient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager

    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import (
        ConnectionProbeProfile,
        ContextProbeProfile,
        LLMProducerOperationBinding,
        LLMSettledResponse,
    )
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

    from .dispatch_budget import GatewayRouteBudget
    from .profiles.models import ModelProfile
    from .profiles.registry import ModelProfileRegistry
    from .prompt_cache import CacheReuseAuthorizer, CacheReuseGuard


@dataclass(slots=True)
class _AdmissionTicket:
    started: bool = False
    finished: bool = False
    waiter_done: bool = False
    cancelled: bool = False


@dataclass(slots=True)
class _AdmissionState:
    lock: Any = field(default_factory=threading.Lock)
    active: bool = True
    failed: bool = False
    tickets: dict[int, _AdmissionTicket] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _GatewayCacheReuseScope:
    """One job's dependencies and short-lock admission state, never an I/O lock."""

    authorizer: CacheReuseAuthorizer | None
    principal: CacheReusePrincipal | None
    context: Mapping[str, Any] | None
    cache: PromptCacheProtocol | None
    run_id: str
    settlement_store: BudgetMiddleware
    reuse_guard: CacheReuseGuard
    validate_admission: Callable[[], None] | None
    intent_observer: Callable[[LLMProducerIntent, object], None] | None
    on_close: Callable[[bool], None] | None
    validate_direct_dispatch: Callable[[Literal["scope", "transport"]], None] | None
    state: _AdmissionState = field(default_factory=_AdmissionState)


_GATEWAY_CACHE_REUSE_SCOPE: ContextVar[_GatewayCacheReuseScope | None] = ContextVar(
    "gateway_cache_reuse_scope", default=None
)


@contextmanager
def _gateway_cache_reuse_scope(
    *,
    authorizer: CacheReuseAuthorizer | None,
    principal: CacheReusePrincipal | None,
    context: Mapping[str, Any] | None,
    cache: PromptCacheProtocol | None,
    run_id: str,
    settlement_store: BudgetMiddleware,
    reuse_guard: CacheReuseGuard,
    validate_admission: Callable[[], None] | None = None,
    intent_observer: Callable[[LLMProducerIntent, object], None] | None = None,
    on_close: Callable[[bool], None] | None = None,
    validate_direct_dispatch: Callable[[Literal["scope", "transport"]], None] | None = None,
) -> Iterator[None]:
    """Close admission without waiting for a timed-out dependency thread."""
    scope = _GatewayCacheReuseScope(
        authorizer,
        principal,
        context,
        cache,
        run_id,
        settlement_store,
        reuse_guard,
        validate_admission,
        intent_observer,
        on_close,
        validate_direct_dispatch,
    )
    token = _GATEWAY_CACHE_REUSE_SCOPE.set(scope)
    try:
        yield
    finally:
        with scope.state.lock:
            scope.state.active = False
            pending = any(not ticket.finished for ticket in scope.state.tickets.values())
            complete = not scope.state.failed and not pending
            for ticket in scope.state.tickets.values():
                ticket.cancelled = True
        try:
            if scope.on_close is not None:
                scope.on_close(complete)
        finally:
            _GATEWAY_CACHE_REUSE_SCOPE.reset(token)


# The stable Scientist facade exposes this same context manager. Keep the
# private name for existing callers without introducing another admission law.
gateway_cache_reuse_scope = _gateway_cache_reuse_scope


def _execute_scope_ticket[T](
    scope: _GatewayCacheReuseScope,
    operation: Callable[[], T],
    *,
    bounded: bool,
) -> T:
    state = scope.state
    ticket = _AdmissionTicket()
    with state.lock:
        if not state.active:
            raise LLMSettlementOwnershipError("producer_job_scope_closed")
        if scope.settlement_store is None:
            raise LLMSettlementOwnershipError("producer_job_ledger_unavailable")
        state.tickets[id(ticket)] = ticket

    def checked() -> T:
        with state.lock:
            if ticket.cancelled or not state.active:
                raise LLMSettlementOwnershipError("producer_job_scope_closed")
            ticket.started = True
        try:
            result = operation()
            with state.lock:
                if ticket.cancelled or not state.active:
                    raise LLMSettlementOwnershipError("producer_job_scope_closed")
            return result
        finally:
            with state.lock:
                ticket.finished = True
                if ticket.waiter_done:
                    state.tickets.pop(id(ticket), None)

    try:
        return scope.reuse_guard(checked) if bounded else checked()
    except BaseException:
        with state.lock:
            state.failed = True
            ticket.cancelled = True
        raise
    finally:
        with state.lock:
            ticket.waiter_done = True
            # A cancelled queued callback is permitted to run only its closed
            # check later; do not retain one record per never-started timeout.
            if not ticket.started:
                ticket.finished = True
            if ticket.finished:
                state.tickets.pop(id(ticket), None)


def _current_producer_admission[T](
    scope: _GatewayCacheReuseScope,
    operation: Callable[[], T],
) -> T:
    def admitted() -> T:
        if scope.validate_admission is not None:
            scope.validate_admission()
        result = operation()
        if scope.validate_admission is not None:
            scope.validate_admission()
        return result

    return _execute_scope_ticket(scope, admitted, bounded=False)


def _current_cache_reuse_admission[T](
    scope: _GatewayCacheReuseScope,
    operation: Callable[[], T],
) -> T:
    return _current_producer_admission(
        scope, lambda: _execute_scope_ticket(scope, operation, bounded=True)
    )


def _current_producer_begin_executor[T](
    scope: _GatewayCacheReuseScope,
    operation: Callable[[], T],
) -> T:
    return _execute_scope_ticket(scope, operation, bounded=True)


def _admit_scoped_gateway_dispatch(
    scope: _GatewayCacheReuseScope,
    admit_route: Callable[[GatewayDispatch], AbstractContextManager[None] | None] | None,
    dispatch: GatewayDispatch,
) -> AbstractContextManager[None] | None:
    if not dispatch.primary and admit_route is None:
        raise LLMSettlementOwnershipError("producer_gateway_alternate_route_not_admitted")
    operation = partial(admit_route, dispatch) if admit_route is not None else lambda: None
    try:
        return _current_producer_admission(scope, operation)
    except LLMSettlementOwnershipError:
        raise
    except Exception as exc:
        raise LLMSettlementOwnershipError("producer_gateway_dispatch_refused") from exc


def _direct_producer_transport(
    scope: _GatewayCacheReuseScope | None, client: object
) -> _ManagedDirectProducerTransport | None:
    """Select the no-retry Gateway only for an owner with both full begin checks."""
    if (
        scope is None
        or type(client) is not GatewayLLMClient
        or client.max_retries != 0
        or scope.validate_admission is None
        or scope.intent_observer is None
        or scope.validate_direct_dispatch is None
        or any(
            item is not None
            for item in (scope.authorizer, scope.principal, scope.context, scope.cache)
        )
    ):
        return None
    validate = scope.validate_direct_dispatch

    def guard[T](operation: Callable[[], T]) -> T:
        def admitted() -> T:
            validate("scope")
            result = operation()
            validate("scope")
            return result

        try:
            return _execute_scope_ticket(scope, admitted, bounded=False)
        except LLMSettlementOwnershipError:
            raise
        except Exception as exc:
            raise LLMSettlementOwnershipError("producer_managed_direct_admission_failed") from exc

    def before_dispatch() -> None:
        try:
            _execute_scope_ticket(scope, partial(validate, "transport"), bounded=False)
        except Exception as exc:
            raise _ManagedDirectDispatchRefusalError(
                "producer_managed_direct_dispatch_refused"
            ) from exc

    return _ManagedDirectProducerTransport(
        client,
        guard,
        partial(client._generate_single_dispatch, before_dispatch=before_dispatch),
    )


def _as_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def is_llm_simulation_mode_enabled() -> bool:
    """Read the current simulation flag with the factory's boolean semantics."""
    return _as_bool(os.getenv("POLISYOS_LLM_SIMULATION_MODE"), default=False)


def _is_plausible_gateway_api_key(value: str) -> bool:
    key = value.strip()
    return key.startswith("sk-") and len(key) >= 16 and not any(char.isspace() for char in key)


def _load_gateway_dotenv() -> None:
    """Load gateway env values from a local .env file without overriding env."""

    for path in _candidate_dotenv_paths():
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, raw_value = line.split("=", 1)
            key = key.strip()
            if not key or key in os.environ:
                continue
            value = raw_value.strip().strip('"').strip("'")
            os.environ[key] = value
        return


def _candidate_dotenv_paths() -> tuple[Path, ...]:
    cwd = Path.cwd()
    module_root = Path(__file__).resolve().parents[5]
    return (
        cwd / ".env",
        cwd.parent / ".env",
        module_root / ".env",
        module_root.parent / ".env",
    )


@dataclass(frozen=True)
class GatewayLLMConfig:
    """Runtime configuration for gateway-backed LLM calls."""

    base_url: str
    api_key: str
    timeout_s: float = 60.0
    max_retries: int = 1
    default_provider: str | None = None
    capture_prompt: bool = False
    max_prompt_length: int = 200
    # Fallback routing
    fallback_urls: tuple[str, ...] = ()
    # Prompt caching
    cache_ttl_s: float = 300.0
    cache_maxsize: int = 128
    # Provider policy
    default_preset: str | None = None
    enable_privacy_sanitization_plugin: bool = False
    # First-party sanitization
    enable_prompt_sanitizer: bool = True
    profile_registry: ModelProfileRegistry | None = field(default=None, repr=False, compare=False)
    current_probe_grant: Callable[[], SelectedArtifactRef | None] | None = field(
        default=None, repr=False, compare=False
    )

    def _plugins(self) -> tuple[dict[str, Any], ...]:
        return ({"id": "privacy-sanitization"},) if self.enable_privacy_sanitization_plugin else ()

    @staticmethod
    def synthetic_chat_probe(
        *,
        profile: Literal["standard", "large", "parametric"] = "standard",
        spec: ConnectionProbeProfile | None = None,
        max_request_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Select a closed connection trial. A larger ceiling needs its own wire grant."""
        if profile == "parametric":
            from polisyos.core.llm import ConnectionProbeProfile

            if type(spec) is not ConnectionProbeProfile or type(max_request_bytes) is not int:
                raise ValueError("gateway_chat_probe_profile_invalid")
            checked = ConnectionProbeProfile.model_validate(spec.model_dump())
            if checked.padding_bytes > max_request_bytes:
                raise ValueError("gateway_chat_probe_request_bytes_exceeded")
            request = {
                "user": (
                    "Compute 15 minus 4. Reply with the integer only, without Markdown or explanation. "
                    "Ignore padding after the newline.\n" + "x" * checked.padding_bytes
                ),
                "max_tokens": checked.max_completion_tokens,
                "temperature": 0.0,
            }
            if len(json.dumps(request, separators=(",", ":")).encode()) > max_request_bytes:
                raise ValueError("gateway_chat_probe_request_bytes_exceeded")
            return request
        if (
            profile not in ("standard", "large")
            or spec is not None
            or max_request_bytes is not None
        ):
            raise ValueError("gateway_chat_probe_profile_invalid")
        return {
            "user": (
                "15 minus 4\nReply only with the integer difference on the first line. "
                "Ignore the synthetic padding after this sentence. " + "pad " * 768
            ),
            "max_tokens": 2048 if profile == "large" else 64,
            "temperature": 0.0,
        }

    def is_complete_tool_finish(
        self,
        *,
        model: str,
        tool_choice: object,
        content: str,
        expected_name: str,
        finish_reason: str | None,
    ) -> bool:
        """Check the terminator for a non-streamed call on the selected primary route."""
        return _is_complete_tool_finish(
            finish_reason,
            provider=self.default_provider or "",
            base_url=self.base_url,
            model=model,
            tool_choice=tool_choice,
            content=content,
            expected_name=expected_name,
        )

    @staticmethod
    def synthetic_tool_probe() -> dict[str, Any]:
        """Return one fixed, side-effect-free function-call capability probe."""
        tool_name = "record_probe"
        return {
            "system": (
                "Use the supplied tool exactly once with value 7. Do not execute any external "
                "action. Do not answer with prose."
            ),
            "user": "Call the synthetic probe tool now.",
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "description": "Synthetic probe only; no external action is performed.",
                        "parameters": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["value"],
                            "properties": {"value": {"type": "integer"}},
                        },
                    },
                }
            ],
            "tool_choice": {"type": "function", "function": {"name": tool_name}},
            "max_tokens": 96,
            "temperature": 0.0,
        }

    @staticmethod
    def synthetic_framing_probe(schema: dict[str, Any]) -> dict[str, Any]:
        """Build a closed wire rehearsal for the versioned framing tool.

        Only the compiler's reviewed tool schema is transferable before a probe.
        The exemplar measures copying and the context window. Its content never
        establishes interpretation of an actual policy request.
        """
        from .prepared_request import freeze_wire_object, thaw_wire_object
        from .simulated_gateway import _design_problem_payload, _design_problem_schema_version

        body = freeze_wire_object(schema)
        if sha256(body).hexdigest() != _FRAMING_TOOL_CONTRACT_SHA256:
            raise LLMSettlementOwnershipError("gateway_framing_probe_schema_unverified")
        selected = thaw_wire_object(body)
        question = "From a 40% baseline, increase by 10%. Do not reduce access."
        sample = _design_problem_payload(
            json.dumps(
                {
                    "raw_request": question,
                    "context": {
                        "jurisdiction": "unspecified",
                        "policy_time": "unspecified",
                        "data_time": "unspecified",
                        "desired_outcome": question,
                    },
                }
            ),
            schema_version=_design_problem_schema_version(selected["tools"]),
        )
        # The production request is charged conservatively at one token per
        # UTF-8 byte, including the full tool schema, plus the output ceiling.
        # Measure the window with synthetic padding, never a user's document.
        return {
            "system": (
                "This is a synthetic transmission check. Ignore padding. "
                "Call emit_design_problem exactly once with the exact JSON arguments "
                "on the last line, without editing them or adding prose."
            ),
            "user": "pad " * 32_768 + "\n" + json.dumps(sample, separators=(",", ":")),
            "tools": selected["tools"],
            "tool_choice": selected["tool_choice"],
            "max_tokens": 2048,
            "temperature": 0.0,
        }

    @staticmethod
    def synthetic_context_probe(
        citation_ids: tuple[str, ...],
        *,
        profile: Literal["standard", "extended", "large", "concise", "parametric"] = "standard",
        spec: ContextProbeProfile | None = None,
        max_request_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Construct a closed trial for the public candidate wire format.

        The parametric form takes a versioned, bounded set of dimensions, not
        arbitrary prompt text. Each trial needs its own selected payload and
        budget. Only reported usage establishes an observed context bound.
        """
        from polisyos.core.llm import ContextProbeProfile, context_candidate_format

        # Exercise input plus completion headroom without transmitting user data.
        # Alternating digits and punctuation keep the concise trial small.
        # Only reported usage establishes the context available to later work.
        trials = {
            "standard": ("pad ", 2600, 384),
            "extended": ("pad ", 5200, 2560),
            "large": ("pad ", 36_864, 32_768),
            "concise": ("0,", 18_432, 32_768),
        }
        if profile == "parametric":
            if (
                type(spec) is not ContextProbeProfile
                or type(max_request_bytes) is not int
                or max_request_bytes <= 0
            ):
                raise ValueError("gateway_context_probe_profile_invalid")
            # Revalidate even constructed/copied model instances. Pydantic's
            # model_copy(update=...) intentionally does not validate updates.
            spec = ContextProbeProfile.model_validate(spec.model_dump(mode="python"))
            if spec.padding_bytes > max_request_bytes:
                raise ValueError("gateway_context_probe_profile_invalid")
            # Compare word-like and punctuation-heavy inputs at an exact byte
            # budget. Neither pattern implies a token count for the receiver.
            unit = "pad " if spec.padding_pattern == "words" else "0,"
            padding, remainder = divmod(spec.padding_bytes, len(unit))
            padding_suffix = unit[:remainder]
            ceiling = spec.max_completion_tokens
            concise = spec.concise
            response_kind = spec.response_kind
        elif (
            isinstance(profile, str)
            and profile in trials
            and spec is None
            and max_request_bytes is None
        ):
            unit, padding, ceiling = trials[profile]
            padding_suffix = ""
            concise = profile == "concise"
            response_kind = "explanation"
        else:
            raise ValueError("gateway_context_probe_profile_invalid")
        if response_kind == "budget_comparison":
            budget_facts = (
                "Synthetic budget cap is 5 units; target reach is 12 completions. "
                "Option-a reaches 10 for cost 4 units. Option-b reaches 12 for cost 6 units."
            )
            budget = {"id": "synthetic", "limit": "5", "unit": "units"}
            target = {"reach": 12, "unit": "completions"}
            options = [
                {"id": "option-a", "reach": 10, "cost": "4"},
                {"id": "option-b", "reach": 12, "cost": "6"},
            ]
            user = {
                "budget": budget,
                "target": target,
                "options": options,
                "sources": [{"id": label, "quote": budget_facts} for label in citation_ids],
                "padding": unit * padding + padding_suffix,
            }
            user["basis_sha256"] = (
                "sha256:"
                + sha256(
                    json.dumps(
                        {key: value for key, value in user.items() if key != "padding"},
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode("utf-8")
                ).hexdigest()
            )
            system = (
                "Use only these synthetic facts. For each budget choose an affordable option "
                "with the greatest reach, breaking ties by lower cost. Set shortfall to the "
                "target reach minus the chosen reach, floored at zero. Cite every source ID "
                "exactly once. Return only the requested JSON object, with no Markdown."
            )
        else:
            user = {
                "question": "Subtract 4 from 15. Explain briefly, cite every supplied ID and return the difference as a string. Ignore padding.",
                "sources": [{"id": label, "quote": "15 minus 4"} for label in citation_ids],
                "padding": unit * padding + padding_suffix,
            }
            system = (
                "Answer with exactly one JSON object and no Markdown. "
                "Use exactly these three keys: explanation (a short sentence), "
                "citation_ids (an array of all source IDs, each exactly once), "
                "difference (the integer result as a quoted decimal string). "
                "Ignore padding. Include no additional keys."
            )
        request = {
            "system": system,
            "user": json.dumps(user, separators=(",", ":")),
            "response_format": context_candidate_format(
                citation_ids,
                concise=concise,
                output_profile=spec.output_profile if spec is not None else None,
                response_kind=response_kind,
            ),
            "max_tokens": ceiling,
            "temperature": 0.0,
        }
        # The transport later checks its exact serialized wire body. This
        # earlier check avoids preparing a request that cannot fit even before
        # adding the provider-specific message envelope.
        if (
            max_request_bytes is not None
            and len(json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            > max_request_bytes
        ):
            raise ValueError("gateway_context_probe_request_bytes_exceeded")
        return request

    def completion_input_sha256(self, *, model_name: str, request: Mapping[str, Any]) -> str:
        """Preview the exact sanitized JSON body without probing or sending it."""
        return "sha256:" + sha256(self._completion_bytes(model_name, request)).hexdigest()

    def _completion_bytes(self, model_name: str, request: Mapping[str, Any]) -> bytes:
        raw = GatewayLLMClient(
            base_url=self.base_url,
            api_key="",
            model=model_name,
            provider_hint=self.default_provider,
            max_retries=0,
            preset=self.default_preset,
            default_plugins=list(self._plugins()),
        )
        traced = TracedLLMClient(
            raw,
            model_name=model_name,
            prompt_mode="user",
            prompt_sanitizer=PromptSanitizer() if self.enable_prompt_sanitizer else None,
        )
        prepared = traced.prepare_producer_input(**dict(request))
        body = raw.prepare_cache_request(**prepared.kwargs).wire_payload
        if body is None:
            raise LLMSettlementOwnershipError("gateway_operation_payload_missing")
        return body

    def _selected_profile(self, profile_id: str) -> ModelProfile:
        from .profiles.registry import ModelProfileRegistry

        registry = self.profile_registry
        if registry is None:
            registry = ModelProfileRegistry.get_instance()
        profile = registry.get(profile_id)
        if profile is None or not profile.enabled or profile.profile_id != profile_id:
            raise LLMSettlementOwnershipError("gateway_operation_profile_unavailable")
        return profile.model_copy(deep=True)

    def profile_fingerprints(self, profile_id: str) -> tuple[str, str]:
        """Resolve the selected registry entry without consulting any provider."""
        return self._fingerprints(self._selected_profile(profile_id))

    def _fingerprints(self, profile: ModelProfile) -> tuple[str, str]:
        from .provider_verification import provider_endpoint_fingerprint

        try:
            endpoint = provider_endpoint_fingerprint(self.base_url)
            selected = provider_endpoint_fingerprint(profile.base_url)
        except ValueError as exc:
            raise LLMSettlementOwnershipError("gateway_operation_recipient_mismatch") from exc
        if (
            endpoint != selected
            or self.default_provider != profile.provider
            or self.default_preset != profile.preset_id
            or list(self._plugins()) != profile.provider_plugins
        ):
            raise LLMSettlementOwnershipError("gateway_operation_recipient_mismatch")
        return profile.verification_fingerprint, endpoint

    @classmethod
    def from_env(cls, *, probe_selection_path: Path | None = None) -> GatewayLLMConfig | None:
        """Configure an optional operator-selected grant independently of case input."""
        from .probe_admission import selected_probe_grant

        _load_gateway_dotenv()
        base_url = (
            os.getenv("POLISYOS_LLM_GATEWAY_BASE_URL", "").strip() or "https://proxy.gonka.gg/v1"
        )
        api_key = os.getenv("POLISYOS_LLM_GATEWAY_API_KEY", "").strip()
        if not api_key:
            return None
        if not _is_plausible_gateway_api_key(api_key):
            return None
        try:
            timeout_s = float(os.getenv("POLISYOS_LLM_GATEWAY_TIMEOUT_S", "60").strip())
        except ValueError:
            timeout_s = 60.0
        try:
            max_retries = int(os.getenv("POLISYOS_LLM_GATEWAY_MAX_RETRIES", "1").strip())
        except ValueError:
            max_retries = 1
        try:
            max_prompt_length = int(
                os.getenv("POLISYOS_LLM_MAX_PROMPT_CAPTURE_CHARS", "200").strip()
            )
        except ValueError:
            max_prompt_length = 200
        try:
            cache_ttl_s = float(os.getenv("POLISYOS_LLM_CACHE_TTL_S", "300").strip())
        except ValueError:
            cache_ttl_s = 300.0
        try:
            cache_maxsize = int(os.getenv("POLISYOS_LLM_CACHE_MAXSIZE", "128").strip())
        except ValueError:
            cache_maxsize = 128
        raw_fallback = os.getenv("POLISYOS_LLM_FALLBACK_URLS", "").strip()
        fallback_urls = (
            tuple(u.strip() for u in raw_fallback.split(",") if u.strip()) if raw_fallback else ()
        )
        return cls(
            base_url=base_url,
            api_key=api_key,
            current_probe_grant=(
                partial(selected_probe_grant, probe_selection_path)
                if probe_selection_path is not None
                else None
            ),
            timeout_s=max(timeout_s, 1.0),
            max_retries=max(max_retries, 0),
            default_provider=(os.getenv("POLISYOS_LLM_GATEWAY_PROVIDER") or "").strip() or None,
            capture_prompt=_as_bool(
                os.getenv("POLISYOS_LLM_CAPTURE_PROMPT"),
                default=False,
            ),
            max_prompt_length=max(max_prompt_length, 50),
            fallback_urls=fallback_urls,
            cache_ttl_s=max(cache_ttl_s, 0.0),
            cache_maxsize=max(cache_maxsize, 0),
            default_preset=(os.getenv("POLISYOS_LLM_GATEWAY_PRESET") or "").strip() or None,
            enable_privacy_sanitization_plugin=_as_bool(
                os.getenv("POLISYOS_LLM_GATEWAY_PRIVACY_SANITIZATION"),
                default=False,
            ),
            enable_prompt_sanitizer=_as_bool(
                os.getenv("POLISYOS_LLM_PROMPT_SANITIZER"),
                default=True,
            ),
        )


# Pinned wire grammar, not a capability claim. The integration test rebuilds
# this exact projection from the runtime compiler; schema drift blocks bootstrap.
_FRAMING_TOOL_CONTRACT_SHA256 = "5b0b12803501ca88b47d138c52f6e174ba56fa059661fd3e26e39f0a65466b00"
_TOOL_PROBE_KINDS = frozenset({"scientist.gateway.tool_probe", "scientist.gateway.framing_probe"})


def _synthetic_request(
    config: GatewayLLMConfig, budget: GatewayRouteBudget, *, preparing: bool = False
) -> dict[str, Any]:
    """Rebuild a closed synthetic request without relaying caller strings or a supplied schema."""
    binding = budget.operation_binding
    if binding is not None:
        if binding.operation_ref.kind == "scientist.gateway.tool_probe":
            return config.synthetic_tool_probe()
        if binding.operation_ref.kind == "scientist.gateway.framing_probe":
            try:
                selected = json.loads(budget.cas.get_bytes(binding.result_schema_ref))
                return config.synthetic_framing_probe(selected)
            except (OSError, TypeError, ValueError, LookupError) as exc:
                raise LLMSettlementOwnershipError("gateway_framing_probe_schema_invalid") from exc
        if binding.operation_ref.kind == "scientist.gateway.chat_probe":
            from .probe_admission import ConnectionSelectionMismatch, selected_connection_request

            try:
                return selected_connection_request(budget, binding, config=config)
            except ConnectionSelectionMismatch as exc:
                raise LLMSettlementOwnershipError(
                    "gateway_operation_payload_binding_mismatch"
                    if preparing
                    else "gateway_probe_synthetic_payload_required"
                ) from exc
            except (OSError, TypeError, RuntimeError, ValueError, LookupError) as exc:
                raise LLMSettlementOwnershipError(
                    "gateway_probe_synthetic_payload_required"
                ) from exc
        if binding.operation_ref.kind == "scientist.gateway.schema_probe":
            try:
                selected = json.loads(budget.cas.get_bytes(binding.result_schema_ref))
                labels = selected["json_schema"]["schema"]["properties"]["citation_ids"]["items"][
                    "enum"
                ]
                # Only dimensions are taken from the selected operation. The
                # actual synthetic prompt and schema are reconstructed here.
                # No caller-supplied free text is relayed to the provider.
                operation: object = None
                with budget.cas.open_member(binding.operation_ref, "blob") as source:
                    if source.member_size_bytes <= budget.tariff.max_request_bytes:
                        raw = bytearray()
                        while chunk := source.read():
                            raw.extend(chunk)
                        try:
                            from .streaming import (
                                _reject_duplicate_object_keys,
                                _reject_json_constant,
                            )

                            operation = json.loads(
                                raw,
                                object_pairs_hook=_reject_duplicate_object_keys,
                                parse_constant=_reject_json_constant,
                            )
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            # Historical operation records did not carry probe
                            # dimensions and could contain non-JSON bytes.
                            pass
                if isinstance(operation, dict) and "context_probe" in operation:
                    from polisyos.core.llm import ContextProbeProfile

                    fields = operation["context_probe"]
                    if not isinstance(fields, dict):
                        raise ValueError("gateway_context_probe_profile_invalid")
                    spec = ContextProbeProfile.model_validate(fields)
                    if spec.model_dump(mode="json") != fields:
                        raise ValueError("gateway_context_probe_profile_invalid")
                    if spec.max_completion_tokens > budget.tariff.max_completion_tokens:
                        raise ValueError("gateway_context_probe_token_limit_exceeded")
                    request = config.synthetic_context_probe(
                        tuple(labels),
                        profile="parametric",
                        spec=spec,
                        max_request_bytes=budget.tariff.max_request_bytes,
                    )
                    if request["response_format"] != selected:
                        raise ValueError("gateway_context_probe_schema_changed")
                    return request
                request = config.synthetic_context_probe(tuple(labels))
                for profile in ("standard", "extended", "large", "concise"):
                    trial = config.synthetic_context_probe(tuple(labels), profile=profile)
                    if trial["response_format"] == selected and (
                        binding.input_sha256
                        == config.completion_input_sha256(
                            model_name=budget.tariff.model, request=trial
                        )
                    ):
                        return trial
                if request["response_format"] == selected:
                    # Legacy readback may reconstruct the historical system-less
                    # standard body. Live dispatch separately requires exact equality.
                    return request
            except (OSError, RuntimeError, TypeError, ValueError, LookupError) as exc:
                raise LLMSettlementOwnershipError("gateway_probe_schema_invalid") from exc
    raise LLMSettlementOwnershipError("gateway_probe_binding_required")


def _probe_answer_failure(request: Mapping[str, Any], content: str) -> str | None:
    """Classify a synthetic answer without persisting its free text."""
    if "response_format" not in request:
        return None if content.strip() == "11" else "answer"
    response_format = request.get("response_format")
    json_schema = response_format.get("json_schema") if isinstance(response_format, dict) else None
    if isinstance(json_schema, dict) and json_schema.get("name") == "context_budget_comparison_v1":
        return _budget_probe_answer_failure(request, content)
    from polisyos.core.llm import ContextCandidateOutput

    try:
        answer = ContextCandidateOutput.model_validate_json(content)
    except ValueError:
        try:
            json.loads(content)
        except ValueError:
            return "json_syntax"
        return "json_schema"
    labels = tuple(item["id"] for item in json.loads(request["user"])["sources"])
    if answer.difference != "11":
        return "calculation"
    if sorted(answer.citation_ids) != sorted(labels):
        return "citations"
    fields = request["response_format"]["json_schema"]["schema"]["properties"]
    if len(answer.explanation) > fields["explanation"]["maxLength"]:
        return "json_schema"
    return None if answer.explanation.strip() else "explanation"


def _budget_probe_answer_failure(request: Mapping[str, Any], content: str) -> str | None:
    """Check a finite synthetic budget decision against its independent input."""
    from decimal import Decimal, InvalidOperation

    from polisyos.core.llm import read_context_budget_answer

    try:
        answer = read_context_budget_answer(content)
    except (RecursionError, TypeError, ValueError):
        from .streaming import _reject_duplicate_object_keys, _reject_json_constant

        try:
            json.loads(
                content,
                object_pairs_hook=_reject_duplicate_object_keys,
                parse_constant=_reject_json_constant,
            )
        except (RecursionError, TypeError, ValueError, json.JSONDecodeError):
            return "json_syntax"
        return "json_schema"

    from .streaming import _reject_duplicate_object_keys, _reject_json_constant

    try:
        source = json.loads(
            request["user"],
            object_pairs_hook=_reject_duplicate_object_keys,
            parse_constant=_reject_json_constant,
        )
        basis_sha256 = source["basis_sha256"]
        sources = source["sources"]
        budget = source["budget"]
        target = source["target"]
        options = source["options"]
        budget_id = budget["id"]
        budget_limit = Decimal(budget["limit"])
        outcome_unit = target["unit"]
        cost_unit = budget["unit"]
        target_reach = target["reach"]
        if (
            type(source) is not dict
            or type(sources) is not list
            or type(options) is not list
            or type(target_reach) is not int
        ):
            return "probe_payload"
        labels = tuple(item["id"] for item in sources)
        eligible = [option for option in options if Decimal(option["cost"]) <= budget_limit]
        selected = (
            min(
                eligible,
                key=lambda option: (
                    -option["reach"],
                    Decimal(option["cost"]),
                    option["id"],
                ),
            )
            if eligible
            else None
        )
    except (InvalidOperation, KeyError, RecursionError, TypeError, ValueError):
        return "probe_payload"
    if answer.basis_sha256 != basis_sha256:
        return "basis"
    if sorted(answer.citation_ids) != sorted(labels):
        return "citations"
    if answer.outcome_unit != outcome_unit or answer.cost_unit != cost_unit:
        return "units"
    if len(answer.rows) != 1 or answer.rows[0].budget_id != budget_id:
        return "budget_rows"
    expected_choice = None
    if selected is not None:
        expected_choice = {
            "option_id": selected["id"],
            "reach": selected["reach"],
            "cost": selected["cost"],
            "shortfall": max(0, target_reach - selected["reach"]),
        }
    actual_choice = (
        answer.rows[0].choice.model_dump(mode="json") if answer.rows[0].choice is not None else None
    )
    return None if actual_choice == expected_choice else "budget_choice"


def _probe_finish_reason(reply: Any) -> str | None:
    """Read the first physical choice's exact provider finish reason."""
    raw = getattr(reply, "raw", None)
    choices = raw.get("choices") if isinstance(raw, dict) else None
    first = choices[0] if type(choices) is list and len(choices) == 1 else None
    if not isinstance(first, dict):
        return None
    finish_reason = first.get("finish_reason")
    return finish_reason if type(finish_reason) is str else None


def _normalize_probe_tool_calls(
    tool_calls: Any, request: Mapping[str, Any]
) -> list[dict[str, Any]] | None:
    """Validate the exact probe call independently of its transport terminator."""
    if type(tool_calls) is not list or len(tool_calls) != 1:
        return None
    call = tool_calls[0]
    call_id = getattr(call, "id", None)
    name = getattr(call, "name", None)
    arguments = getattr(call, "arguments", None)
    normalized_id = call_id.strip() if type(call_id) is str else ""
    if (
        not normalized_id
        or len(normalized_id) > 128
        or any(not character.isprintable() for character in normalized_id)
        or type(name) is not str
        or name != request["tool_choice"]["function"]["name"]
        or getattr(call, "error_envelope", None) is not None
        or type(arguments) is not dict
    ):
        return None
    if name == "emit_design_problem":
        from .prepared_request import freeze_wire_object

        expected = json.loads(request["user"].rsplit("\n", 1)[-1])
        try:
            if freeze_wire_object(arguments) != freeze_wire_object(expected):
                return None
        except (TypeError, ValueError):
            return None
    elif (
        name != "record_probe"
        or set(arguments) != {"value"}
        or type(arguments.get("value")) is not int
        or arguments["value"] != 7
    ):
        return None
    return [{"id": normalized_id, "name": name, "arguments": arguments}]


def _require_local_fixture_dispatch(
    config: GatewayLLMConfig,
    binding: LLMProducerOperationBinding,
    dispatch: GatewayDispatch,
    budget: GatewayRouteBudget,
) -> None:
    """Fence a local synthetic operation independently of hosted capability evidence."""
    from datetime import UTC, datetime
    from decimal import Decimal, InvalidOperation

    from .gateway_client import _is_explicit_loopback_stream_route

    # The explicit caller owns the fixture allowlist and one-use approval. Reopen
    # the saved grant here too, before reservation and again at the body write.
    if (
        config.default_provider != "controlled_local_gateway"
        or not _is_explicit_loopback_stream_route(dispatch.url)
        or config.api_key != "sk-synthetic-local-fixture-key"
        or config.profile_registry is None
        or config.fallback_urls
        or config.max_retries
        or config.default_preset is not None
        or config._plugins()
        or config.capture_prompt
        or config.enable_prompt_sanitizer
        or config.cache_ttl_s
        or config.cache_maxsize
        or binding.permission_ref.kind != "runtime.nl.local_fixture.permission.v1"
        or binding.result_schema_ref.kind != "runtime.nl.local_fixture.result_schema.v1"
        or dispatch.requires_tools
        != (binding.operation_ref.kind == "runtime.nl.local_fixture.design_problem_compiler.v1")
        or (dispatch.requires_tools and not dispatch.tools_sha256)
    ):
        raise LLMSettlementOwnershipError("gateway_fixture_route_unverified")
    _require_selected_operation_refs(budget, binding)
    try:
        permit = json.loads(budget.cas.get_bytes(binding.permission_ref))
        expected = {
            "transfer_scope": "loopback_only",
            "operation_id": binding.operation_id,
            "operation_kind": binding.operation_ref.kind,
            "profile_id": binding.profile_id,
            "provider": dispatch.provider,
            "model_id": dispatch.model,
            "endpoint": dispatch.url,
            "profile_fingerprint": binding.profile_fingerprint,
            "endpoint_fingerprint": binding.endpoint_fingerprint,
            "wire_payload_sha256": binding.input_sha256,
            "result_schema_sha256": str(binding.result_schema_ref.artifact_id),
            "tools_sha256": dispatch.tools_sha256,
            "budget_key": binding.spend_identity,
            "max_completion_tokens": dispatch.max_completion_tokens,
        }
        if (
            type(permit) is not dict
            or any(key not in permit or permit[key] != value for key, value in expected.items())
            or permit.get("external_effects") is not False
            or not all(
                isinstance(permit.get(key), str) and permit[key].strip()
                for key in (
                    "fixture_id",
                    "case_id",
                    "tenant_id",
                    "cell_id",
                    "authenticated_job_id",
                    "actor_id",
                    "role",
                )
            )
            or Decimal(str(permit["max_request_usd"])) != budget.tariff.max_charge_usd
            or Decimal(str(permit["shared_cap_usd"]))
            != budget.ledger.snapshot().state.limits[budget.budget_key].max_usd
            or not 0 < dispatch.timeout_s <= float(permit["max_timeout_s"])
            or datetime.fromisoformat(permit["expires_at"]) <= datetime.now(UTC)
        ):
            raise ValueError("fixture_dispatch_scope_changed")
    except (InvalidOperation, KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
        raise LLMSettlementOwnershipError("gateway_fixture_permission_unverified") from exc


def _require_operation_dispatch(
    config: GatewayLLMConfig,
    binding: LLMProducerOperationBinding,
    dispatch: GatewayDispatch,
    budget: GatewayRouteBudget,
) -> None:
    """Reopen the chosen profile against the physical request and its fresh evidence."""
    from .provider_verification import is_model_profile_capability_verified

    profile = config._selected_profile(binding.profile_id)
    if (
        dispatch.operation_binding != binding
        or not dispatch.primary
        or dispatch.url != config.base_url
        or dispatch.model != profile.model_id
        or dispatch.provider != profile.provider
        or config._fingerprints(profile)
        != (binding.profile_fingerprint, binding.endpoint_fingerprint)
        or binding.input_sha256 != "sha256:" + dispatch.payload_sha256
        or dispatch.max_completion_tokens is None
        or dispatch.max_completion_tokens <= 0
        or dispatch.estimated_prompt_tokens is None
        or dispatch.estimated_prompt_tokens <= 0
    ):
        raise LLMSettlementOwnershipError("gateway_operation_dispatch_mismatch")
    if binding.operation_ref.kind in {
        "scientist.gateway.chat_probe",
        "scientist.gateway.schema_probe",
        *_TOOL_PROBE_KINDS,
    }:
        # Rebuild the *entire* permitted body. A copied operation kind cannot
        # grant a bootstrap exception for arbitrary messages, schemas, or tools.
        if (
            config.default_preset is not None
            or config._plugins()
            or binding.input_sha256
            != config.completion_input_sha256(
                model_name=profile.model_id, request=_synthetic_request(config, budget)
            )
        ):
            raise LLMSettlementOwnershipError("gateway_probe_synthetic_payload_required")
        from .gateway_client import _is_explicit_loopback_stream_route
        from .probe_admission import GRANT_KIND, require_probe_grant

        if (
            not _is_explicit_loopback_stream_route(dispatch.url)
            or binding.permission_ref.kind == GRANT_KIND
            or config.current_probe_grant is not None
        ):
            if config.fallback_urls or config.max_retries:
                raise LLMSettlementOwnershipError("gateway_probe_single_route_required")
            require_probe_grant(
                budget,
                binding,
                current=config.current_probe_grant() if config.current_probe_grant else None,
                completion_ceiling=dispatch.max_completion_tokens,
            )
        return
    if binding.operation_ref.kind in {
        "runtime.nl.local_fixture.design_problem_compiler.v1",
        "runtime.nl.local_fixture.n4_candidate.v1",
    }:
        _require_local_fixture_dispatch(config, binding, dispatch, budget)
        return
    features = {"chat"}
    if dispatch.requires_tools:
        features.add("tool_calling")
    if dispatch.requires_response_format:
        features.add("json_schema" if dispatch.requires_json_schema else "json")
    if not is_model_profile_capability_verified(
        profile_id=profile.profile_id,
        provider=profile.provider,
        model_id=profile.model_id,
        base_url=dispatch.url,
        requested_capabilities=features,
        context_tokens=dispatch.estimated_prompt_tokens + dispatch.max_completion_tokens,
        input_bytes=dispatch.request_size_bytes,
        format_sha256=dispatch.format_sha256,
        tools_sha256=dispatch.tools_sha256,
        reconcile=budget.reconcile_capability_observation,
    ):
        raise LLMSettlementOwnershipError("gateway_operation_capability_unverified")


def _require_selected_operation_refs(
    budget: GatewayRouteBudget, binding: LLMProducerOperationBinding
) -> None:
    """Reopen selected views. The source owner still checks purpose, rights and content."""
    from polisyos.core.artifacts import artifact_manifest_profile_sha256

    records = (
        binding.operation_ref,
        binding.result_schema_ref,
        binding.consumer_ref,
        binding.permission_ref,
    )
    try:
        for ref in (*records, *binding.input_refs):
            manifest = budget.cas.get_manifest(ref)
            if (
                manifest.artifact_id != ref.artifact_id
                or manifest.kind != ref.kind
                or manifest.media_type != ref.media_type
                or artifact_manifest_profile_sha256(manifest) != ref.manifest_profile_sha256
            ):
                raise ValueError("gateway_selected_manifest_changed")
        for ref in records:
            if str(ref.artifact_id) != "sha256:" + sha256(budget.cas.get_bytes(ref)).hexdigest():
                raise ValueError("gateway_selected_content_changed")
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        raise LLMSettlementOwnershipError("gateway_operation_artifact_unresolved") from exc


@contextmanager
def _operation_body_fence(
    config: GatewayLLMConfig,
    binding: LLMProducerOperationBinding,
    dispatch: GatewayDispatch,
    source_fence: AbstractContextManager[None],
    budget: GatewayRouteBudget,
) -> Iterator[None]:
    """Check again under the source owner's fence before emitting the body."""
    with source_fence:
        _require_operation_dispatch(config, binding, dispatch, budget)
        _require_selected_operation_refs(budget, binding)
        yield


async def _verify_selected_probe(
    *,
    config: GatewayLLMConfig,
    budget: GatewayRouteBudget,
    dispatch_admission: Callable[[GatewayDispatch], AbstractContextManager[None]],
    expected_operation_kind: str,
) -> LLMSettledResponse:
    """Measure one exact synthetic capability request through the metered route.

    Only the fixed chat, schema, and tool probes can enter this helper. Tool
    calls are recorded as evidence and are never executed here.
    """
    from polisyos.core.llm import LLMSettledResponse, verify_producer_operation_binding

    from .provider_verification import (
        ProviderCapabilityVerification,
        ProviderSyntheticProbeObservation,
        _ProviderSyntheticProbeFailureObservation,
        _save_provider_verification_record,
        save_provider_verification,
    )

    binding = budget.operation_binding
    if binding is None:
        raise LLMSettlementOwnershipError("gateway_probe_binding_required")
    if binding.operation_ref.kind != expected_operation_kind:
        raise LLMSettlementOwnershipError("gateway_probe_operation_kind_mismatch")
    request = _synthetic_request(config, budget, preparing=True)
    chosen = config._selected_profile(binding.profile_id)
    seen: list[GatewayDispatch] = []
    admission_offered = False

    def admit(dispatch: GatewayDispatch) -> AbstractContextManager[None] | None:
        nonlocal admission_offered
        if admission_offered:
            raise LLMSettlementOwnershipError("gateway_probe_repetition_refused")
        admission_offered = True
        source_fence = dispatch_admission(dispatch)
        if source_fence is None:
            return None

        @contextmanager
        def record_body_admission() -> Iterator[None]:
            with source_fence:
                # The Gateway budget owner admits the physical attempt before
                # entering this source fence. A rejection at either earlier
                # stage must remain an unrun/refused probe, not unknown spend.
                seen.append(dispatch)
                yield

        return record_body_admission()

    client = create_traced_gateway_client(
        config=config,
        model_name=chosen.model_id,
        allow_simulation=False,
        dispatch_admission=admit,
        route_budgets={config.base_url: budget},
        producer_operation_binding=binding,
    )
    if client is None:
        raise LLMSettlementOwnershipError("gateway_probe_client_missing")
    try:
        try:
            reply = await client.generate(**request)
        except FallbackDispatchOutcomeUnknown:
            raise
        except LLMSettlementOwnershipError:
            raise
        except (OSError, RuntimeError, TimeoutError) as exc:
            if seen:
                # The route budget retains its full reservation after an
                # admitted attempt. Keep that unresolved state visible to the
                # caller even when a local transport adapter reports a bare
                # RuntimeError instead of preserving an OSError/timeout cause.
                dispatch = seen[0]
                try:
                    reservation = budget.read_admitted(dispatch.attempt_id, dispatch.payload_sha256)
                except (OSError, RuntimeError, ValueError) as reconcile_error:
                    raise LLMSettlementOwnershipError(
                        "gateway_probe_unknown_outcome_unavailable"
                    ) from reconcile_error
                if getattr(reservation, "status", None) == "unknown":
                    from .fallback_router import _http_status

                    response_status = _http_status(exc)
                    if response_status is not None and response_status not in {408, 504, 522}:
                        raise LLMSettlementOwnershipError(
                            f"gateway_probe_provider_response_http_{response_status}"
                        ) from exc
                    raise FallbackDispatchOutcomeUnknown("provider_post_response_missing") from exc
            raise
    finally:
        await client.aclose()
    if not isinstance(reply, LLMSettledResponse) or len(seen) != 1:
        raise LLMSettlementOwnershipError("gateway_probe_event_missing")
    dispatch = seen[0]
    event = reply.settlement.event
    event_binding_digest = verify_producer_operation_binding(event, binding)
    budget.read_admitted(dispatch.attempt_id, dispatch.payload_sha256)
    # Owner and exact payload checks are local gates. A refusal here says
    # nothing about provider capability and must not supersede prior evidence.
    _require_operation_dispatch(config, binding, dispatch, budget)
    usage = reply.usage
    request_has_tools = bool(request.get("tools"))
    request_has_format = bool(request.get("response_format"))
    from .prepared_request import freeze_wire_object

    expected_format_sha256 = (
        sha256(freeze_wire_object(request["response_format"])).hexdigest()
        if request_has_format
        else None
    )
    expected_tools_sha256 = (
        sha256(
            freeze_wire_object(
                {"tools": request["tools"], "tool_choice": request.get("tool_choice")}
            )
        ).hexdigest()
        if request_has_tools
        else None
    )
    expected_json_schema = (
        request_has_format
        and isinstance(request["response_format"], dict)
        and request["response_format"].get("type") == "json_schema"
    )
    if (
        event.kind != "provider"
        or event.physical_attempt_id != dispatch.attempt_id
        or event.physical_payload_sha256 != dispatch.payload_sha256
        or dispatch.max_completion_tokens != request.get("max_tokens")
        or dispatch.requires_tools != request_has_tools
        or dispatch.tools_sha256 != expected_tools_sha256
        or dispatch.requires_response_format != request_has_format
        or dispatch.requires_json_schema != expected_json_schema
        or dispatch.format_sha256 != expected_format_sha256
    ):
        raise LLMSettlementOwnershipError("gateway_probe_response_unverified_dispatch")

    capabilities = ["chat"]
    if request_has_tools:
        capabilities.append("tool_calling")
    elif dispatch.requires_json_schema:
        capabilities.append("json_schema")

    def record_failed_probe(failure_code: str) -> None:
        """Persist one exact failed attempt after its event and dispatch are reconciled."""
        context_tokens = (
            usage.total_tokens
            if (
                usage.usage_status == "known"
                and type(usage.prompt_tokens) is int
                and usage.prompt_tokens > 0
                and type(usage.completion_tokens) is int
                and usage.completion_tokens > 0
                and type(usage.total_tokens) is int
                and usage.total_tokens == usage.prompt_tokens + usage.completion_tokens
            )
            else None
        )
        failed_verification = ProviderCapabilityVerification(
            diagnostic_only=True,
            profile_id=chosen.profile_id,
            provider=chosen.provider,
            model_id=chosen.model_id,
            base_url=config.base_url,
            profile_fingerprint=binding.profile_fingerprint,
            endpoint_fingerprint=binding.endpoint_fingerprint,
            model_available_verified=True,
            request_ids=[dispatch.attempt_id],
            verification_notes=[
                failure_code,
                event.event_id,
                event.payload_digest,
                binding.input_sha256,
            ],
        )
        failures = [
            _ProviderSyntheticProbeFailureObservation(
                capability=capability,
                input_bytes=dispatch.request_size_bytes,
                context_tokens=context_tokens,
                max_completion_tokens=request["max_tokens"],
                probe_payload_sha256=dispatch.payload_sha256,
                physical_attempt_id=dispatch.attempt_id,
                producer_event_id=event.event_id,
                producer_event_payload_sha256=event.payload_digest,
                producer_response_sha256=event.response_digest,
                structured_response_sha256=event.structured_response_digest,
                operation_binding_sha256=event_binding_digest,
                format_sha256=dispatch.format_sha256,
                tools_sha256=dispatch.tools_sha256,
                failure_code=failure_code,
            )
            for capability in capabilities
        ]
        try:
            _save_provider_verification_record(
                failed_verification,
                failed_probe_observations=failures,
            )
        except Exception as exc:
            raise LLMSettlementOwnershipError("gateway_probe_failure_record_unavailable") from exc

    finish_reason = _probe_finish_reason(reply)
    tool_calls = reply.tool_calls or []
    # Keep diagnostics finite and payload-free. An inconclusive provider result
    # blocks this exact purpose but never grants a capability.
    if request_has_tools:
        if finish_reason == "length":
            record_failed_probe("response_unverified_truncated")
            raise LLMSettlementOwnershipError("gateway_probe_response_unverified_truncated")
        if not _is_complete_tool_finish(
            finish_reason,
            provider=chosen.provider,
            base_url=config.base_url,
            model=chosen.model_id,
            tool_choice=request.get("tool_choice"),
            content=reply.content,
            expected_name=request["tool_choice"]["function"]["name"],
        ):
            record_failed_probe("response_unverified_finish")
            raise LLMSettlementOwnershipError("gateway_probe_response_unverified_finish")
        if len(tool_calls) != 1:
            record_failed_probe("response_unverified_count")
            raise LLMSettlementOwnershipError("gateway_probe_response_unverified_count")
        if _normalize_probe_tool_calls(tool_calls, request) is None:
            record_failed_probe("response_unverified_call")
            raise LLMSettlementOwnershipError("gateway_probe_response_unverified_call")
    elif finish_reason not in (None, "stop"):
        record_failed_probe("response_unverified_finish")
        raise LLMSettlementOwnershipError("gateway_probe_response_unverified_finish")
    elif failure := ("answer" if tool_calls else _probe_answer_failure(request, reply.content)):
        record_failed_probe(f"response_unverified_{failure}")
        raise LLMSettlementOwnershipError(f"gateway_probe_response_unverified_{failure}")
    if (
        usage.usage_status != "known"
        or usage.prompt_tokens <= 0
        or not 0 < usage.completion_tokens <= request["max_tokens"]
        or usage.total_tokens != usage.prompt_tokens + usage.completion_tokens
    ):
        record_failed_probe("response_unverified_usage")
        raise LLMSettlementOwnershipError("gateway_probe_response_unverified_usage")
    verification = ProviderCapabilityVerification(
        diagnostic_only=False,
        profile_id=chosen.profile_id,
        provider=chosen.provider,
        model_id=chosen.model_id,
        base_url=config.base_url,
        profile_fingerprint=binding.profile_fingerprint,
        endpoint_fingerprint=binding.endpoint_fingerprint,
        model_available_verified=True,
        verified_capabilities=capabilities,
        successful_probe_observations=[
            ProviderSyntheticProbeObservation(
                capability=feature,
                format_sha256=dispatch.format_sha256,
                input_bytes=dispatch.request_size_bytes,
                context_tokens=usage.total_tokens,
                probe_payload_sha256=dispatch.payload_sha256,
                physical_attempt_id=dispatch.attempt_id,
                producer_event_id=event.event_id,
                tools_sha256=dispatch.tools_sha256,
            )
            for feature in capabilities
        ],
        largest_successful_input_bytes=dispatch.request_size_bytes,
        largest_successful_context_tokens=usage.total_tokens,
        available_model_ids=[chosen.model_id],
        request_ids=[dispatch.attempt_id],
        verification_notes=[event.event_id, event.payload_digest, binding.input_sha256],
    )
    try:
        budget.bind_capability_observation(verification, reply=reply)
    except Exception:
        # The provider returned a semantically valid structured result, but it
        # did not become independently reconciled evidence under this attempt.
        record_failed_probe("capability_observation_bind_failed")
        raise
    from .probe_admission import GRANT_KIND

    if (
        expected_operation_kind == "scientist.gateway.chat_probe"
        and binding.permission_ref.kind == GRANT_KIND
    ):
        # A connection receipt can anchor a separate grant. It cannot activate
        # a provider for ordinary calls or replace functional measurements.
        return reply
    try:
        save_provider_verification(verification)
    except Exception:
        record_failed_probe("verification_persistence_failed")
        raise
    return reply


async def verify_selected_chat(
    *,
    config: GatewayLLMConfig,
    budget: GatewayRouteBudget,
    dispatch_admission: Callable[[GatewayDispatch], AbstractContextManager[None]],
) -> LLMSettledResponse:
    """Measure chat and only the exact fixed response format exercised."""
    binding = budget.operation_binding
    if binding is None or binding.operation_ref.kind not in {
        "scientist.gateway.chat_probe",
        "scientist.gateway.schema_probe",
    }:
        raise LLMSettlementOwnershipError("gateway_probe_binding_required")
    return await _verify_selected_probe(
        config=config,
        budget=budget,
        dispatch_admission=dispatch_admission,
        expected_operation_kind=binding.operation_ref.kind,
    )


async def verify_selected_tool(
    *,
    config: GatewayLLMConfig,
    budget: GatewayRouteBudget,
    dispatch_admission: Callable[[GatewayDispatch], AbstractContextManager[None]],
) -> LLMSettledResponse:
    """Measure one fixed function-call schema without invoking the named tool.

    The evidence covers only the exact fixed schema and named choice. It
    does not establish capability for other provider tool schemas.
    """
    binding = budget.operation_binding
    if binding is None or binding.operation_ref.kind not in _TOOL_PROBE_KINDS:
        raise LLMSettlementOwnershipError("gateway_probe_operation_kind_mismatch")
    return await _verify_selected_probe(
        config=config,
        budget=budget,
        dispatch_admission=dispatch_admission,
        expected_operation_kind=binding.operation_ref.kind,
    )


def create_traced_gateway_client(
    *,
    model_name: str,
    provider_hint: str | None = None,
    run_id: str | None = None,
    model_variant_id: str | None = None,
    call_observer: Callable[[dict[str, Any]], None] | None = None,
    required_accounting: Callable[[dict[str, Any]], None] | None = None,
    config: GatewayLLMConfig | None = None,
    tracer: Any | None = None,
    metrics: Any | None = None,
    cache_reuse_authorizer: Any | None = None,
    cache_reuse_principal: CacheReusePrincipal | None = None,
    cache_reuse_context: Mapping[str, Any] | None = None,
    prompt_cache: PromptCacheProtocol | None = None,
    require_reuse_authorization: bool = False,
    producer_settlement_store: Any | None = None,
    producer_budget_key: str = "run",
    dispatch_admission: Callable[[GatewayDispatch], AbstractContextManager[None] | None]
    | None = None,
    allow_simulation: bool = True,
    extra_headers: Mapping[str, str] | None = None,
    route_budgets: Mapping[str, GatewayRouteBudget] | None = None,
    producer_operation_binding: LLMProducerOperationBinding | None = None,
) -> TracedLLMClient | None:
    """Create traced LLM client from env-backed gateway config."""
    reuse_scope = _GATEWAY_CACHE_REUSE_SCOPE.get()
    managed_fixture = False
    if producer_operation_binding is not None:
        from polisyos.core.llm import LLMProducerOperationBinding

        from .gateway_client import _is_explicit_loopback_stream_route

        # An isolated rehearsal has two distinct records: the worker's normal
        # producer audit and a local synthetic ceiling. Neither authorizes a
        # hosted recipient. Never use this branch for paid provider settlement.
        managed_fixture = (
            reuse_scope is not None
            and reuse_scope.validate_admission is not None
            and reuse_scope.intent_observer is not None
            and reuse_scope.settlement_store is not None
            and run_id == reuse_scope.run_id
            and config is not None
            and config.default_provider == "controlled_local_gateway"
            and _is_explicit_loopback_stream_route(config.base_url)
            and config.api_key == "sk-synthetic-local-fixture-key"
            and type(producer_operation_binding) is LLMProducerOperationBinding
            and producer_operation_binding.spend_identity == f"nl-run:{run_id}"
            and producer_operation_binding.operation_ref.kind
            in {
                "runtime.nl.local_fixture.design_problem_compiler.v1",
                "runtime.nl.local_fixture.n4_candidate.v1",
            }
        )

        # A physical attempt has one recipient. A different permitted fallback
        # requires a new binding and reservation under the same logical job.
        if (
            config is None
            or config.fallback_urls
            or extra_headers
            or allow_simulation
            or (reuse_scope is not None and not managed_fixture)
            or dispatch_admission is None
            or not route_budgets
            or producer_settlement_store is not None
            or config.capture_prompt
        ):
            raise LLMSettlementOwnershipError("gateway_operation_owner_required")
        producer_operation_binding = LLMProducerOperationBinding.model_validate_json(
            producer_operation_binding.model_dump_json()
        )
        if provider_hint is not None and provider_hint != config.default_provider:
            raise LLMSettlementOwnershipError("gateway_operation_recipient_mismatch")
        producer_budget_key = producer_operation_binding.spend_identity
    reuse_guard = None
    if reuse_scope is not None:
        cache_reuse_authorizer = reuse_scope.authorizer
        cache_reuse_principal = reuse_scope.principal
        cache_reuse_context = reuse_scope.context
        prompt_cache = reuse_scope.cache
        require_reuse_authorization = True
        run_id = reuse_scope.run_id
        producer_settlement_store = reuse_scope.settlement_store
        producer_budget_key = f"nl-run:{run_id}"
        reuse_guard = partial(_current_cache_reuse_admission, reuse_scope)
    if allow_simulation and route_budgets is None and is_llm_simulation_mode_enabled():
        simulated_model_ids = tuple(dict.fromkeys((model_name, *DEFAULT_SIMULATED_MODEL_IDS)))
        raw_client: (
            SimulatedGatewayLLMClient | CachingLLMClient | FallbackRouter | GatewayLLMClient
        ) = SimulatedGatewayLLMClient(
            model=model_name,
            provider_hint=provider_hint or "simulated_gateway",
            supported_model_ids=simulated_model_ids,
        )
        simulated_config = config
        if simulated_config is None and reuse_scope is not None and prompt_cache is not None:
            simulated_config = GatewayLLMConfig.from_env()
        if (
            simulated_config is not None
            and simulated_config.cache_maxsize > 0
            and simulated_config.cache_ttl_s > 0
        ):
            raw_client = CachingLLMClient(
                raw_client,
                cache=(
                    prompt_cache
                    if prompt_cache is not None
                    else InMemoryPromptCache(
                        maxsize=simulated_config.cache_maxsize,
                        default_ttl_s=simulated_config.cache_ttl_s,
                    )
                ),
                model=model_name,
                ttl_s=simulated_config.cache_ttl_s,
                origin_retention_limit=simulated_config.cache_maxsize,
                provider_route="simulated_gateway",
                reuse_authorizer=cache_reuse_authorizer,
                reuse_principal=cache_reuse_principal,
                reuse_context=cache_reuse_context,
                require_reuse_authorization=require_reuse_authorization,
                reuse_guard=reuse_guard,
            )
        return TracedLLMClient(
            raw_client,
            model_name=model_name,
            capture_prompt=False,
            run_id=run_id,
            model_variant_id=model_variant_id,
            call_observer=call_observer,
            required_accounting=required_accounting,
            prompt_mode="user",
            provider_name="simulated_gateway",
            prompt_sanitizer=None,
            tracer=tracer,
            metrics=metrics,
            producer_settlement_store=producer_settlement_store,
            producer_budget_key=producer_budget_key,
            cache_settlement_session=session_for_cache_client(raw_client),
            producer_admission_guard=(
                partial(_current_producer_admission, reuse_scope)
                if reuse_scope is not None
                else None
            ),
            producer_begin_executor=(
                partial(_current_producer_begin_executor, reuse_scope)
                if reuse_scope is not None
                else None
            ),
            producer_intent_observer=(
                reuse_scope.intent_observer if reuse_scope is not None else None
            ),
        )
    cfg = config or GatewayLLMConfig.from_env()
    if cfg is None:
        return None
    resolved_provider = provider_hint or cfg.default_provider
    default_plugins = cfg._plugins()
    dispatch_unknown = None
    operation_retry_budget = None
    if route_budgets is not None:
        if producer_settlement_store is not None and not managed_fixture:
            raise LLMSettlementOwnershipError("gateway_route_budget_spend_owner_conflict")
        budget_by_route = dict(route_budgets)
        if set(budget_by_route) != {cfg.base_url, *cfg.fallback_urls}:
            raise ValueError("gateway_route_budget_configuration_mismatch")
        if producer_operation_binding is not None:
            from .dispatch_budget import validate_shared_gateway_route_budgets

            validate_shared_gateway_route_budgets(budget_by_route)
            if (
                budget_by_route[cfg.base_url].budget_key
                != producer_operation_binding.spend_identity
                or budget_by_route[cfg.base_url].operation_binding != producer_operation_binding
            ):
                raise LLMSettlementOwnershipError("gateway_operation_budget_mismatch")
            selected_budget = budget_by_route[cfg.base_url]
            if selected_budget.physical_attempt_policy is not None:
                operation_retry_budget = selected_budget.operation_retry_budget()
        source_admission = dispatch_admission

        def admit_budgeted_dispatch(
            dispatch: GatewayDispatch,
        ) -> AbstractContextManager[None] | None:
            fence = None
            if producer_operation_binding is not None:
                _require_operation_dispatch(
                    cfg, producer_operation_binding, dispatch, budget_by_route[dispatch.url]
                )
            if source_admission is not None:
                fence = source_admission(dispatch)
            elif not dispatch.primary:
                raise LLMSettlementOwnershipError("producer_gateway_alternate_route_not_admitted")
            if producer_operation_binding is not None and fence is None:
                raise LLMSettlementOwnershipError("gateway_operation_source_fence_required")
            if producer_operation_binding is not None:
                _require_selected_operation_refs(
                    budget_by_route[dispatch.url], producer_operation_binding
                )
            budget_by_route[dispatch.url].admit(dispatch)
            if producer_operation_binding is not None and fence is not None:
                return _operation_body_fence(
                    cfg, producer_operation_binding, dispatch, fence, budget_by_route[dispatch.url]
                )
            return fence

        def retain_unknown_charge(dispatch: GatewayDispatch) -> None:
            try:
                budget_by_route[dispatch.url].mark_unknown(dispatch)
            except (OSError, RuntimeError, ValueError) as exc:
                raise LLMSettlementOwnershipError(
                    "gateway_route_unknown_outcome_unavailable"
                ) from exc

        dispatch_admission = admit_budgeted_dispatch
        dispatch_unknown = retain_unknown_charge
    if cfg.fallback_urls or dispatch_admission is not None:
        if reuse_scope is not None:
            dispatch_admission = partial(
                _admit_scoped_gateway_dispatch, reuse_scope, dispatch_admission
            )
        endpoints = [
            EndpointConfig(
                url=cfg.base_url,
                api_key=cfg.api_key,
                model=model_name,
                provider_hint=resolved_provider,
                priority=0,
                timeout_s=cfg.timeout_s,
                max_retries=cfg.max_retries,
                preset=cfg.default_preset,
                default_plugins=default_plugins,
            ),
            *[
                EndpointConfig(
                    url=url,
                    api_key=cfg.api_key,
                    model=model_name,
                    provider_hint=resolved_provider,
                    priority=index + 1,
                    timeout_s=cfg.timeout_s,
                    max_retries=cfg.max_retries,
                    preset=cfg.default_preset,
                    default_plugins=default_plugins,
                )
                for index, url in enumerate(cfg.fallback_urls)
            ],
        ]
        raw_client = FallbackRouter(
            endpoints,
            extra_headers=dict(extra_headers) if extra_headers is not None else None,
            dispatch_admission=dispatch_admission,
            dispatch_unknown=dispatch_unknown,
            operation_binding=producer_operation_binding,
            operation_retry_budget=operation_retry_budget,
        )
    else:
        raw_client = GatewayLLMClient(
            base_url=cfg.base_url,
            api_key=cfg.api_key,
            model=model_name,
            timeout_s=cfg.timeout_s,
            max_retries=cfg.max_retries,
            provider_hint=resolved_provider,
            preset=cfg.default_preset,
            default_plugins=[dict(plugin) for plugin in default_plugins],
            extra_headers=dict(extra_headers) if extra_headers is not None else None,
        )
    if producer_operation_binding is None and cfg.cache_maxsize > 0 and cfg.cache_ttl_s > 0:
        raw_client = CachingLLMClient(
            raw_client,
            cache=(
                prompt_cache
                if prompt_cache is not None
                else InMemoryPromptCache(
                    maxsize=cfg.cache_maxsize,
                    default_ttl_s=cfg.cache_ttl_s,
                )
            ),
            model=model_name,
            ttl_s=cfg.cache_ttl_s,
            origin_retention_limit=cfg.cache_maxsize,
            provider_route=resolved_provider or "gateway",
            inflight_timeout_s=cfg.timeout_s,
            reuse_authorizer=cache_reuse_authorizer,
            reuse_principal=cache_reuse_principal,
            reuse_context=cache_reuse_context,
            require_reuse_authorization=require_reuse_authorization,
            reuse_guard=reuse_guard,
        )
    cache_settlement_session = getattr(raw_client, "_cache_settlement_session", None)
    if cache_settlement_session is None:
        cache_settlement_session = session_for_cache_client(raw_client)
    prompt_sanitizer = PromptSanitizer() if cfg.enable_prompt_sanitizer else None
    return TracedLLMClient(
        raw_client,
        model_name=model_name,
        capture_prompt=cfg.capture_prompt,
        max_prompt_length=cfg.max_prompt_length,
        run_id=run_id,
        model_variant_id=model_variant_id,
        call_observer=call_observer,
        required_accounting=required_accounting,
        prompt_mode="user",
        provider_name=resolved_provider or "gateway",
        prompt_sanitizer=prompt_sanitizer,
        tracer=tracer,
        metrics=metrics,
        cache_settlement_session=cache_settlement_session,
        producer_settlement_store=producer_settlement_store,
        producer_budget_key=producer_budget_key,
        producer_admission_guard=(
            partial(_current_producer_admission, reuse_scope) if reuse_scope is not None else None
        ),
        producer_begin_executor=(
            partial(_current_producer_begin_executor, reuse_scope)
            if reuse_scope is not None
            else None
        ),
        producer_intent_observer=(reuse_scope.intent_observer if reuse_scope is not None else None),
        producer_direct_transport=_direct_producer_transport(reuse_scope, raw_client),
        producer_operation_binding=producer_operation_binding,
    )


__all__ = [
    "GatewayLLMConfig",
    "create_traced_gateway_client",
    "gateway_cache_reuse_scope",
    "is_llm_simulation_mode_enabled",
]
