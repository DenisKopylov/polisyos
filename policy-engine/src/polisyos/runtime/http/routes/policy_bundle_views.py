"""Serve role-bound reads of a selected policy edition."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, Query, Request, Response

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactIntegrityError,
    ArtifactOwnershipError,
    ArtifactRef,
    artifact_ref_identity_key,
)
from polisyos.core.security import tenant_scope
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    enforce_artifact_tenant_access,
    enforce_run_tenant_access,
    get_runtime_api_context,
    record_data_access_audit,
    require_access_scope,
)
from polisyos.runtime.http.errors import bad_request, conflict, forbidden, not_found
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.policy_bundle_view import (
    POLICY_VIEW_RESOURCE,
    PolicyBundleView,
    PolicyBundleViewRefusedError,
    policy_bundle_audience,
    read_policy_bundle_view,
)
from polisyos.runtime.http.services.source_retirement import prepare_source_delivery

if TYPE_CHECKING:
    from polisyos.runtime.http.services.run_index import IndexedRunRecord

router = APIRouter(prefix="/api/v1/artifacts", tags=["runtime-artifacts"])
_CONTEXT = Depends(get_runtime_api_context)
_EXACT_PROFILE = Query(
    description="The exact manifest profile of the decision packet.",
    pattern=r"^sha256:[0-9a-f]{64}$",
)
_READ = require_action_permission(
    RuntimePermission.RUNS_VIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind=POLICY_VIEW_RESOURCE,
        path_parameter="artifact_id",
        allow_empty_body=True,
    ),
)
_VIEW_EXAMPLE = PolicyBundleView.model_validate(
    {
        "audience": "reader",
        "selected_packet": {
            "artifact_id": "sha256:" + "1" * 64,
            "manifest_profile_sha256": "sha256:" + "2" * 64,
            "kind": "scientist.decision_packet",
            "media_type": "application/json",
        },
        "selected_bundle": {
            "artifact_id": "sha256:" + "3" * 64,
            "manifest_profile_sha256": "sha256:" + "4" * 64,
            "kind": "scientist.policy_artifact_bundle",
            "media_type": "application/json",
        },
        "selected_bundle_created_at": "2026-10-06T14:23:01Z",
        "candidate_id": "transit-pilot",
        "title": "Transit pilot",
        "executive_summary": "The candidate covers the first quarter of the local transit pilot.",
        "candidate_readiness": "research_artifact",
        "validity": {
            "issue_status": "active",
            "issue_evaluated_at": "2026-10-06T14:26:14Z",
            "current_status": "stale",
            "current_evaluated_at": "2026-10-07T09:12:47Z",
            "current_review_required": True,
        },
        "next_action": "review_basis",
        "uncertainty": ["Applying the design outside the pilot is unverified."],
    }
).model_dump(mode="json")


@router.get(
    "/{artifact_id}/policy-view",
    operation_id="get_policy_bundle_view",
    response_model=PolicyBundleView,
    dependencies=[Depends(_READ)],
    responses={
        200: {
            "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}},
            "content": {"application/json": {"example": _VIEW_EXAMPLE}},
        },
    },
)
def get_policy_bundle_view(
    artifact_id: str,
    request: Request,
    response: Response,
    manifest_profile_sha256: str = _EXACT_PROFILE,
    ctx: RuntimeApiContext = _CONTEXT,
) -> PolicyBundleView:
    """Read one policy edition with current effective role and source rights."""
    try:
        packet_id = ArtifactID.model_validate(artifact_id)
    except ValueError as exc:
        raise bad_request("Invalid artifact id", code="invalid_artifact_id") from exc
    if str(packet_id) != artifact_id:
        raise bad_request("Use the canonical artifact id", code="invalid_artifact_id")
    if len(request.query_params.getlist("manifest_profile_sha256")) != 1:
        raise bad_request("Select one exact manifest profile", code="ambiguous_manifest_profile")

    enforce_artifact_tenant_access(
        request,
        ctx=ctx,
        artifact_id=packet_id,
        selected_manifest_profile_sha256=manifest_profile_sha256,
    )
    scope = require_access_scope(request)
    try:
        audience = policy_bundle_audience(scope)
    except PolicyBundleViewRefusedError as exc:
        raise forbidden(
            "The current recipient has no policy bundle view",
            code="policy_bundle_audience_unavailable",
        ) from exc
    packet_ref = ArtifactRef(
        artifact_id=packet_id,
        kind="scientist.decision_packet",
        media_type="application/json",
        manifest_profile_sha256=manifest_profile_sha256,
    )
    resolved_run: IndexedRunRecord | None = None

    def check_current_policy_projection() -> None:
        """Keep role and DecisionPacket validity current through HTTP egress."""
        nonlocal resolved_run
        try:
            current_audience = policy_bundle_audience(require_access_scope(request))
        except PolicyBundleViewRefusedError as exc:
            raise forbidden(
                "The current recipient has no policy bundle view",
                code="policy_bundle_audience_unavailable",
            ) from exc
        if current_audience is not audience:
            raise forbidden(
                "The recipient's policy bundle view changed before delivery",
                code="policy_bundle_audience_changed",
            )
        if resolved_run is None:
            raise conflict(
                "The decision basis was not established before delivery",
                code="policy_bundle_run_binding_missing",
            )
        try:
            with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
                current_run = ctx.run_index.get_run(resolved_run.run_id)
        except (KeyError, ValueError) as exc:
            raise conflict(
                "The selected decision changed before delivery",
                code="policy_bundle_validity_changed_during_delivery",
            ) from exc
        enforce_run_tenant_access(request, ctx=ctx, run=current_run)
        if (
            current_run.details.cell_id != scope.cell_id
            or current_run.decision_packet_ref is None
            or artifact_ref_identity_key(current_run.decision_packet_ref)
            != artifact_ref_identity_key(packet_ref)
        ):
            raise conflict(
                "The selected decision binding changed before delivery",
                code="policy_bundle_binding_changed_during_delivery",
            )
        if (
            current_run.details.decision_validity_status
            != resolved_run.details.decision_validity_status
            or current_run.details.decision_review_required
            != resolved_run.details.decision_review_required
            or current_run.details.decision_superseded_by_ref
            != resolved_run.details.decision_superseded_by_ref
        ):
            raise conflict(
                "The selected decision validity changed before delivery",
                code="policy_bundle_validity_changed_during_delivery",
            )

    def admit_source(ref: ArtifactRef) -> None:
        prepare_source_delivery(
            request,
            ref,
            recheck_recipient=True,
            currentness_check=check_current_policy_projection,
        )

    def resolve_run(run_id: str, ref: ArtifactRef) -> IndexedRunRecord:
        nonlocal resolved_run
        run = ctx.run_index.get_run_metadata(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        if (
            run.details.cell_id != scope.cell_id
            or run.decision_packet_ref is None
            or artifact_ref_identity_key(run.decision_packet_ref) != artifact_ref_identity_key(ref)
        ):
            raise PolicyBundleViewRefusedError("policy_bundle_run_binding_invalid")
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            resolved_run = ctx.run_index.with_current_validity(run)
        return resolved_run

    try:
        view = read_policy_bundle_view(
            ctx.store,
            packet_ref,
            audience=audience,
            resolve_run=resolve_run,
            admit_source=admit_source,
        )
    except (ArtifactOwnershipError, FileNotFoundError, KeyError) as exc:
        raise not_found(
            "The selected policy edition is unavailable", code="policy_bundle_edition_not_found"
        ) from exc
    except (ArtifactIntegrityError, CanonicalProfileRefusalError, ValueError) as exc:
        raise conflict(
            "The exact policy edition could not be verified",
            code="policy_bundle_edition_unverified",
        ) from exc

    record_data_access_audit(
        request,
        resource_id=artifact_id,
        resource_kind=POLICY_VIEW_RESOURCE,
        outcome="prepared",
        metadata={"audience": audience.value},
    )
    response.headers["Cache-Control"] = "no-store"
    return view


__all__ = ["router"]
