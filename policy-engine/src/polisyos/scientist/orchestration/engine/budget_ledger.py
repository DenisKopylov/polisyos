"""File-backed budget ledger for distributed-safe Scientist budget accounting."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import socket
import stat
import tempfile
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, Inexact, localcontext
from itertools import chain
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from polisyos.core import errors as core_errors
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm.cache_settlement import CacheSettlementSession
from polisyos.core.llm.settlement import (
    LLMProducerEvent,
    LLMProducerOperationBinding,
    producer_operation_binding_digest,
)
from polisyos.scientist.orchestration.engine.budget import BudgetState

_CANONICAL_LEDGER_CONTRACT = "scientist.multi_host_budget_ledger.v1"
_COORDINATION_MODE = "shared_posix_file_lock"
_SNAPSHOT_VERSION = "1.8"
_BACKTEST_INVOCATION_SNAPSHOT_VERSION = "1.9"
_PHYSICAL_ATTEMPT_SNAPSHOT_VERSION = "1.10"
_GENERAL_ATTEMPT_SNAPSHOT_VERSION = "1.11"
_BOUND_ATTEMPT_SNAPSHOT_VERSION = "1.12"
_OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION = "1.13"
_ENGINE_EVENT_PREFIX = "scientist.engine-invocation:"
_PROVIDER_OBSERVATION_OPERATION_KINDS = frozenset(
    {
        "scientist.gateway.chat_probe",
        "scientist.gateway.schema_probe",
        "scientist.gateway.tool_probe",
        "scientist.gateway.framing_probe",
    }
)
_LEDGER_THREAD_GATES = tuple(threading.RLock() for _ in range(64))

type _BudgetResourceIdentity = tuple[int, int, str, int, int]
type _BudgetSnapshotAnchor = tuple[int, str]

__all__ = [
    "BudgetLedger",
    "BudgetLedgerMutation",
    "BudgetLedgerMutationResult",
    "BudgetLedgerSnapshot",
    "BudgetLedgerComputeReservation",
    "BudgetLedgerPhysicalAttemptPolicy",
    "BudgetLedgerPhysicalAttempt",
    "BudgetLedgerPhysicalAttemptAuthorizer",
    "BudgetInvocationQuotaPolicy",
    "BudgetLedgerInvocationProfile",
    "BudgetLedgerInvocationReservation",
    "BudgetBacktestInvocationQuotaV2",
    "BudgetLedgerBacktestInvocationProfileV2",
    "BudgetLedgerBacktestInvocationReservationV2",
    "BudgetLedgerBacktestInvocationQuotaExhaustedError",
    "BudgetLedgerBacktestInvocationUnresolvedError",
    "BudgetLedgerInvocationQuotaExhaustedError",
    "BudgetLedgerReentryBudgetScope",
    "BudgetLedgerReentryBudgetWindow",
    "BudgetLedgerWriter",
    "BudgetLedgerSpendReceipt",
    "BudgetLedgerProducerRecord",
    "BudgetLedgerCacheReuseAdmission",
    "BudgetLedgerProducerRunBinding",
    "BudgetLedgerSettlementOutcomeUnknownError",
    "BudgetLedgerProducerOperationReplayReadbackRequiredError",
    "FileBudgetLedger",
    "recompute_settled_producer_prefix",
]


class BudgetLedgerWriter(BaseModel):
    """Identity of the process or host that last mutated the ledger."""

    model_config = ConfigDict(extra="forbid")

    host_id: str = Field(min_length=1)
    writer_id: str = Field(min_length=1)
    pid: int = Field(ge=0)


class BudgetLedgerMutation(BaseModel):
    """Bounded mutation journal entry for the canonical ledger contract."""

    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0)
    operation: Literal[
        "bootstrap",
        "record_spend",
        "reserve",
        "release",
        "commit_reservation",
        "settle_spend",
        "begin_producer_event",
        "settle_producer_event",
        "reserve_compute",
        "bind_provider_observation",
        "settle_compute",
        "mark_compute_unknown",
        "configure_invocation_quota",
        "select_unconfigured_invocation_quota",
        "configure_backtest_invocation_quota",
        "reserve_backtest_invocation",
        "finish_backtest_invocation",
        "open_reentry_budget_window",
        "reserve_invocation",
        "finish_invocation",
        "admit_physical_attempt",
        "open_physical_scope",
    ]
    key: str | None = None
    amount: Decimal | None = None
    applied_amount: Decimal | None = None
    provider: str | None = None
    reserved: bool | None = None
    writer: BudgetLedgerWriter
    committed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class BudgetLedgerSpendReceipt(BaseModel):
    """Durable local accounting acknowledgment for one producer settlement event.

    This binds an observed producer payload to one local charge. It does not
    certify external billing authority or supply permission to run new work.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(min_length=1)
    payload_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    key: str = Field(min_length=1)
    amount: Decimal = Field(ge=0, allow_inf_nan=False)
    provider: str | None = None
    revision: int = Field(ge=1)
    committed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class BudgetLedgerProducerRunBinding(BaseModel):
    """Immutable server-issued run scope used to reconcile producer events."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.scientist.budget_ledger.producer_run_binding.v1"] = (
        "polisyos.scientist.budget_ledger.producer_run_binding.v1"
    )
    run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    profile_id: str = Field(min_length=1)
    control_job_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def _require_established_identity(self) -> BudgetLedgerProducerRunBinding:
        values = (
            self.run_id,
            self.tenant_id,
            self.cell_id,
            self.profile_id,
            self.control_job_id,
        )
        if any(
            not value.strip()
            or value != value.strip()
            or value.casefold() in {"unknown", "none", "null", "anonymous"}
            for value in values
        ):
            raise ValueError("producer_run_binding_identity_not_established")
        return self


class BudgetLedgerCacheReuseAdmission(BaseModel):
    """Frozen local admission of an exact authorized cache edge across runs.

    This is an accounting observation by the ledger, not external permission.
    Only the live Core response verifier can create it at a new write; readers
    recheck its exact source/receiver graph bindings without reissuing the source.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    verifier: Literal["core.cache_settlement.response.v1"] = "core.cache_settlement.response.v1"
    cache_key: str = Field(min_length=1)
    response_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    structured_response_digest: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        exclude_if=lambda value: value is None,
    )
    scope_key: tuple[str, ...] = Field(min_length=10)

    @property
    def issuer(self) -> str:
        """Return the configured authorizer issuer frozen by Core."""
        return self.scope_key[0]

    @property
    def epoch(self) -> str:
        """Return its exact permission epoch at admission."""
        return self.scope_key[1]

    def validate_edge(
        self, receiver: BudgetLedgerProducerRecord, source: BudgetLedgerProducerRecord
    ) -> None:
        """Recompute cache identity and both physical/reuse payload digests."""
        scope = self.scope_key
        if (
            any(
                not scope[index] or scope[index] != scope[index].strip()
                for index in (*range(6), 7, 8)
            )
            or scope[7] != receiver.model
            or scope[8] != receiver.request_digest
        ):
            raise ValueError("producer_reuse_admission_scope_mismatch")
        expected_key = hashlib.sha256(
            json.dumps(
                [receiver.request_digest, scope, receiver.request_digest],
                separators=(",", ":"),
                sort_keys=True,
            ).encode()
        ).hexdigest()
        if self.cache_key != expected_key:
            raise ValueError("producer_reuse_admission_cache_key_mismatch")
        for record in (source, receiver):
            event = LLMProducerEvent(
                event_id=record.event_id,
                request_digest=record.request_digest,
                response_digest=self.response_digest,
                model=record.model,
                provider=record.provider,
                amount=record.amount,
                cost_origin=record.cost_origin,
                kind="provider" if record is source else "reuse",
                origin_event_id=record.origin_event_id,
                structured_response_digest=self.structured_response_digest,
            )
            if event.payload_digest != record.payload_digest:
                raise ValueError("producer_reuse_origin_cross_run_payload_mismatch")


def _verified_cache_reuse_admission(
    *,
    session: CacheSettlementSession | None,
    response: object | None,
    event_id: str,
    request_digest: str,
    payload_digest: str,
    origin_event_id: str | None,
    model: str,
    provider: str,
) -> BudgetLedgerCacheReuseAdmission | None:
    """Resolve the opaque Core proof and bind all current event payload fields."""
    if session is None and response is None:
        return None
    if type(session) is not CacheSettlementSession or response is None:
        raise ValueError("producer_reuse_admission_missing_core_response")
    proof = getattr(response, "_polisyos_reuse_provenance", None)
    evidence = session.verify_reuse_attestation(proof, response)
    if evidence is None:
        raise ValueError("producer_reuse_admission_invalid_core_response")
    scope = evidence.scope_key
    if (
        evidence.reuse_event_id != event_id
        or evidence.request_digest != request_digest
        or evidence.origin_event_id != origin_event_id
    ):
        raise ValueError("producer_reuse_admission_event_mismatch")
    event = LLMProducerEvent(
        event_id=event_id,
        request_digest=request_digest,
        response_digest=evidence.response_digest,
        model=model,
        provider=provider,
        amount=Decimal(0),
        cost_origin="reuse",
        kind="reuse",
        origin_event_id=origin_event_id,
        structured_response_digest=evidence.structured_response_digest,
    )
    if event.payload_digest != payload_digest:
        raise ValueError("producer_reuse_admission_payload_mismatch")
    # Ordinary same-run cache reuse still uses the original ledger contract.
    # Only a current authorizer decision can widen it across run boundaries.
    if len(scope) < 10 or scope[7] != model or scope[8] != request_digest:
        return None
    return BudgetLedgerCacheReuseAdmission(
        cache_key=evidence.cache_key,
        response_digest=evidence.response_digest,
        structured_response_digest=evidence.structured_response_digest,
        scope_key=scope,
    )


def _canonical_producer_operation_binding(
    operation_binding: dict[str, Any] | None,
    binding_digest: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and canonicalize one typed Core binding before ledger persistence."""
    if operation_binding is None and binding_digest is None:
        return None, None
    if type(operation_binding) is not dict or not isinstance(binding_digest, str):
        raise ValueError("producer_operation_binding_pair_invalid")
    if not re.fullmatch(r"[a-f0-9]{64}", binding_digest):
        raise ValueError("producer_operation_binding_digest_invalid")
    try:
        encoded = json.dumps(
            operation_binding,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        if len(encoded) > 65_536:
            raise ValueError("producer_operation_binding_too_large")
        binding = LLMProducerOperationBinding.model_validate_json(encoded)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValueError("producer_operation_binding_invalid") from exc
    actual = producer_operation_binding_digest(binding)
    if binding_digest != actual:
        raise ValueError("producer_operation_binding_digest_mismatch")
    return binding.model_dump(mode="json"), actual


class BudgetLedgerProducerRecord(BaseModel):
    """Durable state of one provider outcome, including unresolved attempts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(min_length=1)
    request_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    payload_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    key: str = Field(min_length=1)
    model: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    amount: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    cost_origin: Literal["reported", "estimated", "reuse", "unknown"] = "unknown"
    status: Literal["pending", "committed", "unknown", "unmanaged"] = "pending"
    origin_event_id: str | None = None
    run_binding: BudgetLedgerProducerRunBinding | None = Field(
        default=None,
        json_schema_extra={"introduced_in": "1.3"},
    )
    control_job_attempt: int | None = Field(
        default=None,
        ge=1,
        strict=True,
        json_schema_extra={"introduced_in": "1.4"},
    )
    pre_admission_attempt_id: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{32}$",
        json_schema_extra={"introduced_in": "1.4"},
    )
    operation_binding: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    binding_digest: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        exclude_if=lambda value: value is None,
    )
    reuse_admission: BudgetLedgerCacheReuseAdmission | None = Field(
        default=None, json_schema_extra={"introduced_in": "1.5"}
    )
    revision: int = Field(ge=1)
    committed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def model_post_init(self, __context: Any) -> None:
        _canonical_producer_operation_binding(self.operation_binding, self.binding_digest)
        if self.status == "pending" and (
            self.payload_digest is not None or self.amount is not None
        ):
            raise ValueError("pending producer event cannot claim a response or amount")
        if self.cost_origin == "unknown" and self.amount is not None:
            raise ValueError("unknown producer cost cannot carry an amount")
        if self.amount is None and self.cost_origin != "unknown":
            raise ValueError("missing producer amount must retain unknown cost origin")
        if self.status == "committed" and self.amount is None:
            raise ValueError("committed producer outcome requires a known amount")
        if self.status in {"unknown", "committed"} and self.payload_digest is None:
            raise ValueError("settled producer outcome requires a response digest")
        if self.cost_origin == "reuse":
            if (
                self.status != "committed"
                or self.amount != Decimal(0)
                or not self.origin_event_id
                or not self.origin_event_id.strip()
            ):
                raise ValueError("producer_reuse_origin_invalid")
        elif self.origin_event_id is not None or self.reuse_admission is not None:
            raise ValueError("producer_reuse_origin_unexpected")
        if self.run_binding is not None and self.key != f"nl-run:{self.run_binding.run_id}":
            raise ValueError("producer_run_binding_budget_key_mismatch")
        if self.control_job_attempt is not None and self.pre_admission_attempt_id is not None:
            raise ValueError("producer_attempt_attribution_is_ambiguous")

    def validate_reuse_origin(self, source: BudgetLedgerProducerRecord | None) -> None:
        """Reconcile the exact physical source under the canonical ledger contract."""
        self._validate_new_settlement_origin(source)

    def _validate_new_settlement_origin(
        self,
        source: BudgetLedgerProducerRecord | None,
    ) -> None:
        """Require a new reuse write to bind an exact committed source in this ledger."""
        if self.cost_origin != "reuse":
            if self.origin_event_id is not None:
                raise ValueError("producer_reuse_origin_unexpected")
            return
        if (
            self.status != "committed"
            or self.amount != Decimal(0)
            or not self.origin_event_id
            or not self.origin_event_id.strip()
        ):
            raise ValueError("producer_reuse_origin_invalid")
        if source is None or source.event_id != self.origin_event_id:
            raise ValueError("producer_reuse_origin_missing")
        source_has_known_physical_cost = (
            source.status == "committed"
            and source.cost_origin in {"reported", "estimated"}
            and source.amount is not None
            and source.amount.is_finite()
            and source.amount >= Decimal(0)
        )
        source_has_terminal_unknown_cost = (
            source.status == "unknown" and source.cost_origin == "unknown" and source.amount is None
        )
        if (
            source.event_id == self.event_id
            or not (source_has_known_physical_cost or source_has_terminal_unknown_cost)
            or source.payload_digest is None
            or source.origin_event_id is not None
            or source.request_digest != self.request_digest
            or source.model != self.model
            or source.provider != self.provider
        ):
            raise ValueError("producer_reuse_origin_mismatch")
        admission = self.reuse_admission
        if admission is not None:
            admission.validate_edge(self, source)
        if source.key == self.key and source.run_binding == self.run_binding:
            return
        source_binding, receiver_binding = source.run_binding, self.run_binding
        if (
            admission is None
            or source_binding is None
            or receiver_binding is None
            or (source_binding.tenant_id, source_binding.cell_id, source_binding.profile_id)
            != (receiver_binding.tenant_id, receiver_binding.cell_id, receiver_binding.profile_id)
            or admission.scope_key[3] != receiver_binding.tenant_id
            or admission.scope_key[4] != f"{receiver_binding.tenant_id}/{receiver_binding.cell_id}"
        ):
            raise ValueError("producer_reuse_origin_cross_run_admission_missing")


def _validate_producer_settlement_origin_graph(
    records: dict[str, BudgetLedgerProducerRecord],
) -> None:
    """Require every reuse edge to resolve to its same-request physical source."""
    for event_id, record in records.items():
        if record.event_id != event_id:
            raise ValueError("producer settlement identity disagrees with snapshot")
        source = records.get(record.origin_event_id) if record.origin_event_id is not None else None
        record._validate_new_settlement_origin(source)


class BudgetLedgerSettlementOutcomeUnknownError(RuntimeError):
    """A filesystem publication failed without establishing charge acknowledgment."""

    # Fatal means a retry dispatcher must not repeat a potentially executed
    # effect. It does not assert that the settlement itself failed.
    default_category = core_errors.ErrorCategory.FATAL
    code = "node.budget_settlement_outcome_unknown"

    def __init__(self, event_id: str, payload_digest: str) -> None:
        self.event_id = event_id
        self.payload_digest = payload_digest
        super().__init__(
            f"budget settlement outcome unknown for event {event_id!r}; "
            "resolve or retry the same event before assuming any charge outcome"
        )


class BudgetLedgerProducerOperationReplayReadbackRequiredError(RuntimeError):
    """A physical replay matched an exact bound producer event already in the ledger.

    Read the prior_event_id and call BudgetMiddleware.resolve_producer_event_safe
    before deciding whether the consumer has the original result. The ledger retains
    response digests and charge status, not response bodies; a missing consumer result
    therefore requires a new independently bound operation before physical redispatch.
    """

    code = "node.budget_producer_operation_replay_readback_required"

    def __init__(
        self,
        prior_event_id: str,
        binding_digest: str,
        prior_status: Literal["pending", "committed"],
    ) -> None:
        self.prior_event_id = prior_event_id
        self.binding_digest = binding_digest
        self.prior_status = prior_status
        super().__init__(
            f"physical producer dispatch refused for an exact bound operation; "
            f"read back event {prior_event_id!r} (status={prior_status}) with "
            "resolve_producer_event_safe before retrying"
        )


class BudgetLedgerInvocationQuotaExhaustedError(ValueError):
    """The selected physical-invocation allocation has no unit for this purpose."""


def _validate_physical_scope_id(scope_id: str) -> None:
    if type(scope_id) is not str:
        raise TypeError("physical_attempt_scope_invalid")
    if (
        not scope_id
        or len(scope_id) > 160
        or scope_id != scope_id.strip()
        or scope_id.casefold() in {"unknown", "none", "null", "anonymous"}
    ):
        raise ValueError("physical_attempt_scope_invalid")


class BudgetLedgerPhysicalAttemptPolicy(BaseModel):
    """Owner-selected shared ceiling for physical sends in one logical operation.

    The same immutable policy must accompany every route and page in the
    operation. The UTC deadline supports continuation in a different process.
    A running caller must additionally enforce its monotonic deadline while
    waiting for a response.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["scientist.physical_attempt_policy.v1"] = (
        "scientist.physical_attempt_policy.v1"
    )
    scope_id: str = Field(min_length=1, max_length=160)
    max_attempts: int = Field(ge=1)
    deadline_utc: datetime
    scope_binding_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def _validate_scope(self) -> BudgetLedgerPhysicalAttemptPolicy:
        _validate_physical_scope_id(self.scope_id)
        if self.deadline_utc.tzinfo is None or self.deadline_utc.utcoffset() is None:
            raise ValueError("physical_attempt_deadline_timezone_missing")
        return self

    @field_serializer("deadline_utc", when_used="json")
    def _serialize_deadline(self, value: datetime) -> str:
        """Serialize equivalent timezone-aware deadlines to one UTC identity."""
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class BudgetLedgerPhysicalAttempt(BaseModel):
    """Durable pre-send admission for a non-monetary physical request."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    attempt_id: str = Field(min_length=1, max_length=256)
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    logical_request_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy: BudgetLedgerPhysicalAttemptPolicy
    retryable: bool
    purpose: Literal["data", "health"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    operation_binding_digest: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    revision: int = Field(ge=1)

    @model_validator(mode="after")
    def _validate_binding(self) -> BudgetLedgerPhysicalAttempt:
        selected = self.policy.scope_binding_sha256
        if selected is None:
            if self.purpose is not None or self.operation_binding_digest is not None:
                raise ValueError("physical_attempt_scope_binding_not_selected")
        elif self.purpose == "data":
            if self.operation_binding_digest != selected:
                raise ValueError("physical_attempt_scope_binding_mismatch")
        elif self.purpose != "health" or self.operation_binding_digest is not None:
            raise ValueError("physical_attempt_scope_binding_required")
        return self


class BudgetLedgerPhysicalAttemptAuthorizer(Protocol):
    """Async admission callback for one actual physical request."""

    async def __call__(
        self,
        attempt_id: str,
        request_digest: str,
        retryable: bool,
        logical_request_id: str,
        operation_binding_digest: str | None = None,
    ) -> None: ...


class BudgetLedgerComputeProviderDispatch(BaseModel):
    """Durable provider profile, exact request body, and originating operation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    profile_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    control_job_attempt: int = Field(ge=1)
    payload_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    operation_binding: LLMProducerOperationBinding | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    physical_attempt_policy: BudgetLedgerPhysicalAttemptPolicy | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def _validate_operation_body_binding(self) -> BudgetLedgerComputeProviderDispatch:
        if self.operation_binding is not None and self.payload_sha256 is None:
            raise ValueError("compute_provider_dispatch_binding_requires_body_digest")
        if self.physical_attempt_policy is not None and self.operation_binding is None:
            raise ValueError("physical_attempt_policy_requires_operation_binding")
        _require_compute_scope_binding(self)
        return self


def _require_compute_scope_binding(
    provider_dispatch: BudgetLedgerComputeProviderDispatch | None,
) -> None:
    """Require a monetary LLM attempt to match its selected physical scope binding."""
    if provider_dispatch is None or provider_dispatch.physical_attempt_policy is None:
        return
    selected = provider_dispatch.physical_attempt_policy.scope_binding_sha256
    if selected is None:
        return
    binding = provider_dispatch.operation_binding
    if binding is None or producer_operation_binding_digest(binding) != selected:
        raise ValueError("physical_attempt_scope_binding_mismatch")


class BudgetLedgerComputeReservation(BaseModel):
    """One durable, identified compute reservation and its eventual actual charge."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    event_id: str = Field(min_length=1)
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    key: str = Field(min_length=1)
    reserved_amount: Decimal
    request_limit_usd: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False, exclude_if=lambda value: value is None
    )
    status: Literal["reserved", "unknown", "settled"]
    actual_amount: Decimal | None = None
    settlement_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    selected_receipt_ref: SelectedArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    selected_observation_ref: SelectedArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    provider_dispatch: BudgetLedgerComputeProviderDispatch | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    reconciled_control_job_attempt: int | None = Field(
        default=None, strict=True, ge=1, exclude_if=lambda value: value is None
    )
    revision: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_status(self) -> BudgetLedgerComputeReservation:
        if not self.reserved_amount.is_finite() or self.reserved_amount <= 0:
            raise ValueError("compute_reservation_amount_must_be_positive_and_finite")
        if self.selected_observation_ref is not None and (
            self.selected_observation_ref.kind != "scientist.gateway.capability_observation"
            or self.provider_dispatch is None
            or self.provider_dispatch.operation_binding is None
            or self.provider_dispatch.operation_binding.operation_ref.kind
            not in _PROVIDER_OBSERVATION_OPERATION_KINDS
        ):
            raise ValueError("compute_provider_observation_binding_invalid")
        if self.status in {"reserved", "unknown"} and (
            self.actual_amount is not None
            or self.settlement_digest is not None
            or self.selected_receipt_ref is not None
        ):
            raise ValueError("compute_reservation_pending_has_settlement")
        if self.status == "settled" and (
            self.actual_amount is None
            or not self.actual_amount.is_finite()
            or self.actual_amount < 0
            or self.settlement_digest is None
        ):
            raise ValueError("compute_reservation_settlement_incomplete")
        if self.reconciled_control_job_attempt is not None and (
            self.status != "settled"
            or self.provider_dispatch is None
            or self.reconciled_control_job_attempt <= self.provider_dispatch.control_job_attempt
        ):
            raise ValueError("compute_reservation_reconciliation_attempt_invalid")
        if (
            self.provider_dispatch is not None
            and self.status == "settled"
            and self.selected_receipt_ref is None
        ):
            raise ValueError("compute_reservation_provider_receipt_missing")
        return self


