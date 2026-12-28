"""Budget the stock Gateway POST and reconcile the independent provider receipt."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactID,
    ArtifactRef,
    PutOptions,
    SchemaInfo,
)
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import (
    LLMProducerEvent,
    LLMProducerOperationBinding,
    LLMSettledResponse,
    LLMSettlementOwnershipError,
    producer_operation_binding_digest,
    producer_structured_response_digest,
    verify_producer_operation_binding,
)
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerComputeProviderDispatch,
    BudgetLedgerComputeReservation,
    BudgetLedgerPhysicalAttemptPolicy,
)

from .fallback_router import FallbackDispatchUnrun, GatewayRouteUnavailable, LLMOperationRetryBudget
from .gateway_client import _is_complete_tool_finish

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger

    from .fallback_router import GatewayDispatch
    from .provider_verification import ProviderCapabilityVerification
    from .request_profile import (
        ModelRequestIdentity,
        RequestProfileResolution,
        RequestWireInspector,
    )

_HexDigest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_AttemptId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
_TariffKind = "scientist.gateway.issued_tariff"
_ReceiptKind = "scientist.gateway.provider_receipt"
_ObservationKind = "scientist.gateway.capability_observation"


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class _ObservedToolCall(_Contract):
    """One normalized, non-executed tool call observed in a synthetic probe."""

    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, object]


class _ObservedProbe(_Contract):
    event: LLMProducerEvent
    synthetic_answer: str = Field(max_length=8192)
    prompt_tokens: int = Field(gt=0)
    completion_tokens: int = Field(gt=0)
    verification: dict[str, object]
    finish_reason: str | None = Field(default=None, max_length=64)
    tool_calls: list[_ObservedToolCall] = Field(default_factory=list, max_length=1)


class GatewayRouteTariff(_Contract):
    """An admitted route's firm USD bound and independent receipt issuer."""

    tariff_id: str = Field(min_length=1)
    provider_route: str = Field(min_length=1)
    model: str = Field(min_length=1)
    provider_receipt_public_key: _HexDigest | None
    max_charge_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    max_request_bytes: int = Field(gt=0)
    max_completion_tokens: int = Field(gt=0)
    max_timeout_s: int = Field(gt=0)
    tools_allowed: bool
    response_format_allowed: bool


class GatewayProviderReceipt(_Contract):
    """Independently issued physical completion and actual billed amount."""

    attempt_id: _AttemptId
    payload_sha256: _HexDigest
    provider_route: str = Field(min_length=1)
    model: str = Field(min_length=1)
    provider_request_id: str = Field(min_length=1)
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    cost_usd: Annotated[str, Field(pattern=r"^[0-9]{1,12}(\.[0-9]{1,12})?$")]


class SignedGatewayProviderReceipt(_Contract):
    """A receipt verifiable without trusting the response or the calling process."""

    receipt: GatewayProviderReceipt
    signature: Annotated[str, Field(pattern=r"^[a-f0-9]{128}$")]


def _bytes(payload: object) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _digest(payload: object) -> str:
    return sha256(_bytes(payload)).hexdigest()


def _store(cas: FileSystemCAS, model: BaseModel, kind: str) -> SelectedArtifactRef:
    ref = cas.put_json(
        model.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version="1"),
            governance=ArtifactGovernanceInfo(classification="restricted"),
        ),
        return_selected_profile=True,
    )
    return SelectedArtifactRef.model_validate(ref, from_attributes=True)


