"""Bind isolated local NL rehearsals to the actual worker and gateway calls."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from polisyos.common.producer_request import ProducerRequestBinding, owned_producer_request_context
from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.scientist import create_traced_gateway_client

from .nl_local_dispatch import (
    _FIXTURE_API_KEY,
    LocalNLAuthenticatedJob,
    LocalNLDispatchAdmission,
    LocalNLPreparedOperation,
    _CompilerKind,
    _is_numeric_loopback_endpoint,
    _N4Kind,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from polisyos.scientist import GatewayLLMConfig

    from .selected_llm_profile import SelectedLLMProfile

LOCAL_FIXTURE_CONTEXT = "_policyos_local_fixture_job"


@dataclass(frozen=True, slots=True)
class LocalNLFixtureIssuer:
    """Server-only handler scoped to an explicit finite set of synthetic questions."""

    profile_id: str
    model_id: str
    endpoint: str
    questions: tuple[str, ...]
    issue: Callable[[LocalNLAuthenticatedJob, LocalNLPreparedOperation], LocalNLDispatchAdmission]


def local_fixture_issuer(
    service: object,
    selected: SelectedLLMProfile,
    config: GatewayLLMConfig,
    *,
    profile: str,
    question: object,
) -> LocalNLFixtureIssuer | None:
    """Require explicit on-server registration at both launch and worker admission."""
    issuer = getattr(service, "_local_nl_fixture", None)
    if (
        type(issuer) is not LocalNLFixtureIssuer
        or profile != "dev"
        or selected.provider != "controlled_local_gateway"
        or selected.profile_id != issuer.profile_id
        or selected.model_id != issuer.model_id
        or selected.base_url != issuer.endpoint
        or config.base_url != issuer.endpoint
        or not _is_numeric_loopback_endpoint(issuer.endpoint)
        or config.api_key != _FIXTURE_API_KEY
        or config.default_provider != selected.provider
        or config.default_preset is not None
        or config._plugins()
        or config.fallback_urls
        or config.max_retries
        or config.capture_prompt
        or config.cache_ttl_s
        or config.cache_maxsize
        or type(question) is not str
        or not question
        or type(issuer.questions) is not tuple
        or question not in issuer.questions
        or not callable(issuer.issue)
    ):
        return None
    return issuer


@dataclass(frozen=True, slots=True)
class LocalNLFixtureJob:
    """Ephemeral worker identity and original input, excluded from all prompts."""

    issuer: LocalNLFixtureIssuer
    authenticated: LocalNLAuthenticatedJob
    question: str


@dataclass(frozen=True, slots=True)
class LocalNLFixtureClient:
    """Request a separate permission after the actual producer has prepared each call."""

    n4_completion_token_limit = 8192
    n4_response_healing_allowed = False

    job: LocalNLFixtureJob
    config: GatewayLLMConfig
    profile: Mapping[str, object]
    client_options: Mapping[str, Any]
    compiler: bool

    def _config(self) -> GatewayLLMConfig:
        issuer = self.job.issuer
        if (
            self.config.base_url != issuer.endpoint
            or self.config.api_key != _FIXTURE_API_KEY
            or self.config.default_provider != "controlled_local_gateway"
            or not _is_numeric_loopback_endpoint(issuer.endpoint)
            or self.profile.get("profile_id") != issuer.profile_id
            or self.profile.get("model_id") != issuer.model_id
            or self.job.question not in issuer.questions
            or self.config.fallback_urls
            or self.config.default_preset is not None
            or self.config._plugins()
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_route_changed")
        return replace(self.config, enable_prompt_sanitizer=False)

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        """Check the actual local /models route without submitting prompt data."""
        from .nl_pipeline import _close_llm_client

        client = create_traced_gateway_client(
            model_name=self.job.issuer.model_id, config=self._config(), allow_simulation=False
        )
        if client is None:
            raise LLMSettlementOwnershipError("nl_local_fixture_preflight_missing")
        try:
            return await client.list_model_ids(timeout=timeout)
        finally:
            await _close_llm_client(client)

    async def generate(self, **request: object) -> object:
        """Preserve the native provider scope, per-call cap, and durable producer audit."""
        from .nl_pipeline import _close_llm_client, _selected_dispatch_kwargs

        config = self._config()
        issuer = self.job.issuer
        binding = None
        if not self.compiler:
            owner = owned_producer_request_context(request)
            binding = ProducerRequestBinding(
                owner["subject_ref"], owner["model_id"], owner["producer_id"]
            )
        wire = config._completion_bytes(issuer.model_id, request)
        kind = _CompilerKind if self.compiler else _N4Kind
        op = LocalNLPreparedOperation(
            operation_id=f"{self.job.authenticated.job_id}:{sha256(wire).hexdigest()}",
            operation_kind=kind,
            raw_input=self.job.question.encode("utf-8"),
            wire_payload=wire,
            n4_binding=binding,
        )
        admission = issuer.issue(self.job.authenticated, op)
        if (
            type(admission) is not LocalNLDispatchAdmission
            or admission.producer_operation_binding.operation_id != op.operation_id
            or admission.producer_operation_binding.operation_ref.kind != kind
            or admission.gateway_config.base_url != issuer.endpoint
            or admission.gateway_config.profile_registry is not config.profile_registry
            or admission.gateway_config._completion_bytes(issuer.model_id, request) != wire
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_admission_mismatch")
        dispatch = _selected_dispatch_kwargs(
            context={
                "_policyos_selected_llm_profile": self.profile,
                "_policyos_selected_llm_dispatch": admission.owner_context(),
            },
            config=admission.gateway_config,
        )
        client = create_traced_gateway_client(
            model_name=issuer.model_id,
            config=admission.gateway_config,
            **dispatch,
            **self.client_options,
        )
        if client is None:
            raise LLMSettlementOwnershipError("nl_local_fixture_client_missing")
        try:
            return await client.generate(**request)
        finally:
            await _close_llm_client(client)