class BudgetInvocationQuotaPolicy(BaseModel):
    """Owner-selected finite allocation of physical N5 invocation units.

    The protected portion is shared by diagnostic and counterevidence work.
    It is a count of physical calls, not a USD price or a calibration claim.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["scientist.n5_invocation_quota.v1"] = "scientist.n5_invocation_quota.v1"
    allocation_id: str = Field(min_length=1, max_length=160)
    total_units: int = Field(ge=0, strict=True)
    protected_units: int = Field(ge=0, strict=True)
    work_unit: Literal["n5_physical_invocation"] = "n5_physical_invocation"
    price_origin: Literal["unknown"] = "unknown"

    @model_validator(mode="after")
    def _validate_allocation(self) -> BudgetInvocationQuotaPolicy:
        if self.allocation_id != self.allocation_id.strip():
            raise ValueError("invocation_quota_allocation_id_invalid")
        if self.protected_units > self.total_units:
            raise ValueError("invocation_quota_protected_exceeds_total")
        return self


class BudgetLedgerInvocationProfile(BudgetInvocationQuotaPolicy):
    """A finite policy bound to the actual server-issued run owner."""

    run_binding: BudgetLedgerProducerRunBinding

    @classmethod
    def from_policy(
        cls, run_binding: BudgetLedgerProducerRunBinding, policy: BudgetInvocationQuotaPolicy
    ) -> BudgetLedgerInvocationProfile:
        """Bind an owner-selected policy to this actual run without inventing scope."""
        if type(policy) is not BudgetInvocationQuotaPolicy:
            raise TypeError("invocation_quota_policy_untyped")
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("invocation_quota_run_binding_untyped")
        return cls(**policy.model_dump(mode="python"), run_binding=run_binding)

    @property
    def profile_digest(self) -> str:
        """Hash the complete versioned profile, including owner and unit basis."""
        return content_hash(to_canonical_bytes(self.model_dump(mode="json")))


class BudgetLedgerInvocationReservation(BaseModel):
    """One admitted invocation, counted even if its outcome remains unknown."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_id: str = Field(min_length=1)
    profile_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    purpose: Literal["standard", "diagnostic", "counterevidence"]
    units: int = Field(default=1, ge=1, le=1, strict=True)
    status: Literal["reserved", "completed", "failed", "unknown"] = "reserved"
    revision: int = Field(ge=1)


class BudgetBacktestInvocationQuotaV2(BaseModel):
    """Owner-selected non-monetary budget for physical Foundry backtest calls."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["scientist.backtest_foundry_invocation_quota.v2"] = (
        "scientist.backtest_foundry_invocation_quota.v2"
    )
    allocation_id: str = Field(min_length=1, max_length=160)
    total_units: int = Field(ge=0, strict=True)
    work_unit: Literal["backtest_foundry_execute"] = "backtest_foundry_execute"
    price_origin: Literal["unknown"] = "unknown"

    @model_validator(mode="after")
    def _validate_allocation(self) -> BudgetBacktestInvocationQuotaV2:
        if self.allocation_id != self.allocation_id.strip():
            raise ValueError("backtest_invocation_allocation_id_invalid")
        return self


class BudgetLedgerBacktestInvocationProfileV2(BudgetBacktestInvocationQuotaV2):
    """Versioned physical-call quota bound to one existing run owner."""

    run_binding: BudgetLedgerProducerRunBinding

    @classmethod
    def from_policy(
        cls,
        run_binding: BudgetLedgerProducerRunBinding,
        policy: BudgetBacktestInvocationQuotaV2,
    ) -> BudgetLedgerBacktestInvocationProfileV2:
        """Bind an owner-selected Foundry allocation to its exact run identity."""
        if type(policy) is not BudgetBacktestInvocationQuotaV2:
            raise TypeError("backtest_invocation_quota_policy_untyped")
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("backtest_invocation_run_binding_untyped")
        return cls(**policy.model_dump(mode="python"), run_binding=run_binding)

    @property
    def profile_digest(self) -> str:
        """Hash the complete versioned Foundry allocation and run owner."""
        return content_hash(to_canonical_bytes(self.model_dump(mode="json")))


class BudgetLedgerBacktestInvocationReservationV2(BaseModel):
    """One durable Foundry physical-call unit and its terminal observed outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["scientist.backtest_foundry_invocation_reservation.v2"] = (
        "scientist.backtest_foundry_invocation_reservation.v2"
    )
    operation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_id: str = Field(min_length=1)
    profile_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    work_unit: Literal["backtest_foundry_execute"] = "backtest_foundry_execute"
    units: int = Field(default=1, ge=1, le=1, strict=True)
    status: Literal["reserved", "completed", "failed", "unknown"] = "reserved"
    revision: int = Field(ge=1)


class BudgetLedgerBacktestInvocationQuotaExhaustedError(ValueError):
    """The selected backtest invocation allocation has no physical-call unit."""


class BudgetLedgerBacktestInvocationUnresolvedError(ValueError):
    """A prior Foundry call is still potentially active or has unknown outcome."""


class BudgetLedgerReentryBudgetScope(BaseModel):
    """Owner-selected acquisition action that receives one fresh USD window."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_binding: BudgetLedgerProducerRunBinding
    action_job_id: str = Field(min_length=1)
    route_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    action_generation: int = Field(ge=1, strict=True)
    action_phase_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_payload_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    profile_selection_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_action_id(self) -> BudgetLedgerReentryBudgetScope:
        if not self.action_job_id.strip() or self.action_job_id != self.action_job_id.strip():
            raise ValueError("reentry_budget_action_job_invalid")
        return self

    @property
    def window_id(self) -> str:
        """Keep one identity across phase or attempt changes within this action."""
        return content_hash(
            to_canonical_bytes(
                {
                    "run_binding": self.run_binding.model_dump(mode="json"),
                    "action_job_id": self.action_job_id,
                    "route_id": self.route_id,
                    "action_generation": self.action_generation,
                }
            )
        )


class BudgetLedgerReentryBudgetWindow(BaseModel):
    """Immutable owner-observed starting point for a bounded reentry allocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["scientist.reentry_budget_window.v1"] = (
        "scientist.reentry_budget_window.v1"
    )
    scope: BudgetLedgerReentryBudgetScope
    ledger_id: str = Field(min_length=1)
    resource_identity: tuple[int, int, str, int, int]
    fresh_limit_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    global_limit_usd: Decimal = Field(ge=0, allow_inf_nan=False)
    baseline_total_usd: Decimal = Field(ge=0, allow_inf_nan=False)
    baseline_revision: int = Field(ge=0)
    baseline_prefix_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    revision: int = Field(ge=1)

    @property
    def window_id(self) -> str:
        """Return the stable action identity, independent of retry attempt."""
        return self.scope.window_id

    @property
    def record_digest(self) -> str:
        """Identify the complete original owner-issued record for action custody."""
        return content_hash(to_canonical_bytes(self.model_dump(mode="json")))

    @property
    def effective_limit_usd(self) -> Decimal:
        """Bound the full-run total by both global and fresh-window limits."""
        if self.global_limit_usd <= self.baseline_total_usd:
            return self.global_limit_usd
        return min(
            self.global_limit_usd, _reentry_add(self.baseline_total_usd, self.fresh_limit_usd)
        )