@dataclass(frozen=True, slots=True)
class GatewayRouteBudget:
    """Authorize one physical route against its separately allocated durable budget."""

    ledger: FileBudgetLedger
    cas: FileSystemCAS
    tariff: GatewayRouteTariff
    budget_key: str
    attempt_number: int
    operation_binding: LLMProducerOperationBinding | None = None
    functional_probe_key: str | None = None
    physical_attempt_policy: BudgetLedgerPhysicalAttemptPolicy | None = None

    def __post_init__(self) -> None:
        """Require the configured operation scope to use the canonical typed binding."""
        if self.operation_binding is not None and type(self.operation_binding) is not (
            LLMProducerOperationBinding
        ):
            raise TypeError("gateway_route_operation_binding_untyped")
        if self.physical_attempt_policy is not None and (
            type(self.physical_attempt_policy) is not BudgetLedgerPhysicalAttemptPolicy
            or self.operation_binding is None
        ):
            raise TypeError("gateway_route_physical_attempt_policy_unbound")
        if (
            self.physical_attempt_policy is not None
            and self.physical_attempt_policy.scope_binding_sha256 is not None
            and self._operation_binding_digest()
            != self.physical_attempt_policy.scope_binding_sha256
        ):
            raise ValueError("gateway_route_scope_binding_mismatch")

    def _operation_binding_digest(self) -> str | None:
        if self.operation_binding is None:
            return None
        return producer_operation_binding_digest(self.operation_binding)

    def operation_retry_budget(self) -> LLMOperationRetryBudget:
        """Create an in-process guard from the same durable physical-send policy.

        The returned scope should be shared by all pages and routes of the
        logical operation. Recreated scopes still require the ledger admission,
        which counts earlier sends across processes. The monotonic deadline also
        covers queueing, retries and a request already in progress.

        Returns:
            A guard with the admitted attempt ceiling and remaining time.

        Raises:
            ValueError: If no physical attempt policy was selected.
            FallbackDispatchUnrun: If the durable deadline has already expired.
        """
        policy = self.physical_attempt_policy
        if policy is None:
            raise ValueError("gateway_physical_attempt_policy_missing")
        remaining_s = (policy.deadline_utc - datetime.now(UTC)).total_seconds()
        if remaining_s <= 0:
            raise FallbackDispatchUnrun("operation_deadline")
        return LLMOperationRetryBudget(
            max_physical_attempts=policy.max_attempts,
            timeout_s=remaining_s,
        )

    def _profile(self) -> str:
        return _digest(self.tariff.model_dump(mode="json"))

    @property
    def tariff_sha256(self) -> str:
        """Return the stable bare SHA-256 identity of the selected route tariff."""
        return self._profile()

    def _event_id(self, attempt_id: str) -> str:
        return f"gateway:{attempt_id}"

    def _request_digest(self, attempt_id: str, payload_sha256: str) -> str:
        identity = {
            "attempt_id": attempt_id,
            "payload_sha256": payload_sha256,
            "tariff_sha256": self._profile(),
            "budget_key": self.budget_key,
        }
        binding_digest = self._operation_binding_digest()
        if binding_digest is not None:
            identity["operation_binding_sha256"] = binding_digest
        if self.physical_attempt_policy is not None:
            identity["physical_attempt_policy_sha256"] = _digest(
                self.physical_attempt_policy.model_dump(mode="json")
            )
        return _digest(identity)

    def _provider_dispatch_matches(
        self,
        provider_dispatch: BudgetLedgerComputeProviderDispatch | None,
        payload_sha256: str,
    ) -> bool:
        """Check a reopened ledger attempt against this route's durable admission scope."""
        if (
            provider_dispatch is None
            or provider_dispatch.profile_sha256 != self._profile()
            or provider_dispatch.control_job_attempt > self.attempt_number
            or provider_dispatch.operation_binding != self.operation_binding
            or provider_dispatch.physical_attempt_policy != self.physical_attempt_policy
        ):
            return False
        if (
            self.physical_attempt_policy is not None
            and self.physical_attempt_policy.scope_binding_sha256 is not None
            and self._operation_binding_digest()
            != self.physical_attempt_policy.scope_binding_sha256
        ):
            return False
        if provider_dispatch.payload_sha256 is None:
            return self.operation_binding is None
        return provider_dispatch.payload_sha256 == payload_sha256

    def admit(self, dispatch: GatewayDispatch) -> None:
        """Reserve the selected route's maximum before one physical attempt."""
        tariff = self.tariff
        dispatch_binding = getattr(dispatch, "operation_binding", None)
        if dispatch_binding is not None and type(dispatch_binding) is not (
            LLMProducerOperationBinding
        ):
            raise GatewayRouteUnavailable("gateway_route_operation_binding_mismatch")
        dispatch_binding_digest = (
            producer_operation_binding_digest(dispatch_binding)
            if dispatch_binding is not None
            else None
        )
        expected_binding_digest = self._operation_binding_digest()
        if (
            (dispatch.url, dispatch.model) != (tariff.provider_route, tariff.model)
            or dispatch_binding_digest != expected_binding_digest
            or (
                self.physical_attempt_policy is not None
                and self.physical_attempt_policy.scope_binding_sha256 is not None
                and dispatch_binding_digest != self.physical_attempt_policy.scope_binding_sha256
            )
            or (tariff.provider_receipt_public_key is None and self.operation_binding is None)
            or (
                self.operation_binding is not None
                and self.operation_binding.spend_identity != self.budget_key
            )
            or dispatch.request_size_bytes > tariff.max_request_bytes
            or dispatch.max_completion_tokens is None
            or not 0 < dispatch.max_completion_tokens <= tariff.max_completion_tokens
            or not 0 < dispatch.timeout_s <= tariff.max_timeout_s
            or (dispatch.requires_tools and not tariff.tools_allowed)
            or (dispatch.requires_response_format and not tariff.response_format_allowed)
        ):
            raise GatewayRouteUnavailable("gateway_route_tariff_not_admitted")
        try:
            issued = _store(self.cas, tariff, _TariffKind)
            if str(issued.artifact_id) != f"sha256:{self._profile()}":
                raise ValueError("gateway_issued_tariff_digest_mismatch")
            _, created = self.ledger.reserve_compute_once(
                self._event_id(dispatch.attempt_id),
                self._request_digest(dispatch.attempt_id, dispatch.payload_sha256),
                self.budget_key,
                tariff.max_charge_usd,
                provider_dispatch=BudgetLedgerComputeProviderDispatch(
                    profile_sha256=self._profile(),
                    control_job_attempt=self.attempt_number,
                    payload_sha256=dispatch.payload_sha256,
                    operation_binding=self.operation_binding,
                    physical_attempt_policy=self.physical_attempt_policy,
                ),
            )
        except ValueError as exc:
            if str(exc) == "physical_attempt_limit_exhausted":
                raise FallbackDispatchUnrun("physical_attempt_limit") from exc
            if str(exc) == "physical_attempt_deadline_expired":
                raise FallbackDispatchUnrun("operation_deadline") from exc
            if str(exc) in {"compute_budget_exhausted", "compute_budget_unresolved_reservation"}:
                raise GatewayRouteUnavailable("gateway_route_budget_not_admitted") from exc
            raise LLMSettlementOwnershipError("gateway_route_budget_inconsistent") from exc
        except (OSError, RuntimeError) as exc:
            raise LLMSettlementOwnershipError("gateway_route_budget_unavailable") from exc
        if not created:
            raise LLMSettlementOwnershipError("gateway_route_attempt_already_reserved")

    def read_admitted(self, attempt_id: str, payload_sha256: str) -> BudgetLedgerComputeReservation:
        """Reopen one attempt and independently validate its complete admission scope."""
        if len(attempt_id) != 32 or any(
            character not in "0123456789abcdef" for character in attempt_id
        ):
            raise LLMSettlementOwnershipError("gateway_route_budget_attempt_id_invalid")
        if len(payload_sha256) != 64 or any(
            character not in "0123456789abcdef" for character in payload_sha256
        ):
            raise LLMSettlementOwnershipError("gateway_route_budget_payload_digest_invalid")
        record = self.ledger.resolve_compute(self._event_id(attempt_id))
        if (
            record is None
            or record.request_digest != self._request_digest(attempt_id, payload_sha256)
            or record.key != self.budget_key
            or record.reserved_amount != self.tariff.max_charge_usd
            or not self._provider_dispatch_matches(record.provider_dispatch, payload_sha256)
        ):
            raise LLMSettlementOwnershipError("gateway_route_budget_attempt_scope_mismatch")
        return record

    def mark_unknown(self, dispatch: GatewayDispatch) -> BudgetLedgerComputeReservation:
        """Keep the full reservation while physical provider completion is unknown."""
        event_id = self._event_id(dispatch.attempt_id)
        request_digest = self._request_digest(dispatch.attempt_id, dispatch.payload_sha256)
        self.read_admitted(dispatch.attempt_id, dispatch.payload_sha256)
        try:
            return self.ledger.mark_compute_unknown(event_id, request_digest)
        except ValueError as exc:
            current = self.ledger.resolve_compute(event_id)
            if (
                str(exc) != "compute_settlement_already_known"
                or current is None
                or current.request_digest != request_digest
                or current.status != "settled"
            ):
                raise
            return current

    def _check_observed_probe(
        self, observed: _ObservedProbe, verification: ProviderCapabilityVerification
    ) -> int:
        """Verify the exact synthetic body and recover its requested output ceiling."""
        from .factory import (
            GatewayLLMConfig,
            _normalize_probe_tool_calls,
            _probe_answer_failure,
            _synthetic_request,
        )
        from .prepared_request import freeze_wire_object

        binding = self.operation_binding
        if binding is None:
            raise ValueError("gateway_capability_scope_mismatch")
        config = GatewayLLMConfig(
            base_url=self.tariff.provider_route, api_key="", default_provider=verification.provider
        )
        request = _synthetic_request(config, self)
        body = config._completion_bytes(self.tariff.model, request)
        if (
            binding.operation_ref.kind == "scientist.gateway.schema_probe"
            and "sha256:" + sha256(body).hexdigest() != binding.input_sha256
        ):
            # Only historical readback may reproduce the original system-less
            # probe. New dispatches still require the full current request.
            legacy = {key: value for key, value in request.items() if key != "system"}
            body = config._completion_bytes(self.tariff.model, legacy)
        if (
            binding.operation_ref.kind == "scientist.gateway.chat_probe"
            and "sha256:" + sha256(body).hexdigest() != binding.input_sha256
        ):
            # Retained receipts for the earlier, larger synthetic body remain
            # readable. Live requests must match a currently selected payload.
            request = {**request, "max_tokens": 256}
            body = config._completion_bytes(self.tariff.model, request)
        fmt = request.get("response_format")
        tools = request.get("tools")
        format_digest = sha256(freeze_wire_object(fmt)).hexdigest() if fmt else None
        tools_digest = (
            sha256(
                freeze_wire_object({"tools": tools, "tool_choice": request.get("tool_choice")})
            ).hexdigest()
            if tools
            else None
        )
        expected = (
            ["chat", "tool_calling"] if tools else (["chat", "json_schema"] if fmt else ["chat"])
        )
        tokens = observed.prompt_tokens + observed.completion_tokens
        event = observed.event
        rows = verification.successful_probe_observations
        expected_structured_digest = producer_structured_response_digest(
            observed.synthetic_answer,
            observed.tool_calls,
            observed.finish_reason,
        )
        tool_calls_match = (
            _is_complete_tool_finish(
                observed.finish_reason,
                provider=event.provider,
                base_url=self.tariff.provider_route,
                model=event.model,
                tool_choice=request.get("tool_choice"),
                content=observed.synthetic_answer,
                expected_name=request["tool_choice"]["function"]["name"],
            )
            and _normalize_probe_tool_calls(observed.tool_calls, request) is not None
            and expected_structured_digest is not None
            and event.structured_response_digest == expected_structured_digest
            if tools
            else (
                not observed.tool_calls
                and observed.finish_reason is None
                and event.structured_response_digest is None
            )
        )
        if (
            verification.verified_capabilities != expected
            or [item.capability for item in rows] != expected
            or verification.profile_id != binding.profile_id
            or verification.largest_successful_input_bytes != len(body)
            or verification.largest_successful_context_tokens != tokens
            or observed.completion_tokens > request["max_tokens"]
            or "sha256:" + sha256(body).hexdigest() != binding.input_sha256
            or sha256(observed.synthetic_answer.encode()).hexdigest() != event.response_digest
            or (
                not tool_calls_match
                if tools
                else _probe_answer_failure(request, observed.synthetic_answer) is not None
            )
            or any(
                item.format_sha256 != format_digest
                or item.tools_sha256 != tools_digest
                or item.probe_payload_sha256 != event.physical_payload_sha256
                or item.producer_event_id != event.event_id
                or item.physical_attempt_id != event.physical_attempt_id
                or item.input_bytes != len(body)
                or item.context_tokens != tokens
                for item in rows
            )
        ):
            raise ValueError("gateway_capability_measurement_mismatch")
        return int(request["max_tokens"])

    def bind_capability_observation(
        self, verification: ProviderCapabilityVerification, *, reply: LLMSettledResponse
    ) -> SelectedArtifactRef:
        """Pin a checked synthetic response without recording a financial receipt."""
        binding = self.operation_binding
        observations = verification.successful_probe_observations
        if (
            binding is None
            or verification.diagnostic_only
            or not observations
            or verification.profile_fingerprint != binding.profile_fingerprint
            or verification.endpoint_fingerprint != binding.endpoint_fingerprint
            or verification.model_id != self.tariff.model
            or len({item.physical_attempt_id for item in observations}) != 1
            or len({item.producer_event_id for item in observations}) != 1
            or any(
                binding.input_sha256 != "sha256:" + item.probe_payload_sha256
                for item in observations
            )
        ):
            raise ValueError("gateway_capability_scope_mismatch")
        attempt = observations[0].physical_attempt_id
        if not attempt or not observations[0].producer_event_id:
            raise ValueError("gateway_capability_attempt_missing")
        record = self.read_admitted(attempt, observations[0].probe_payload_sha256)
        if (
            not isinstance(reply, LLMSettledResponse)
            or reply.usage.usage_status != "known"
            or reply.usage.prompt_tokens + reply.usage.completion_tokens != reply.usage.total_tokens
        ):
            raise ValueError("gateway_capability_reply_invalid")
        from .factory import _TOOL_PROBE_KINDS, _probe_finish_reason

        is_tool_probe = binding.operation_ref.kind in _TOOL_PROBE_KINDS
        finish_reason = _probe_finish_reason(reply)
        if not is_tool_probe:
            if finish_reason not in (None, "stop"):
                raise ValueError("gateway_capability_reply_invalid")
            finish_reason = None
        # The same exact schema and argument check is applied to this observed
        # record and to every subsequent cold read below.
        if is_tool_probe:
            if type(reply.tool_calls) is not list or len(reply.tool_calls) != 1:
                raise ValueError("gateway_capability_reply_invalid")
            if getattr(reply.tool_calls[0], "error_envelope", None) is not None:
                raise ValueError("gateway_capability_reply_invalid")
        elif reply.tool_calls:
            raise ValueError("gateway_capability_reply_invalid")
        event = reply.settlement.event
        verify_producer_operation_binding(event, binding)
        if (
            event.kind != "provider"
            or event.physical_attempt_id != attempt
            or event.physical_payload_sha256 != observations[0].probe_payload_sha256
            or event.event_id != observations[0].producer_event_id
            or event.model != verification.model_id
            or event.provider != verification.provider
        ):
            raise ValueError("gateway_capability_event_mismatch")
        observed = _ObservedProbe(
            event=event,
            synthetic_answer=reply.content,
            prompt_tokens=reply.usage.prompt_tokens,
            completion_tokens=reply.usage.completion_tokens,
            finish_reason=finish_reason,
            tool_calls=[
                _ObservedToolCall(
                    id=call.id,
                    name=call.name,
                    arguments=call.arguments,
                )
                for call in (reply.tool_calls or [])
                if is_tool_probe
            ],
            verification=verification.model_dump(mode="json"),
        )
        self._check_observed_probe(observed, verification)
        ref = _store(self.cas, observed, _ObservationKind)
        self.ledger.bind_provider_observation(record.event_id, record.request_digest, ref)
        if not self._reconcile_observation(verification, allow_connection=True):
            raise ValueError("gateway_capability_readback_failed")
        return ref

    def require_connection_observation(
        self, attempt_id: str, binding: LLMProducerOperationBinding, *, issued_at: datetime
    ) -> None:
        """Reopen a prior measured connection on its own stage account."""
        from .probe_admission import GRANT_KIND, _connection_ceiling, reopen_probe_grant
        from .provider_verification import ProviderCapabilityVerification

        record = self.ledger.resolve_compute(self._event_id(attempt_id))
        origin = record.provider_dispatch if record else None
        prior = origin.operation_binding if origin else None
        if (
            record is None
            or origin is None
            or record.key == self.budget_key
            or record.selected_observation_ref is None
            or prior is None
            or prior.permission_ref.kind != GRANT_KIND
            or prior.permission_ref == binding.permission_ref
            or prior.operation_ref.kind != "scientist.gateway.chat_probe"
            or prior.profile_id != binding.profile_id
            or prior.profile_fingerprint != binding.profile_fingerprint
            or prior.endpoint_fingerprint != binding.endpoint_fingerprint
        ):
            raise ValueError("gateway_probe_connection_required")
        observed = _ObservedProbe.model_validate_json(
            self.cas.get_bytes(record.selected_observation_ref)
        )
        verification = ProviderCapabilityVerification.model_validate(observed.verification)
        source = replace(self, budget_key=record.key)
        grant, _ = reopen_probe_grant(source, prior, tariff_sha256=origin.profile_sha256)
        if (
            not grant.issued_at <= verification.checked_at <= issued_at
            or observed.event.physical_attempt_id != attempt_id
            or (
                observed.completion_tokens > 64
                and observed.completion_tokens > _connection_ceiling(source, prior)
            )
            or not source._reconcile_observation(verification, allow_connection=True)
        ):
            raise ValueError("gateway_probe_connection_unverified")

    def reconcile_capability_observation(
        self,
        verification: ProviderCapabilityVerification,
        *,
        schema_completion_ceiling: int | None = None,
    ) -> bool:
        """Recheck functional evidence for a selected provider capability.

        ``schema_completion_ceiling`` remains accepted for callers replaying
        older bindings. It does not cap a new request: only exact measured
        context, route tariff, wire-size and currently available spend establish
        a permitted size. Actual output evidence remains separately observable.
        """
        if schema_completion_ceiling is not None and (
            type(schema_completion_ceiling) is not int or schema_completion_ceiling <= 0
        ):
            return False
        if self.functional_probe_key is not None:
            if (
                not self.functional_probe_key.strip()
                or self.functional_probe_key == self.budget_key
            ):
                return False
            return replace(self, budget_key=self.functional_probe_key)._reconcile_observation(
                verification,
                allow_connection=False,
                schema_completion_ceiling=schema_completion_ceiling,
            )
        return self._reconcile_observation(
            verification,
            allow_connection=False,
            schema_completion_ceiling=schema_completion_ceiling,
        )

    def resolve_request_profile(
        self,
        *,
        identity: ModelRequestIdentity,
        estimated_prompt_tokens: int,
        context_margin_tokens: int,
        desired_completion_tokens: int,
        minimum_completion_tokens: int,
        inspect_wire: RequestWireInspector,
    ) -> RequestProfileResolution:
        """Resolve one request from reconciled provider evidence and current spend.

        This public budget facade reopens the exact saved provider verification,
        its capability observation and usage artifact before selecting a size.
        It keeps the measured output length separate from the permitted request
        ceiling. Current request size is bounded by the measured total context,
        exact wire byte lower bound, current route tariff and available budget.

        Args:
            identity: Exact model profile, endpoint, provider, and response schema.
            estimated_prompt_tokens: Conservative estimate for this request body.
            context_margin_tokens: Explicit space reserved after prompt and output.
            desired_completion_tokens: Caller-selected upper completion size.
            minimum_completion_tokens: Smallest useful permitted size.
            inspect_wire: Exact canonical request serializer for each candidate.

        Returns:
            RequestProfileResolution: Reconciled size, evidence, and spend bounds.

        Raises:
            RequestProfileRefused: When evidence, route, wire scope or budget is
                missing, stale, unbound, mismatched, or insufficient.
        """
        from .provider_verification import (
            is_model_profile_capability_verified,
            load_provider_verification,
            provider_endpoint_fingerprint,
        )
        from .request_profile import (
            ReconciledRequestCapacity,
            RequestBudgetEnvelope,
            RequestProfileRefused,
            resolve_request_profile,
        )

        tariff = self.tariff
        try:
            tariff_endpoint = provider_endpoint_fingerprint(tariff.provider_route)
        except ValueError as exc:
            raise RequestProfileRefused("request_profile_tariff_scope_mismatch") from exc
        if tariff.model != identity.model_id or tariff_endpoint != identity.endpoint_fingerprint:
            raise RequestProfileRefused("request_profile_tariff_scope_mismatch")
        if not tariff.response_format_allowed:
            raise RequestProfileRefused("request_profile_schema_not_permitted")
        verification = load_provider_verification(
            provider=identity.provider,
            model_id=identity.model_id,
            profile_id=identity.profile_id,
        )
        if (
            verification is None
            or verification.diagnostic_only
            or not verification.model_available_verified
            or verification.profile_id != identity.profile_id
            or verification.provider.strip().lower() != identity.provider.strip().lower()
            or verification.model_id != identity.model_id
            or verification.endpoint_fingerprint != identity.endpoint_fingerprint
            or verification.profile_fingerprint != identity.profile_fingerprint
            or "json_schema" not in verification.verified_capabilities
        ):
            raise RequestProfileRefused("request_profile_measurement_not_current")
        exact_schema_observations = [
            observation
            for observation in verification.successful_probe_observations
            if observation.capability == "json_schema"
            and observation.format_sha256 == identity.response_format_sha256
            and observation.tools_sha256 is None
            and observation.physical_attempt_id
            and observation.producer_event_id
        ]
        if not exact_schema_observations:
            raise RequestProfileRefused("request_profile_measurement_scope_mismatch")
        first = verification.successful_probe_observations[0]
        selected = exact_schema_observations[0]
        if (
            first.physical_attempt_id != selected.physical_attempt_id
            or first.probe_payload_sha256 != selected.probe_payload_sha256
            or first.input_bytes != selected.input_bytes
            or first.context_tokens != selected.context_tokens
            or first.format_sha256 != identity.response_format_sha256
            or first.context_tokens is None
            or not self.reconcile_capability_observation(verification)
        ):
            raise RequestProfileRefused("request_profile_measurement_not_current")
        probe_budget_key = self.functional_probe_key or self.budget_key
        try:
            record = replace(self, budget_key=probe_budget_key).ledger.resolve_compute(
                self._event_id(first.physical_attempt_id or "")
            )
            if record is None or record.selected_observation_ref is None:
                raise RequestProfileRefused("request_profile_measurement_artifact_missing")
            raw_observation = self.cas.get_bytes(record.selected_observation_ref)
            observed = _ObservedProbe.model_validate_json(raw_observation)
            if (
                str(record.selected_observation_ref.artifact_id)
                != "sha256:" + sha256(raw_observation).hexdigest()
                or observed.prompt_tokens + observed.completion_tokens != first.context_tokens
                or observed.event.physical_attempt_id != first.physical_attempt_id
                or observed.event.event_id != first.producer_event_id
                or observed.event.physical_payload_sha256 != first.probe_payload_sha256
                or observed.event.model != identity.model_id
                or observed.event.provider.strip().lower() != identity.provider.strip().lower()
            ):
                raise RequestProfileRefused("request_profile_measurement_artifact_mismatch")
            capacity = ReconciledRequestCapacity(
                identity=identity,
                observed_at=verification.checked_at,
                input_bytes=first.input_bytes,
                prompt_tokens=observed.prompt_tokens,
                completion_tokens=observed.completion_tokens,
                context_tokens=first.context_tokens,
                evidence_ref=str(record.selected_observation_ref.artifact_id),
                probe_payload_sha256=first.probe_payload_sha256,
                physical_attempt_id=first.physical_attempt_id,
                producer_event_id=first.producer_event_id,
            )
        except RequestProfileRefused:
            raise
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            raise RequestProfileRefused("request_profile_measurement_reconcile_failed") from exc
        if not is_model_profile_capability_verified(
            profile_id=identity.profile_id,
            provider=identity.provider,
            model_id=identity.model_id,
            base_url=verification.base_url,
            requested_capabilities=("json_schema",),
            format_sha256=identity.response_format_sha256,
            reconcile=self.reconcile_capability_observation,
        ):
            raise RequestProfileRefused("request_profile_measurement_not_current")
        try:
            state, available = self.ledger.load_for_admission(self.budget_key)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            raise RequestProfileRefused("request_profile_budget_not_established") from exc
        if available is None:
            raise RequestProfileRefused("request_profile_budget_not_established")
        budget_snapshot = {
            "budget_key": self.budget_key,
            "state": state.model_dump(mode="json"),
            "available_usd": str(available),
        }
        snapshot_sha256 = "sha256:" + sha256(_bytes(budget_snapshot)).hexdigest()
        envelope = RequestBudgetEnvelope(
            identity=identity,
            budget_key=self.budget_key,
            tariff_sha256=self.tariff_sha256,
            budget_snapshot_sha256=snapshot_sha256,
            max_request_bytes=tariff.max_request_bytes,
            max_completion_tokens=tariff.max_completion_tokens,
            max_charge_usd=tariff.max_charge_usd,
            available_usd=available,
            response_format_allowed=tariff.response_format_allowed,
        )
        return resolve_request_profile(
            identity=identity,
            capacity=capacity,
            budget=envelope,
            estimated_prompt_tokens=estimated_prompt_tokens,
            context_margin_tokens=context_margin_tokens,
            desired_completion_tokens=desired_completion_tokens,
            minimum_completion_tokens=minimum_completion_tokens,
            inspect_wire=inspect_wire,
            reconcile_capacity=lambda _capacity: self.reconcile_capability_observation(
                verification
            ),
        )

    def _reconcile_observation(
        self,
        verification: ProviderCapabilityVerification,
        *,
        allow_connection: bool,
        schema_completion_ceiling: int | None = None,
    ) -> bool:
        from .gateway_client import _is_explicit_loopback_stream_route
        from .probe_admission import GRANT_KIND

        if verification.diagnostic_only or not verification.successful_probe_observations:
            return False
        first = verification.successful_probe_observations[0]
        if not first.physical_attempt_id:
            return False
        try:
            record = self.ledger.resolve_compute(self._event_id(first.physical_attempt_id))
            if record is None or record.key != self.budget_key:
                return False
            ref = record.selected_observation_ref
            origin = record.provider_dispatch
            if (
                ref is None
                or ref.kind != _ObservationKind
                or origin is None
                or origin.operation_binding is None
                or origin.operation_binding.profile_fingerprint != verification.profile_fingerprint
                or origin.operation_binding.endpoint_fingerprint
                != verification.endpoint_fingerprint
                or origin.operation_binding.input_sha256 != "sha256:" + first.probe_payload_sha256
            ):
                return False
            payload = self.cas.get_bytes(ref)
            observed = _ObservedProbe.model_validate_json(payload)
            verify_producer_operation_binding(observed.event, origin.operation_binding)
            if (
                str(ref.artifact_id) != "sha256:" + sha256(payload).hexdigest()
                or observed.event.kind != "provider"
                or observed.event.event_id != first.producer_event_id
                or observed.event.physical_attempt_id != first.physical_attempt_id
                or observed.event.physical_payload_sha256 != first.probe_payload_sha256
                or observed.event.model != verification.model_id
                or observed.event.provider != verification.provider
                or observed.verification != verification.model_dump(mode="json")
            ):
                return False
            raw = self.cas.get_bytes(
                ArtifactRef(
                    artifact_id=ArtifactID.from_sha256_hex(origin.profile_sha256),
                    kind=_TariffKind,
                    media_type="application/json",
                )
            )
            if sha256(raw).hexdigest() != origin.profile_sha256:
                return False
            original = replace(
                self,
                tariff=GatewayRouteTariff.model_validate_json(raw),
                attempt_number=origin.control_job_attempt,
                operation_binding=origin.operation_binding,
                # Replay the sender's bound attempt policy, not the spending
                # scope of the later stage that reads this observation.
                physical_attempt_policy=origin.physical_attempt_policy,
            )
            if not allow_connection and (
                self.functional_probe_key is not None
                or not _is_explicit_loopback_stream_route(original.tariff.provider_route)
                or origin.operation_binding.permission_ref.kind == GRANT_KIND
            ):
                if (
                    origin.operation_binding.permission_ref.kind != GRANT_KIND
                    or origin.operation_binding.operation_ref.kind == "scientist.gateway.chat_probe"
                ):
                    return False
            # The probe's requested max_tokens is not evidence of generated
            # length and is not a provider-wide maximum. Future dispatch size
            # is admitted from measured context, exact schema, route tariff,
            # request bytes, and available spend; it can be permitted but still
            # unmeasured as a completion length.
            original._check_observed_probe(observed, verification)
            return (
                original.read_admitted(first.physical_attempt_id, first.probe_payload_sha256)
                == record
            )
        except (OSError, RuntimeError, ValueError, KeyError):
            return False

    def _verify(
        self, signed: SignedGatewayProviderReceipt
    ) -> tuple[GatewayProviderReceipt, BudgetLedgerComputeReservation]:
        if self.tariff.provider_receipt_public_key is None:
            raise ValueError("gateway_provider_receipt_verification_key_missing")
        receipt = signed.receipt
        profile = self._profile()
        tariff_ref = ArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(profile),
            kind=_TariffKind,
            media_type="application/json",
        )
        issued = self.cas.get_bytes(tariff_ref)
        if sha256(issued).hexdigest() != profile or (
            GatewayRouteTariff.model_validate_json(issued) != self.tariff
        ):
            raise ValueError("gateway_issued_tariff_does_not_reopen")
        key = Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(self.tariff.provider_receipt_public_key)
        )
        try:
            key.verify(bytes.fromhex(signed.signature), _bytes(receipt.model_dump(mode="json")))
        except InvalidSignature as exc:
            raise ValueError("gateway_provider_receipt_signature_invalid") from exc
        try:
            record = self.read_admitted(receipt.attempt_id, receipt.payload_sha256)
        except LLMSettlementOwnershipError as exc:
            raise ValueError("gateway_provider_receipt_scope_mismatch") from exc
        if (
            (receipt.provider_route, receipt.model)
            != (self.tariff.provider_route, self.tariff.model)
            or receipt.completion_tokens > self.tariff.max_completion_tokens
            or Decimal(receipt.cost_usd) > record.reserved_amount
        ):
            raise ValueError("gateway_provider_receipt_scope_mismatch")
        return receipt, record

    def settle(self, signed: SignedGatewayProviderReceipt) -> BudgetLedgerComputeReservation:
        """Settle once against a separately signed complete receipt, even after a timeout."""
        receipt, prior = self._verify(signed)
        ref = _store(self.cas, signed, _ReceiptKind)
        return self.ledger.settle_compute(
            prior.event_id,
            prior.request_digest,
            _digest(signed.model_dump(mode="json")),
            Decimal(receipt.cost_usd),
            selected_receipt_ref=ref,
        )

    def read_settled(self, attempt_id: str) -> SignedGatewayProviderReceipt:
        """Independently reopen the selected receipt and check it against the ledger."""
        if self.tariff.provider_receipt_public_key is None:
            raise ValueError("gateway_provider_receipt_verification_key_missing")
        record = self.ledger.resolve_compute(self._event_id(attempt_id))
        if record is None or record.status != "settled" or record.selected_receipt_ref is None:
            raise ValueError("gateway_provider_receipt_unresolved")
        selected = record.selected_receipt_ref
        payload = self.cas.get_bytes(selected)
        if (
            selected.kind != _ReceiptKind
            or str(selected.artifact_id) != f"sha256:{sha256(payload).hexdigest()}"
        ):
            raise ValueError("gateway_provider_receipt_integrity")
        signed = SignedGatewayProviderReceipt.model_validate_json(payload)
        receipt, matched = self._verify(signed)
        if (
            receipt.attempt_id != attempt_id
            or record != matched
            or _digest(signed.model_dump(mode="json")) != record.settlement_digest
            or Decimal(receipt.cost_usd) != record.actual_amount
        ):
            raise ValueError("gateway_provider_receipt_readback_mismatch")
        return signed


