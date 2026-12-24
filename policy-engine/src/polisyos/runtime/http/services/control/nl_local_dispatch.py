"""Admit exact, server-owned synthetic NL fixture calls to one loopback model.

This module has no environment lookup, profile singleton, simulation path, or
remote route. Its caller must inject the server's selected registry, the exact
``ControlledCandidateGateway.environment()`` mapping, a durable CAS, a shared
finite budget ledger, and a fixture scope that was created by the server owner.
"""

from __future__ import annotations

import json
import os
import stat
import threading
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.common.producer_request import (
    ProducerRequestBinding,
    read_producer_payload,
)
from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactTenantContextInfo,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import LLMProducerOperationBinding, LLMSettlementOwnershipError
from polisyos.runtime.http.services.control.selected_llm_profile import (
    selected_llm_profile_from_model,
)
from polisyos.scientist import (
    GatewayDispatch,
    GatewayLLMConfig,
    GatewayRouteBudget,
    GatewayRouteTariff,
    freeze_wire_object,
    normalize_provider_endpoint,
)
from polisyos.scientist.orchestration.engine import BudgetLimit, FileBudgetLedger
from polisyos.scientist.orchestration.llm.profiles import ModelProfile, ModelProfileRegistry

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_HexDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Stage = Literal["draft", "drafter_multipass", "drafter_consolidation", "formalizer", "critic"]
_CompilerKind = "runtime.nl.local_fixture.design_problem_compiler.v1"
_N4Kind = "runtime.nl.local_fixture.n4_candidate.v1"
_PermissionKind = "runtime.nl.local_fixture.permission.v1"
_InputKind = "runtime.nl.local_fixture.input_digest.v1"
_SCHEMA_KIND = "runtime.nl.local_fixture.result_schema.v1"
_ConsumerKind = "runtime.nl.local_fixture.consumer.v1"
_COMPILER_TOOL = "emit_design_problem"
_N4_OWNER = "scientist.n4"
_FIXTURE_API_KEY = "sk-synthetic-local-fixture-key"
_ENVIRONMENT_KEYS = frozenset(
    {
        "POLISYOS_LLM_SIMULATION_MODE",
        "POLISYOS_LLM_GATEWAY_BASE_URL",
        "POLISYOS_LLM_GATEWAY_API_KEY",
        "POLISYOS_LLM_GATEWAY_MAX_RETRIES",
        "POLISYOS_LLM_FALLBACK_URLS",
    }
)


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class LocalNLFixtureOperationPermission(_Contract):
    """One fixed raw input, exact wire request, result contract, and finite call."""

    operation_id: str = Field(min_length=1, max_length=160)
    operation_kind: Literal[_CompilerKind, _N4Kind]
    stage: _Stage | None = None
    raw_input_sha256: _Digest
    wire_payload_sha256: _Digest
    result_schema_sha256: _Digest
    tools_sha256: _HexDigest | None
    max_request_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    max_completion_tokens: int = Field(gt=0, le=32768)
    max_timeout_s: int = Field(gt=0, le=300)
    expires_at: datetime
    attempt_number: int = Field(default=1, ge=1)
    n4_subject_ref: _Digest | None = None
    n4_source_input_sha256: _HexDigest | None = None
    n4_prepared_input_sha256: _HexDigest | None = None
    n4_context_id: _HexDigest | None = None
    n4_instance: str | None = None
    n4_attempt: int | None = None

    @model_validator(mode="after")
    def _validate_operation_kind(self) -> LocalNLFixtureOperationPermission:
        """Keep compiler and N4 permissions structurally distinct."""
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ValueError("nl_local_fixture_operation_expiry_must_be_aware")
        n4_fields = (
            self.n4_subject_ref,
            self.n4_source_input_sha256,
            self.n4_prepared_input_sha256,
            self.n4_context_id,
            self.n4_instance,
            self.n4_attempt,
        )
        if self.operation_kind == _CompilerKind:
            if (
                self.stage is not None
                or self.tools_sha256 is None
                or any(value is not None for value in n4_fields)
            ):
                raise ValueError("nl_local_fixture_compiler_permission_shape_invalid")
        elif (
            self.stage is None
            or self.tools_sha256 is not None
            or any(value is None for value in n4_fields)
            or not self.n4_instance
            or self.n4_attempt is None
        ):
            raise ValueError("nl_local_fixture_n4_permission_shape_invalid")
        return self