class BudgetLedgerSnapshot(BaseModel):
    """Persisted budget ledger state."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default=_SNAPSHOT_VERSION, pattern=r"^\d+\.\d+$")
    canonical_contract: str = Field(default=_CANONICAL_LEDGER_CONTRACT, min_length=1)
    coordination_mode: str = Field(default=_COORDINATION_MODE, min_length=1)
    ledger_id: str | None = None
    revision: int = Field(default=0, ge=0)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_writer: BudgetLedgerWriter | None = None
    recent_mutations: list[BudgetLedgerMutation] = Field(default_factory=list)
    state: BudgetState = Field(default_factory=BudgetState)
    spend_receipts: dict[str, BudgetLedgerSpendReceipt] = Field(
        default_factory=dict, json_schema_extra={"introduced_in": "1.1"}
    )
    producer_settlements: dict[str, BudgetLedgerProducerRecord] = Field(
        default_factory=dict, json_schema_extra={"introduced_in": "1.2"}
    )
    # Legacy pre-1.6 snapshots have no identified compute reservation records.
    compute_reservations: dict[str, BudgetLedgerComputeReservation] = Field(
        default_factory=dict, json_schema_extra={"introduced_in": "1.6"}
    )
    invocation_profiles: dict[
        str, BudgetLedgerInvocationProfile | BudgetLedgerBacktestInvocationProfileV2
    ] = Field(default_factory=dict, json_schema_extra={"introduced_in": "1.7"})
    invocation_unconfigured_runs: dict[str, BudgetLedgerProducerRunBinding] = Field(
        default_factory=dict, json_schema_extra={"introduced_in": "1.7"}
    )
    invocation_reservations: dict[
        str, BudgetLedgerInvocationReservation | BudgetLedgerBacktestInvocationReservationV2
    ] = Field(default_factory=dict, json_schema_extra={"introduced_in": "1.7"})
    reentry_budget_windows: dict[str, BudgetLedgerReentryBudgetWindow] = Field(
        default_factory=dict, json_schema_extra={"introduced_in": "1.8"}
    )
    physical_attempts: dict[str, BudgetLedgerPhysicalAttempt] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra={"introduced_in": "1.11"},
    )
    physical_scope_policies: dict[str, BudgetLedgerPhysicalAttemptPolicy] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra={"introduced_in": "1.13"},
    )


def _reentry_add(left: Decimal, right: Decimal) -> Decimal:
    """Refuse rather than silently round a USD admission calculation."""
    try:
        with localcontext() as context:
            context.traps[Inexact] = True
            return left + right
    except ArithmeticError as exc:
        raise ValueError("reentry_budget_arithmetic_not_established") from exc


def _reentry_prefix(
    snapshot: BudgetLedgerSnapshot,
    binding: BudgetLedgerProducerRunBinding,
    *,
    cutoff: int | None,
) -> tuple[Decimal, str]:
    """Recompute one exact known-cost run prefix from the durable producer owner."""
    key = f"nl-run:{binding.run_id}"
    records = sorted(
        (
            record
            for record in snapshot.producer_settlements.values()
            if (record.key == key or record.run_binding == binding)
            and (cutoff is None or record.revision <= cutoff)
        ),
        key=lambda record: record.event_id,
    )
    if not records:
        raise ValueError("reentry_budget_producer_prefix_not_established")
    total = Decimal(0)
    for record in records:
        if record.key != key or record.run_binding != binding:
            raise ValueError("reentry_budget_producer_binding_mismatch")
        if (
            record.status != "committed"
            or record.amount is None
            or not record.amount.is_finite()
            or record.amount < 0
            or record.payload_digest is None
            or record.cost_origin not in {"reported", "estimated", "reuse"}
        ):
            raise ValueError("reentry_budget_producer_outcome_not_established")
        if record.cost_origin == "reuse":
            record.validate_reuse_origin(
                snapshot.producer_settlements.get(record.origin_event_id or "")
            )
        total = _reentry_add(total, record.amount)
        if not total.is_finite():
            raise ValueError("reentry_budget_producer_total_invalid")
    digest = content_hash(
        to_canonical_bytes([record.model_dump(mode="json") for record in records])
    )
    return total, digest


def recompute_settled_producer_prefix(
    snapshot: BudgetLedgerSnapshot,
    binding: BudgetLedgerProducerRunBinding,
    *,
    cutoff: int | None,
) -> tuple[Decimal, str]:
    """Recompute the settled producer cost and digest from a selected snapshot.

    Args:
        snapshot: Snapshot independently reopened by the caller from its ledger owner.
        binding: Exact run binding whose producer records form the prefix.
        cutoff: Inclusive ledger revision, or None for all rows in the snapshot.

    Returns:
        The exact known-cost USD total and canonical digest of the selected rows.

    Raises:
        ValueError: If the prefix selection or a required settled record is unestablished.

    This calculation establishes neither live ledger identity nor spending permission.
    """
    if (
        type(snapshot) is not BudgetLedgerSnapshot
        or type(binding) is not BudgetLedgerProducerRunBinding
    ):
        raise ValueError("reentry_budget_producer_prefix_selection_untyped")
    if cutoff is not None and (type(cutoff) is not int or not 0 <= cutoff <= snapshot.revision):
        raise ValueError("reentry_budget_producer_prefix_cutoff_not_established")
    return _reentry_prefix(snapshot, binding, cutoff=cutoff)


def _same_reentry_action_basis(
    first: BudgetLedgerReentryBudgetScope, current: BudgetLedgerReentryBudgetScope
) -> bool:
    """The action owner separately verifies phase ancestry across attempts."""
    return (
        first.window_id == current.window_id
        and first.source_payload_ref == current.source_payload_ref
        and first.profile_selection_ref == current.profile_selection_ref
    )


def _reentry_limit_identity(value: Decimal) -> str:
    """Canonicalize a finite Decimal without context-dependent rounding."""
    sign, digits, exponent = value.as_tuple()
    significant = list(digits)
    if not any(significant):
        return "0"
    while significant[-1] == 0:
        significant.pop()
        exponent += 1
    return f"{sign}:{''.join(str(digit) for digit in significant)}:{exponent}"


@dataclass
class _LockedEventOutcome:
    """Track only the event whose acknowledgment depends on this lock."""

    event_id: str
    payload_digest: str
    published_snapshot: BudgetLedgerSnapshot | None = None
    acknowledged: bool = False


_PERSISTED_SNAPSHOT_SCHEMA = BudgetLedgerSnapshot.model_json_schema(mode="serialization")


def _require_wire_fields(
    value: object,
    schema: dict[str, Any],
    definitions: dict[str, Any],
    *,
    location: str = "snapshot",
    version: str = _SNAPSHOT_VERSION,
) -> None:
    """Require non-nullable writer fields before constructor defaults can apply."""
    if "$ref" in schema:
        schema = definitions[schema["$ref"].rsplit("/", 1)[1]]
    alternatives = schema.get("anyOf", []) or schema.get("oneOf", [])
    if alternatives:
        candidates = [item for item in alternatives if item.get("type") != "null"]
        matching: list[dict[str, Any]] = []
        if isinstance(value, dict) and len(candidates) > 1:
            for candidate in candidates:
                candidate_schema = candidate
                if "$ref" in candidate_schema:
                    candidate_schema = definitions[candidate_schema["$ref"].rsplit("/", 1)[1]]
                properties = candidate_schema.get("properties", {})
                if candidate_schema.get("type") == "object":
                    if candidate_schema.get("additionalProperties") is False and any(
                        name not in properties for name in value
                    ):
                        continue
                    if not set(candidate_schema.get("required", ())).issubset(value):
                        continue
                    if any(
                        name in value
                        and (
                            ("const" in field_schema and value[name] != field_schema["const"])
                            or ("enum" in field_schema and value[name] not in field_schema["enum"])
                        )
                        for name, field_schema in properties.items()
                    ):
                        continue
                    matching.append(candidate)
        schema = (
            matching[0]
            if len(matching) == 1
            else next((item for item in candidates if item.get("type") != "null"), schema)
        )
        if "$ref" in schema:
            schema = definitions[schema["$ref"].rsplit("/", 1)[1]]
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name, field_schema in properties.items():
            nullable = any(item.get("type") == "null" for item in field_schema.get("anyOf", []))
            introduced = field_schema.get("introduced_in", "1.0")
            required_in_version = tuple(map(int, introduced.split("."))) <= tuple(
                map(int, version.split("."))
            )
            if name not in value and not nullable and required_in_version:
                raise ValueError(f"incomplete budget ledger: missing {location}.{name}")
        for name, item in value.items():
            field_schema = properties.get(name, schema.get("additionalProperties", {}))
            if isinstance(field_schema, dict):
                _require_wire_fields(
                    item, field_schema, definitions, location=f"{location}.{name}", version=version
                )
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _require_wire_fields(
                item,
                schema.get("items", {}),
                definitions,
                location=f"{location}[{index}]",
                version=version,
            )


def _require_nonnegative_amounts(value: object) -> None:
    """Reject nonfinite or negative accounting amounts in a persisted snapshot."""
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0:
            raise ValueError("budget ledger accounting amounts must be finite and nonnegative")
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            _require_nonnegative_amounts(getattr(value, name))
    elif isinstance(value, dict):
        for item in value.values():
            _require_nonnegative_amounts(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_nonnegative_amounts(item)


def decode_budget_ledger_snapshot(raw: bytes) -> BudgetLedgerSnapshot:
    """Decode and validate the exact persisted ledger bytes.

    Args:
        raw: Complete UTF-8 ledger snapshot bytes.

    Returns:
        The validated persisted snapshot.
    """
    return _decode_snapshot(raw.decode("utf-8"))


def _decode_snapshot(raw: str) -> BudgetLedgerSnapshot:
    """Decode complete persisted wire data without treating corruption as defaults."""
    if not raw.strip():
        raise ValueError("existing budget ledger is empty")
    value = json.loads(raw)
    version = value.get("schema_version") if isinstance(value, dict) else None
    if not isinstance(version, str) or version not in {
        "1.0",
        "1.1",
        "1.2",
        "1.3",
        "1.4",
        "1.5",
        "1.6",
        "1.7",
        _SNAPSHOT_VERSION,
        _BACKTEST_INVOCATION_SNAPSHOT_VERSION,
        _PHYSICAL_ATTEMPT_SNAPSHOT_VERSION,
        _GENERAL_ATTEMPT_SNAPSHOT_VERSION,
        _BOUND_ATTEMPT_SNAPSHOT_VERSION,
        _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION,
    }:
        raise ValueError("budget ledger schema_version is missing or unsupported")
    if (
        value.get("canonical_contract") != _CANONICAL_LEDGER_CONTRACT
        or value.get("coordination_mode") != _COORDINATION_MODE
    ):
        raise ValueError("budget ledger contract or coordination mode is unsupported")
    if version not in {
        "1.7",
        _SNAPSHOT_VERSION,
        _BACKTEST_INVOCATION_SNAPSHOT_VERSION,
        _PHYSICAL_ATTEMPT_SNAPSHOT_VERSION,
        _GENERAL_ATTEMPT_SNAPSHOT_VERSION,
        _BOUND_ATTEMPT_SNAPSHOT_VERSION,
        _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION,
    } and (
        value.get("invocation_profiles")
        or value.get("invocation_unconfigured_runs")
        or value.get("invocation_reservations")
    ):
        raise ValueError("budget_ledger_invocation_fields_require_version_1_7")
    if version not in {
        _SNAPSHOT_VERSION,
        _BACKTEST_INVOCATION_SNAPSHOT_VERSION,
        _PHYSICAL_ATTEMPT_SNAPSHOT_VERSION,
        _GENERAL_ATTEMPT_SNAPSHOT_VERSION,
        _BOUND_ATTEMPT_SNAPSHOT_VERSION,
        _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION,
    } and value.get("reentry_budget_windows"):
        raise ValueError("budget_ledger_reentry_windows_require_version_1_8")
    has_backtest_v2 = any(
        isinstance(item, dict)
        and item.get("schema_version")
        in {
            "scientist.backtest_foundry_invocation_quota.v2",
            "scientist.backtest_foundry_invocation_reservation.v2",
        }
        for field in ("invocation_profiles", "invocation_reservations")
        for item in (value.get(field, {}).values() if isinstance(value.get(field), dict) else ())
    )
    if has_backtest_v2 and version not in {
        _BACKTEST_INVOCATION_SNAPSHOT_VERSION,
        _PHYSICAL_ATTEMPT_SNAPSHOT_VERSION,
        _GENERAL_ATTEMPT_SNAPSHOT_VERSION,
        _BOUND_ATTEMPT_SNAPSHOT_VERSION,
        _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION,
    }:
        raise ValueError("backtest_invocation_fields_require_version_1_9")
    has_physical_attempt_policy = any(
        isinstance(item, dict)
        and isinstance(item.get("provider_dispatch"), dict)
        and item["provider_dispatch"].get("physical_attempt_policy") is not None
        for item in (
            value.get("compute_reservations", {}).values()
            if isinstance(value.get("compute_reservations"), dict)
            else ()
        )
    )
    if has_physical_attempt_policy and version not in {
        _PHYSICAL_ATTEMPT_SNAPSHOT_VERSION,
        _GENERAL_ATTEMPT_SNAPSHOT_VERSION,
        _BOUND_ATTEMPT_SNAPSHOT_VERSION,
        _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION,
    }:
        raise ValueError("physical_attempt_policy_requires_version_1_10")
    if version in {
        _GENERAL_ATTEMPT_SNAPSHOT_VERSION,
        _BOUND_ATTEMPT_SNAPSHOT_VERSION,
        _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION,
    }:
        if not isinstance(value.get("physical_attempts"), dict):
            raise ValueError("physical_attempts_missing_from_version_1_11")
    elif value.get("physical_attempts") is not None:
        raise ValueError("physical_attempts_require_version_1_11")
    compute_entries = value.get("compute_reservations", {})
    attempt_entries = value.get("physical_attempts", {})
    policy_payloads = [
        item.get("provider_dispatch", {}).get("physical_attempt_policy")
        for item in (compute_entries.values() if isinstance(compute_entries, dict) else ())
        if isinstance(item, dict) and isinstance(item.get("provider_dispatch"), dict)
    ]
    policy_payloads.extend(
        item.get("policy")
        for item in (attempt_entries.values() if isinstance(attempt_entries, dict) else ())
        if isinstance(item, dict)
    )
    has_bound_attempt_policy = any(
        isinstance(item, dict) and item.get("scope_binding_sha256") is not None
        for item in policy_payloads
    )
    if version == _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION:
        if not isinstance(value.get("physical_scope_policies"), dict) or not value.get(
            "physical_scope_policies"
        ):
            raise ValueError("physical_scope_policies_missing_from_version_1_13")
    elif value.get("physical_scope_policies") is not None:
        raise ValueError("physical_scope_policies_require_version_1_13")
    if version != _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION and has_bound_attempt_policy != (
        version == _BOUND_ATTEMPT_SNAPSHOT_VERSION
    ):
        raise ValueError("physical_attempt_scope_binding_requires_version_1_12")
    _require_wire_fields(
        value,
        _PERSISTED_SNAPSHOT_SCHEMA,
        _PERSISTED_SNAPSHOT_SCHEMA.get("$defs", {}),
        version=version,
    )
    snapshot = BudgetLedgerSnapshot.model_validate_json(raw, strict=True)
    if snapshot.ledger_id is not None and not snapshot.ledger_id.strip():
        raise ValueError("budget_ledger_identity_invalid")
    _require_nonnegative_amounts(snapshot)
    amounts: dict[str, Decimal] = {}
    provider_amounts: dict[str, Decimal] = {}
    for event_id, receipt in snapshot.spend_receipts.items():
        if receipt.event_id != event_id or receipt.revision > snapshot.revision:
            raise ValueError("budget settlement receipt identity/revision disagrees with snapshot")
        amounts[receipt.key] = amounts.get(receipt.key, Decimal("0")) + receipt.amount
        if receipt.provider is not None:
            provider_amounts[receipt.provider] = (
                provider_amounts.get(receipt.provider, Decimal("0")) + receipt.amount
            )
    for event_id, record in snapshot.producer_settlements.items():
        if record.event_id != event_id or record.revision > snapshot.revision:
            raise ValueError("producer settlement identity/revision disagrees with snapshot")
        receipt = snapshot.spend_receipts.get(event_id)
        if record.status == "committed":
            if (
                receipt is None
                or receipt.amount != record.amount
                or receipt.key != record.key
                or receipt.provider != record.provider
            ):
                raise ValueError("committed producer outcome requires its exact spend receipt")
            if receipt.payload_digest != record.payload_digest:
                raise ValueError("producer settlement and spend receipt digest disagree")
    identified_reserved: dict[str, Decimal] = {}
    physical_scopes: dict[str, tuple[str, BudgetLedgerPhysicalAttemptPolicy, int]] = {}
    operation_scopes: dict[tuple[str, str], str | None] = {}
    for event_id, record in (snapshot.compute_reservations or {}).items():
        if record.event_id != event_id or record.revision > snapshot.revision:
            raise ValueError("compute reservation identity/revision disagrees with snapshot")
        if event_id in snapshot.producer_settlements:
            raise ValueError("compute reservation conflicts with producer event")
        dispatch = record.provider_dispatch
        _require_compute_scope_binding(dispatch)
        policy = dispatch.physical_attempt_policy if dispatch is not None else None
        binding = dispatch.operation_binding if dispatch is not None else None
        if binding is not None:
            operation = (record.key, binding.operation_id)
            scope_id = policy.scope_id if policy is not None else None
            if operation in operation_scopes and operation_scopes[operation] != scope_id:
                raise ValueError("physical_attempt_operation_scope_conflict")
            operation_scopes[operation] = scope_id
        if policy is not None:
            scope = physical_scopes.get(policy.scope_id)
            if scope is not None and (scope[0] != record.key or scope[1] != policy):
                raise ValueError("physical_attempt_scope_conflict")
            count = 1 if scope is None else scope[2] + 1
            if count > policy.max_attempts:
                raise ValueError("physical_attempt_scope_exceeded")
            physical_scopes[policy.scope_id] = (record.key, policy, count)
        receipt = snapshot.spend_receipts.get(event_id)
        if record.status in {"reserved", "unknown"}:
            if receipt is not None:
                raise ValueError("pending compute reservation already has spend receipt")
            identified_reserved[record.key] = (
                identified_reserved.get(record.key, Decimal(0)) + record.reserved_amount
            )
        elif (
            receipt is None
            or receipt.key != record.key
            or receipt.amount != record.actual_amount
            or receipt.payload_digest != record.settlement_digest
        ):
            raise ValueError("settled compute reservation requires exact spend receipt")
    request_modes: dict[tuple[str, str], bool] = {}
    for attempt_id, attempt in (snapshot.physical_attempts or {}).items():
        if (
            attempt.attempt_id != attempt_id
            or attempt.revision > snapshot.revision
            or attempt_id in snapshot.compute_reservations
            or attempt_id in snapshot.spend_receipts
            or attempt_id in snapshot.producer_settlements
        ):
            raise ValueError("physical_attempt_identity_or_revision_invalid")
        request_identity = (attempt.policy.scope_id, attempt.logical_request_id)
        if request_identity in request_modes and (
            not attempt.retryable or request_modes[request_identity] != attempt.retryable
        ):
            raise ValueError("physical_attempt_retry_authority_conflict")
        request_modes[request_identity] = attempt.retryable
        scope = physical_scopes.get(attempt.policy.scope_id)
        if scope is not None and scope[1] != attempt.policy:
            raise ValueError("physical_attempt_scope_conflict")
        count = 1 if scope is None else scope[2] + 1
        if count > attempt.policy.max_attempts:
            raise ValueError("physical_attempt_scope_exceeded")
        physical_scopes[attempt.policy.scope_id] = (
            "" if scope is None else scope[0],
            attempt.policy,
            count,
        )
    for scope_id, opened_policy in (snapshot.physical_scope_policies or {}).items():
        if scope_id != opened_policy.scope_id:
            raise ValueError("physical_scope_policy_identity_mismatch")
        used_scope = physical_scopes.get(scope_id)
        if used_scope is not None and used_scope[1] != opened_policy:
            raise ValueError("physical_attempt_scope_conflict")
    for key, amount in identified_reserved.items():
        if snapshot.state.reserved.get(key, Decimal(0)) < amount:
            raise ValueError("identified reservations exceed aggregate reserved amount")
    invocation_usage: dict[str, tuple[int, int]] = {}
    backtest_invocation_usage: dict[str, int] = {}
    for run_id, profile in snapshot.invocation_profiles.items():
        if type(profile) not in {
            BudgetLedgerInvocationProfile,
            BudgetLedgerBacktestInvocationProfileV2,
        }:
            raise ValueError("invocation_quota_profile_type_invalid")
        if run_id != profile.run_binding.run_id:
            raise ValueError("invocation_quota_run_binding_mismatch")
        if run_id in snapshot.invocation_unconfigured_runs:
            raise ValueError("invocation_quota_mode_conflict")
    for run_id, binding in snapshot.invocation_unconfigured_runs.items():
        if run_id != binding.run_id:
            raise ValueError("invocation_quota_run_binding_mismatch")
    for operation_id, record in snapshot.invocation_reservations.items():
        profile = snapshot.invocation_profiles.get(record.run_id)
        if (
            operation_id != record.operation_id
            or record.revision > snapshot.revision
            or profile is None
            or record.profile_digest != profile.profile_digest
        ):
            raise ValueError("invocation_reservation_identity_mismatch")
        if type(record) is BudgetLedgerBacktestInvocationReservationV2:
            if (
                type(profile) is not BudgetLedgerBacktestInvocationProfileV2
                or record.work_unit != profile.work_unit
            ):
                raise ValueError("backtest_invocation_reservation_profile_mismatch")
            consumed = backtest_invocation_usage.get(record.run_id, 0) + record.units
            if consumed > profile.total_units:
                raise ValueError("backtest_invocation_quota_exceeded")
            backtest_invocation_usage[record.run_id] = consumed
            continue
        if (
            type(record) is not BudgetLedgerInvocationReservation
            or type(profile) is not BudgetLedgerInvocationProfile
        ):
            raise ValueError("invocation_reservation_profile_type_mismatch")
        standard, protected = invocation_usage.get(record.run_id, (0, 0))
        if record.purpose == "standard":
            standard += record.units
        else:
            protected += record.units
        if standard > profile.total_units - profile.protected_units:
            raise ValueError("invocation_quota_standard_exceeded")
        if protected > profile.protected_units:
            raise ValueError("invocation_quota_protected_exceeded")
        invocation_usage[record.run_id] = (standard, protected)
    for window_id, window in snapshot.reentry_budget_windows.items():
        if (
            window_id != window.window_id
            or window.ledger_id != snapshot.ledger_id
            or window.revision > snapshot.revision
            or window.baseline_revision >= window.revision
        ):
            raise ValueError("reentry_budget_window_identity_mismatch")
        total, digest = _reentry_prefix(
            snapshot, window.scope.run_binding, cutoff=window.baseline_revision
        )
        if total != window.baseline_total_usd or digest != window.baseline_prefix_digest:
            raise ValueError("reentry_budget_window_prefix_mismatch")
    _validate_producer_settlement_origin_graph(snapshot.producer_settlements)
    for key, amount in amounts.items():
        if snapshot.state.spent.get(key, Decimal("0")) < amount:
            raise ValueError("budget settlement receipts exceed the recorded spend")
    for provider, amount in provider_amounts.items():
        if snapshot.state.provider_spent.get(provider, Decimal("0")) < amount:
            raise ValueError("budget settlement receipts exceed the recorded provider spend")
    return snapshot


@dataclass(frozen=True)
class BudgetLedgerMutationResult:
    """Result of a ledger mutation."""

    state: BudgetState
    revision: int
    applied_amount: Decimal = Decimal("0")
    reserved: bool | None = None


class BudgetLedger(Protocol):
    """Protocol for distributed-safe budget ledgers."""

    @property
    def settlement_owner_identity(self) -> tuple[str, str, str]: ...

    def load(self) -> BudgetState: ...
    def load_for_admission(self, budget_key: str) -> tuple[BudgetState, Decimal | None]: ...
    def load_existing(
        self,
        expected_owner_identity: tuple[str, str, str],
        *,
        expected_resource_identity: _BudgetResourceIdentity | None = None,
        expected_snapshot_anchor: _BudgetSnapshotAnchor | None = None,
    ) -> BudgetState: ...
    def continuation_binding(
        self,
    ) -> tuple[tuple[str, str, str], _BudgetResourceIdentity, _BudgetSnapshotAnchor]: ...
    def snapshot(self) -> BudgetLedgerSnapshot: ...
    def load_or_bootstrap(self, initial_state: BudgetState) -> BudgetState: ...
    def record_spend(
        self,
        key: str,
        amount: Decimal,
        *,
        provider: str | None = None,
    ) -> BudgetLedgerMutationResult: ...
    def reserve(self, key: str, amount: Decimal) -> BudgetLedgerMutationResult: ...
    def release(self, key: str, amount: Decimal) -> BudgetLedgerMutationResult: ...
    def commit_reservation(
        self,
        key: str,
        amount: Decimal,
        *,
        provider: str | None = None,
    ) -> BudgetLedgerMutationResult: ...
    def settle_spend(
        self,
        event_id: str,
        key: str,
        amount: Decimal,
        *,
        payload_digest: str,
        provider: str | None = None,
    ) -> BudgetLedgerSpendReceipt: ...
    def resolve_spend(self, event_id: str) -> BudgetLedgerSpendReceipt | None: ...

    def reserve_compute(
        self, event_id: str, request_digest: str, key: str, amount: Decimal
    ) -> BudgetLedgerComputeReservation: ...

    def reserve_compute_once(
        self,
        event_id: str,
        request_digest: str,
        key: str,
        amount: Decimal,
        *,
        provider_dispatch: BudgetLedgerComputeProviderDispatch | None = None,
        request_limit_usd: Decimal | None = None,
    ) -> tuple[BudgetLedgerComputeReservation, bool]: ...

    def settle_compute(
        self,
        event_id: str,
        request_digest: str,
        settlement_digest: str,
        amount: Decimal,
        *,
        selected_receipt_ref: SelectedArtifactRef | None = None,
        reconciled_control_job_attempt: int | None = None,
    ) -> BudgetLedgerComputeReservation: ...

    def bind_provider_observation(
        self,
        event_id: str,
        request_digest: str,
        selected_observation_ref: SelectedArtifactRef,
    ) -> BudgetLedgerComputeReservation: ...

    def mark_compute_unknown(
        self, event_id: str, request_digest: str
    ) -> BudgetLedgerComputeReservation: ...

    def resolve_compute(self, event_id: str) -> BudgetLedgerComputeReservation | None: ...
    def open_physical_scope(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptPolicy: ...
    def get_physical_scope(self, scope_id: str) -> BudgetLedgerPhysicalAttemptPolicy | None: ...
    def reserve_physical_attempt_once(
        self,
        attempt_id: str,
        request_digest: str,
        *,
        policy: BudgetLedgerPhysicalAttemptPolicy,
        logical_request_id: str,
        retryable: bool = False,
        purpose: Literal["data", "health"] | None = None,
        operation_binding_digest: str | None = None,
    ) -> tuple[BudgetLedgerPhysicalAttempt, bool]: ...
    def configure_invocation_profile(
        self, profile: BudgetLedgerInvocationProfile
    ) -> BudgetLedgerInvocationProfile: ...
    def select_unconfigured_invocations(self, binding: BudgetLedgerProducerRunBinding) -> None: ...
    def reserve_invocation(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerInvocationProfile,
        purpose: Literal["standard", "diagnostic", "counterevidence"],
    ) -> tuple[BudgetLedgerInvocationReservation, bool]: ...
    def finish_invocation(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerInvocationProfile,
        outcome: Literal["completed", "failed", "unknown"],
    ) -> BudgetLedgerInvocationReservation: ...
    def resolve_invocation(
        self, operation_id: str, *, profile: BudgetLedgerInvocationProfile
    ) -> BudgetLedgerInvocationReservation | None: ...
    def configure_backtest_invocation_profile(
        self, profile: BudgetLedgerBacktestInvocationProfileV2
    ) -> BudgetLedgerBacktestInvocationProfileV2: ...
    def reserve_backtest_invocation(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerBacktestInvocationProfileV2,
    ) -> tuple[BudgetLedgerBacktestInvocationReservationV2, bool]: ...
    def finish_backtest_invocation(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerBacktestInvocationProfileV2,
        outcome: Literal["completed", "failed", "unknown"],
    ) -> BudgetLedgerBacktestInvocationReservationV2: ...
    def resolve_backtest_invocation(
        self, operation_id: str, *, profile: BudgetLedgerBacktestInvocationProfileV2
    ) -> BudgetLedgerBacktestInvocationReservationV2 | None: ...
    def open_reentry_budget_window(
        self,
        scope: BudgetLedgerReentryBudgetScope,
        *,
        fresh_limit_usd: Decimal,
        global_limit_usd: Decimal,
    ) -> BudgetLedgerReentryBudgetWindow: ...
    def resolve_reentry_budget_window(
        self, scope: BudgetLedgerReentryBudgetScope
    ) -> BudgetLedgerReentryBudgetWindow | None: ...
    def begin_producer_event(
        self,
        event_id: str,
        request_digest: str,
        key: str,
        model: str,
        provider: str,
        *,
        run_binding: BudgetLedgerProducerRunBinding | None = None,
        control_job_attempt: int | None = None,
        pre_admission_attempt_id: str | None = None,
        operation_binding: dict[str, Any] | None = None,
        binding_digest: str | None = None,
    ) -> BudgetLedgerProducerRecord: ...
    def settle_producer_event(
        self,
        event_id: str,
        request_digest: str,
        payload_digest: str,
        key: str,
        model: str,
        provider: str,
        amount: Decimal | None,
        cost_origin: Literal["reported", "estimated", "reuse", "unknown"],
        origin_event_id: str | None = None,
        run_binding: BudgetLedgerProducerRunBinding | None = None,
        control_job_attempt: int | None = None,
        pre_admission_attempt_id: str | None = None,
        cache_reuse_session: CacheSettlementSession | None = None,
        cache_reuse_response: object | None = None,
        operation_binding: dict[str, Any] | None = None,
        binding_digest: str | None = None,
    ) -> BudgetLedgerProducerRecord: ...
    def resolve_producer_event(self, event_id: str) -> BudgetLedgerProducerRecord | None: ...
    def list_producer_events_for_run(
        self, run_binding: BudgetLedgerProducerRunBinding
    ) -> tuple[BudgetLedgerProducerRecord, ...]: ...


def _fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _snapshot_anchor(snapshot: BudgetLedgerSnapshot) -> _BudgetSnapshotAnchor:
    return snapshot.revision, content_hash(
        to_canonical_bytes(snapshot, CanonSpec(forbid_floats=False))
    )


def _legacy_snapshot_anchor_v16(snapshot: BudgetLedgerSnapshot) -> _BudgetSnapshotAnchor:
    """Reproduce the predecessor owner's exact normalized 1.6 anchor."""
    projection = snapshot.model_dump(
        mode="python",
        by_alias=True,
        exclude_none=True,
        exclude={
            "invocation_profiles",
            "invocation_unconfigured_runs",
            "invocation_reservations",
            "reentry_budget_windows",
        },
    )
    projection["schema_version"] = "1.6"
    return snapshot.revision, content_hash(
        to_canonical_bytes(projection, CanonSpec(forbid_floats=False))
    )


def _legacy_snapshot_anchor_v17(snapshot: BudgetLedgerSnapshot) -> _BudgetSnapshotAnchor:
    """Reproduce the actual previous owner's normalized 1.7 anchor."""
    projection = snapshot.model_dump(
        mode="python", by_alias=True, exclude_none=True, exclude={"reentry_budget_windows"}
    )
    projection["schema_version"] = "1.7"
    return snapshot.revision, content_hash(
        to_canonical_bytes(projection, CanonSpec(forbid_floats=False))
    )


def _normalize_public_event_id(event_id: str, *, allow_engine_event: bool = False) -> str:
    """Normalize one typed public event identity before checking or using it."""
    if not isinstance(event_id, str):
        raise TypeError("budget_ledger_event_id_invalid")
    normalized = str.__str__(event_id)
    if not allow_engine_event and str.startswith(normalized, _ENGINE_EVENT_PREFIX):
        raise ValueError("budget_ledger_engine_event_reserved")
    return normalized


