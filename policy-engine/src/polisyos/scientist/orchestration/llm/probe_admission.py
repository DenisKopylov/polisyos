"""Reopen the operator's selected external probe grant before an attempted send.

The source owner selects the current permission under the dispatch fence.
A grant found in the caller's CAS alone cannot authorize a request.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.llm import LLMSettlementOwnershipError

if TYPE_CHECKING:
    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import LLMProducerOperationBinding

    from .dispatch_budget import GatewayRouteBudget

GRANT_KIND = "scientist.gateway.live_probe_grant.v1"
_CONNECTION = "scientist.gateway.chat_probe"


class ProbeSelection(BaseModel):
    """One exact operation and tariff within a single approved stage."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    operation_kind: Literal[
        "scientist.gateway.chat_probe",
        "scientist.gateway.schema_probe",
        "scientist.gateway.tool_probe",
        "scientist.gateway.framing_probe",
    ]
    operation_id: str = Field(min_length=1)
    profile_id: str = Field(min_length=1)
    profile_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    endpoint_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    input_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    tariff_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    connection_attempt: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class LiveProbeGrant(BaseModel):
    """One time-bounded approval for either connectivity or functional checks."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["scientist.gateway.live_probe_grant.v1"]
    issuer: str = Field(min_length=1)
    purpose: Literal["connection", "functional"]
    ledger_id: str = Field(min_length=1)
    spend_identity: str = Field(min_length=1)
    max_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    selections: tuple[ProbeSelection, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_stage(self) -> LiveProbeGrant:
        connection = self.purpose == "connection"
        rows = self.selections
        if (
            not timedelta(0) < self.expires_at - self.issued_at <= timedelta(minutes=15)
            or not self.issuer.strip()
            or len({row.operation_id for row in rows}) != len(rows)
            or len({(row.operation_kind, row.profile_id) for row in rows}) != len(rows)
            or len({(row.operation_kind, row.profile_fingerprint) for row in rows}) != len(rows)
            or (connection and len(rows) > 2)
            or any(
                (row.operation_kind == _CONNECTION) != connection
                or (row.connection_attempt is None) != connection
                for row in rows
            )
        ):
            raise ValueError("gateway_probe_grant_stage_invalid")
        return self


def selected_probe_grant(path: Path) -> SelectedArtifactRef | None:
    """Read the current reference from an operator-owned file on every fence."""
    from polisyos.core.contracts import SelectedArtifactRef

    try:
        if not path.is_absolute() or not path.is_file() or path.is_symlink():
            return None
        return SelectedArtifactRef.model_validate_json(path.read_bytes())
    except (OSError, ValueError):
        return None


def reopen_probe_grant(
    budget: GatewayRouteBudget,
    binding: LLMProducerOperationBinding,
    *,
    tariff_sha256: str,
) -> tuple[LiveProbeGrant, ProbeSelection]:
    """Resolve a still-live stage and its exact operation, including historical anchors."""
    ref = binding.permission_ref
    payload = budget.cas.get_bytes(ref)
    if ref.kind != GRANT_KIND or str(ref.artifact_id) != "sha256:" + sha256(payload).hexdigest():
        raise ValueError("gateway_probe_permission_content_changed")
    grant = LiveProbeGrant.model_validate_json(payload)
    snapshot = budget.ledger.snapshot()
    limit = snapshot.state.limits.get(grant.spend_identity)
    if (
        not grant.issued_at <= datetime.now(UTC) < grant.expires_at
        or grant.ledger_id != snapshot.ledger_id
        or grant.spend_identity != binding.spend_identity
        or grant.spend_identity != budget.budget_key
        or limit is None
        or limit.max_usd != grant.max_usd
    ):
        raise ValueError("gateway_probe_grant_bounds_mismatch")
    row = next((r for r in grant.selections if r.operation_id == binding.operation_id), None)
    if (
        row is None
        or row.operation_kind != binding.operation_ref.kind
        or row.profile_id != binding.profile_id
        or row.profile_fingerprint != binding.profile_fingerprint
        or row.endpoint_fingerprint != binding.endpoint_fingerprint
        or row.input_sha256 != binding.input_sha256
        or row.tariff_sha256 != tariff_sha256
    ):
        raise ValueError("gateway_probe_grant_selection_mismatch")
    return grant, row


def require_probe_grant(
    budget: GatewayRouteBudget,
    binding: LLMProducerOperationBinding,
    *,
    current: SelectedArtifactRef | None,
    completion_ceiling: int,
) -> None:
    """Reconcile operator selection, CAS, price, stage and live ledger identity."""
    if current is None or binding.permission_ref != current or current.kind != GRANT_KIND:
        raise LLMSettlementOwnershipError("gateway_probe_grant_not_current")
    try:
        grant, row = reopen_probe_grant(budget, binding, tariff_sha256=budget._profile())
        if (
            not Decimal(0) < budget.tariff.max_charge_usd <= grant.max_usd
            or not 0 < completion_ceiling <= budget.tariff.max_completion_tokens
            or (grant.purpose == "connection" and completion_ceiling > 64)
        ):
            raise ValueError("gateway_probe_grant_bounds_mismatch")
        if row.connection_attempt is not None:
            budget.require_connection_observation(
                row.connection_attempt, binding, issued_at=grant.issued_at
            )
    except (OSError, RuntimeError, LookupError, TypeError, ValueError) as exc:
        raise LLMSettlementOwnershipError("gateway_probe_grant_not_admitted") from exc