class LocalNLFixtureScope(_Contract):
    """Server-injected, finite synthetic fixture authority for one authenticated job."""

    fixture_id: str = Field(min_length=1, max_length=160)
    case_id: str = Field(min_length=1, max_length=160)
    tenant_id: str = Field(min_length=1, max_length=160)
    cell_id: str | None
    authenticated_job_id: str = Field(min_length=1, max_length=160)
    run_id: str = Field(min_length=1, max_length=160)
    actor_id: str = Field(min_length=1, max_length=160)
    role: str = Field(min_length=1, max_length=128)
    profile_id: str = Field(min_length=1, max_length=128)
    profile_fingerprint: _Digest
    endpoint_fingerprint: _Digest
    selection_fingerprint: _Digest
    model_id: str = Field(min_length=1, max_length=256)
    endpoint: str = Field(min_length=1, max_length=512)
    budget_key: str = Field(min_length=1, max_length=256)
    shared_cap_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    expires_at: datetime
    operations: tuple[LocalNLFixtureOperationPermission, ...] = Field(min_length=1)
    transfer_scope: Literal["loopback_only"] = "loopback_only"
    external_effects: Literal[False] = False

    @model_validator(mode="after")
    def _validate_scope(self) -> LocalNLFixtureScope:
        """Reject expired, ambiguous, over-cap, or externally routed fixture grants."""
        now = datetime.now(UTC)
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ValueError("nl_local_fixture_scope_expiry_must_be_aware")
        if self.expires_at <= now:
            raise ValueError("nl_local_fixture_scope_expired")
        if any(
            item.expires_at <= now
            or item.expires_at > self.expires_at
            or item.max_request_usd > self.shared_cap_usd
            for item in self.operations
        ):
            raise ValueError("nl_local_fixture_operation_scope_invalid")
        if len({item.operation_id for item in self.operations}) != len(self.operations):
            raise ValueError("nl_local_fixture_operation_id_duplicate")
        if self.budget_key != f"nl-run:{self.run_id}":
            raise ValueError("nl_local_fixture_budget_must_match_run")
        if normalize_provider_endpoint(self.endpoint) != self.endpoint:
            raise ValueError("nl_local_fixture_endpoint_not_canonical")
        if not _is_numeric_loopback_endpoint(self.endpoint):
            raise ValueError("nl_local_fixture_endpoint_not_loopback")
        return self


class LocalNLAuthenticatedJob(_Contract):
    """Authenticated, replay-validated worker identity passed separately from a grant."""

    tenant_id: str = Field(min_length=1, max_length=160)
    cell_id: str | None
    job_id: str = Field(min_length=1, max_length=160)
    run_id: str = Field(min_length=1, max_length=160)
    actor_id: str = Field(min_length=1, max_length=160)
    role: str = Field(min_length=1, max_length=128)


@dataclass(frozen=True, slots=True)
class LocalNLPreparedOperation:
    """Actual final wire body plus the exact raw fixture input, never a client claim."""

    operation_id: str
    operation_kind: Literal[_CompilerKind, _N4Kind]
    raw_input: bytes = field(repr=False)
    wire_payload: bytes = field(repr=False)
    n4_binding: ProducerRequestBinding | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class LocalNLDispatchAdmission:
    """Server-built config and dispatch proof consumed by the real Gateway factory."""

    gateway_config: GatewayLLMConfig = field(repr=False)
    producer_operation_binding: LLMProducerOperationBinding
    route_budgets: Mapping[str, GatewayRouteBudget] = field(repr=False)
    dispatch_admission: Callable[[GatewayDispatch], AbstractContextManager[None]] = field(
        repr=False, compare=False
    )

    def owner_context(self) -> dict[str, object]:
        """Return the exact three internal values accepted by NL dispatch wiring."""
        return {
            "producer_operation_binding": self.producer_operation_binding,
            "route_budgets": self.route_budgets,
            "dispatch_admission": self.dispatch_admission,
        }