def _require_invocation_digest(value: str, error_code: str) -> None:
    """Require the stable lower-case SHA-256 identity used by invocation records."""
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError(error_code)


_LIVE_PROBE_PERMISSION_KIND = "scientist.gateway.live_probe_grant.v1"
_LIVE_PROBE_CONNECTION_KIND = "scientist.gateway.chat_probe"
_LIVE_PROBE_SEMANTIC_KINDS = frozenset(
    {
        "scientist.gateway.schema_probe",
        "scientist.gateway.tool_probe",
        "scientist.gateway.framing_probe",
    }
)


def _live_probe_reservation_scope(
    binding: LLMProducerOperationBinding | None,
) -> tuple[str, str, str, str, str, str] | None:
    """Return grant, stage, spend key, profile ID, fingerprint, and operation kind."""
    if binding is None or binding.permission_ref.kind != _LIVE_PROBE_PERMISSION_KIND:
        return None
    operation_kind = binding.operation_ref.kind
    if operation_kind == _LIVE_PROBE_CONNECTION_KIND:
        stage = "connection"
    elif operation_kind in _LIVE_PROBE_SEMANTIC_KINDS:
        stage = "semantic"
    else:
        raise ValueError("compute_live_probe_operation_not_admitted")
    return (
        str(binding.permission_ref.artifact_id),
        stage,
        binding.spend_identity,
        binding.profile_id,
        binding.profile_fingerprint,
        operation_kind,
    )


def _physical_scope_policy(
    snapshot: BudgetLedgerSnapshot, scope_id: str
) -> BudgetLedgerPhysicalAttemptPolicy | None:
    """Resolve an opened scope or one established by a legacy physical attempt."""
    selected = (snapshot.physical_scope_policies or {}).get(scope_id)
    policies = (
        record.provider_dispatch.physical_attempt_policy
        for record in snapshot.compute_reservations.values()
        if record.provider_dispatch is not None
        and record.provider_dispatch.physical_attempt_policy is not None
    )
    for candidate in chain(
        policies, (row.policy for row in (snapshot.physical_attempts or {}).values())
    ):
        if candidate.scope_id != scope_id:
            continue
        if selected is not None and selected != candidate:
            raise ValueError("physical_attempt_scope_conflict")
        selected = candidate
    return selected


def _physical_attempt_count(
    snapshot: BudgetLedgerSnapshot, policy: BudgetLedgerPhysicalAttemptPolicy
) -> int:
    """Count both monetary and non-monetary admissions in one selected scope."""
    selected = (snapshot.physical_scope_policies or {}).get(policy.scope_id)
    if selected is not None and selected != policy:
        raise ValueError("physical_attempt_scope_conflict")
    count = 0
    for record in snapshot.compute_reservations.values():
        dispatch = record.provider_dispatch
        previous = dispatch.physical_attempt_policy if dispatch is not None else None
        if previous is not None and previous.scope_id == policy.scope_id:
            if previous != policy:
                raise ValueError("physical_attempt_scope_conflict")
            count += 1
    for attempt in (snapshot.physical_attempts or {}).values():
        if attempt.policy.scope_id == policy.scope_id:
            if attempt.policy != policy:
                raise ValueError("physical_attempt_scope_conflict")
            count += 1
    return count


def _require_physical_attempt_available(
    snapshot: BudgetLedgerSnapshot, policy: BudgetLedgerPhysicalAttemptPolicy
) -> None:
    if datetime.now(UTC) >= policy.deadline_utc:
        raise ValueError("physical_attempt_deadline_expired")
    if _physical_attempt_count(snapshot, policy) >= policy.max_attempts:
        raise ValueError("physical_attempt_limit_exhausted")


def _enforce_physical_attempt_scope(
    snapshot: BudgetLedgerSnapshot,
    *,
    key: str,
    provider_dispatch: BudgetLedgerComputeProviderDispatch | None,
) -> None:
    """Count durable physical admissions under the same lock as their cost reserve."""
    _require_compute_scope_binding(provider_dispatch)
    if provider_dispatch is None:
        return
    policy = provider_dispatch.physical_attempt_policy
    binding = provider_dispatch.operation_binding
    for prior in snapshot.compute_reservations.values():
        previous = prior.provider_dispatch
        if previous is None:
            continue
        previous_policy = previous.physical_attempt_policy
        previous_binding = previous.operation_binding
        if (
            binding is not None
            and previous_binding is not None
            and prior.key == key
            and previous_binding.operation_id == binding.operation_id
            and (policy is None) != (previous_policy is None)
        ):
            # An earlier unmetered admission cannot be retroactively made part
            # of a bounded logical operation, and the reverse is a downgrade.
            raise ValueError("physical_attempt_scope_mode_conflict")
        if policy is None or previous_policy is None:
            continue
        if previous_policy.scope_id == policy.scope_id:
            if prior.key != key or previous_policy != policy:
                raise ValueError("physical_attempt_scope_conflict")
        elif (
            binding is not None
            and previous_binding is not None
            and prior.key == key
            and previous_binding.operation_id == binding.operation_id
        ):
            raise ValueError("physical_attempt_scope_conflict")
    if policy is None:
        return
    _require_physical_attempt_available(snapshot, policy)


def _enforce_live_probe_reservation_scope(
    snapshot: BudgetLedgerSnapshot,
    *,
    key: str,
    provider_dispatch: BudgetLedgerComputeProviderDispatch | None,
) -> None:
    """Apply one grant's physical-call limits while the ledger writer lock is held."""
    binding = provider_dispatch.operation_binding if provider_dispatch is not None else None
    scope = _live_probe_reservation_scope(binding)
    grant_id = scope[0] if scope is not None else None
    stage = scope[1] if scope is not None else None

    same_grant: list[BudgetLedgerComputeReservation] = []
    scoped_account: list[BudgetLedgerComputeReservation] = []
    for prior in snapshot.compute_reservations.values():
        prior_binding = (
            prior.provider_dispatch.operation_binding
            if prior.provider_dispatch is not None
            else None
        )
        prior_is_live_probe = (
            prior_binding is not None
            and prior_binding.permission_ref.kind == _LIVE_PROBE_PERMISSION_KIND
        )
        prior_grant_id = (
            str(prior_binding.permission_ref.artifact_id) if prior_is_live_probe else None
        )
        if prior.key == key:
            if scope is None:
                if prior_is_live_probe:
                    raise ValueError("compute_live_probe_account_not_exclusive")
                continue
            if not prior_is_live_probe or prior_grant_id != grant_id:
                raise ValueError("compute_live_probe_account_not_exclusive")
            prior_scope = _live_probe_reservation_scope(prior_binding)
            assert prior_scope is not None
            if prior_scope[1] != stage:
                raise ValueError("compute_live_probe_grant_stage_conflict")
            if prior_scope[2] != key or prior.key != prior_scope[2]:
                raise ValueError("compute_live_probe_spend_identity_conflict")
            scoped_account.append(prior)
        elif scope is not None and prior_is_live_probe and prior_grant_id == grant_id:
            prior_scope = _live_probe_reservation_scope(prior_binding)
            assert prior_scope is not None
            if prior_scope[1] != stage:
                raise ValueError("compute_live_probe_grant_stage_conflict")
            if prior_scope[2] != key or prior.key != key:
                raise ValueError("compute_live_probe_spend_identity_conflict")

        if scope is not None and prior_is_live_probe and prior_grant_id == grant_id:
            same_grant.append(prior)

    if scope is None:
        return

    # Non-compute settlement and receipt routes cannot share a stage account.
    if any(record.key == key for record in snapshot.producer_settlements.values()):
        raise ValueError("compute_live_probe_account_not_exclusive")
    account_receipts = [
        receipt for receipt in snapshot.spend_receipts.values() if receipt.key == key
    ]
    if any(
        receipt.event_id not in snapshot.compute_reservations
        or snapshot.compute_reservations[receipt.event_id].key != key
        or snapshot.compute_reservations[receipt.event_id].status != "settled"
        or snapshot.compute_reservations[receipt.event_id].actual_amount != receipt.amount
        for receipt in account_receipts
    ):
        raise ValueError("compute_live_probe_account_not_exclusive")

    # Reconcile aggregate account state, including mutations without a scoped record.
    expected_reserved = sum(
        (
            prior.reserved_amount
            for prior in scoped_account
            if prior.status in {"reserved", "unknown"}
        ),
        Decimal(0),
    )
    expected_spent = sum(
        (
            prior.actual_amount
            for prior in scoped_account
            if prior.status == "settled" and prior.actual_amount is not None
        ),
        Decimal(0),
    )
    if (
        snapshot.state.reserved.get(key, Decimal(0)) != expected_reserved
        or snapshot.state.spent.get(key, Decimal(0)) != expected_spent
    ):
        raise ValueError("compute_live_probe_account_not_exclusive")

    if stage == "connection":
        if any(
            prior.provider_dispatch is not None
            and prior.provider_dispatch.operation_binding is not None
            and prior.provider_dispatch.operation_binding.profile_id == scope[3]
            and prior.provider_dispatch.operation_binding.profile_fingerprint == scope[4]
            for prior in same_grant
        ):
            raise ValueError("compute_live_probe_profile_repeated")
        if len(same_grant) >= 2:
            raise ValueError("compute_live_probe_attempt_limit_exhausted")
        return

    if any(
        prior.provider_dispatch is not None
        and prior.provider_dispatch.operation_binding is not None
        and prior.provider_dispatch.operation_binding.profile_id == scope[3]
        and prior.provider_dispatch.operation_binding.profile_fingerprint == scope[4]
        and prior.provider_dispatch.operation_binding.operation_ref.kind == scope[5]
        for prior in same_grant
    ):
        raise ValueError("compute_live_probe_semantic_attempt_repeated")