def validate_shared_gateway_route_budgets(
    route_budgets: Mapping[str, GatewayRouteBudget],
) -> None:
    """Require routes in one governed operation to share its durable account cap."""
    refusal = GatewayRouteUnavailable("gateway_route_budget_scope_mismatch")
    if not route_budgets:
        raise refusal

    identity: (
        tuple[
            Path,
            tuple[str, str, str],
            str,
            Decimal,
            str | None,
            BudgetLedgerPhysicalAttemptPolicy | None,
        ]
        | None
    ) = None
    for route, budget in route_budgets.items():
        try:
            ledger_path = Path(budget.ledger._path)
            if ledger_path.is_symlink():
                raise refusal
            owner = budget.ledger.settlement_owner_identity
            snapshot = budget.ledger.snapshot()
            limit = snapshot.state.limits.get(budget.budget_key)
            if (
                route != budget.tariff.provider_route
                or limit is None
                or limit.key != budget.budget_key
                or not limit.max_usd.is_finite()
                or limit.max_usd <= 0
                or budget.tariff.max_charge_usd > limit.max_usd
                or (
                    budget.tariff.provider_receipt_public_key is None
                    and budget.operation_binding is None
                )
                or (
                    budget.operation_binding is not None
                    and budget.operation_binding.spend_identity != budget.budget_key
                )
            ):
                raise refusal
            current = (
                ledger_path.resolve(strict=True),
                owner,
                budget.budget_key,
                limit.max_usd,
                budget._operation_binding_digest(),
                budget.physical_attempt_policy,
            )
            if identity is None:
                identity = current
            elif current != identity:
                raise refusal
        except GatewayRouteUnavailable:
            raise
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise GatewayRouteUnavailable("gateway_route_budget_scope_mismatch") from exc