def local_nl_gateway_config_for_profile(
    *,
    registry: ModelProfileRegistry,
    profile_id: str,
    gateway_environment: Mapping[str, str],
    max_timeout_s: int,
) -> GatewayLLMConfig:
    """Build the no-fallback fixture config before preparing an exact wire body."""
    if type(registry) is not ModelProfileRegistry or type(max_timeout_s) is not int:
        raise LLMSettlementOwnershipError("nl_local_fixture_config_owner_untyped")
    if not 0 < max_timeout_s <= 300:
        raise LLMSettlementOwnershipError("nl_local_fixture_timeout_invalid")
    profile = registry.get(profile_id)
    if type(profile) is not ModelProfile or not profile.enabled:
        raise LLMSettlementOwnershipError("nl_local_fixture_profile_unavailable")
    selected = selected_llm_profile_from_model(profile)
    if (
        selected.profile_id != profile_id
        or selected.provider != "controlled_local_gateway"
        or profile.preset_id is not None
        or profile.provider_plugins
        or not _is_numeric_loopback_endpoint(selected.base_url)
    ):
        raise LLMSettlementOwnershipError("nl_local_fixture_profile_not_isolated")
    base_url = _validate_gateway_environment(gateway_environment)
    if selected.base_url != base_url:
        raise LLMSettlementOwnershipError("nl_local_fixture_gateway_route_mismatch")
    return GatewayLLMConfig(
        base_url=base_url,
        api_key=gateway_environment["POLISYOS_LLM_GATEWAY_API_KEY"],
        timeout_s=float(max_timeout_s),
        max_retries=0,
        default_provider="controlled_local_gateway",
        capture_prompt=False,
        fallback_urls=(),
        cache_ttl_s=0,
        cache_maxsize=0,
        default_preset=None,
        enable_privacy_sanitization_plugin=False,
        enable_prompt_sanitizer=False,
        profile_registry=registry,
    )


def local_nl_tools_sha256(wire_payload: bytes) -> str | None:
    """Return the exact Gateway ``tools_sha256`` for a detached wire payload."""
    body = _decode_wire_payload(wire_payload)
    return _tools_sha256(body)