class FileBudgetLedger:
    """Atomic JSON budget ledger shared across threads/processes."""

    def __init__(
        self,
        path: Path,
        *,
        ledger_id: str | None = None,
        host_id: str | None = None,
        writer_id: str | None = None,
        mutation_history_limit: int = 32,
    ) -> None:
        if ledger_id is not None and (not isinstance(ledger_id, str) or not ledger_id.strip()):
            raise ValueError("budget_ledger_identity_invalid")
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self._path.with_suffix(self._path.suffix + ".lock")
        self._thread_lock = threading.Lock()
        self._producer_admission: ContextVar[
            Callable[[BudgetLedgerProducerRecord], bool] | None
        ] = ContextVar(f"budget_ledger_producer_admission_{id(self)}", default=None)
        self._expected_ledger_id = ledger_id
        self._require_existing = False
        self._expected_resource_identity: _BudgetResourceIdentity | None = None
        self._strict_snapshot_anchor: _BudgetSnapshotAnchor | None = None
        self._pending_owned_snapshot: BudgetLedgerSnapshot | None = None
        self._pending_owned_identity: tuple[str, str] | None = None
        self._locked_event_outcome: _LockedEventOutcome | None = None
        self.__engine_settlement_capability = object()
        self._ledger_id = ledger_id if ledger_id is not None else _default_ledger_id(self._path)
        resolved_host_id = str(
            host_id or os.getenv("POLISYOS_LEDGER_HOST_ID") or socket.gethostname()
        )
        self._host_id = resolved_host_id.strip() or "localhost"
        resolved_writer_id = str(writer_id or f"{self._host_id}:{os.getpid()}:{self._path.name}")
        self._writer = BudgetLedgerWriter(
            host_id=self._host_id,
            writer_id=resolved_writer_id.strip() or f"{self._host_id}:{os.getpid()}",
            pid=os.getpid(),
        )
        self._mutation_history_limit = max(int(mutation_history_limit), 1)

    def load(self) -> BudgetState:
        with self._thread_lock, self._file_lock(exclusive=True):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError(
                    "budget ledger requires explicit load_or_bootstrap before use"
                )
            self._confirm_snapshot_durability("ledger-snapshot", snapshot)
            return snapshot.state

    def load_for_admission(self, budget_key: str) -> tuple[BudgetState, Decimal | None]:
        """Reconcile the selected budget and evaluate its remaining amount under the lock."""
        with self._thread_lock, self._file_lock(exclusive=True):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires an existing snapshot")
            self._confirm_snapshot_durability("ledger-snapshot", snapshot)
            return snapshot.state, snapshot.state.remaining(budget_key)

    def open_physical_scope(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptPolicy:
        """Durably select one immutable physical-attempt policy before any send.

        Reopening an identical policy is idempotent. An existing deadline, cap,
        or binding cannot be changed, including for scopes established by older
        attempt records. Opening consumes neither a physical attempt nor money.

        Args:
            policy: Exact owner-selected scope, deadline, cap and binding.

        Returns:
            The policy durably selected for the scope.
        """
        if type(policy) is not BudgetLedgerPhysicalAttemptPolicy:
            raise TypeError("physical_attempt_policy_untyped")
        try:
            selected = BudgetLedgerPhysicalAttemptPolicy.model_validate(
                policy.model_dump(mode="python"), strict=True
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("physical_attempt_policy_invalid") from exc
        event_id = f"physical-scope:{selected.scope_id}"
        digest = hashlib.sha256(selected.model_dump_json().encode("utf-8")).hexdigest()
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            existing = _physical_scope_policy(snapshot, selected.scope_id)
            if existing is not None and existing != selected:
                raise ValueError("physical_attempt_scope_conflict")
            if selected.scope_id in (snapshot.physical_scope_policies or {}):
                self._confirm_snapshot_durability(event_id, snapshot, payload_digest=digest)
                return selected
            revision = snapshot.revision + 1
            policies = dict(snapshot.physical_scope_policies or {})
            policies[selected.scope_id] = selected
            try:
                written = self._persist_snapshot(
                    self._build_snapshot(
                        prior_snapshot=snapshot,
                        state=snapshot.state,
                        revision=revision,
                        recent_mutations=[
                            *snapshot.recent_mutations,
                            self._build_mutation(
                                revision=revision,
                                operation="open_physical_scope",
                                key=selected.scope_id,
                            ),
                        ],
                        spend_receipts=snapshot.spend_receipts,
                        producer_settlements=snapshot.producer_settlements,
                        compute_reservations=snapshot.compute_reservations,
                        physical_scope_policies=policies,
                    )
                )
            except OSError as exc:
                raise BudgetLedgerSettlementOutcomeUnknownError(event_id, digest) from exc
            assert written.physical_scope_policies is not None
            return written.physical_scope_policies[selected.scope_id]

    def get_physical_scope(self, scope_id: str) -> BudgetLedgerPhysicalAttemptPolicy | None:
        """Read the durable policy, including one implied by legacy attempts.

        Args:
            scope_id: Stable identity of the selected logical operation.

        Returns:
            The exact selected policy, or None if the scope was never opened.
        """
        _validate_physical_scope_id(scope_id)
        event_id = f"physical-scope:{scope_id}"
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, "readback")),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            selected = _physical_scope_policy(snapshot, scope_id)
            self._confirm_snapshot_durability(event_id, snapshot)
            return selected

    def reserve_physical_attempt_once(
        self,
        attempt_id: str,
        request_digest: str,
        *,
        policy: BudgetLedgerPhysicalAttemptPolicy,
        logical_request_id: str,
        retryable: bool = False,
        purpose: Literal["data", "health"] | None = None,
        operation_binding_digest: str | None = None,
    ) -> tuple[BudgetLedgerPhysicalAttempt, bool]:
        """Reserve one non-monetary send under a durable shared attempt ceiling.

        The creator alone receives a permit. Reopening the same attempt after a
        crash never grants another send. The consumed slot remains recorded
        when the outcome is unknown. It is independent of monetary reserves.

        Args:
            attempt_id: Unique identity for this prospective physical send.
            request_digest: SHA-256 digest of the exact request and scope.
            policy: Immutable owner-selected ceiling and deadline.
            logical_request_id: Stable SHA-256 identity for this logical request.
            retryable: Whether the selected request may be sent again.
            purpose: Select data or health when the scope has a bound configuration.
            operation_binding_digest: Actual configuration digest for a data request.

        Returns:
            The persisted record and whether this call created it.

        Raises:
            ValueError: If the scope, request, deadline or ceiling is invalid.
            FileNotFoundError: If the ledger has not been explicitly bootstrapped.
        """
        if type(policy) is not BudgetLedgerPhysicalAttemptPolicy:
            raise TypeError("physical_attempt_policy_untyped")
        attempt_id = _normalize_public_event_id(attempt_id)
        candidate = BudgetLedgerPhysicalAttempt(
            attempt_id=attempt_id,
            request_digest=request_digest,
            logical_request_id=logical_request_id,
            policy=policy,
            retryable=retryable,
            purpose=purpose,
            operation_binding_digest=operation_binding_digest,
            revision=1,
        )
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(attempt_id, request_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            existing = (snapshot.physical_attempts or {}).get(attempt_id)
            if existing is not None:
                if (
                    existing.request_digest != request_digest
                    or existing.logical_request_id != logical_request_id
                    or existing.policy != policy
                    or existing.retryable != retryable
                    or existing.purpose != purpose
                    or existing.operation_binding_digest != operation_binding_digest
                ):
                    raise ValueError("physical_attempt_identity_conflict")
                self._confirm_snapshot_durability(attempt_id, snapshot)
                return existing, False
            if (
                attempt_id in snapshot.compute_reservations
                or attempt_id in snapshot.spend_receipts
                or attempt_id in snapshot.producer_settlements
            ):
                raise ValueError("physical_attempt_identity_conflict")
            _require_physical_attempt_available(snapshot, policy)
            for prior in (snapshot.physical_attempts or {}).values():
                if (
                    prior.policy.scope_id == policy.scope_id
                    and prior.logical_request_id == logical_request_id
                ):
                    if prior.retryable != retryable:
                        raise ValueError("physical_attempt_retry_authority_conflict")
                    if not retryable:
                        raise ValueError("physical_attempt_request_outcome_not_reconciled")
            revision = snapshot.revision + 1
            records = dict(snapshot.physical_attempts or {})
            records[attempt_id] = candidate.model_copy(update={"revision": revision})
            try:
                written = self._persist_snapshot(
                    self._build_snapshot(
                        prior_snapshot=snapshot,
                        state=snapshot.state,
                        revision=revision,
                        recent_mutations=[
                            *snapshot.recent_mutations,
                            self._build_mutation(
                                revision=revision,
                                operation="admit_physical_attempt",
                                key=policy.scope_id,
                            ),
                        ],
                        spend_receipts=snapshot.spend_receipts,
                        producer_settlements=snapshot.producer_settlements,
                        compute_reservations=snapshot.compute_reservations,
                        physical_attempts=records,
                    )
                )
            except OSError as exc:
                raise BudgetLedgerSettlementOutcomeUnknownError(attempt_id, request_digest) from exc
            assert written.physical_attempts is not None
            return written.physical_attempts[attempt_id], True

    def physical_attempt_authorizer(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptAuthorizer:
        """Bind a policy to an async pre-send callback for a separate connector.

        The caller still owns request identification and repeat authority. A
        cancelled wait leaves any published admission consumed until reconciled.

        Args:
            policy: Immutable shared policy selected by the operation owner.

        Returns:
            An asynchronous callback accepting attempt ID, digest, retryability,
            logical request identity and the actual selected configuration digest.
        """
        return self._physical_attempt_authorizer(policy, purpose="data")

    def physical_health_attempt_authorizer(
        self, policy: BudgetLedgerPhysicalAttemptPolicy
    ) -> BudgetLedgerPhysicalAttemptAuthorizer:
        """Create a separate health-only admission against the same attempt scope.

        Args:
            policy: Immutable shared policy selected by the operation owner.

        Returns:
            An asynchronous callback requiring no data-configuration digest.
        """
        return self._physical_attempt_authorizer(policy, purpose="health")

    def _physical_attempt_authorizer(
        self,
        policy: BudgetLedgerPhysicalAttemptPolicy,
        *,
        purpose: Literal["data", "health"],
    ) -> BudgetLedgerPhysicalAttemptAuthorizer:
        if type(policy) is not BudgetLedgerPhysicalAttemptPolicy:
            raise TypeError("physical_attempt_policy_untyped")

        async def authorize(
            attempt_id: str,
            request_digest: str,
            retryable: bool,
            logical_request_id: str,
            operation_binding_digest: str | None = None,
        ) -> None:
            _, created = await asyncio.to_thread(
                self.reserve_physical_attempt_once,
                attempt_id,
                request_digest,
                policy=policy,
                retryable=retryable,
                logical_request_id=logical_request_id,
                purpose=purpose if policy.scope_binding_sha256 is not None else None,
                operation_binding_digest=operation_binding_digest,
            )
            if not created:
                raise ValueError("physical_attempt_already_admitted")

        return authorize

    def load_existing(
        self,
        expected_owner_identity: tuple[str, str, str],
        *,
        expected_resource_identity: _BudgetResourceIdentity | None = None,
        expected_snapshot_anchor: _BudgetSnapshotAnchor | None = None,
    ) -> BudgetState:
        """Bind a continuing owner to an existing, confirmed ledger without bootstrap.

        The supplied identity must come from the original admitted execution.
        Once continuation is requested, this instance never bootstraps a
        missing ledger or adopts an ID-less snapshot.
        """
        if (
            type(expected_owner_identity) is not tuple
            or len(expected_owner_identity) != 3
            or any(
                not isinstance(value, str) or not value.strip() for value in expected_owner_identity
            )
            or expected_owner_identity[1:] != (_CANONICAL_LEDGER_CONTRACT, _COORDINATION_MODE)
        ):
            raise ValueError("budget_ledger_identity_invalid")
        if (expected_resource_identity is None) != (expected_snapshot_anchor is None):
            raise ValueError("budget_ledger_continuation_binding_incomplete")
        if expected_resource_identity is not None and (
            type(expected_resource_identity) is not tuple
            or len(expected_resource_identity) != 5
            or any(type(expected_resource_identity[index]) is not int for index in (0, 1, 3, 4))
            or not isinstance(expected_resource_identity[2], str)
            or not expected_resource_identity[2]
        ):
            raise ValueError("budget_ledger_resource_identity_invalid")
        if expected_snapshot_anchor is not None and (
            type(expected_snapshot_anchor) is not tuple
            or len(expected_snapshot_anchor) != 2
            or type(expected_snapshot_anchor[0]) is not int
            or expected_snapshot_anchor[0] < 0
            or not isinstance(expected_snapshot_anchor[1], str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_snapshot_anchor[1]) is None
        ):
            raise ValueError("budget_ledger_snapshot_anchor_invalid")
        expected_id = expected_owner_identity[0]
        with (
            self._thread_lock,
            self._file_lock(
                exclusive=True, require_concrete=expected_resource_identity is not None
            ) as lock_fd,
        ):
            self._require_existing = True
            if self._expected_ledger_id is not None and self._expected_ledger_id != expected_id:
                raise ValueError("budget_ledger_identity_mismatch")
            self._expected_ledger_id = expected_id
            if expected_resource_identity is not None:
                if (
                    self._expected_resource_identity is not None
                    and self._expected_resource_identity != expected_resource_identity
                ):
                    raise ValueError("budget_ledger_resource_identity_mismatch")
                self._expected_resource_identity = expected_resource_identity
                if self._resource_identity(lock_fd) != expected_resource_identity:
                    raise ValueError("budget_ledger_resource_identity_mismatch")
                if (
                    self._strict_snapshot_anchor is not None
                    and self._strict_snapshot_anchor != expected_snapshot_anchor
                ):
                    raise ValueError("budget_ledger_snapshot_anchor_mismatch")
                self._strict_snapshot_anchor = expected_snapshot_anchor
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger continuation requires an existing snapshot")
            if self._needs_contract_upgrade(snapshot):
                snapshot = self._persist_snapshot(self._normalize_snapshot(snapshot))
            else:
                self._confirm_snapshot_durability("ledger-snapshot", snapshot)
            return snapshot.state

    def continuation_binding(
        self,
    ) -> tuple[tuple[str, str, str], _BudgetResourceIdentity, _BudgetSnapshotAnchor]:
        """Read the confirmed local owner, actual lock resource, and snapshot together."""
        owner, resource, anchor, _snapshot = self._continuation_state()
        return owner, resource, anchor

    def _bind_live_producer_resource(
        self,
    ) -> tuple[tuple[str, str, str], _BudgetResourceIdentity]:
        """Pin a live producer to this existing owner and concrete lock resource."""
        with self._thread_lock, self._file_lock(exclusive=True, require_concrete=True) as lock_fd:
            snapshot = self._load_snapshot()
            if snapshot is None or snapshot.ledger_id is None:
                raise ValueError("budget_ledger_identity_not_established")
            owner = (snapshot.ledger_id, snapshot.canonical_contract, snapshot.coordination_mode)
            resource = self._resource_identity(lock_fd)
            if self._expected_ledger_id is not None and self._expected_ledger_id != owner[0]:
                raise ValueError("budget_ledger_identity_mismatch")
            if (
                self._expected_resource_identity is not None
                and self._expected_resource_identity != resource
            ):
                raise ValueError("budget_ledger_resource_identity_mismatch")
            self._confirm_snapshot_durability("ledger-snapshot", snapshot)
            self._expected_ledger_id = owner[0]
            self._expected_resource_identity = resource
            self._require_existing = True
            return owner, resource

    def _continuation_state(
        self, *, require_existing_lock: bool = False
    ) -> tuple[
        tuple[str, str, str], _BudgetResourceIdentity, _BudgetSnapshotAnchor, BudgetLedgerSnapshot
    ]:
        """Read one confirmed owner, physical resource, and detached normalized snapshot."""
        file_lock = (
            self._file_lock(exclusive=True, require_concrete=True, create_if_missing=False)
            if require_existing_lock
            else self._file_lock(exclusive=True, require_concrete=True)
        )
        with self._thread_lock, file_lock as lock_fd:
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires an existing snapshot")
            if snapshot.ledger_id is None:
                raise ValueError("budget_ledger_identity_not_established")
            self._confirm_snapshot_durability("ledger-snapshot", snapshot)
            normalized = self._normalize_snapshot(snapshot)
            return (
                (snapshot.ledger_id, snapshot.canonical_contract, snapshot.coordination_mode),
                self._resource_identity(lock_fd),
                _snapshot_anchor(normalized),
                normalized.model_copy(deep=True),
            )

    @property
    def settlement_owner_identity(self) -> tuple[str, str, str]:
        """Return the persisted owner/contract identity for producer cache isolation."""
        with self._thread_lock, self._file_lock(exclusive=True):
            snapshot = self._load_snapshot()
        if snapshot is None:
            raise FileNotFoundError("budget ledger requires explicit load_or_bootstrap before use")
        if snapshot.ledger_id is None:
            raise ValueError("durable settlement owner requires a persisted ledger identity")
        return snapshot.ledger_id, snapshot.canonical_contract, snapshot.coordination_mode

    def snapshot(self) -> BudgetLedgerSnapshot:
        with self._thread_lock, self._file_lock(exclusive=True):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError(
                    "budget ledger requires explicit load_or_bootstrap before use"
                )
            self._confirm_snapshot_durability("ledger-snapshot", snapshot)
            return self._normalize_snapshot(snapshot)

    def snapshot_with_raw_bytes(self) -> tuple[BudgetLedgerSnapshot, bytes]:
        """Read and reconcile a concrete snapshot and its bytes under the owner lock."""
        if self._path.is_symlink():
            raise ValueError("budget_ledger_path_is_symlink")
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, require_concrete=True, create_if_missing=False),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger snapshot is unavailable")
            raw = self._path.read_bytes()
            if decode_budget_ledger_snapshot(raw) != snapshot:
                raise ValueError("budget ledger bytes changed during snapshot")
            return snapshot, raw

    def load_or_bootstrap(self, initial_state: BudgetState) -> BudgetState:
        with self._thread_lock:
            with self._file_lock(exclusive=True):
                snapshot = self._load_snapshot()
                if snapshot is None:
                    if self._require_existing:
                        raise FileNotFoundError(
                            "budget ledger continuation requires an existing snapshot"
                        )
                    snapshot = self._persist_snapshot(
                        self._build_snapshot(
                            prior_snapshot=None,
                            state=initial_state,
                            recent_mutations=(
                                self._build_mutation(
                                    revision=0,
                                    operation="bootstrap",
                                ),
                            ),
                        )
                    )
                else:
                    needs_upgrade = self._needs_contract_upgrade(snapshot)
                    if not needs_upgrade:
                        self._confirm_snapshot_durability("ledger-snapshot", snapshot)
                    snapshot = self._normalize_snapshot(snapshot)
                    if needs_upgrade:
                        snapshot = self._persist_snapshot(snapshot)
                return snapshot.state

    def record_spend(
        self,
        key: str,
        amount: Decimal,
        *,
        provider: str | None = None,
    ) -> BudgetLedgerMutationResult:
        def apply(state: BudgetState) -> BudgetLedgerMutationResult:
            state.record_spend(key, amount, provider=provider)
            return BudgetLedgerMutationResult(
                state=state,
                revision=0,
                applied_amount=amount,
            )

        return self._mutate(
            "record_spend",
            key,
            amount,
            provider=provider,
            operation=apply,
        )

    def reserve(self, key: str, amount: Decimal) -> BudgetLedgerMutationResult:
        def apply(state: BudgetState) -> BudgetLedgerMutationResult:
            reserved = state.reserve(key, amount)
            return BudgetLedgerMutationResult(
                state=state,
                revision=0,
                applied_amount=amount if reserved else Decimal("0"),
                reserved=reserved,
            )

        return self._mutate("reserve", key, amount, operation=apply)

    def release(self, key: str, amount: Decimal) -> BudgetLedgerMutationResult:
        def apply(state: BudgetState) -> BudgetLedgerMutationResult:
            released = state.release(key, amount)
            return BudgetLedgerMutationResult(
                state=state,
                revision=0,
                applied_amount=released,
            )

        return self._mutate("release", key, amount, operation=apply)

    def commit_reservation(
        self,
        key: str,
        amount: Decimal,
        *,
        provider: str | None = None,
    ) -> BudgetLedgerMutationResult:
        def apply(state: BudgetState) -> BudgetLedgerMutationResult:
            committed = state.commit_reservation(key, amount, provider=provider)
            return BudgetLedgerMutationResult(
                state=state,
                revision=0,
                applied_amount=committed,
            )

        return self._mutate(
            "commit_reservation",
            key,
            amount,
            provider=provider,
            operation=apply,
        )

    def reserve_compute(
        self, event_id: str, request_digest: str, key: str, amount: Decimal
    ) -> BudgetLedgerComputeReservation:
        """Reserve budget or return the exact existing record for reconciliation."""
        reservation, _ = self.reserve_compute_once(event_id, request_digest, key, amount)
        return reservation

    def reserve_compute_once(
        self,
        event_id: str,
        request_digest: str,
        key: str,
        amount: Decimal,
        *,
        provider_dispatch: BudgetLedgerComputeProviderDispatch | None = None,
        request_limit_usd: Decimal | None = None,
    ) -> tuple[BudgetLedgerComputeReservation, bool]:
        """Return the exact reservation and whether this call durably created it.

        Only the creator may dispatch physical work. Reopening an existing
        reservation, including one with an uncertain outcome, yields no grant.
        A request limit can further constrain new work within the owner limit
        using the live total of spend and reservations under the writer lock.
        """
        if provider_dispatch is not None and type(provider_dispatch) is not (
            BudgetLedgerComputeProviderDispatch
        ):
            raise TypeError("compute_reservation_requires_typed_provider_dispatch")
        _require_compute_scope_binding(provider_dispatch)
        if (
            provider_dispatch is not None
            and provider_dispatch.operation_binding is not None
            and provider_dispatch.operation_binding.spend_identity != key
        ):
            raise ValueError("compute_provider_dispatch_spend_identity_mismatch")
        if request_limit_usd is not None and (
            type(request_limit_usd) is not Decimal
            or not request_limit_usd.is_finite()
            or request_limit_usd < 0
        ):
            raise ValueError("compute_request_budget_invalid")
        event_id = _normalize_public_event_id(event_id)
        candidate = BudgetLedgerComputeReservation(
            event_id=event_id,
            request_digest=request_digest,
            key=key,
            reserved_amount=amount,
            request_limit_usd=request_limit_usd,
            status="reserved",
            provider_dispatch=provider_dispatch,
            revision=0,
        )
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, request_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            existing = snapshot.compute_reservations.get(event_id)
            if existing is not None:
                if (
                    existing.request_digest != request_digest
                    or existing.key != key
                    or existing.reserved_amount != amount
                    or existing.provider_dispatch != provider_dispatch
                    or existing.request_limit_usd != request_limit_usd
                ):
                    raise ValueError("compute_reservation_event_conflict")
                self._confirm_snapshot_durability(event_id, snapshot)
                return existing, False
            if event_id in snapshot.spend_receipts or event_id in snapshot.producer_settlements:
                raise ValueError("compute_reservation_event_conflict")
            _enforce_live_probe_reservation_scope(
                snapshot, key=key, provider_dispatch=provider_dispatch
            )
            _enforce_physical_attempt_scope(snapshot, key=key, provider_dispatch=provider_dispatch)
            pending = [
                item
                for item in snapshot.compute_reservations.values()
                if item.key == key and item.status in {"reserved", "unknown"}
            ]
            if pending:
                can_share_scoped_budget = (
                    provider_dispatch is not None
                    and provider_dispatch.operation_binding is not None
                    and provider_dispatch.payload_sha256 is not None
                    and all(
                        item.provider_dispatch is not None
                        and item.provider_dispatch.operation_binding is not None
                        and item.provider_dispatch.payload_sha256 is not None
                        and item.provider_dispatch.operation_binding.spend_identity == key
                        and item.provider_dispatch.operation_binding.operation_id
                        != provider_dispatch.operation_binding.operation_id
                        for item in pending
                    )
                )
                if not can_share_scoped_budget:
                    raise ValueError("compute_budget_unresolved_reservation")
            state = _branch_budget_state(snapshot.state)
            if state.remaining(key) is None:
                raise ValueError("compute_budget_limit_not_configured")
            if request_limit_usd is not None:
                try:
                    with localcontext() as context:
                        context.traps[Inexact] = True
                        total = (
                            state.spent.get(key, Decimal(0))
                            + state.reserved.get(key, Decimal(0))
                            + amount
                        )
                except ArithmeticError as exc:
                    raise ValueError("compute_request_budget_arithmetic_not_established") from exc
                if total > request_limit_usd:
                    raise ValueError("compute_request_budget_exhausted")
            if not state.reserve(key, amount):
                raise ValueError("compute_budget_exhausted")
            record = candidate.model_copy(update={"revision": snapshot.revision + 1})
            records = dict(snapshot.compute_reservations)
            records[event_id] = record
            try:
                written = self._persist_snapshot(
                    self._build_snapshot(
                        prior_snapshot=snapshot,
                        state=state,
                        revision=record.revision,
                        recent_mutations=[
                            *snapshot.recent_mutations,
                            self._build_mutation(
                                revision=record.revision,
                                operation="reserve_compute",
                                key=key,
                                amount=amount,
                                applied_amount=amount,
                                reserved=True,
                            ),
                        ],
                        spend_receipts=snapshot.spend_receipts,
                        producer_settlements=snapshot.producer_settlements,
                        compute_reservations=records,
                    )
                )
            except OSError as exc:
                raise BudgetLedgerSettlementOutcomeUnknownError(event_id, request_digest) from exc
            return written.compute_reservations[event_id], True

    def settle_compute(
        self,
        event_id: str,
        request_digest: str,
        settlement_digest: str,
        amount: Decimal,
        *,
        selected_receipt_ref: SelectedArtifactRef | None = None,
        reconciled_control_job_attempt: int | None = None,
    ) -> BudgetLedgerComputeReservation:
        """Charge once and retain the exact selected receipt in the same write."""
        event_id = _normalize_public_event_id(event_id)
        if (
            selected_receipt_ref is not None
            and type(selected_receipt_ref) is not SelectedArtifactRef
        ):
            raise TypeError("compute_settlement_receipt_ref_must_select_exact_profile")
        if type(amount) is not Decimal or not amount.is_finite() or amount < 0:
            raise ValueError("compute_actual_cost_must_be_finite_and_nonnegative")
        if re.fullmatch(r"[0-9a-f]{64}", settlement_digest) is None:
            raise ValueError("compute_settlement_digest_invalid")
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, settlement_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            existing = snapshot.compute_reservations.get(event_id)
            if existing is None or existing.request_digest != request_digest:
                raise ValueError("compute_reservation_missing_or_conflicting")
            if reconciled_control_job_attempt is not None and (
                type(reconciled_control_job_attempt) is not int
                or existing.provider_dispatch is None
                or reconciled_control_job_attempt <= existing.provider_dispatch.control_job_attempt
            ):
                raise ValueError("compute_reservation_reconciliation_attempt_invalid")
            if existing.provider_dispatch is not None and selected_receipt_ref is None:
                raise ValueError("compute_reservation_provider_receipt_missing")
            if existing.status == "settled":
                if (
                    existing.actual_amount != amount
                    or existing.settlement_digest != settlement_digest
                    or existing.selected_receipt_ref != selected_receipt_ref
                    or existing.reconciled_control_job_attempt != reconciled_control_job_attempt
                ):
                    raise ValueError("compute_settlement_event_conflict")
                self._confirm_snapshot_durability(event_id, snapshot)
                return existing
            if event_id in snapshot.spend_receipts:
                raise ValueError("compute_settlement_receipt_conflict")
            state = _branch_budget_state(snapshot.state)
            if state.release(existing.key, existing.reserved_amount) != existing.reserved_amount:
                raise ValueError("compute_reservation_balance_invalid")
            state.record_spend(existing.key, amount)
            revision = snapshot.revision + 1
            record = existing.model_copy(
                update={
                    "status": "settled",
                    "actual_amount": amount,
                    "settlement_digest": settlement_digest,
                    "selected_receipt_ref": selected_receipt_ref,
                    "reconciled_control_job_attempt": reconciled_control_job_attempt,
                    "revision": revision,
                }
            )
            records = dict(snapshot.compute_reservations)
            records[event_id] = record
            receipts = dict(snapshot.spend_receipts)
            receipts[event_id] = BudgetLedgerSpendReceipt(
                event_id=event_id,
                payload_digest=settlement_digest,
                key=existing.key,
                amount=amount,
                revision=revision,
            )
            try:
                written = self._persist_snapshot(
                    self._build_snapshot(
                        prior_snapshot=snapshot,
                        state=state,
                        revision=revision,
                        recent_mutations=[
                            *snapshot.recent_mutations,
                            self._build_mutation(
                                revision=revision,
                                operation="settle_compute",
                                key=existing.key,
                                amount=amount,
                                applied_amount=amount,
                            ),
                        ],
                        spend_receipts=receipts,
                        producer_settlements=snapshot.producer_settlements,
                        compute_reservations=records,
                    )
                )
            except OSError as exc:
                raise BudgetLedgerSettlementOutcomeUnknownError(
                    event_id, settlement_digest
                ) from exc
            return written.compute_reservations[event_id]

    def bind_provider_observation(
        self,
        event_id: str,
        request_digest: str,
        selected_observation_ref: SelectedArtifactRef,
    ) -> BudgetLedgerComputeReservation:
        """Pin one selected Gateway capability observation to its probe reservation.

        Args:
            event_id: Existing compute reservation identity.
            request_digest: Exact request digest used to create the reservation.
            selected_observation_ref: Selected CAS reference for the capability observation.

        Returns:
            The durable reservation containing the immutable observation reference.

        Raises:
            TypeError: If the reference is not a selected artifact reference.
            ValueError: If the reservation, probe operation, or reference conflicts.
        """
        event_id = _normalize_public_event_id(event_id)
        if type(selected_observation_ref) is not SelectedArtifactRef:
            raise TypeError("compute_provider_observation_ref_must_select_exact_profile")
        if selected_observation_ref.kind != "scientist.gateway.capability_observation":
            raise ValueError("compute_provider_observation_ref_kind_invalid")
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, request_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            existing = snapshot.compute_reservations.get(event_id)
            if existing is None or existing.request_digest != request_digest:
                raise ValueError("compute_reservation_missing_or_conflicting")
            dispatch = existing.provider_dispatch
            if (
                dispatch is None
                or dispatch.operation_binding is None
                or dispatch.operation_binding.operation_ref.kind
                not in _PROVIDER_OBSERVATION_OPERATION_KINDS
            ):
                raise ValueError("compute_provider_observation_operation_not_synthetic")
            if existing.selected_observation_ref is not None:
                if existing.selected_observation_ref != selected_observation_ref:
                    raise ValueError("compute_provider_observation_conflict")
                self._confirm_snapshot_durability(event_id, snapshot)
                return existing
            if existing.status not in {"reserved", "unknown"}:
                raise ValueError("compute_provider_observation_reservation_not_open")
            revision = snapshot.revision + 1
            record = existing.model_copy(
                update={
                    "selected_observation_ref": selected_observation_ref,
                    "revision": revision,
                }
            )
            records = dict(snapshot.compute_reservations)
            records[event_id] = record
            try:
                written = self._persist_snapshot(
                    self._build_snapshot(
                        prior_snapshot=snapshot,
                        state=snapshot.state,
                        revision=revision,
                        recent_mutations=[
                            *snapshot.recent_mutations,
                            self._build_mutation(
                                revision=revision,
                                operation="bind_provider_observation",
                                key=existing.key,
                            ),
                        ],
                        spend_receipts=snapshot.spend_receipts,
                        producer_settlements=snapshot.producer_settlements,
                        compute_reservations=records,
                    )
                )
            except OSError as exc:
                raise BudgetLedgerSettlementOutcomeUnknownError(event_id, request_digest) from exc
            return written.compute_reservations[event_id]

    def mark_compute_unknown(
        self, event_id: str, request_digest: str
    ) -> BudgetLedgerComputeReservation:
        """Retain the reservation when actual work cost cannot be established."""
        event_id = _normalize_public_event_id(event_id)
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, request_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            existing = snapshot.compute_reservations.get(event_id)
            if existing is None or existing.request_digest != request_digest:
                raise ValueError("compute_reservation_missing_or_conflicting")
            if existing.status == "settled":
                raise ValueError("compute_settlement_already_known")
            if existing.status == "unknown":
                self._confirm_snapshot_durability(event_id, snapshot)
                return existing
            revision = snapshot.revision + 1
            record = existing.model_copy(update={"status": "unknown", "revision": revision})
            records = dict(snapshot.compute_reservations)
            records[event_id] = record
            try:
                written = self._persist_snapshot(
                    self._build_snapshot(
                        prior_snapshot=snapshot,
                        state=snapshot.state,
                        revision=revision,
                        recent_mutations=[
                            *snapshot.recent_mutations,
                            self._build_mutation(
                                revision=revision,
                                operation="mark_compute_unknown",
                                key=existing.key,
                            ),
                        ],
                        spend_receipts=snapshot.spend_receipts,
                        producer_settlements=snapshot.producer_settlements,
                        compute_reservations=records,
                    )
                )
            except OSError as exc:
                raise BudgetLedgerSettlementOutcomeUnknownError(event_id, request_digest) from exc
            return written.compute_reservations[event_id]

    def _confirm_snapshot_durability(
        self, event_id: str, snapshot: BudgetLedgerSnapshot, *, payload_digest: str = "readback"
    ) -> None:
        """Confirm the selected snapshot under the caller's stable exclusive lock."""
        try:
            _fsync_dir(self._path.parent)
            confirmed = self._load_snapshot()
        except (OSError, ValueError) as exc:
            raise BudgetLedgerSettlementOutcomeUnknownError(event_id, payload_digest) from exc
        if confirmed != snapshot:
            raise BudgetLedgerSettlementOutcomeUnknownError(event_id, payload_digest)
        outcome = self._locked_event_outcome
        if outcome is not None and outcome.event_id == event_id:
            if payload_digest != "readback":
                outcome.payload_digest = payload_digest
            outcome.acknowledged = True

    def resolve_compute(self, event_id: str) -> BudgetLedgerComputeReservation | None:
        """Reread this owner's durable record; absent does not prove zero work."""
        event_id = _normalize_public_event_id(event_id, allow_engine_event=True)
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, "readback")),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            if event_id not in snapshot.compute_reservations and (
                event_id in snapshot.spend_receipts or event_id in snapshot.producer_settlements
            ):
                raise ValueError("budget_event_kind_conflict")
            self._confirm_snapshot_durability(event_id, snapshot)
            record = snapshot.compute_reservations.get(event_id)
            if record is not None:
                _require_compute_scope_binding(record.provider_dispatch)
            return record

    def _persist_invocation_update(
        self,
        snapshot: BudgetLedgerSnapshot,
        *,
        mutation: BudgetLedgerMutation,
        profiles: dict[str, BudgetLedgerInvocationProfile | BudgetLedgerBacktestInvocationProfileV2]
        | None = None,
        unconfigured_runs: dict[str, BudgetLedgerProducerRunBinding] | None = None,
        reservations: dict[
            str, BudgetLedgerInvocationReservation | BudgetLedgerBacktestInvocationReservationV2
        ]
        | None = None,
    ) -> BudgetLedgerSnapshot:
        """Persist invocation-unit changes in the existing locked budget snapshot."""
        return self._persist_snapshot(
            self._build_snapshot(
                prior_snapshot=snapshot,
                state=snapshot.state,
                revision=mutation.revision,
                recent_mutations=[*snapshot.recent_mutations, mutation],
                spend_receipts=snapshot.spend_receipts,
                producer_settlements=snapshot.producer_settlements,
                compute_reservations=snapshot.compute_reservations,
                invocation_profiles=profiles,
                invocation_unconfigured_runs=unconfigured_runs,
                invocation_reservations=reservations,
            )
        )

    def configure_invocation_profile(
        self, profile: BudgetLedgerInvocationProfile
    ) -> BudgetLedgerInvocationProfile:
        """Persist one immutable, owner-selected unit allocation for this run."""
        if type(profile) is not BudgetLedgerInvocationProfile:
            raise TypeError("invocation_quota_profile_untyped")
        run_id = profile.run_binding.run_id
        event_id = f"n5-invocation-profile:{profile.profile_digest}"
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, profile.profile_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            if run_id in snapshot.invocation_unconfigured_runs:
                raise ValueError("invocation_quota_run_already_unconfigured")
            existing = snapshot.invocation_profiles.get(run_id)
            if existing is not None:
                if type(existing) is not BudgetLedgerInvocationProfile or existing != profile:
                    raise ValueError("invocation_quota_profile_conflict")
                self._confirm_snapshot_durability(event_id, snapshot)
                return existing
            profiles = dict(snapshot.invocation_profiles)
            profiles[run_id] = profile
            revision = snapshot.revision + 1
            written = self._persist_invocation_update(
                snapshot,
                profiles=profiles,
                mutation=self._build_mutation(
                    revision=revision,
                    operation="configure_invocation_quota",
                    key=f"nl-run:{run_id}",
                ),
            )
            self._confirm_snapshot_durability(
                event_id, written, payload_digest=profile.profile_digest
            )
            configured = written.invocation_profiles[run_id]
            if type(configured) is not BudgetLedgerInvocationProfile:
                raise RuntimeError("invocation_quota_profile_write_type_mismatch")
            return configured

    def select_unconfigured_invocations(self, binding: BudgetLedgerProducerRunBinding) -> None:
        """Atomically select no guarantee for this exact run, before physical work.

        Once selected, finite quota cannot be introduced for the run: earlier
        unmetered work cannot truthfully be counted towards a new allocation.
        """
        if type(binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("invocation_quota_run_binding_untyped")
        binding_digest = content_hash(to_canonical_bytes(binding.model_dump(mode="json")))
        event_id = f"n5-invocation-unconfigured:{binding_digest}"
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, binding_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            if binding.run_id in snapshot.invocation_profiles:
                raise ValueError("invocation_quota_profile_required")
            existing = snapshot.invocation_unconfigured_runs.get(binding.run_id)
            if existing is not None:
                if existing != binding:
                    raise ValueError("invocation_quota_run_binding_mismatch")
                self._confirm_snapshot_durability(event_id, snapshot)
                return
            runs = dict(snapshot.invocation_unconfigured_runs)
            runs[binding.run_id] = binding
            written = self._persist_invocation_update(
                snapshot,
                unconfigured_runs=runs,
                mutation=self._build_mutation(
                    revision=snapshot.revision + 1,
                    operation="select_unconfigured_invocation_quota",
                    key=f"nl-run:{binding.run_id}",
                ),
            )
            self._confirm_snapshot_durability(event_id, written, payload_digest=binding_digest)

    def open_reentry_budget_window(
        self,
        scope: BudgetLedgerReentryBudgetScope,
        *,
        fresh_limit_usd: Decimal,
        global_limit_usd: Decimal,
    ) -> BudgetLedgerReentryBudgetWindow:
        """Issue or reopen one owner-observed window before the action fetches.

        The caller is the action owner: it verifies the current action phase,
        its ancestry, and the selected source/profile and limits. The ledger
        fixes the actual producer prefix once for this stable action identity.
        """
        if type(scope) is not BudgetLedgerReentryBudgetScope:
            raise TypeError("reentry_budget_scope_untyped")
        if (
            type(fresh_limit_usd) is not Decimal
            or not fresh_limit_usd.is_finite()
            or fresh_limit_usd <= 0
            or type(global_limit_usd) is not Decimal
            or not global_limit_usd.is_finite()
            or global_limit_usd < 0
        ):
            raise ValueError("reentry_budget_limit_invalid")
        event_id = f"reentry-budget:{scope.window_id}"
        request_digest = content_hash(
            to_canonical_bytes(
                {
                    "window_id": scope.window_id,
                    "source_payload_ref": scope.source_payload_ref,
                    "profile_selection_ref": scope.profile_selection_ref,
                    "fresh_limit_usd": _reentry_limit_identity(fresh_limit_usd),
                    "global_limit_usd": _reentry_limit_identity(global_limit_usd),
                }
            )
        )
        with (
            self._thread_lock,
            self._file_lock(
                exclusive=True, require_concrete=True, outcome_identity=(event_id, request_digest)
            ) as lock_fd,
        ):
            snapshot = self._load_snapshot()
            if snapshot is None or snapshot.ledger_id is None:
                raise ValueError("budget_ledger_identity_not_established")
            resource = self._resource_identity(lock_fd)
            existing = snapshot.reentry_budget_windows.get(scope.window_id)
            if existing is not None:
                if (
                    not _same_reentry_action_basis(existing.scope, scope)
                    or existing.fresh_limit_usd != fresh_limit_usd
                    or existing.global_limit_usd != global_limit_usd
                    or existing.resource_identity != resource
                ):
                    raise ValueError("reentry_budget_window_conflict")
                _reentry_prefix(snapshot, scope.run_binding, cutoff=None)
                self._confirm_snapshot_durability(event_id, snapshot, payload_digest=request_digest)
                return existing
            baseline_total, prefix_digest = _reentry_prefix(
                snapshot, scope.run_binding, cutoff=None
            )
            revision = snapshot.revision + 1
            window = BudgetLedgerReentryBudgetWindow(
                scope=scope,
                ledger_id=snapshot.ledger_id,
                resource_identity=resource,
                fresh_limit_usd=fresh_limit_usd,
                global_limit_usd=global_limit_usd,
                baseline_total_usd=baseline_total,
                baseline_revision=snapshot.revision,
                baseline_prefix_digest=prefix_digest,
                revision=revision,
            )
            # Validate arithmetic before persisting an unusable or rounded allowance.
            if not window.effective_limit_usd.is_finite():
                raise ValueError("reentry_budget_arithmetic_not_established")
            windows = dict(snapshot.reentry_budget_windows)
            windows[scope.window_id] = window
            written = self._persist_snapshot(
                self._build_snapshot(
                    prior_snapshot=snapshot,
                    state=snapshot.state,
                    revision=revision,
                    recent_mutations=[
                        *snapshot.recent_mutations,
                        self._build_mutation(
                            revision=revision,
                            operation="open_reentry_budget_window",
                            key=f"nl-run:{scope.run_binding.run_id}",
                        ),
                    ],
                    spend_receipts=snapshot.spend_receipts,
                    producer_settlements=snapshot.producer_settlements,
                    compute_reservations=snapshot.compute_reservations,
                    reentry_budget_windows=windows,
                )
            )
            self._confirm_snapshot_durability(event_id, written, payload_digest=request_digest)
            return written.reentry_budget_windows[scope.window_id]

    def resolve_reentry_budget_window(
        self, scope: BudgetLedgerReentryBudgetScope
    ) -> BudgetLedgerReentryBudgetWindow | None:
        """Read the same durable action window; never select a new baseline."""
        if type(scope) is not BudgetLedgerReentryBudgetScope:
            raise TypeError("reentry_budget_scope_untyped")
        event_id = f"reentry-budget:{scope.window_id}"
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, require_concrete=True) as lock_fd,
        ):
            snapshot = self._load_snapshot()
            if snapshot is None or snapshot.ledger_id is None:
                raise ValueError("budget_ledger_identity_not_established")
            window = snapshot.reentry_budget_windows.get(scope.window_id)
            if window is not None and (
                not _same_reentry_action_basis(window.scope, scope)
                or window.resource_identity != self._resource_identity(lock_fd)
            ):
                raise ValueError("reentry_budget_window_conflict")
            self._confirm_snapshot_durability(event_id, snapshot)
            return window

    def reserve_invocation(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerInvocationProfile,
        purpose: Literal["standard", "diagnostic", "counterevidence"],
    ) -> tuple[BudgetLedgerInvocationReservation, bool]:
        """Reserve one physical call; an existing operation is never a new permit."""
        if type(profile) is not BudgetLedgerInvocationProfile:
            raise TypeError("invocation_quota_profile_untyped")
        candidate = BudgetLedgerInvocationReservation(
            operation_id=operation_id,
            request_digest=request_digest,
            run_id=profile.run_binding.run_id,
            profile_digest=profile.profile_digest,
            purpose=purpose,
            revision=1,
        )
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(operation_id, request_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            current_profile = snapshot.invocation_profiles.get(candidate.run_id)
            if (
                type(current_profile) is not BudgetLedgerInvocationProfile
                or current_profile != profile
            ):
                raise ValueError("invocation_quota_profile_not_current")
            existing = snapshot.invocation_reservations.get(operation_id)
            if existing is not None:
                if type(existing) is not BudgetLedgerInvocationReservation or any(
                    getattr(existing, field) != getattr(candidate, field)
                    for field in ("request_digest", "run_id", "profile_digest", "purpose")
                ):
                    raise ValueError("invocation_reservation_identity_conflict")
                self._confirm_snapshot_durability(operation_id, snapshot)
                return existing, False
            protected = purpose != "standard"
            consumed = sum(
                item.units
                for item in snapshot.invocation_reservations.values()
                if type(item) is BudgetLedgerInvocationReservation
                and item.run_id == candidate.run_id
                and (item.purpose != "standard") == protected
            )
            limit = (
                profile.protected_units
                if protected
                else profile.total_units - profile.protected_units
            )
            if consumed >= limit:
                raise BudgetLedgerInvocationQuotaExhaustedError("invocation_quota_exhausted")
            revision = snapshot.revision + 1
            record = candidate.model_copy(update={"revision": revision})
            reservations = dict(snapshot.invocation_reservations)
            reservations[operation_id] = record
            written = self._persist_invocation_update(
                snapshot,
                reservations=reservations,
                mutation=self._build_mutation(
                    revision=revision, operation="reserve_invocation", key=f"nl-run:{record.run_id}"
                ),
            )
            self._confirm_snapshot_durability(operation_id, written, payload_digest=request_digest)
            reserved = written.invocation_reservations[operation_id]
            if type(reserved) is not BudgetLedgerInvocationReservation:
                raise RuntimeError("invocation_reservation_write_type_mismatch")
            return reserved, True

    def finish_invocation(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerInvocationProfile,
        outcome: Literal["completed", "failed", "unknown"],
    ) -> BudgetLedgerInvocationReservation:
        """Record the real terminal outcome without returning a used unit."""
        if type(profile) is not BudgetLedgerInvocationProfile:
            raise TypeError("invocation_quota_profile_untyped")
        if outcome not in {"completed", "failed", "unknown"}:
            raise ValueError("invocation_outcome_invalid")
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(operation_id, request_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            existing = snapshot.invocation_reservations.get(operation_id)
            if (
                type(snapshot.invocation_profiles.get(profile.run_binding.run_id))
                is not BudgetLedgerInvocationProfile
                or snapshot.invocation_profiles.get(profile.run_binding.run_id) != profile
                or type(existing) is not BudgetLedgerInvocationReservation
                or existing.run_id != profile.run_binding.run_id
                or existing.profile_digest != profile.profile_digest
                or existing.request_digest != request_digest
            ):
                raise ValueError("invocation_reservation_missing_or_conflicting")
            if existing.status != "reserved":
                if existing.status != outcome:
                    raise ValueError("invocation_outcome_conflict")
                self._confirm_snapshot_durability(operation_id, snapshot)
                return existing
            revision = snapshot.revision + 1
            record = existing.model_copy(update={"status": outcome, "revision": revision})
            reservations = dict(snapshot.invocation_reservations)
            reservations[operation_id] = record
            written = self._persist_invocation_update(
                snapshot,
                reservations=reservations,
                mutation=self._build_mutation(
                    revision=revision, operation="finish_invocation", key=f"nl-run:{record.run_id}"
                ),
            )
            self._confirm_snapshot_durability(operation_id, written, payload_digest=request_digest)
            finished = written.invocation_reservations[operation_id]
            if type(finished) is not BudgetLedgerInvocationReservation:
                raise RuntimeError("invocation_reservation_write_type_mismatch")
            return finished

    def resolve_invocation(
        self, operation_id: str, *, profile: BudgetLedgerInvocationProfile
    ) -> BudgetLedgerInvocationReservation | None:
        """Read an exact invocation record; absence never proves that work was free."""
        if type(profile) is not BudgetLedgerInvocationProfile:
            raise TypeError("invocation_quota_profile_untyped")
        _require_invocation_digest(operation_id, "invocation_operation_id_invalid")
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(operation_id, "readback")),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            current_profile = snapshot.invocation_profiles.get(profile.run_binding.run_id)
            if (
                type(current_profile) is not BudgetLedgerInvocationProfile
                or current_profile != profile
            ):
                raise ValueError("invocation_quota_profile_not_current")
            record = snapshot.invocation_reservations.get(operation_id)
            if record is not None and type(record) is not BudgetLedgerInvocationReservation:
                raise ValueError("invocation_reservation_owner_mismatch")
            if record is not None and record.run_id != profile.run_binding.run_id:
                raise ValueError("invocation_reservation_owner_mismatch")
            self._confirm_snapshot_durability(operation_id, snapshot)
            return record

    def configure_backtest_invocation_profile(
        self, profile: BudgetLedgerBacktestInvocationProfileV2
    ) -> BudgetLedgerBacktestInvocationProfileV2:
        """Persist one immutable Foundry physical-call allocation for its run."""
        if type(profile) is not BudgetLedgerBacktestInvocationProfileV2:
            raise TypeError("backtest_invocation_profile_untyped")
        run_id = profile.run_binding.run_id
        event_id = f"backtest-invocation-profile:{profile.profile_digest}"
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, profile.profile_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            if run_id in snapshot.invocation_unconfigured_runs:
                raise ValueError("invocation_quota_run_already_unconfigured")
            existing = snapshot.invocation_profiles.get(run_id)
            if existing is not None:
                if (
                    type(existing) is not BudgetLedgerBacktestInvocationProfileV2
                    or existing != profile
                ):
                    raise ValueError("backtest_invocation_profile_conflict")
                self._confirm_snapshot_durability(event_id, snapshot)
                return existing
            profiles = dict(snapshot.invocation_profiles)
            profiles[run_id] = profile
            revision = snapshot.revision + 1
            written = self._persist_invocation_update(
                snapshot,
                profiles=profiles,
                mutation=self._build_mutation(
                    revision=revision,
                    operation="configure_backtest_invocation_quota",
                    key=f"backtest-run:{run_id}",
                ),
            )
            self._confirm_snapshot_durability(
                event_id, written, payload_digest=profile.profile_digest
            )
            configured = written.invocation_profiles[run_id]
            if type(configured) is not BudgetLedgerBacktestInvocationProfileV2:
                raise RuntimeError("backtest_invocation_profile_write_type_mismatch")
            return configured

    def reserve_backtest_invocation(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerBacktestInvocationProfileV2,
    ) -> tuple[BudgetLedgerBacktestInvocationReservationV2, bool]:
        """Reserve one exact Foundry dispatch; a replay never issues a second permit."""
        if type(profile) is not BudgetLedgerBacktestInvocationProfileV2:
            raise TypeError("backtest_invocation_profile_untyped")
        _require_invocation_digest(operation_id, "backtest_invocation_operation_id_invalid")
        _require_invocation_digest(request_digest, "backtest_invocation_request_digest_invalid")
        candidate = BudgetLedgerBacktestInvocationReservationV2(
            operation_id=operation_id,
            request_digest=request_digest,
            run_id=profile.run_binding.run_id,
            profile_digest=profile.profile_digest,
            work_unit=profile.work_unit,
            revision=1,
        )
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(operation_id, request_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            current_profile = snapshot.invocation_profiles.get(candidate.run_id)
            if (
                type(current_profile) is not BudgetLedgerBacktestInvocationProfileV2
                or current_profile != profile
            ):
                raise ValueError("backtest_invocation_profile_not_current")
            existing = snapshot.invocation_reservations.get(operation_id)
            if existing is not None:
                if type(existing) is not BudgetLedgerBacktestInvocationReservationV2 or any(
                    getattr(existing, field) != getattr(candidate, field)
                    for field in ("request_digest", "run_id", "profile_digest", "work_unit")
                ):
                    raise ValueError("backtest_invocation_identity_conflict")
                self._confirm_snapshot_durability(operation_id, snapshot)
                return existing, False
            if any(
                type(item) is BudgetLedgerBacktestInvocationReservationV2
                and item.run_id == candidate.run_id
                and item.status in {"reserved", "unknown"}
                for item in snapshot.invocation_reservations.values()
            ):
                raise BudgetLedgerBacktestInvocationUnresolvedError(
                    "backtest_invocation_unresolved_prior_call"
                )
            consumed = sum(
                item.units
                for item in snapshot.invocation_reservations.values()
                if type(item) is BudgetLedgerBacktestInvocationReservationV2
                and item.run_id == candidate.run_id
                and item.work_unit == candidate.work_unit
            )
            if consumed >= profile.total_units:
                raise BudgetLedgerBacktestInvocationQuotaExhaustedError(
                    "backtest_invocation_quota_exhausted"
                )
            revision = snapshot.revision + 1
            record = candidate.model_copy(update={"revision": revision})
            reservations = dict(snapshot.invocation_reservations)
            reservations[operation_id] = record
            written = self._persist_invocation_update(
                snapshot,
                reservations=reservations,
                mutation=self._build_mutation(
                    revision=revision,
                    operation="reserve_backtest_invocation",
                    key=f"backtest-run:{record.run_id}",
                ),
            )
            self._confirm_snapshot_durability(operation_id, written, payload_digest=request_digest)
            reserved = written.invocation_reservations[operation_id]
            if type(reserved) is not BudgetLedgerBacktestInvocationReservationV2:
                raise RuntimeError("backtest_invocation_reservation_write_type_mismatch")
            return reserved, True

    def finish_backtest_invocation(
        self,
        operation_id: str,
        request_digest: str,
        *,
        profile: BudgetLedgerBacktestInvocationProfileV2,
        outcome: Literal["completed", "failed", "unknown"],
    ) -> BudgetLedgerBacktestInvocationReservationV2:
        """Record an observed terminal outcome without returning its consumed unit."""
        if type(profile) is not BudgetLedgerBacktestInvocationProfileV2:
            raise TypeError("backtest_invocation_profile_untyped")
        _require_invocation_digest(operation_id, "backtest_invocation_operation_id_invalid")
        _require_invocation_digest(request_digest, "backtest_invocation_request_digest_invalid")
        if outcome not in {"completed", "failed", "unknown"}:
            raise ValueError("backtest_invocation_outcome_invalid")
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(operation_id, request_digest)),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            existing = snapshot.invocation_reservations.get(operation_id)
            current_profile = snapshot.invocation_profiles.get(profile.run_binding.run_id)
            if (
                type(current_profile) is not BudgetLedgerBacktestInvocationProfileV2
                or current_profile != profile
                or type(existing) is not BudgetLedgerBacktestInvocationReservationV2
                or existing.run_id != profile.run_binding.run_id
                or existing.profile_digest != profile.profile_digest
                or existing.work_unit != profile.work_unit
                or existing.request_digest != request_digest
            ):
                raise ValueError("backtest_invocation_reservation_missing_or_conflicting")
            if existing.status != "reserved":
                if existing.status != outcome:
                    raise ValueError("backtest_invocation_outcome_conflict")
                self._confirm_snapshot_durability(operation_id, snapshot)
                return existing
            revision = snapshot.revision + 1
            record = existing.model_copy(update={"status": outcome, "revision": revision})
            reservations = dict(snapshot.invocation_reservations)
            reservations[operation_id] = record
            written = self._persist_invocation_update(
                snapshot,
                reservations=reservations,
                mutation=self._build_mutation(
                    revision=revision,
                    operation="finish_backtest_invocation",
                    key=f"backtest-run:{record.run_id}",
                ),
            )
            self._confirm_snapshot_durability(operation_id, written, payload_digest=request_digest)
            finished = written.invocation_reservations[operation_id]
            if type(finished) is not BudgetLedgerBacktestInvocationReservationV2:
                raise RuntimeError("backtest_invocation_reservation_write_type_mismatch")
            return finished

    def resolve_backtest_invocation(
        self,
        operation_id: str,
        *,
        profile: BudgetLedgerBacktestInvocationProfileV2,
    ) -> BudgetLedgerBacktestInvocationReservationV2 | None:
        """Read one exact backtest dispatch outcome; absence does not grant admission."""
        if type(profile) is not BudgetLedgerBacktestInvocationProfileV2:
            raise TypeError("backtest_invocation_profile_untyped")
        _require_invocation_digest(operation_id, "backtest_invocation_operation_id_invalid")
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(operation_id, "readback")),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger requires explicit bootstrap")
            current_profile = snapshot.invocation_profiles.get(profile.run_binding.run_id)
            if (
                type(current_profile) is not BudgetLedgerBacktestInvocationProfileV2
                or current_profile != profile
            ):
                raise ValueError("backtest_invocation_profile_not_current")
            record = snapshot.invocation_reservations.get(operation_id)
            if record is not None and (
                type(record) is not BudgetLedgerBacktestInvocationReservationV2
                or record.run_id != profile.run_binding.run_id
                or record.profile_digest != profile.profile_digest
                or record.work_unit != profile.work_unit
            ):
                raise ValueError("backtest_invocation_reservation_owner_mismatch")
            self._confirm_snapshot_durability(operation_id, snapshot)
            if (
                record is not None
                and type(record) is not BudgetLedgerBacktestInvocationReservationV2
            ):
                raise RuntimeError("backtest_invocation_reservation_read_type_mismatch")
            return record

    def settle_spend(
        self,
        event_id: str,
        key: str,
        amount: Decimal,
        *,
        payload_digest: str,
        provider: str | None = None,
    ) -> BudgetLedgerSpendReceipt:
        """Atomically charge one exact event once and return its durable receipt.

        Exact retries return the original receipt, including after journal
        eviction or process restart. A reused ID with different payload or
        charge refuses. Filesystem failure is an unknown acknowledgment;
        resolve or retry this same ID instead of inventing a second event.
        """
        event_id = _normalize_public_event_id(event_id)
        return self._settle_spend(
            event_id, key, amount, payload_digest=payload_digest, provider=provider
        )

    def _issue_engine_settlement_writer(
        self,
    ) -> Callable[[str, Decimal, str, str | None], BudgetLedgerSpendReceipt]:
        """Issue one private writer only from an armed, current ledger owner."""
        with self._thread_lock, self._file_lock(exclusive=True):
            if self._expected_resource_identity is None or self._strict_snapshot_anchor is None:
                raise ValueError("budget_ledger_engine_guard_not_armed")
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError("budget ledger continuation requires an existing snapshot")
            self._confirm_snapshot_durability("ledger-snapshot", snapshot)
            capability = self.__engine_settlement_capability

        def write(
            event_id: str, amount: Decimal, payload_digest: str, provider: str | None
        ) -> BudgetLedgerSpendReceipt:
            if (
                capability is not self.__engine_settlement_capability
                or type(event_id) is not str
                or not str.startswith(event_id, _ENGINE_EVENT_PREFIX)
            ):
                raise ValueError("budget_ledger_engine_capability_invalid")
            return self._settle_spend(
                event_id, "run", amount, payload_digest=payload_digest, provider=provider
            )

        return write

    def _settle_spend(
        self,
        event_id: str,
        key: str,
        amount: Decimal,
        *,
        payload_digest: str,
        provider: str | None,
    ) -> BudgetLedgerSpendReceipt:
        candidate = BudgetLedgerSpendReceipt(
            event_id=event_id,
            payload_digest=payload_digest,
            key=key,
            amount=amount,
            provider=provider,
            revision=1,
        )
        with self._thread_lock:
            with self._file_lock(exclusive=True, outcome_identity=(event_id, payload_digest)):
                snapshot = self._load_snapshot()
                if snapshot is None:
                    raise FileNotFoundError(
                        "budget ledger requires explicit load_or_bootstrap before use"
                    )
                if event_id in snapshot.compute_reservations:
                    raise ValueError("budget_event_kind_conflict")
                existing = snapshot.spend_receipts.get(event_id)
                if existing is not None:
                    identity = ("event_id", "payload_digest", "key", "amount", "provider")
                    if any(
                        getattr(existing, field) != getattr(candidate, field) for field in identity
                    ):
                        raise ValueError("settlement event ID conflicts with an existing charge")
                    self._confirm_snapshot_durability(
                        event_id, snapshot, payload_digest=payload_digest
                    )
                    return existing
                state = _branch_budget_state(snapshot.state)
                state.record_spend(key, candidate.amount, provider=provider)
                revision = snapshot.revision + 1
                receipt = candidate.model_copy(update={"revision": revision})
                receipts = dict(snapshot.spend_receipts)
                receipts[event_id] = receipt
                mutations = list(snapshot.recent_mutations)
                mutations.append(
                    self._build_mutation(
                        revision=revision,
                        operation="settle_spend",
                        key=key,
                        amount=candidate.amount,
                        applied_amount=candidate.amount,
                        provider=provider,
                    )
                )
                try:
                    written = self._persist_snapshot(
                        self._build_snapshot(
                            prior_snapshot=snapshot,
                            state=state,
                            revision=revision,
                            recent_mutations=mutations,
                            spend_receipts=receipts,
                            producer_settlements=snapshot.producer_settlements,
                            compute_reservations=snapshot.compute_reservations,
                        )
                    )
                except (OSError, BudgetLedgerSettlementOutcomeUnknownError) as exc:
                    if self._pending_owned_snapshot is not None:
                        self._pending_owned_identity = (event_id, payload_digest)
                    raise BudgetLedgerSettlementOutcomeUnknownError(
                        event_id, payload_digest
                    ) from exc
                return written.spend_receipts[event_id]

    @contextmanager
    def _guarded_producer_begin(
        self, is_live_attempt: Callable[[BudgetLedgerProducerRecord], bool]
    ) -> Iterator[None]:
        """Bind an owner check to one call without replacing the normal begin seam."""
        token = self._producer_admission.set(is_live_attempt)
        try:
            yield
        finally:
            self._producer_admission.reset(token)

    def begin_producer_event(
        self,
        event_id: str,
        request_digest: str,
        key: str,
        model: str,
        provider: str,
        *,
        run_binding: BudgetLedgerProducerRunBinding | None = None,
        control_job_attempt: int | None = None,
        pre_admission_attempt_id: str | None = None,
        operation_binding: dict[str, Any] | None = None,
        binding_digest: str | None = None,
    ) -> BudgetLedgerProducerRecord:
        """Persist the provider intent before dispatch; pending is never zero."""
        operation_binding, binding_digest = _canonical_producer_operation_binding(
            operation_binding, binding_digest
        )
        return self._begin_producer_event(
            event_id,
            request_digest,
            key,
            model,
            provider,
            run_binding=run_binding,
            control_job_attempt=control_job_attempt,
            pre_admission_attempt_id=pre_admission_attempt_id,
            operation_binding=operation_binding,
            binding_digest=binding_digest,
            is_live_attempt=self._producer_admission.get(),
        )

    def _begin_producer_event(
        self,
        event_id: str,
        request_digest: str,
        key: str,
        model: str,
        provider: str,
        *,
        run_binding: BudgetLedgerProducerRunBinding | None = None,
        control_job_attempt: int | None = None,
        pre_admission_attempt_id: str | None = None,
        operation_binding: dict[str, Any] | None = None,
        binding_digest: str | None = None,
        is_live_attempt: Callable[[BudgetLedgerProducerRecord], bool] | None = None,
    ) -> BudgetLedgerProducerRecord:
        """Check the current run and issue one intent in a single ledger transaction.

        The predicate is owned by the middleware and reads its live registry at
        admission time. A different process cannot assert that its pending row
        is active: absent local ownership, the outcome stays unresolved. Guarded
        physical begins also reject a prior pending or committed event with the
        same run, exact operation binding, and request digest. Verified cache
        reuse has no physical admission predicate and remains eligible to replay.
        """
        event_id = _normalize_public_event_id(event_id)
        with self._thread_lock:
            with self._file_lock(exclusive=True, outcome_identity=(event_id, request_digest)):
                snapshot = self._load_snapshot()
                if snapshot is None:
                    raise FileNotFoundError(
                        "budget ledger requires explicit load_or_bootstrap before use"
                    )
                if is_live_attempt is not None:
                    if run_binding is None or key != f"nl-run:{run_binding.run_id}":
                        raise ValueError("producer_spend_owner_not_established")
                    for prior in snapshot.producer_settlements.values():
                        if prior.key != key:
                            continue
                        if prior.run_binding != run_binding:
                            raise ValueError("producer_spend_owner_binding_conflict")
                        if (
                            prior.event_id != event_id
                            and prior.status in {"pending", "committed"}
                            and operation_binding is not None
                            and binding_digest is not None
                            and prior.operation_binding == operation_binding
                            and prior.binding_digest == binding_digest
                            and prior.request_digest == request_digest
                            and prior.model == model
                            and prior.provider == provider
                        ):
                            raise BudgetLedgerProducerOperationReplayReadbackRequiredError(
                                prior.event_id,
                                binding_digest,
                                prior.status,
                            )
                        if prior.status == "committed":
                            continue
                        if (
                            prior.status == "pending"
                            and is_live_attempt(prior)
                            and prior.control_job_attempt == control_job_attempt
                            and prior.pre_admission_attempt_id == pre_admission_attempt_id
                        ):
                            continue
                        raise BudgetLedgerSettlementOutcomeUnknownError(
                            prior.event_id, prior.payload_digest or prior.request_digest
                        )
                if event_id in snapshot.compute_reservations:
                    raise ValueError("budget_event_kind_conflict")
                existing = snapshot.producer_settlements.get(event_id)
                if existing is not None:
                    if (
                        existing.request_digest != request_digest
                        or existing.key != key
                        or existing.model != model
                        or existing.provider != provider
                        or existing.run_binding != run_binding
                        or existing.control_job_attempt != control_job_attempt
                        or existing.pre_admission_attempt_id != pre_admission_attempt_id
                        or existing.operation_binding != operation_binding
                        or existing.binding_digest != binding_digest
                    ):
                        raise ValueError("producer event ID conflicts with an existing intent")
                    self._confirm_snapshot_durability(
                        event_id, snapshot, payload_digest=request_digest
                    )
                    return existing
                revision = snapshot.revision + 1
                record = BudgetLedgerProducerRecord(
                    event_id=event_id,
                    request_digest=request_digest,
                    key=key,
                    model=model,
                    provider=provider,
                    run_binding=run_binding,
                    control_job_attempt=control_job_attempt,
                    pre_admission_attempt_id=pre_admission_attempt_id,
                    operation_binding=operation_binding,
                    binding_digest=binding_digest,
                    amount=None,
                    cost_origin="unknown",
                    status="pending",
                    revision=revision,
                )
                settlements = dict(snapshot.producer_settlements)
                settlements[event_id] = record
                mutations = list(snapshot.recent_mutations)
                mutations.append(
                    self._build_mutation(
                        revision=revision,
                        operation="begin_producer_event",
                        key=key,
                        provider=provider,
                    )
                )
                try:
                    written = self._persist_snapshot(
                        self._build_snapshot(
                            prior_snapshot=snapshot,
                            state=snapshot.state,
                            revision=revision,
                            recent_mutations=mutations,
                            spend_receipts=snapshot.spend_receipts,
                            producer_settlements=settlements,
                            compute_reservations=snapshot.compute_reservations,
                        )
                    )
                except OSError as exc:
                    raise BudgetLedgerSettlementOutcomeUnknownError(
                        event_id, request_digest
                    ) from exc
                return written.producer_settlements[event_id]

    def settle_producer_event(
        self,
        event_id: str,
        request_digest: str,
        payload_digest: str,
        key: str,
        model: str,
        provider: str,
        amount: Decimal | None,
        cost_origin: Literal["reported", "estimated", "reuse", "unknown"],
        origin_event_id: str | None = None,
        run_binding: BudgetLedgerProducerRunBinding | None = None,
        control_job_attempt: int | None = None,
        pre_admission_attempt_id: str | None = None,
        cache_reuse_session: CacheSettlementSession | None = None,
        cache_reuse_response: object | None = None,
        operation_binding: dict[str, Any] | None = None,
        binding_digest: str | None = None,
    ) -> BudgetLedgerProducerRecord:
        """Atomically publish one terminal producer status and any known charge."""
        operation_binding, binding_digest = _canonical_producer_operation_binding(
            operation_binding, binding_digest
        )
        event_id = _normalize_public_event_id(event_id)
        status: Literal["committed", "unknown"] = "unknown" if amount is None else "committed"
        if cost_origin != "reuse" and (
            cache_reuse_session is not None or cache_reuse_response is not None
        ):
            raise ValueError("producer_reuse_admission_unexpected")
        admission = (
            _verified_cache_reuse_admission(
                session=cache_reuse_session,
                response=cache_reuse_response,
                event_id=event_id,
                request_digest=request_digest,
                payload_digest=payload_digest,
                origin_event_id=origin_event_id,
                model=model,
                provider=provider,
            )
            if cost_origin == "reuse"
            else None
        )
        candidate = BudgetLedgerProducerRecord(
            event_id=event_id,
            request_digest=request_digest,
            payload_digest=payload_digest,
            key=key,
            model=model,
            provider=provider,
            amount=amount,
            cost_origin=cost_origin,
            reuse_admission=admission,
            status=status,
            origin_event_id=origin_event_id,
            run_binding=run_binding,
            control_job_attempt=control_job_attempt,
            pre_admission_attempt_id=pre_admission_attempt_id,
            operation_binding=operation_binding,
            binding_digest=binding_digest,
            revision=1,
        )
        with self._thread_lock:
            with self._file_lock(exclusive=True, outcome_identity=(event_id, payload_digest)):
                snapshot = self._load_snapshot()
                if snapshot is None:
                    raise FileNotFoundError(
                        "budget ledger requires explicit load_or_bootstrap before use"
                    )
                if event_id in snapshot.compute_reservations:
                    raise ValueError("budget_event_kind_conflict")
                _validate_producer_settlement_origin_graph(snapshot.producer_settlements)
                existing_record = snapshot.producer_settlements.get(event_id)
                if existing_record is not None:
                    intent_identity = (
                        "request_digest",
                        "key",
                        "model",
                        "provider",
                        "run_binding",
                        "operation_binding",
                        "binding_digest",
                    )
                    if any(
                        getattr(existing_record, field) != getattr(candidate, field)
                        for field in intent_identity
                    ):
                        raise ValueError(
                            "producer event run binding conflicts with existing intent"
                        )
                    for field in ("control_job_attempt", "pre_admission_attempt_id"):
                        incoming = getattr(candidate, field)
                        persisted = getattr(existing_record, field)
                        if incoming is not None and incoming != persisted:
                            raise ValueError(
                                "producer event attempt attribution conflicts with existing intent"
                            )
                        if incoming is None:
                            candidate = candidate.model_copy(update={field: persisted})
                    if existing_record.status != "pending":
                        identity = (
                            "payload_digest",
                            "key",
                            "model",
                            "provider",
                            "amount",
                            "cost_origin",
                            "status",
                            "origin_event_id",
                            "reuse_admission",
                            "control_job_attempt",
                            "pre_admission_attempt_id",
                            "operation_binding",
                            "binding_digest",
                        )
                        if any(
                            getattr(existing_record, field) != getattr(candidate, field)
                            for field in identity
                        ):
                            raise ValueError("producer event retry conflicts with prior outcome")
                        self._confirm_snapshot_durability(
                            event_id, snapshot, payload_digest=payload_digest
                        )
                        return existing_record

                origin_source = (
                    snapshot.producer_settlements.get(candidate.origin_event_id)
                    if candidate.origin_event_id is not None
                    else None
                )
                candidate._validate_new_settlement_origin(origin_source)

                state = _branch_budget_state(snapshot.state)
                receipts = dict(snapshot.spend_receipts)
                if amount is not None:
                    existing_receipt = receipts.get(event_id)
                    if existing_receipt is not None:
                        identity = ("payload_digest", "key", "amount", "provider")
                        if any(
                            getattr(existing_receipt, field)
                            != getattr(
                                BudgetLedgerSpendReceipt(
                                    event_id=event_id,
                                    payload_digest=payload_digest,
                                    key=key,
                                    amount=amount,
                                    provider=provider,
                                    revision=existing_receipt.revision,
                                ),
                                field,
                            )
                            for field in identity
                        ):
                            raise ValueError("producer charge conflicts with existing receipt")
                    else:
                        state.record_spend(key, amount, provider=provider)
                        revision = snapshot.revision + 1
                        receipts[event_id] = BudgetLedgerSpendReceipt(
                            event_id=event_id,
                            payload_digest=payload_digest,
                            key=key,
                            amount=amount,
                            provider=provider,
                            revision=revision,
                        )
                revision = snapshot.revision + 1
                record = candidate.model_copy(update={"revision": revision})
                settlements = dict(snapshot.producer_settlements)
                settlements[event_id] = record
                mutations = list(snapshot.recent_mutations)
                mutations.append(
                    self._build_mutation(
                        revision=revision,
                        operation="settle_producer_event",
                        key=key,
                        amount=amount,
                        applied_amount=amount,
                        provider=provider,
                    )
                )
                try:
                    written = self._persist_snapshot(
                        self._build_snapshot(
                            prior_snapshot=snapshot,
                            state=state,
                            revision=revision,
                            recent_mutations=mutations,
                            spend_receipts=receipts,
                            producer_settlements=settlements,
                            compute_reservations=snapshot.compute_reservations,
                        )
                    )
                except OSError as exc:
                    raise BudgetLedgerSettlementOutcomeUnknownError(
                        event_id, payload_digest
                    ) from exc
                return written.producer_settlements[event_id]

    def resolve_producer_event(self, event_id: str) -> BudgetLedgerProducerRecord | None:
        """Read exact pending, unknown, or committed producer status."""
        event_id = _normalize_public_event_id(event_id, allow_engine_event=True)
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, "readback")),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError(
                    "budget ledger requires explicit load_or_bootstrap before use"
                )
            if event_id in snapshot.compute_reservations:
                raise ValueError("budget_event_kind_conflict")
            record = snapshot.producer_settlements.get(event_id)
            digest = (
                (record.payload_digest or record.request_digest)
                if record is not None
                else "readback"
            )
            self._confirm_snapshot_durability(event_id, snapshot, payload_digest=digest)
            return record

    def list_producer_events_for_run(
        self,
        run_binding: BudgetLedgerProducerRunBinding,
    ) -> tuple[BudgetLedgerProducerRecord, ...]:
        """Read only producer records whose immutable run binding exactly matches."""
        if type(run_binding) is not BudgetLedgerProducerRunBinding:
            raise TypeError("producer_run_binding_must_be_typed")
        with self._thread_lock, self._file_lock(exclusive=True):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError(
                    "budget ledger requires explicit load_or_bootstrap before use"
                )
            self._confirm_snapshot_durability("ledger-snapshot", snapshot)
            records = (
                record
                for record in snapshot.producer_settlements.values()
                if record.run_binding == run_binding
            )
            return tuple(sorted(records, key=lambda record: (record.revision, record.event_id)))

    def resolve_spend(self, event_id: str) -> BudgetLedgerSpendReceipt | None:
        """Resolve a durable local receipt; absence is not an assertion of zero cost."""
        event_id = _normalize_public_event_id(event_id, allow_engine_event=True)
        with (
            self._thread_lock,
            self._file_lock(exclusive=True, outcome_identity=(event_id, "readback")),
        ):
            snapshot = self._load_snapshot()
            if snapshot is None:
                raise FileNotFoundError(
                    "budget ledger requires explicit load_or_bootstrap before use"
                )
            if event_id in snapshot.compute_reservations:
                raise ValueError("budget_event_kind_conflict")
            receipt = snapshot.spend_receipts.get(event_id)
            digest = receipt.payload_digest if receipt is not None else "readback"
            self._confirm_snapshot_durability(event_id, snapshot, payload_digest=digest)
            return receipt

    def _resource_identity(self, lock_fd: int) -> _BudgetResourceIdentity:
        """Measure the local directory entry and its actually locked inode."""
        try:
            directory = self._path.parent.stat()
            linked_lock = os.stat(self._lock_path, follow_symlinks=False)
            opened_lock = os.fstat(lock_fd)
            ledger_file = os.stat(self._path, follow_symlinks=False)
        except OSError as exc:
            if self._pending_owned_snapshot is not None:
                raise self._pending_outcome_unknown() from exc
            raise
        if (
            not stat.S_ISREG(linked_lock.st_mode)
            or not stat.S_ISREG(opened_lock.st_mode)
            or (linked_lock.st_dev, linked_lock.st_ino) != (opened_lock.st_dev, opened_lock.st_ino)
            or not stat.S_ISREG(ledger_file.st_mode)
        ):
            raise ValueError("budget_ledger_resource_identity_mismatch")
        return (
            directory.st_dev,
            directory.st_ino,
            self._path.name,
            opened_lock.st_dev,
            opened_lock.st_ino,
        )

    @contextmanager
    def _file_lock(
        self,
        *,
        exclusive: bool,
        require_concrete: bool = False,
        create_if_missing: bool = True,
        outcome_identity: tuple[str, str] | None = None,
    ) -> Iterator[int]:
        """Hold the stable lockfile for one complete read or publication."""
        try:
            import fcntl
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("fcntl is required for file budget ledger locking") from exc

        try:
            parent = self._path.parent.stat()
        except OSError as exc:
            if self._pending_owned_snapshot is not None:
                raise self._pending_outcome_unknown() from exc
            raise
        gate = _LEDGER_THREAD_GATES[
            hash((parent.st_dev, parent.st_ino, self._path.name)) % len(_LEDGER_THREAD_GATES)
        ]
        concrete = require_concrete or self._expected_resource_identity is not None
        flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        if create_if_missing:
            flags |= os.O_CREAT
        if concrete:
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            if not nofollow:
                raise RuntimeError("budget_ledger_no_follow_unavailable")
            flags |= nofollow
        with gate:
            try:
                fd = os.open(str(self._lock_path), flags, 0o644)
            except OSError as exc:
                if self._pending_owned_snapshot is not None:
                    raise self._pending_outcome_unknown() from exc
                raise
            outcome = (
                _LockedEventOutcome(*outcome_identity) if outcome_identity is not None else None
            )
            self._locked_event_outcome = outcome
            failure: BaseException | None = None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                if (
                    self._expected_resource_identity is not None
                    and self._resource_identity(fd) != self._expected_resource_identity
                ):
                    raise ValueError("budget_ledger_resource_identity_mismatch")
                yield fd
                if concrete:
                    identity = self._resource_identity(fd)
                    if (
                        self._expected_resource_identity is not None
                        and identity != self._expected_resource_identity
                    ):
                        raise ValueError("budget_ledger_resource_identity_mismatch")
            except BaseException as exc:
                failure = exc
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BaseException as exc:
                    if failure is None:
                        failure = exc
                    else:
                        failure.add_note(f"budget lock release also failed: {exc!r}")
                try:
                    os.close(fd)
                except BaseException as exc:
                    if failure is None:
                        failure = exc
                    else:
                        failure.add_note(f"budget lock close also failed: {exc!r}")
                self._locked_event_outcome = None
            if failure is not None:
                if outcome is not None and (
                    outcome.published_snapshot is not None or outcome.acknowledged
                ):
                    if (
                        outcome.published_snapshot is not None
                        and self._strict_snapshot_anchor is not None
                    ):
                        self._pending_owned_snapshot = outcome.published_snapshot
                        self._pending_owned_identity = (outcome.event_id, outcome.payload_digest)
                    if isinstance(failure, BudgetLedgerSettlementOutcomeUnknownError):
                        if (failure.event_id, failure.payload_digest) == (
                            outcome.event_id,
                            outcome.payload_digest,
                        ):
                            raise failure
                        raise BudgetLedgerSettlementOutcomeUnknownError(
                            outcome.event_id, outcome.payload_digest
                        ) from failure
                    if isinstance(failure, Exception):
                        raise BudgetLedgerSettlementOutcomeUnknownError(
                            outcome.event_id, outcome.payload_digest
                        ) from failure
                    failure.add_note(
                        "budget settlement acknowledgment is unknown for event "
                        f"{outcome.event_id!r} with digest {outcome.payload_digest!r}"
                    )
                raise failure

    def _mutate(
        self,
        mutation_kind: Literal[
            "record_spend",
            "reserve",
            "release",
            "commit_reservation",
        ],
        key: str,
        amount: Decimal,
        *,
        provider: str | None = None,
        operation: Callable[[BudgetState], BudgetLedgerMutationResult],
    ) -> BudgetLedgerMutationResult:
        with self._thread_lock:
            with self._file_lock(exclusive=True):
                if self._strict_snapshot_anchor is not None:
                    raise ValueError("budget_ledger_unattributed_mutation_forbidden")
                snapshot = self._load_snapshot()
                if snapshot is None:
                    raise FileNotFoundError(
                        "budget ledger requires explicit load_or_bootstrap before use"
                    )
                snapshot = self._normalize_snapshot(snapshot)
                if mutation_kind in {"release", "commit_reservation"}:
                    identified_floor = sum(
                        (
                            record.reserved_amount
                            for record in snapshot.compute_reservations.values()
                            if record.status in {"reserved", "unknown"} and record.key == key
                        ),
                        Decimal(0),
                    )
                    available = snapshot.state.reserved.get(key, Decimal(0)) - identified_floor
                    if amount > available and identified_floor > 0:
                        raise ValueError("legacy_mutation_cannot_consume_identified_reservation")
                state = _branch_budget_state(snapshot.state)
                result = operation(state)
                revision = snapshot.revision + 1
                mutations = list(snapshot.recent_mutations)
                mutations.append(
                    self._build_mutation(
                        revision=revision,
                        operation=mutation_kind,
                        key=key,
                        amount=amount,
                        applied_amount=result.applied_amount,
                        provider=provider,
                        reserved=result.reserved,
                    )
                )
                written = self._persist_snapshot(
                    self._build_snapshot(
                        prior_snapshot=snapshot,
                        revision=revision,
                        state=state,
                        recent_mutations=tuple(mutations[-self._mutation_history_limit :]),
                        spend_receipts=snapshot.spend_receipts,
                        producer_settlements=snapshot.producer_settlements,
                        compute_reservations=snapshot.compute_reservations,
                    )
                )
                return BudgetLedgerMutationResult(
                    state=written.state,
                    revision=written.revision,
                    applied_amount=result.applied_amount,
                    reserved=result.reserved,
                )

    def _read_snapshot(self) -> BudgetLedgerSnapshot | None:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return _decode_snapshot(raw)

    def _pending_outcome_unknown(self) -> BudgetLedgerSettlementOutcomeUnknownError:
        event_id, digest = self._pending_owned_identity or ("ledger-snapshot", "readback")
        return BudgetLedgerSettlementOutcomeUnknownError(event_id, digest)

    def _load_snapshot(self) -> BudgetLedgerSnapshot | None:
        try:
            snapshot = self._read_snapshot()
        except (OSError, ValueError) as exc:
            if self._pending_owned_snapshot is not None:
                raise self._pending_outcome_unknown() from exc
            raise
        if self._pending_owned_snapshot is not None:
            if snapshot != self._pending_owned_snapshot:
                raise self._pending_outcome_unknown()
            try:
                _fsync_dir(self._path.parent)
                confirmed = self._read_snapshot()
            except (OSError, ValueError) as exc:
                raise self._pending_outcome_unknown() from exc
            if confirmed != snapshot:
                raise self._pending_outcome_unknown()
            self._strict_snapshot_anchor = _snapshot_anchor(self._normalize_snapshot(snapshot))
            self._pending_owned_snapshot = None
            self._pending_owned_identity = None
        if snapshot is None:
            return None
        if self._require_existing and snapshot.ledger_id is None:
            raise ValueError("budget_ledger_identity_not_established")
        if (
            self._expected_ledger_id is not None
            and snapshot.ledger_id is not None
            and snapshot.ledger_id != self._expected_ledger_id
        ):
            raise ValueError("budget_ledger_identity_mismatch")
        if self._strict_snapshot_anchor is not None:
            normalized = self._normalize_snapshot(snapshot)
            current_anchor = _snapshot_anchor(normalized)
            legacy_16_match = (
                snapshot.schema_version not in {"1.7", _SNAPSHOT_VERSION}
                and not snapshot.invocation_profiles
                and not snapshot.invocation_unconfigured_runs
                and not snapshot.invocation_reservations
                and not snapshot.reentry_budget_windows
                and _legacy_snapshot_anchor_v16(normalized) == self._strict_snapshot_anchor
            )
            legacy_17_match = (
                snapshot.schema_version == "1.7"
                and not snapshot.reentry_budget_windows
                and _legacy_snapshot_anchor_v17(normalized) == self._strict_snapshot_anchor
            )
            if current_anchor != self._strict_snapshot_anchor and not (
                legacy_16_match or legacy_17_match
            ):
                raise ValueError("budget_ledger_snapshot_anchor_mismatch")
        return snapshot

    def _persist_snapshot(self, snapshot: BudgetLedgerSnapshot) -> BudgetLedgerSnapshot:
        normalized = self._normalize_snapshot(snapshot)
        payload = normalized.model_dump_json(by_alias=True, exclude_none=True, indent=2).encode(
            "utf-8"
        )
        # Constructor defaults are permitted for an explicit bootstrap only.
        # Every published byte record must also pass the strict persisted inlet.
        normalized = _decode_snapshot(payload.decode("utf-8"))
        # tempfile applies lexical abspath normalization, which can choose a different
        # directory from the ledger path when a symlink is followed by ``..``.
        temp_parent = self._path.parent.resolve(strict=True)
        temp_fd, temp_name = tempfile.mkstemp(
            prefix=f".{self._path.name}.tmp-",
            dir=temp_parent,
        )
        replaced = False
        try:
            offset = 0
            while offset < len(payload):
                written = os.write(temp_fd, payload[offset:])
                if written <= 0:
                    raise OSError("budget ledger temporary write made no progress")
                offset += written
            os.fsync(temp_fd)
            os.close(temp_fd)
            temp_fd = -1
            os.replace(temp_name, self._path)
            replaced = True
            if self._locked_event_outcome is not None:
                self._locked_event_outcome.published_snapshot = normalized
            _fsync_dir(self._path.parent)
            if self._strict_snapshot_anchor is not None:
                try:
                    confirmed = self._read_snapshot()
                except (OSError, ValueError) as exc:
                    raise BudgetLedgerSettlementOutcomeUnknownError(
                        "ledger-snapshot", "readback"
                    ) from exc
                if confirmed != normalized:
                    raise BudgetLedgerSettlementOutcomeUnknownError("ledger-snapshot", "readback")
                self._strict_snapshot_anchor = _snapshot_anchor(normalized)
                self._pending_owned_snapshot = None
                self._pending_owned_identity = None
            return normalized
        except (OSError, BudgetLedgerSettlementOutcomeUnknownError):
            if replaced and self._strict_snapshot_anchor is not None:
                self._pending_owned_snapshot = normalized
                if self._locked_event_outcome is not None:
                    self._pending_owned_identity = (
                        self._locked_event_outcome.event_id,
                        self._locked_event_outcome.payload_digest,
                    )
            raise
        finally:
            if temp_fd >= 0:
                os.close(temp_fd)
            Path(temp_name).unlink(missing_ok=True)

    def _build_snapshot(
        self,
        *,
        prior_snapshot: BudgetLedgerSnapshot | None,
        state: BudgetState,
        revision: int = 0,
        recent_mutations: tuple[BudgetLedgerMutation, ...] | list[BudgetLedgerMutation] = (),
        spend_receipts: dict[str, BudgetLedgerSpendReceipt] | None = None,
        producer_settlements: dict[str, BudgetLedgerProducerRecord] | None = None,
        compute_reservations: dict[str, BudgetLedgerComputeReservation] | None = None,
        physical_attempts: dict[str, BudgetLedgerPhysicalAttempt] | None = None,
        physical_scope_policies: dict[str, BudgetLedgerPhysicalAttemptPolicy] | None = None,
        invocation_profiles: dict[
            str, BudgetLedgerInvocationProfile | BudgetLedgerBacktestInvocationProfileV2
        ]
        | None = None,
        invocation_unconfigured_runs: dict[str, BudgetLedgerProducerRunBinding] | None = None,
        invocation_reservations: dict[
            str, BudgetLedgerInvocationReservation | BudgetLedgerBacktestInvocationReservationV2
        ]
        | None = None,
        reentry_budget_windows: dict[str, BudgetLedgerReentryBudgetWindow] | None = None,
    ) -> BudgetLedgerSnapshot:
        return BudgetLedgerSnapshot(
            canonical_contract=_CANONICAL_LEDGER_CONTRACT,
            coordination_mode=_COORDINATION_MODE,
            ledger_id=(prior_snapshot.ledger_id if prior_snapshot is not None else None)
            or self._ledger_id,
            revision=revision,
            updated_at=datetime.now(UTC),
            last_writer=self._writer,
            recent_mutations=list(recent_mutations)[-self._mutation_history_limit :],
            state=state,
            spend_receipts=dict(spend_receipts or {}),
            producer_settlements=dict(producer_settlements or {}),
            compute_reservations=dict(compute_reservations or {}),
            physical_attempts=(
                dict(physical_attempts)
                if physical_attempts is not None
                else dict(prior_snapshot.physical_attempts)
                if prior_snapshot is not None and prior_snapshot.physical_attempts is not None
                else None
            ),
            physical_scope_policies=(
                dict(physical_scope_policies)
                if physical_scope_policies is not None
                else dict(prior_snapshot.physical_scope_policies)
                if prior_snapshot is not None and prior_snapshot.physical_scope_policies is not None
                else None
            ),
            invocation_profiles=dict(
                invocation_profiles
                if invocation_profiles is not None
                else prior_snapshot.invocation_profiles
                if prior_snapshot is not None
                else {}
            ),
            invocation_unconfigured_runs=dict(
                invocation_unconfigured_runs
                if invocation_unconfigured_runs is not None
                else prior_snapshot.invocation_unconfigured_runs
                if prior_snapshot is not None
                else {}
            ),
            invocation_reservations=dict(
                invocation_reservations
                if invocation_reservations is not None
                else prior_snapshot.invocation_reservations
                if prior_snapshot is not None
                else {}
            ),
            reentry_budget_windows=dict(
                reentry_budget_windows
                if reentry_budget_windows is not None
                else prior_snapshot.reentry_budget_windows
                if prior_snapshot is not None
                else {}
            ),
        )

    def _build_mutation(
        self,
        *,
        revision: int,
        operation: Literal[
            "bootstrap",
            "record_spend",
            "reserve",
            "release",
            "commit_reservation",
            "settle_spend",
            "begin_producer_event",
            "settle_producer_event",
            "reserve_compute",
            "settle_compute",
            "bind_provider_observation",
            "mark_compute_unknown",
            "configure_invocation_quota",
            "select_unconfigured_invocation_quota",
            "configure_backtest_invocation_quota",
            "reserve_backtest_invocation",
            "finish_backtest_invocation",
            "open_reentry_budget_window",
            "reserve_invocation",
            "finish_invocation",
            "admit_physical_attempt",
            "open_physical_scope",
        ],
        key: str | None = None,
        amount: Decimal | None = None,
        applied_amount: Decimal | None = None,
        provider: str | None = None,
        reserved: bool | None = None,
    ) -> BudgetLedgerMutation:
        return BudgetLedgerMutation(
            revision=revision,
            operation=operation,
            key=key,
            amount=amount,
            applied_amount=applied_amount,
            provider=provider,
            reserved=reserved,
            writer=self._writer,
        )

    def _normalize_snapshot(self, snapshot: BudgetLedgerSnapshot) -> BudgetLedgerSnapshot:
        has_bound_attempt_policy = any(
            item.provider_dispatch is not None
            and item.provider_dispatch.physical_attempt_policy is not None
            and item.provider_dispatch.physical_attempt_policy.scope_binding_sha256 is not None
            for item in snapshot.compute_reservations.values()
        ) or any(
            item.policy.scope_binding_sha256 is not None
            for item in (snapshot.physical_attempts or {}).values()
        )
        has_physical_attempt_policy = any(
            item.provider_dispatch is not None
            and item.provider_dispatch.physical_attempt_policy is not None
            for item in snapshot.compute_reservations.values()
        )
        has_backtest_invocations = any(
            type(item) is BudgetLedgerBacktestInvocationProfileV2
            for item in snapshot.invocation_profiles.values()
        ) or any(
            type(item) is BudgetLedgerBacktestInvocationReservationV2
            for item in snapshot.invocation_reservations.values()
        )
        version = (
            _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION
            if snapshot.physical_scope_policies is not None
            or snapshot.schema_version == _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION
            else _BOUND_ATTEMPT_SNAPSHOT_VERSION
            if has_bound_attempt_policy
            or snapshot.schema_version == _BOUND_ATTEMPT_SNAPSHOT_VERSION
            else _GENERAL_ATTEMPT_SNAPSHOT_VERSION
            if snapshot.physical_attempts is not None
            or snapshot.schema_version == _GENERAL_ATTEMPT_SNAPSHOT_VERSION
            else _PHYSICAL_ATTEMPT_SNAPSHOT_VERSION
            if has_physical_attempt_policy
            or snapshot.schema_version == _PHYSICAL_ATTEMPT_SNAPSHOT_VERSION
            else _BACKTEST_INVOCATION_SNAPSHOT_VERSION
            if has_backtest_invocations
            or snapshot.schema_version == _BACKTEST_INVOCATION_SNAPSHOT_VERSION
            else _SNAPSHOT_VERSION
        )
        return snapshot.model_copy(
            update={
                "canonical_contract": snapshot.canonical_contract or _CANONICAL_LEDGER_CONTRACT,
                "coordination_mode": snapshot.coordination_mode or _COORDINATION_MODE,
                "ledger_id": snapshot.ledger_id or self._ledger_id,
                "schema_version": version,
                "physical_attempts": (
                    snapshot.physical_attempts or {}
                    if version
                    in {_BOUND_ATTEMPT_SNAPSHOT_VERSION, _OPEN_PHYSICAL_SCOPE_SNAPSHOT_VERSION}
                    else snapshot.physical_attempts
                ),
            }
        )

    def _needs_contract_upgrade(self, snapshot: BudgetLedgerSnapshot) -> bool:
        return bool(
            snapshot.ledger_id is None
            or tuple(map(int, snapshot.schema_version.split("."))) < (1, 3)
            or snapshot.canonical_contract != _CANONICAL_LEDGER_CONTRACT
            or snapshot.coordination_mode != _COORDINATION_MODE
        )


def _branch_budget_state(state: BudgetState) -> BudgetState:
    """Copy only the mutable budget maps before one ledger mutation."""

    branched = state.model_copy(deep=False)
    branched.limits = dict(state.limits)
    branched.spent = dict(state.spent)
    branched.provider_spent = dict(state.provider_spent)
    branched.reserved = dict(state.reserved)
    return branched


def _default_ledger_id(path: Path) -> str:
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
    return f"ledger:{digest[:16]}"
