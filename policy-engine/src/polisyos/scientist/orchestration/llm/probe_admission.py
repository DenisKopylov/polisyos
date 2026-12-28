"""Reopen the operator's selected external probe grant before an attempted send.

The source owner selects the current permission under the dispatch fence.
A grant found in the caller's CAS alone cannot authorize a request.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.llm import LLMSettlementOwnershipError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import LLMProducerOperationBinding

    from .dispatch_budget import GatewayRouteBudget
    from .factory import GatewayLLMConfig
    from .fallback_router import GatewayDispatch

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


def _connection_ceiling(budget: GatewayRouteBudget, binding: LLMProducerOperationBinding) -> int:
    """Recover the limit from an exact selected chat payload, never from the tariff."""
    from .factory import GatewayLLMConfig

    config = GatewayLLMConfig(base_url=budget.tariff.provider_route, api_key="")
    return int(selected_connection_request(budget, binding, config=config)["max_tokens"])


class ConnectionSelectionMismatch(ValueError):
    """The selected digest cannot be rebuilt from the authorized dimensions."""


def selected_connection_request(
    budget: GatewayRouteBudget, binding: LLMProducerOperationBinding, *, config: GatewayLLMConfig
) -> dict[str, Any]:
    """Reconstruct the same closed chat request at admission and readback."""
    from polisyos.core.llm import ConnectionProbeProfile

    model = budget.tariff.model
    for profile in ("standard", "large"):
        request = config.synthetic_chat_probe(profile=profile)
        if binding.input_sha256 == config.completion_input_sha256(
            model_name=model, request=request
        ):
            return request
    ceiling = budget.tariff.max_request_bytes
    with budget.cas.open_member(binding.operation_ref, "blob") as source:
        if source.member_size_bytes > ceiling:
            raise ValueError("gateway_chat_probe_request_bytes_exceeded")
        raw = bytearray()
        while chunk := source.read():
            if len(raw) + len(chunk) > ceiling:
                raise ValueError("gateway_chat_probe_request_bytes_exceeded")
            raw.extend(chunk)
    from .streaming import _reject_duplicate_object_keys, _reject_json_constant

    operation = json.loads(
        raw, object_pairs_hook=_reject_duplicate_object_keys, parse_constant=_reject_json_constant
    )
    if not isinstance(operation, dict) or not isinstance(operation.get("connection_probe"), dict):
        raise ConnectionSelectionMismatch("gateway_connection_probe_selection_mismatch")
    fields = operation["connection_probe"]
    checked = ConnectionProbeProfile.model_validate(fields)
    if (
        checked.model_dump(mode="json") != fields
        or checked.max_completion_tokens > budget.tariff.max_completion_tokens
    ):
        raise ConnectionSelectionMismatch("gateway_connection_probe_selection_mismatch")
    request = config.synthetic_chat_probe(
        profile="parametric", spec=checked, max_request_bytes=ceiling
    )
    if len(config._completion_bytes(model, request)) > ceiling:
        raise ValueError("gateway_chat_probe_request_bytes_exceeded")
    if binding.input_sha256 != config.completion_input_sha256(model_name=model, request=request):
        raise ConnectionSelectionMismatch("gateway_connection_probe_selection_mismatch")
    return request


def require_probe_grant(
    budget: GatewayRouteBudget,
    binding: LLMProducerOperationBinding,
    *,
    current: SelectedArtifactRef | None,
    completion_ceiling: int,
) -> None:
    """Reconcile operator selection, CAS, price, stage and live ledger identity."""
    from urllib.parse import urlsplit

    from .gateway_client import _is_explicit_loopback_stream_route

    route = budget.tariff.provider_route
    if not _is_explicit_loopback_stream_route(route) and urlsplit(route).scheme != "https":
        raise LLMSettlementOwnershipError("gateway_probe_https_required")
    if current is None or binding.permission_ref != current or current.kind != GRANT_KIND:
        raise LLMSettlementOwnershipError("gateway_probe_grant_not_current")
    try:
        grant, row = reopen_probe_grant(budget, binding, tariff_sha256=budget._profile())
        if (
            not Decimal(0) < budget.tariff.max_charge_usd <= grant.max_usd
            or type(completion_ceiling) is not int
            or not 0 < completion_ceiling <= budget.tariff.max_completion_tokens
            or (
                grant.purpose == "connection"
                and completion_ceiling != _connection_ceiling(budget, binding)
            )
        ):
            raise ValueError("gateway_probe_grant_bounds_mismatch")
        if row.connection_attempt is not None:
            budget.require_connection_observation(
                row.connection_attempt, binding, issued_at=grant.issued_at
            )
    except (OSError, RuntimeError, LookupError, TypeError, ValueError) as exc:
        raise LLMSettlementOwnershipError("gateway_probe_grant_not_admitted") from exc


async def run_selected_probe(
    *, workspace: Path, model_id: str, base_url: str, verification_dir: Path
) -> dict[str, object]:
    """Use one operator-provisioned stage, without minting grants or funding accounts."""
    import os

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.llm import LLMProducerOperationBinding
    from polisyos.scientist.orchestration.engine import FileBudgetLedger

    from .dispatch_budget import GatewayRouteBudget, GatewayRouteTariff
    from .factory import GatewayLLMConfig, verify_selected_chat, verify_selected_tool

    if not workspace.is_absolute() or workspace.resolve() != workspace:
        raise ValueError("probe_workspace_must_be_absolute")
    selection = workspace / "operator-selection.json"
    owner_lock = workspace / "operator.lock"
    ledger_path = workspace / "scoped-ledger.json"
    operation_path = workspace / "operation.json"
    tariff_path = workspace / "tariff.json"
    paths = (selection, owner_lock, ledger_path, operation_path, tariff_path)
    if any(p.resolve() != p or not p.is_file() for p in paths):
        raise ValueError("probe_workspace_incomplete")
    cas_root = workspace / "scoped-cas"
    if cas_root.resolve() != cas_root or not cas_root.is_dir():
        raise ValueError("probe_workspace_cas_missing")
    config = GatewayLLMConfig.from_env(probe_selection_path=selection)
    if (
        config is None
        or config.base_url != base_url
        or config.max_retries
        or config.fallback_urls
        or verification_dir.resolve()
        != Path(
            os.getenv("POLISYOS_PROVIDER_VERIFICATION_DIR") or ".polisyos/provider_verification"
        ).resolve()
    ):
        raise ValueError("probe_runner_config_mismatch")
    binding = LLMProducerOperationBinding.model_validate_json(operation_path.read_bytes())
    tariff = GatewayRouteTariff.model_validate_json(tariff_path.read_bytes())
    if (
        binding.permission_ref.kind != GRANT_KIND
        or binding.permission_ref != selected_probe_grant(selection)
        or tariff.provider_route != base_url
        or tariff.model != model_id
        or config._selected_profile(binding.profile_id).model_id != model_id
    ):
        raise ValueError("probe_runner_recipient_mismatch")
    budget = GatewayRouteBudget(
        FileBudgetLedger(ledger_path),
        FileSystemCAS(cas_root),
        tariff,
        binding.spend_identity,
        1,
        operation_binding=binding,
    )

    @contextmanager
    def hold_selection() -> Iterator[None]:
        import fcntl

        with owner_lock.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if binding.permission_ref != selected_probe_grant(selection):
                raise ValueError("probe_runner_selection_changed")
            yield

    def admit(dispatch: GatewayDispatch) -> AbstractContextManager[None]:
        if dispatch.operation_binding != binding:
            raise ValueError("probe_runner_operation_changed")
        return hold_selection()

    kind = binding.operation_ref.kind
    verifier = (
        verify_selected_tool
        if kind in {"scientist.gateway.tool_probe", "scientist.gateway.framing_probe"}
        else verify_selected_chat
    )
    result = await verifier(config=config, budget=budget, dispatch_admission=admit)
    event = result.settlement.event
    if not event.physical_attempt_id or not event.physical_payload_sha256:
        raise ValueError("probe_runner_missing_attempt")
    record = budget.read_admitted(event.physical_attempt_id, event.physical_payload_sha256)
    if record.selected_observation_ref is None:
        raise ValueError("probe_runner_observation_missing")
    return {
        "stage": "connection" if kind == _CONNECTION else "functional",
        "operation": kind,
        "profile_id": binding.profile_id,
        "model_id": model_id,
        "attempt_id": event.physical_attempt_id,
        "grant": binding.permission_ref.model_dump(mode="json"),
        "observation": record.selected_observation_ref.model_dump(mode="json"),
        "reservation_status": record.status,
        "charge_status": "settled" if record.status == "settled" else "unknown",
        "charge_usd": str(record.actual_amount) if record.actual_amount is not None else None,
        "unresolved_by_construction": ["external_invoice", "unmeasured_capabilities"],
    }