def local_nl_result_schema_sha256(
    operation_kind: Literal[_CompilerKind, _N4Kind],
    wire_payload: bytes,
    *,
    n4_binding: ProducerRequestBinding | None = None,
) -> str:
    """Return the CAS artifact digest for the exact compiler or N4 result schema."""
    body = _decode_wire_payload(wire_payload)
    if not _wire_is_candidate_only(body, operation_kind):
        raise LLMSettlementOwnershipError("nl_local_fixture_prepared_request_mismatch")
    n4_context: dict[str, object] | None = None
    if operation_kind == _N4Kind:
        if type(n4_binding) is not ProducerRequestBinding or n4_binding.producer_id != _N4_OWNER:
            raise LLMSettlementOwnershipError("nl_local_fixture_n4_binding_missing")
        try:
            n4_context = read_producer_payload(body)
        except (TypeError, ValueError) as exc:
            raise LLMSettlementOwnershipError("nl_local_fixture_n4_context_invalid") from exc
        if (
            n4_context.get("producer_id") != n4_binding.producer_id
            or n4_context.get("subject_ref") != n4_binding.subject_ref
            or n4_context.get("model_id") != n4_binding.model_id
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_n4_binding_mismatch")
    elif n4_binding is not None:
        raise LLMSettlementOwnershipError("nl_local_fixture_compiler_n4_binding_refused")
    payload = _result_schema_payload(operation_kind, body, n4_context)
    return "sha256:" + sha256(to_canonical_bytes(payload, CanonSpec())).hexdigest()


def build_local_nl_dispatch_admission(
    *,
    scope: LocalNLFixtureScope,
    authenticated_job: LocalNLAuthenticatedJob,
    operation: LocalNLPreparedOperation,
    registry: ModelProfileRegistry,
    gateway_environment: Mapping[str, str],
    cas: FileSystemCAS,
    ledger: FileBudgetLedger,
) -> LocalNLDispatchAdmission:
    """Build one exact loopback route binding from a prepared real request.

    The request must match a pre-existing server-owned fixture operation grant
    byte-for-byte. This function does not issue grants or approve user input.
    """
    if (
        type(scope) is not LocalNLFixtureScope
        or type(authenticated_job) is not LocalNLAuthenticatedJob
        or type(operation) is not LocalNLPreparedOperation
    ):
        raise LLMSettlementOwnershipError("nl_local_fixture_owner_input_untyped")
    if type(registry) is not ModelProfileRegistry:
        raise LLMSettlementOwnershipError("nl_local_fixture_registry_not_injected")
    if type(cas) is not FileSystemCAS or type(ledger) is not FileBudgetLedger:
        raise LLMSettlementOwnershipError("nl_local_fixture_durable_owner_missing")
    now = datetime.now(UTC)
    if scope.expires_at <= now:
        raise LLMSettlementOwnershipError("nl_local_fixture_scope_expired")
    if (
        authenticated_job.tenant_id != scope.tenant_id
        or authenticated_job.cell_id != scope.cell_id
        or authenticated_job.job_id != scope.authenticated_job_id
        or authenticated_job.run_id != scope.run_id
        or authenticated_job.actor_id != scope.actor_id
        or authenticated_job.role != scope.role
    ):
        raise LLMSettlementOwnershipError("nl_local_fixture_authenticated_job_mismatch")

    grant = next(
        (item for item in scope.operations if item.operation_id == operation.operation_id), None
    )
    if grant is None or grant.operation_kind != operation.operation_kind or grant.expires_at <= now:
        raise LLMSettlementOwnershipError("nl_local_fixture_operation_not_authorized")

    profile = registry.get(scope.profile_id)
    if type(profile) is not ModelProfile or not profile.enabled:
        raise LLMSettlementOwnershipError("nl_local_fixture_profile_unavailable")
    selected = selected_llm_profile_from_model(profile)
    if (
        profile.profile_id != scope.profile_id
        or profile.provider != "controlled_local_gateway"
        or profile.model_id != scope.model_id
        or profile.preset_id is not None
        or profile.provider_plugins
        or selected.profile_fingerprint != scope.profile_fingerprint
        or selected.endpoint_fingerprint != scope.endpoint_fingerprint
        or selected.selection_fingerprint != scope.selection_fingerprint
        or selected.base_url != scope.endpoint
    ):
        raise LLMSettlementOwnershipError("nl_local_fixture_profile_scope_mismatch")

    config = local_nl_gateway_config_for_profile(
        registry=registry,
        profile_id=scope.profile_id,
        gateway_environment=gateway_environment,
        max_timeout_s=grant.max_timeout_s,
    )
    base_url = config.base_url

    body = _decode_wire_payload(operation.wire_payload)
    raw_input_sha256 = "sha256:" + sha256(operation.raw_input).hexdigest()
    wire_payload_sha256 = "sha256:" + sha256(operation.wire_payload).hexdigest()
    if (
        raw_input_sha256 != grant.raw_input_sha256
        or wire_payload_sha256 != grant.wire_payload_sha256
        or body.get("model") != scope.model_id
        or type(body.get("max_tokens")) is not int
        or body["max_tokens"] != grant.max_completion_tokens
        or not _wire_is_candidate_only(body, operation.operation_kind)
    ):
        raise LLMSettlementOwnershipError("nl_local_fixture_prepared_request_mismatch")
    tools_sha256 = _tools_sha256(body)
    if tools_sha256 != grant.tools_sha256:
        raise LLMSettlementOwnershipError("nl_local_fixture_tool_schema_mismatch")

    n4_context: dict[str, object] | None = None
    if operation.operation_kind == _N4Kind:
        binding = operation.n4_binding
        if type(binding) is not ProducerRequestBinding or binding.producer_id != _N4_OWNER:
            raise LLMSettlementOwnershipError("nl_local_fixture_n4_binding_missing")
        try:
            n4_context = read_producer_payload(body)
        except (TypeError, ValueError) as exc:
            raise LLMSettlementOwnershipError("nl_local_fixture_n4_context_invalid") from exc
        if (
            n4_context.get("producer_id") != _N4_OWNER
            or n4_context.get("subject_ref") != grant.n4_subject_ref
            or n4_context.get("model_id") != scope.model_id
            or n4_context.get("stage") != grant.stage
            or n4_context.get("source_input_sha256") != grant.n4_source_input_sha256
            or n4_context.get("prepared_input_sha256") != grant.n4_prepared_input_sha256
            or n4_context.get("context_id") != grant.n4_context_id
            or n4_context.get("instance") != grant.n4_instance
            or n4_context.get("attempt") != grant.n4_attempt
            or (binding.subject_ref, binding.model_id, binding.producer_id)
            != (grant.n4_subject_ref, scope.model_id, _N4_OWNER)
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_n4_context_scope_mismatch")
    elif operation.n4_binding is not None:
        raise LLMSettlementOwnershipError("nl_local_fixture_compiler_n4_binding_refused")

    schema_payload = _result_schema_payload(operation.operation_kind, body, n4_context)
    store = cas.for_tenant(scope.tenant_id, scope.cell_id)
    result_schema_ref = _store_artifact(store, scope, _SCHEMA_KIND, schema_payload)
    if str(result_schema_ref.artifact_id) != grant.result_schema_sha256:
        raise LLMSettlementOwnershipError("nl_local_fixture_result_schema_mismatch")
    input_ref = _store_artifact(
        store,
        scope,
        _InputKind,
        {
            "raw_input_sha256": raw_input_sha256,
            "wire_payload_sha256": wire_payload_sha256,
            "operation_id": grant.operation_id,
            "fixture_id": scope.fixture_id,
        },
    )
    operation_payload: dict[str, object] = {
        "operation_id": grant.operation_id,
        "operation_kind": grant.operation_kind,
        "fixture_id": scope.fixture_id,
        "case_id": scope.case_id,
        "authenticated_job_id": scope.authenticated_job_id,
        "actor_id": scope.actor_id,
        "role": scope.role,
        "profile_id": scope.profile_id,
        "profile_fingerprint": scope.profile_fingerprint,
        "endpoint_fingerprint": scope.endpoint_fingerprint,
        "selection_fingerprint": scope.selection_fingerprint,
        "wire_payload_sha256": wire_payload_sha256,
        "result_schema_sha256": grant.result_schema_sha256,
        "stage": grant.stage,
    }
    if n4_context is not None:
        operation_payload["producer_request"] = {
            key: n4_context[key]
            for key in (
                "producer_id",
                "subject_ref",
                "model_id",
                "stage",
                "instance",
                "attempt",
                "source_input_sha256",
                "prepared_input_sha256",
                "context_id",
            )
        }
    operation_ref = _store_artifact(store, scope, grant.operation_kind, operation_payload)
    consumer_ref = _store_artifact(
        store,
        scope,
        _ConsumerKind,
        _consumer_payload(operation.operation_kind, grant.stage),
    )
    permission_ref = _store_artifact(
        store,
        scope,
        _PermissionKind,
        _permission_payload(scope, grant, tools_sha256),
    )
    binding = LLMProducerOperationBinding(
        operation_ref=operation_ref,
        input_refs=(input_ref,),
        input_sha256=wire_payload_sha256,
        result_schema_ref=result_schema_ref,
        consumer_ref=consumer_ref,
        permission_ref=permission_ref,
        profile_id=scope.profile_id,
        profile_fingerprint=scope.profile_fingerprint,
        endpoint_fingerprint=scope.endpoint_fingerprint,
        operation_id=grant.operation_id,
        spend_identity=scope.budget_key,
    )

    state, remaining = ledger.load_for_admission(scope.budget_key)
    limit = state.limits.get(scope.budget_key)
    if (
        type(limit) is not BudgetLimit
        or not limit.max_usd.is_finite()
        or limit.max_usd != scope.shared_cap_usd
        or remaining is None
        or remaining < grant.max_request_usd
    ):
        raise LLMSettlementOwnershipError("nl_local_fixture_shared_budget_not_admitted")
    tariff = GatewayRouteTariff(
        tariff_id=f"nl-local-fixture:{scope.fixture_id}:{grant.operation_id}",
        provider_route=base_url,
        model=scope.model_id,
        provider_receipt_public_key=None,
        max_charge_usd=grant.max_request_usd,
        max_request_bytes=len(operation.wire_payload),
        max_completion_tokens=grant.max_completion_tokens,
        max_timeout_s=grant.max_timeout_s,
        tools_allowed=operation.operation_kind == _CompilerKind,
        response_format_allowed=body.get("response_format") == {"type": "json_object"},
    )
    budget = GatewayRouteBudget(
        ledger=ledger,
        cas=store,
        tariff=tariff,
        budget_key=scope.budget_key,
        attempt_number=grant.attempt_number,
        operation_binding=binding,
    )
    _claim_operation_once(ledger, scope, grant)
    admission = _one_use_dispatch_admission(
        scope=scope,
        grant=grant,
        operation=operation,
        config=config,
        binding=binding,
        tools_sha256=tools_sha256,
        timeout_s=grant.max_timeout_s,
    )
    return LocalNLDispatchAdmission(
        gateway_config=config,
        producer_operation_binding=binding,
        route_budgets={base_url: budget},
        dispatch_admission=admission,
    )


def _validate_gateway_environment(environment: Mapping[str, str]) -> str:
    """Accept only the dedicated synthetic loopback fixture environment."""
    if type(environment) is not dict or set(environment) != _ENVIRONMENT_KEYS:
        raise LLMSettlementOwnershipError("nl_local_fixture_environment_shape_invalid")
    if (
        environment["POLISYOS_LLM_SIMULATION_MODE"] != "0"
        or environment["POLISYOS_LLM_GATEWAY_API_KEY"] != _FIXTURE_API_KEY
        or environment["POLISYOS_LLM_GATEWAY_MAX_RETRIES"] != "0"
        or environment["POLISYOS_LLM_FALLBACK_URLS"] != ""
    ):
        raise LLMSettlementOwnershipError("nl_local_fixture_environment_not_isolated")
    endpoint = environment["POLISYOS_LLM_GATEWAY_BASE_URL"]
    if not _is_numeric_loopback_endpoint(endpoint):
        raise LLMSettlementOwnershipError("nl_local_fixture_endpoint_not_loopback")
    try:
        return normalize_provider_endpoint(endpoint)
    except ValueError as exc:
        raise LLMSettlementOwnershipError("nl_local_fixture_endpoint_invalid") from exc


def _is_numeric_loopback_endpoint(endpoint: str) -> bool:
    """Require an explicit numeric loopback HTTP URL with no redirecting syntax."""
    from ipaddress import ip_address
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(endpoint)
        address = ip_address(parts.hostname or "")
        port = parts.port
    except (ValueError, TypeError):
        return False
    return (
        parts.scheme == "http"
        and address.is_loopback
        and parts.username is None
        and parts.password is None
        and parts.query == ""
        and parts.fragment == ""
        and port is not None
        and 0 < port <= 65535
        and bool(parts.path)
        and not parts.path.endswith("//")
    )


def _decode_wire_payload(wire_payload: bytes) -> dict[str, object]:
    if type(wire_payload) is not bytes or not wire_payload:
        raise LLMSettlementOwnershipError("nl_local_fixture_wire_payload_missing")
    try:
        body = json.loads(wire_payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LLMSettlementOwnershipError("nl_local_fixture_wire_payload_invalid") from exc
    if type(body) is not dict:
        raise LLMSettlementOwnershipError("nl_local_fixture_wire_payload_invalid")
    try:
        if freeze_wire_object(body) != wire_payload:
            raise ValueError("wire_bytes_not_canonical")
    except (TypeError, ValueError) as exc:
        raise LLMSettlementOwnershipError("nl_local_fixture_wire_payload_not_canonical") from exc
    return body


def _wire_is_candidate_only(body: Mapping[str, object], operation_kind: str) -> bool:
    allowed_keys = {
        "model",
        "messages",
        "max_tokens",
        "temperature",
        "seed",
        "tools",
        "tool_choice",
        "metadata",
        "response_format",
    }
    messages = body.get("messages")
    if (
        set(body) - allowed_keys
        or type(messages) is not list
        or not messages
        or any(
            type(message) is not dict
            or set(message) != {"role", "content"}
            or type(message.get("role")) is not str
            or message.get("role") not in {"system", "user", "assistant"}
            or type(message.get("content")) is not str
            for message in messages
        )
    ):
        return False
    if type(body.get("temperature")) not in (int, float) or body.get("temperature") != 0:
        return False
    if body.get("stream") is True or (
        "response_format" in body
        and (operation_kind != _N4Kind or body["response_format"] != {"type": "json_object"})
    ):
        return False
    if operation_kind == _CompilerKind:
        if "metadata" in body:
            return False
        tools = body.get("tools")
        choice = body.get("tool_choice")
        return (
            type(tools) is list
            and len(tools) == 1
            and type(tools[0]) is dict
            and tools[0].get("type") == "function"
            and type(tools[0].get("function")) is dict
            and tools[0]["function"].get("name") == _COMPILER_TOOL
            and choice == {"type": "function", "function": {"name": _COMPILER_TOOL}}
        )
    metadata = body.get("metadata")
    return (
        not body.get("tools")
        and body.get("tool_choice") is None
        and type(metadata) is dict
        and set(metadata) == {"polisyos_producer_request"}
    )


def _tools_sha256(body: Mapping[str, object]) -> str | None:
    tools = body.get("tools")
    if not tools:
        return None
    try:
        return sha256(
            freeze_wire_object({"tools": tools, "tool_choice": body.get("tool_choice")})
        ).hexdigest()
    except (TypeError, ValueError) as exc:
        raise LLMSettlementOwnershipError("nl_local_fixture_tool_schema_invalid") from exc


def _result_schema_payload(
    operation_kind: str,
    body: Mapping[str, object],
    n4_context: Mapping[str, object] | None,
) -> dict[str, object]:
    if operation_kind == _CompilerKind:
        return {
            "schema_version": "polisyos.runtime.nl.local_fixture.design_problem_result.v1",
            "tool_name": _COMPILER_TOOL,
            "tools": body["tools"],
            "tool_choice": body["tool_choice"],
            "consumer": "DesignProblem.model_validate+admissibility_grounding",
            "finish_reason": "tool_calls",
            "authority": "candidate_only",
        }
    if n4_context is None:
        raise LLMSettlementOwnershipError("nl_local_fixture_n4_result_schema_context_missing")
    return {
        "schema_version": "polisyos.runtime.nl.local_fixture.n4_candidate_result.v1",
        "producer_id": _N4_OWNER,
        "subject_ref": n4_context["subject_ref"],
        "model_id": n4_context["model_id"],
        "stage": n4_context["stage"],
        "instance": n4_context["instance"],
        "attempt": n4_context["attempt"],
        "response_contract": "assistant_text_stop_no_tools",
        "consumer": "scientist.n4.stage_candidate_validator",
        "authority": "candidate_unverified",
    }


def _consumer_payload(operation_kind: str, stage: str | None) -> dict[str, object]:
    return {
        "operation_kind": operation_kind,
        "consumer": (
            "DesignProblem.model_validate+admissibility_grounding"
            if operation_kind == _CompilerKind
            else "scientist.n4.stage_candidate_validator"
        ),
        "stage": stage,
        "authority": "candidate_only",
        "promotion": "forbidden",
    }


def _permission_payload(
    scope: LocalNLFixtureScope,
    grant: LocalNLFixtureOperationPermission,
    tools_sha256: str | None,
) -> dict[str, object]:
    """Return the exact permission wire shape validated by the gateway factory."""
    return {
        "fixture_id": scope.fixture_id,
        "case_id": scope.case_id,
        "tenant_id": scope.tenant_id,
        "cell_id": scope.cell_id,
        "authenticated_job_id": scope.authenticated_job_id,
        "actor_id": scope.actor_id,
        "role": scope.role,
        "profile_id": scope.profile_id,
        "provider": "controlled_local_gateway",
        "model_id": scope.model_id,
        "endpoint": scope.endpoint,
        "profile_fingerprint": scope.profile_fingerprint,
        "endpoint_fingerprint": scope.endpoint_fingerprint,
        "operation_id": grant.operation_id,
        "operation_kind": grant.operation_kind,
        "stage": grant.stage,
        "raw_input_sha256": grant.raw_input_sha256,
        "wire_payload_sha256": grant.wire_payload_sha256,
        "result_schema_sha256": grant.result_schema_sha256,
        "tools_sha256": tools_sha256,
        "budget_key": scope.budget_key,
        "shared_cap_usd": str(scope.shared_cap_usd),
        "max_request_usd": str(grant.max_request_usd),
        "max_completion_tokens": grant.max_completion_tokens,
        "max_timeout_s": grant.max_timeout_s,
        "expires_at": grant.expires_at.isoformat(),
        "transfer_scope": "loopback_only",
        "external_effects": False,
    }


def _store_artifact(
    store: FileSystemCAS,
    scope: LocalNLFixtureScope,
    kind: str,
    payload: dict[str, object],
) -> SelectedArtifactRef:
    ref = store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1"),
            governance=ArtifactGovernanceInfo(classification="restricted"),
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=scope.tenant_id, cell_id=scope.cell_id
            ),
        ),
        return_selected_profile=True,
    )
    return SelectedArtifactRef.model_validate(ref, from_attributes=True)


