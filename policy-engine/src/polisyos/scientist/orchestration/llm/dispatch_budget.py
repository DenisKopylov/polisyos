"""Budget the stock Gateway POST and reconcile the independent provider receipt."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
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
    LLMProducerOperationBinding,
    LLMSettlementOwnershipError,
    producer_operation_binding_digest,
)
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerComputeProviderDispatch,
    BudgetLedgerComputeReservation,
)

from .fallback_router import GatewayRouteUnavailable

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger

    from .fallback_router import GatewayDispatch

_HexDigest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_AttemptId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
_TariffKind = "scientist.gateway.issued_tariff"
_ReceiptKind = "scientist.gateway.provider_receipt"


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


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


def _store(cas: FileSystemCAS, model: _Contract, kind: str) -> SelectedArtifactRef:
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

    def __post_init__(self) -> None:
        """Require the configured operation scope to use the canonical typed binding."""
        if self.operation_binding is not None and type(self.operation_binding) is not (
            LLMProducerOperationBinding
        ):
            raise TypeError("gateway_route_operation_binding_untyped")

    def _operation_binding_digest(self) -> str | None:
        if self.operation_binding is None:
            return None
        return producer_operation_binding_digest(self.operation_binding)

    def _profile(self) -> str:
        return _digest(self.tariff.model_dump(mode="json"))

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
                ),
            )
        except ValueError as exc:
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

    identity: tuple[Path, tuple[str, str, str], str, Decimal, str | None] | None = None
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
            )
            if identity is None:
                identity = current
            elif current != identity:
                raise refusal
        except GatewayRouteUnavailable:
            raise
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise GatewayRouteUnavailable("gateway_route_budget_scope_mismatch") from exc
