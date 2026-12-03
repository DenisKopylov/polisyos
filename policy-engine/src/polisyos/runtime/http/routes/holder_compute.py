"""Accept a signed receipt from an authorized holder-side Fabric computation."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated, Literal, cast

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from polisyos.core.artifacts import ArtifactOwnershipError, ArtifactRef
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.fabric import (
    HolderComputeQuery,
    HolderComputeReceiver,
    SignedHolderComputeReceipt,
    SourceAccessRefusal,
)
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import RuntimeApiContext, get_runtime_api_context
from polisyos.runtime.http.errors import forbidden, not_found
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.routes.private_sources import (
    mark_source_grant_response,
    require_source_profile,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import CoreJSONArtifactStore

holder_compute_router = APIRouter(prefix="/api/v1/fabric/holder-compute", tags=["runtime-fabric"])
_CONTEXT = Depends(get_runtime_api_context)
_SELECTORS = ("query", "receipt")
_RECEIVE = require_action_permission(
    RuntimePermission.EVIDENCE_RESOLVE,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.fabric.holder_compute.receive",
        selector_fields=_SELECTORS,
        required_selector_fields=_SELECTORS,
    ),
)
_COMPARISON_SELECTORS = ("query", "receipt_ref", "unit", "target")
_COMPARE = require_action_permission(
    RuntimePermission.EVIDENCE_RESOLVE,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.fabric.holder_compute.compare_to_target",
        selector_fields=_COMPARISON_SELECTORS,
        required_selector_fields=_COMPARISON_SELECTORS,
    ),
)
_Unit = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.:@-]{1,128}$")]


class HolderComputeReceiveRequest(BaseModel):
    """Exact holder query and its independently signed receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    query: HolderComputeQuery
    receipt: SignedHolderComputeReceipt

    @field_validator("receipt", mode="before")
    @classmethod
    def _validate_receipt_json(cls, value: object) -> object:
        if type(value) is dict:
            return SignedHolderComputeReceipt.model_validate_json(json.dumps(value))
        return value


class HolderComputeReceiptRef(SelectedArtifactRef):
    """Identify the precise admitted manifest of a signed holder aggregate."""

    kind: Literal["fabric.holder_compute_receipt"] = "fabric.holder_compute_receipt"
    media_type: Literal["application/json"] = "application/json"


class CompareHolderAggregateToTargetRequest(BaseModel):
    """Select an admitted measurement and supply a planning target in its unit."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    query: HolderComputeQuery
    receipt_ref: HolderComputeReceiptRef
    unit: _Unit
    target: int = Field(ge=-(10**15), le=10**15)


class HolderAggregateTargetComparison(BaseModel):
    """Project the measured difference or the holder's non-disclosing status."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    receipt_ref: HolderComputeReceiptRef
    unit: _Unit
    target: int
    state: Literal["complete", "suppressed"]
    observed_total: int | None
    difference: int | None
    reason: Literal["insufficient_protected_units"] | None


def _receiver(request: Request) -> HolderComputeReceiver:
    receiver = getattr(request.app.state, "runtime_holder_compute_receiver", None)
    if type(receiver) is not HolderComputeReceiver:
        raise not_found("Holder computation is unavailable in this runtime profile.")
    return receiver


@holder_compute_router.post(
    "/receive",
    operation_id="receive_fabric_holder_compute",
    response_model=ArtifactRef,
    dependencies=[Depends(_RECEIVE)],
)
def receive_fabric_holder_compute(
    body: HolderComputeReceiveRequest, request: Request, ctx: RuntimeApiContext = _CONTEXT
) -> ArtifactRef:
    """Verify and store one holder aggregate for the exact current recipient."""
    receiver = _receiver(request)
    scope = require_source_profile(request, body.query.use)
    try:
        result = receiver.admit(
            scope, body.query, body.receipt, store=cast("CoreJSONArtifactStore", ctx.store)
        )
    except SourceAccessRefusal as exc:
        raise forbidden("The holder result is unavailable for this use.") from exc
    mark_source_grant_response(
        request, receiver, body.query.use, ("compute", "derive", "store", "release")
    )
    return result


@holder_compute_router.post(
    "/compare-to-target",
    operation_id="compare_fabric_holder_aggregate_to_target",
    response_model=HolderAggregateTargetComparison,
    dependencies=[Depends(_COMPARE)],
)
def compare_fabric_holder_aggregate_to_target(
    body: CompareHolderAggregateToTargetRequest,
    request: Request,
    ctx: RuntimeApiContext = _CONTEXT,
) -> HolderAggregateTargetComparison:
    """Compare one currently admitted holder result with the recipient's planning target."""
    receiver = _receiver(request)
    scope = require_source_profile(request, body.query.use)
    try:
        aggregate = receiver.read_for_comparison(
            scope,
            body.query,
            ArtifactRef.model_validate(body.receipt_ref.model_dump()),
            unit=body.unit,
            store=cast("CoreJSONArtifactStore", ctx.store),
        )
    except (ArtifactOwnershipError, FileNotFoundError, ValueError) as exc:
        raise forbidden("The holder result is unavailable for this use.") from exc
    mark_source_grant_response(request, receiver, body.query.use, ("compute", "derive", "release"))
    return HolderAggregateTargetComparison(
        receipt_ref=body.receipt_ref,
        unit=body.unit,
        target=body.target,
        state=aggregate.state,
        observed_total=aggregate.total,
        difference=aggregate.total - body.target if aggregate.total is not None else None,
        reason=aggregate.reason,
    )
