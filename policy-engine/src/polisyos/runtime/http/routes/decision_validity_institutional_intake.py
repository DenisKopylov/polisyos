"""Authenticated bridge from verified institutional intake to packet validity."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.contracts.decision_validity import DecisionValidityEvaluation
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    enforce_artifact_tenant_access,
    get_runtime_api_context,
    require_access_cell_id,
    require_access_scope,
    set_authz_resource,
)
from polisyos.runtime.http.errors import conflict, forbidden, service_unavailable
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.step_up import StepUpClass, require_step_up

router = APIRouter(prefix="/api/v1/control/decision-validity", tags=["runtime-decision-validity"])

_AUTHZ = require_action_permission(
    RuntimePermission.DECISIONS_VALIDITY_PUBLISH,
    ResourceBindingSpec(
        source=ResourceBindingSource.REQUEST_COMPOSITE,
        resource_kind="runtime.decision_validity.event",
        selector_fields=("packet_ref", "intake_result_ref"),
    ),
)
_PUBLISH_STEP_UP = require_step_up(StepUpClass.PUBLICATION)


class InstitutionalIntakeSelection(SelectedArtifactRef):
    """Select one exact, profiled institutional intake result."""

    kind: Literal["runtime.quality.institutional_event_intake"]
    media_type: Literal["application/json"]


class InstitutionalIntakeApplyRequest(BaseModel):
    """Bind a verified intake result to one tenant-owned decision packet."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    packet_ref: ArtifactID
    intake_result_ref: InstitutionalIntakeSelection


@router.post(
    "/packets/{packet_ref}/institutional-intakes",
    response_model=list[DecisionValidityEvaluation],
    operation_id="apply_institutional_event_intake",
    summary="Apply a verified institutional intake to decision validity",
    dependencies=[Depends(_AUTHZ), Depends(_PUBLISH_STEP_UP)],
)
def apply_institutional_event_intake(
    packet_ref: Annotated[str, Path(min_length=7, max_length=80)],
    body: InstitutionalIntakeApplyRequest,
    request: Request,
    ctx: Annotated[RuntimeApiContext, Depends(get_runtime_api_context)],
) -> list[DecisionValidityEvaluation]:
    """Apply only intake evidence reverified by the configured institutional reader."""
    try:
        parsed_packet_ref = ArtifactID(packet_ref)
    except ValueError as exc:
        raise conflict(
            "The decision packet reference is invalid",
            code="decision_institutional_packet_ref_invalid",
        ) from exc
    scope = require_access_scope(request)
    cell_id = require_access_cell_id(request, scope=scope)
    if parsed_packet_ref != body.packet_ref:
        raise conflict(
            "The request packet does not match its resource path",
            code="decision_institutional_packet_path_mismatch",
        )
    tenant_id = enforce_artifact_tenant_access(
        request,
        ctx=ctx,
        artifact_id=parsed_packet_ref,
    )
    if tenant_id != scope.tenant_id:
        raise forbidden(
            "The decision packet is outside the authenticated tenant",
            code="decision_institutional_packet_tenant_mismatch",
        )
    set_authz_resource(
        request,
        tenant_id=tenant_id,
        kind="control.apply_institutional_event_intake",
        artifact_id=str(parsed_packet_ref),
    )
    container = getattr(request.app.state, "runtime_container", None)
    service = getattr(container, "decision_validity_service", None)
    apply_intake = getattr(service, "apply_institutional_event_intake", None)
    if not callable(apply_intake):
        raise service_unavailable(
            "Institutional decision-validity intake is unavailable",
            code="decision_institutional_intake_owner_not_configured",
        )
    try:
        selected_intake_ref = ArtifactRef.model_validate(
            body.intake_result_ref.model_dump(mode="python")
        )
        evaluations = apply_intake(
            str(parsed_packet_ref),
            selected_intake_ref,
            expected_tenant_id=scope.tenant_id,
            expected_cell_id=cell_id,
        )
    except ValueError as exc:
        code = str(exc) or "decision_institutional_intake_not_admitted"
        if code == "decision_institutional_intake_reader_not_configured":
            raise service_unavailable(
                "Institutional decision-validity intake is not configured",
                code=code,
            ) from exc
        if "scope_" in code or ("authenticated_" in code and code.endswith("_mismatch")):
            raise forbidden(
                "The selected institutional evidence is outside the packet scope",
                code=code,
            ) from exc
        raise conflict(
            "The institutional intake could not be admitted for this packet",
            code=code,
        ) from exc
    return list(evaluations)