def _claim_operation_once(
    ledger: FileBudgetLedger,
    scope: LocalNLFixtureScope,
    grant: LocalNLFixtureOperationPermission,
) -> None:
    """Durably consume one local operation ID before it can reach a provider."""
    ledger_path = getattr(ledger, "_path", None)
    try:
        if not isinstance(ledger_path, Path) or ledger_path.is_symlink():
            raise ValueError("ledger_path_not_concrete")
        ledger_stat = ledger_path.lstat()
        parent_stat = ledger_path.parent.lstat()
        if not stat.S_ISREG(ledger_stat.st_mode) or not stat.S_ISDIR(parent_stat.st_mode):
            raise ValueError("ledger_owner_path_not_concrete")
        ledger_id = ledger.settlement_owner_identity[0]
    except (AttributeError, FileNotFoundError, OSError, ValueError, IndexError) as exc:
        raise LLMSettlementOwnershipError("nl_local_fixture_operation_claim_unavailable") from exc

    identity = {
        "ledger_id": ledger_id,
        "fixture_id": scope.fixture_id,
        "case_id": scope.case_id,
        "run_id": scope.run_id,
        "job_id": scope.authenticated_job_id,
        "operation_id": grant.operation_id,
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    identity_sha256 = sha256(encoded).hexdigest()
    marker = ledger_path.parent / f".{ledger_path.name}.nl-local-{identity_sha256}.claim"
    record = json.dumps(
        {"operation_identity_sha256": identity_sha256},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = -1
    try:
        descriptor = os.open(marker, flags, 0o600)
        view = memoryview(record)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("operation marker short write")
            view = view[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        directory_descriptor = os.open(ledger_path.parent, directory_flags)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except FileExistsError as exc:
        raise LLMSettlementOwnershipError("nl_local_fixture_operation_replayed") from exc
    except OSError as exc:
        raise LLMSettlementOwnershipError("nl_local_fixture_operation_claim_unavailable") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _one_use_dispatch_admission(
    *,
    scope: LocalNLFixtureScope,
    grant: LocalNLFixtureOperationPermission,
    operation: LocalNLPreparedOperation,
    config: GatewayLLMConfig,
    binding: LLMProducerOperationBinding,
    tools_sha256: str | None,
    timeout_s: int,
) -> Callable[[GatewayDispatch], AbstractContextManager[None]]:
    lock = threading.Lock()
    issued = False
    output_format = _decode_wire_payload(operation.wire_payload).get("response_format")
    format_digest = sha256(freeze_wire_object(output_format)).hexdigest() if output_format else None

    def admit(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
        nonlocal issued
        if (
            type(dispatch) is not GatewayDispatch
            or dispatch.url != scope.endpoint
            or dispatch.provider != "controlled_local_gateway"
            or dispatch.model != scope.model_id
            or not dispatch.primary
            or dispatch.operation_binding != binding
            or dispatch.payload_sha256 != grant.wire_payload_sha256.removeprefix("sha256:")
            or dispatch.request_size_bytes != len(operation.wire_payload)
            or dispatch.max_completion_tokens != grant.max_completion_tokens
            or dispatch.timeout_s > timeout_s
            or dispatch.requires_tools != (operation.operation_kind == _CompilerKind)
            or dispatch.requires_response_format != bool(output_format)
            or dispatch.format_sha256 != format_digest
            or dispatch.tools_sha256 != tools_sha256
        ):
            raise LLMSettlementOwnershipError("nl_local_fixture_dispatch_mismatch")
        with lock:
            if issued:
                raise LLMSettlementOwnershipError("nl_local_fixture_dispatch_replayed")
            issued = True

        @contextmanager
        def fence() -> object:
            if datetime.now(UTC) >= grant.expires_at or datetime.now(UTC) >= scope.expires_at:
                raise LLMSettlementOwnershipError("nl_local_fixture_permission_expired")
            if (
                config.base_url != scope.endpoint
                or config.default_provider != "controlled_local_gateway"
                or config.max_retries != 0
                or config.fallback_urls
                or config.cache_maxsize != 0
                or config.cache_ttl_s != 0
                or config.default_preset is not None
                or config._plugins()
                or config.enable_prompt_sanitizer
                or config.capture_prompt
                or binding.profile_id != scope.profile_id
            ):
                raise LLMSettlementOwnershipError("nl_local_fixture_route_changed")
            yield

        return fence()

    return admit


__all__ = [
    "LocalNLAuthenticatedJob",
    "LocalNLDispatchAdmission",
    "LocalNLFixtureOperationPermission",
    "LocalNLFixtureScope",
    "LocalNLPreparedOperation",
    "build_local_nl_dispatch_admission",
    "local_nl_gateway_config_for_profile",
    "local_nl_result_schema_sha256",
    "local_nl_tools_sha256",
]
