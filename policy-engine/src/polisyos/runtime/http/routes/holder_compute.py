"""Accept a signed receipt from an authorized holder-side Fabric computation."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, field_validator

from polisyos.core.artifacts import ArtifactRef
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
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    get_runtime_api_context,
    require_access_scope,
)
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
    receiver = getattr(request.app.state, "runtime_holder_compute_receiver", None)
    if type(receiver) is not HolderComputeReceiver:
        raise not_found("Holder computation is unavailable in this runtime profile.")
    require_source_profile(request, body.query.use)
    scope = require_access_scope(request)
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
