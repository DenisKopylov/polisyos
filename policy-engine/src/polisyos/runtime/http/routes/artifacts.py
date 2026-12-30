"""Public routes artifacts module API."""

from __future__ import annotations

import codecs
import hashlib
import json
import mimetypes
import re
from dataclasses import dataclass, replace
from datetime import datetime
from io import BytesIO
from typing import TYPE_CHECKING, Any, Literal, cast

from polisyos.common.canonical_profile import (
    CanonicalProfileDeclaration,
    CanonicalProfileRefusalError,
)
from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactIntegrityError,
    ArtifactManifest,
    ArtifactMemberReadBoundsError,
    ArtifactOwnershipError,
    ArtifactRef,
    ArtifactUnavailableError,
    CoreJsonManifestBoundedRead,
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    InputRef,
    SegmentedArtifactProfile,
    SelectedProfileVerificationReader,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    enforce_core_json_structure_bounds,
    read_core_input_manifest_profile_bounded,
    read_core_manifest_profile_bounded,
)
from polisyos.core.contracts import ARTIFACT_PREVIEW_MAX_BYTES, DecisionValidityEvaluation
from polisyos.core.contracts.runtime import (
    ArtifactBatchRequest,
    ArtifactBatchResponse,
    ArtifactContentResponse,
    ArtifactLineageResponse,
    ArtifactManifestResponse,
    ArtifactSchemaResponse,
    BureaucraticDocument,
    BureaucraticDraftArtifact,
    BureaucraticDraftExportResponse,
    BureaucraticDraftSaveRequest,
    BureaucraticDraftVersionResponse,
    BureaucraticEditablePath,
    BureaucraticExportFormat,
    BureaucraticExportResponse,
    BureaucraticGenre,
    BureaucraticRenderRequest,
    BureaucraticRenderResponse,
    PredictiveCoverageDiagnosticPreview,
    TemporalScope,
)
from polisyos.core.security import AccessScope, tenant_scope
from polisyos.runtime.http.artifact_handoff import (
    DECISION_GRADE_PROTECTED_KINDS,
    DECISION_GRADE_ROOT_KIND,
    DECISION_SEGMENT_ROOT_SCHEMA,
    ArtifactHandoffClosedError,
    DecisionGradeSegmentBinding,
    decision_grade_export_digest,
    mark_artifact_census,
    mark_decision_grade_census,
)
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    build_meta,
    enforce_artifact_tenant_access,
    enforce_run_tenant_access,
    get_access_scope,
    get_runtime_api_context,
    parse_artifact_ids,
    record_data_access_audit,
    require_access_scope,
    set_authz_resource,
)
from polisyos.runtime.http.errors import (
    RuntimeHTTPError,
    bad_request,
    conflict,
    forbidden,
    not_acceptable,
    not_found,
    service_unavailable,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resilience import _apply_guarded_artifact_profile_census
from polisyos.runtime.http.resource_limits import (
    artifact_profile_census_limits,
    decision_grade_read_limits,
    preview_limit,
    raw_json_structure_limits,
    raw_semantic_limit,
)
from polisyos.runtime.http.response_policies import (
    add_artifact_link_relations,
    build_artifact_etag,
    build_not_modified_response,
    set_artifact_view_headers,
)
from polisyos.runtime.http.routes._export_replay import bind_export_replay_or_conflict
from polisyos.runtime.http.services.artifact_inspector import (
    CORE_TAG_POLICY_ID,
    INSPECTOR_BOUNDED_READ_POLICY_ID,
    INSPECTOR_JSON_MAX_DEPTH,
    INSPECTOR_JSON_MAX_ELEMENTS,
    INSPECTOR_MANIFEST_MAX_BYTES,
    SCHEMA_INSPECTION_POLICY_ID,
    ArtifactSurfaceAdmissionError,
    BenchmarkEvaluationAccountingRefusedError,
    is_benchmark_evaluation_artifact_kind,
)
from polisyos.runtime.http.services.bureaucratic_docx import (
    BureaucraticDocxUnavailableError,
    render_editable_policy_draft_docx,
)
from polisyos.runtime.http.services.bureaucratic_rendering import (
    BureaucraticDraftConflictError,
    BureaucraticDraftUnavailableError,
    BureaucraticExportFormatUnavailableError,
    render_document_html,
)
from polisyos.runtime.http.services.distributional_histogram import (
    DistributionalHistogramOwnerError,
    DistributionalHistogramRunOwner,
    DistributionalHistogramSourceLimitError,
    distributional_histogram_preview,
    load_distributional_histogram_run_owner,
)
from polisyos.runtime.http.services.export_replay import EXPORT_REPLAY_RESPONSE_HEADERS
from polisyos.runtime.http.services.migration_inspection import (
    MigrationInspectionRefusedError,
    migration_surface,
)
from polisyos.runtime.http.services.policy_bundle_view import (
    PolicyBundleAudience,
    PolicyBundleViewRefusedError,
    policy_bundle_audience,
)
from polisyos.runtime.http.services.source_retirement import (
    prepare_source_delivery,
    source_delivery_marked,
)
from polisyos.runtime.http.temporary_artifact_egress import prepare_temporary_artifact_read
from polisyos.runtime.quality.authority import authority_surface_decision
from polisyos.runtime.quality.technical_inspection_evidence import (
    TECHNICAL_INSPECTION_EVIDENCE_KIND,
    TECHNICAL_INSPECTION_EVIDENCE_MEDIA_TYPE,
    TECHNICAL_INSPECTION_PURPOSE,
)

_CANDIDATE_DESCRIPTIVE_PROJECTION_SCAN_SCOPE = "dashboard/public/export packets"
_CLOSED_DECISION_GRADE_SEGMENT_KINDS = frozenset(
    {
        "scientist.decision_grade_export.segment",
        "scientist.decision_grade_export.segment_index",
    }
)

_TEMPORARY_ARTIFACT_GRANT_PARAMETERS = {
    "parameters": [
        {
            "name": "X-PolicyOS-Artifact-Grant",
            "in": "header",
            "required": False,
            "description": "Exact local grant for a deployment-authorized temporary reader.",
            "schema": {"type": "string"},
        },
        {
            "name": "X-PolicyOS-Artifact-Purpose",
            "in": "header",
            "required": False,
            "description": "Purpose named by the exact local grant.",
            "schema": {"type": "string"},
        },
    ]
}

_ARTIFACT_PROFILE_RESOLUTION_RESPONSES = {
    409: {
        "description": (
            "A route-specific conflict or refusal; the response code identifies the cause."
        ),
        "content": {
            "application/problem+json": {
                "schema": {"$ref": "#/components/schemas/RuntimeApiProblem"}
            }
        },
    }
}

# Persisted content address of the captured fabric.data_snapshot documentation example.
_BATCH_EXAMPLE_ARTIFACT_ID = ArtifactID.from_sha256_hex(
    "80285685466288cb9ef413d6960e0721fd7c96962befa62c36aaf2e2b064f084"
)
_BATCH_EXAMPLE_ARTIFACT_ROUTE = f"/api/v1/artifacts/{_BATCH_EXAMPLE_ARTIFACT_ID}"
_ARTIFACT_BATCH_RESPONSES = {
    409: {
        "description": (
            "The batch is refused when manifest-read usage cannot establish its byte budget "
            "or composed surface admission blocks a selected artifact."
        ),
        "content": {
            "application/problem+json": {
                "schema": {"$ref": "#/components/schemas/RuntimeApiProblem"},
                "examples": {
                    "manifest_read_budget_exceeded": {
                        "summary": "Measured manifest reads exceed the batch byte budget.",
                        "value": {
                            "type": "about:blank",
                            "title": "Conflict",
                            "status": 409,
                            "detail": (
                                "The selected artifact manifest reads exceed or cannot prove "
                                "the batch byte budget."
                            ),
                            "code": "artifact_batch_manifest_read_budget_exceeded",
                            "instance": "/api/v1/artifacts/batch",
                            "request_id": "req_artifact_batch_budget",
                            "error": "artifact_batch_manifest_read_budget_exceeded",
                            "status_code": 409,
                            "extensions": {
                                "artifact_ref_or_route": _BATCH_EXAMPLE_ARTIFACT_ROUTE,
                                "requested_id_count": 1,
                                "limit_source_bytes": 2000000,
                                "consumed_source_bytes": 1999999,
                                "observed_source_bytes": 2,
                            },
                        },
                    },
                    "manifest_read_usage_unavailable": {
                        "summary": (
                            "The Core read did not provide a trustworthy byte-usage receipt."
                        ),
                        "value": {
                            "type": "about:blank",
                            "title": "Conflict",
                            "status": 409,
                            "detail": (
                                "The selected artifact manifest reads exceed or cannot prove "
                                "the batch byte budget."
                            ),
                            "code": "artifact_batch_manifest_read_usage_unavailable",
                            "instance": "/api/v1/artifacts/batch",
                            "request_id": "req_artifact_batch_usage",
                            "error": "artifact_batch_manifest_read_usage_unavailable",
                            "status_code": 409,
                            "extensions": {
                                "artifact_ref_or_route": _BATCH_EXAMPLE_ARTIFACT_ROUTE,
                                "requested_id_count": 1,
                                "limit_source_bytes": 2000000,
                                "consumed_source_bytes": 4096,
                                "observed_source_bytes": None,
                            },
                        },
                    },
                    "surface_admission_blocked": {
                        "summary": "A selected artifact is blocked by surface admission.",
                        "value": {
                            "type": "about:blank",
                            "title": "Conflict",
                            "status": 409,
                            "detail": (
                                "Artifact surface blocked or downgraded by composed authority "
                                "surface admission."
                            ),
                            "code": "authority_surface_admission_blocked",
                            "instance": "/api/v1/artifacts/batch",
                            "request_id": "req_artifact_batch_admission",
                            "error": "authority_surface_admission_blocked",
                            "status_code": 409,
                        },
                    },
                },
            }
        },
    }
}

_BUREAUCRATIC_OBSERVATION_TIMESTAMP = re.compile(
    r"(?:Дата формування|Час створення проєкту|Draft rendered at): "
    + r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    + r"(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
)


def _single_manifest_profile_selection(
    request: Request,
    parsed_value: str | None,
) -> str | None:
    """Reject repeated profile selectors instead of choosing one value."""
    values = request.query_params.getlist("manifest_profile_sha256")
    if len(values) > 1:
        raise bad_request(
            "manifest_profile_sha256 must be supplied at most once",
            code="ambiguous_manifest_profile_selector",
        )
    if not values:
        return None
    if values[0] != parsed_value:
        raise bad_request(
            "manifest_profile_sha256 did not resolve to the supplied selector",
            code="invalid_manifest_profile_selector",
        )
    return parsed_value


def _technical_inspection_evidence_selection(
    request: Request, evidence_id: str | None, evidence_profile: str | None
) -> ArtifactRef | None:
    """Accept only an explicit, unambiguous full selected evidence reference."""
    for key in ("technical_inspection_evidence_id", "technical_inspection_evidence_profile_sha256"):
        if len(request.query_params.getlist(key)) > 1:
            raise bad_request(
                "Repeated inspection evidence selector", code="ambiguous_inspection_evidence"
            )
    if evidence_id is None and evidence_profile is None:
        return None
    if evidence_id is None or evidence_profile is None:
        raise bad_request(
            "Both inspection evidence selectors are required", code="incomplete_inspection_evidence"
        )
    return ArtifactRef(
        artifact_id=_parse_artifact_id(evidence_id),
        kind=TECHNICAL_INSPECTION_EVIDENCE_KIND,
        media_type=TECHNICAL_INSPECTION_EVIDENCE_MEDIA_TYPE,
        manifest_profile_sha256=evidence_profile,
    )


def _artifact_ref_for_manifest(manifest: ArtifactManifest) -> ArtifactRef:
    """Bind a route's selected CAS manifest to its exact artifact reference."""
    return ArtifactRef(
        artifact_id=manifest.artifact_id,
        kind=manifest.kind,
        media_type=manifest.media_type,
        manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
    )


def _is_json_artifact_media_type(media_type: str) -> bool:
    """Match the inspector's JSON representation classifier, including +json."""
    normalized = media_type.lower()
    return normalized == "application/json" or normalized.endswith("+json")


def _require_json_artifact_profile(
    manifest: ArtifactManifest,
    declaration: CanonicalProfileDeclaration,
) -> None:
    """Require a verified profile only when the selected representation is JSON."""
    if not _is_json_artifact_media_type(manifest.media_type):
        return
    if declaration.status == "absent":
        raise CanonicalProfileRefusalError("canon_profile_absent")
    if declaration.status != "declared":
        raise CanonicalProfileRefusalError("canon_profile_not_verified")


def _canonical_profile_conflict(
    exc: CanonicalProfileRefusalError,
    *,
    artifact_ref_or_route: str,
) -> Exception:
    """Map exact owner refusals and typed absence separately from profile conflicts."""
    if isinstance(exc, CoreJsonReadBoundsRefusalError):
        if exc.original_exception_type == "ArtifactOwnershipError":
            return not_found(
                "Selected artifact manifest profile is unavailable",
                code="artifact_manifest_profile_not_found",
            )
        if exc.code == "selected_artifact_not_found":
            return not_found("Artifact not found", code="artifact_not_found")
    return conflict(
        "The selected artifact canon profile is malformed or does not reproduce its bytes",
        code=exc.code,
        extensions={"artifact_ref_or_route": artifact_ref_or_route},
    )


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import APIRouter, Depends, Query, Request, Response

    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.contracts import DistributionalHistogramPreview
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import APIRouter, Depends, Query, Request, Response
    except ModuleNotFoundError:  # pragma: no cover
        APIRouter = cast("Any", None)
        Depends = cast("Any", None)
        Query = cast("Any", None)
        Request = cast("Any", Any)
        Response = cast("Any", Any)


def _build_router() -> APIRouter:
    if APIRouter is None:  # pragma: no cover - runtime dependency guard
        raise RuntimeError("runtime HTTP routes require FastAPI to be installed")
    return APIRouter(prefix="/api/v1/artifacts", tags=["runtime-artifacts"])


router = _build_router()
_GET_ARTIFACT_BATCH_AUTHZ = require_action_permission(
    RuntimePermission.ARTIFACTS_BATCH_READ,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_BATCH,
        resource_kind="runtime.artifact.batch",
        body_field="artifact_ids",
    ),
)
_RENDER_BUREAUCRATIC_ARTIFACT_AUTHZ = require_action_permission(
    RuntimePermission.ARTIFACTS_RENDER,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.artifact.bureaucratic_render",
        path_parameter="packet_id",
    ),
)
_BUREAUCRATIC_DRAFT_AUTHZ = require_action_permission(
    RuntimePermission.ARTIFACTS_RENDER,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.artifact_bureaucratic_draft",
        path_parameter="packet_id",
    ),
)
_BUREAUCRATIC_DRAFT_READ_AUTHZ = require_action_permission(
    RuntimePermission.ARTIFACTS_RENDER,
    ResourceBindingSpec(
        source=ResourceBindingSource.OWNED_EXISTING_PATH,
        resource_kind="runtime.artifact_bureaucratic_draft",
        path_parameter="packet_id",
        allow_empty_body=True,
    ),
)


def _prepare_artifact_inspector_delivery(
    request: Request,
    selected_ref: ArtifactRef,
    *,
    purpose: str | None = None,
    review_audience: str | None = None,
    recheck_recipient: bool = False,
) -> None:
    """Keep direct links to the unprojected policy basis in the expert view."""
    restricted = selected_ref.kind in {"scientist.policy_artifact_bundle", "scientist.policy_brief"}
    if restricted:
        try:
            audience = policy_bundle_audience(require_access_scope(request))
        except PolicyBundleViewRefusedError:
            audience = None
        if audience != PolicyBundleAudience.EXPERT:
            raise forbidden(
                "The current recipient can request a policy edition view",
                code="policy_bundle_raw_basis_forbidden",
            )
    prepare_source_delivery(
        request,
        selected_ref,
        purpose=purpose,
        recheck_recipient=restricted or review_audience is not None or recheck_recipient,
        review_audience=review_audience,
    )


if router is not None:

    @router.post(
        "/batch",
        response_model=ArtifactBatchResponse,
        operation_id="get_artifact_batch",
        responses=_ARTIFACT_BATCH_RESPONSES,
        dependencies=[Depends(_GET_ARTIFACT_BATCH_AUTHZ)],
    )
    def get_artifact_batch(
        body: ArtifactBatchRequest,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> ArtifactBatchResponse:
        parsed_ids = _parse_artifact_ids(body.artifact_ids)
        views = []
        manifest_read_budget = _new_artifact_batch_manifest_read_budget(len(parsed_ids))
        for parsed_id in parsed_ids:
            tenant_id = enforce_artifact_tenant_access(request, ctx=ctx, artifact_id=parsed_id)
            set_authz_resource(
                request,
                tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
                kind="runtime.artifact_manifest_batch",
                artifact_id=str(parsed_id),
            )
            try:
                manifest_read = _resolve_selected_artifact_manifest(
                    ctx.store,
                    parsed_id,
                    None,
                    artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}",
                    read_budget=manifest_read_budget,
                )
                manifest = manifest_read.manifest
                _prepare_artifact_inspector_delivery(request, _artifact_ref_for_manifest(manifest))
                _require_json_artifact_profile(manifest, manifest_read.declaration)
                _ensure_surface_admission_allowed(
                    manifest.model_dump(mode="json"),
                    artifact_ref_or_route=f"cas-manifest://{parsed_id}",
                    surface="artifact",
                    scope="CAS manifests",
                    artifact_store=ctx.store,
                    artifact_id=parsed_id,
                )
                view = ctx.artifacts.get_manifest_view(parsed_id, manifest=manifest)
                _ensure_surface_admission_allowed(
                    view.model_dump(mode="json"),
                    artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}",
                    surface="dashboard",
                    scope="dashboard/public/export packets",
                    artifact_store=ctx.store,
                    artifact_id=parsed_id,
                )
                views.append(view)
            except FileNotFoundError as exc:
                raise not_found(str(exc), code="artifact_not_found") from exc
            except ArtifactSurfaceAdmissionError as exc:
                raise _artifact_surface_admission_conflict(
                    exc,
                    artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}",
                ) from exc
        record_data_access_audit(
            request,
            resource_id="artifact.batch",
            tenant_id=getattr(request.state, "tenant_id", None),
            metadata={"count": len(views)},
        )
        return ArtifactBatchResponse(meta=build_meta(request), artifacts=views)

    @router.get(
        "/{artifact_id}",
        response_model=ArtifactManifestResponse,
        operation_id="get_artifact_manifest",
        responses=_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
    )
    def get_artifact_manifest(
        artifact_id: str,
        request: Request,
        response: Response,
        manifest_profile_sha256: str | None = Query(
            default=None,
            description=(
                "Optional exact manifest profile. Supply at most once; repeated values are "
                "ambiguous and rejected."
            ),
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> ArtifactManifestResponse | Response:
        manifest_profile_sha256 = _single_manifest_profile_selection(
            request,
            manifest_profile_sha256,
        )
        parsed_id = _parse_artifact_id(artifact_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=manifest_profile_sha256,
        )
        set_authz_resource(
            request,
            tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
            kind="runtime.artifact_manifest",
            artifact_id=str(parsed_id),
        )
        try:
            manifest_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                manifest_profile_sha256,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}",
                migration_metadata=True,
            )
            manifest = manifest_read.manifest
            _prepare_artifact_inspector_delivery(request, _artifact_ref_for_manifest(manifest))
            _require_json_artifact_profile(manifest, manifest_read.declaration)
            if not migration_surface(manifest):
                _ensure_surface_admission_allowed(
                    manifest.model_dump(mode="json"),
                    artifact_ref_or_route=f"cas-manifest://{parsed_id}",
                    surface="artifact",
                    scope="CAS manifests",
                    artifact_store=ctx.store,
                    artifact_id=parsed_id,
                    artifact_ref=_artifact_ref_for_manifest(manifest),
                )
            view = ctx.artifacts.get_manifest_view(parsed_id, manifest=manifest)
        except MigrationInspectionRefusedError as exc:
            raise conflict(
                "Selected migration metadata could not be verified",
                code="migration_inspection_refused",
            ) from exc
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        except ArtifactSurfaceAdmissionError as exc:
            raise _artifact_surface_admission_conflict(
                exc,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}",
            ) from exc
        if migration_surface(manifest):
            _ensure_candidate_descriptive_projection_admission_allowed(
                view.model_dump(mode="json"),
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}",
                artifact_store=ctx.store,
                artifact_id=parsed_id,
                artifact_ref=_artifact_ref_for_manifest(manifest),
                refusal_detail="Migration metadata is restricted to verified audit views",
            )
        else:
            _ensure_surface_admission_allowed(
                view.model_dump(mode="json"),
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}",
                surface="dashboard",
                scope="dashboard/public/export packets",
                artifact_store=ctx.store,
                artifact_id=parsed_id,
                artifact_ref=_artifact_ref_for_manifest(manifest),
            )
        etag = build_artifact_etag(
            view.artifact_id,
            view.integrity_sha256,
            "manifest",
            view.manifest_profile_sha256 or "unqualified",
        )
        not_modified = build_not_modified_response(
            request.headers,
            etag=etag,
            last_modified=view.created_at,
            profile_selected=manifest_profile_sha256 is not None,
        )
        if not_modified is not None and not source_delivery_marked(request):
            add_artifact_link_relations(
                not_modified,
                artifact_id=str(parsed_id),
                manifest_profile_sha256=view.manifest_profile_sha256,
            )
            return not_modified
        set_artifact_view_headers(
            response,
            etag=etag,
            last_modified=view.created_at,
            profile_selected=manifest_profile_sha256 is not None,
        )
        add_artifact_link_relations(
            response,
            artifact_id=str(parsed_id),
            manifest_profile_sha256=view.manifest_profile_sha256,
        )
        record_data_access_audit(
            request,
            resource_id=str(parsed_id),
            tenant_id=tenant_id,
        )
        return ArtifactManifestResponse(meta=build_meta(request), artifact=view)

    @router.get(
        "/{artifact_id}/predictive-coverage-diagnostic",
        response_model=PredictiveCoverageDiagnosticPreview,
        operation_id="get_predictive_coverage_diagnostic",
        responses=_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
    )
    def get_predictive_coverage_diagnostic(
        artifact_id: str,
        request: Request,
        response: Response,
        manifest_profile_sha256: str | None = Query(
            default=None,
            description=(
                "Optional exact manifest profile. Supply at most once; repeated values are "
                "ambiguous and rejected."
            ),
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> PredictiveCoverageDiagnosticPreview | Response:
        """Return a reader-materialized predictive diagnostic, never raw report bytes."""
        manifest_profile_sha256 = _single_manifest_profile_selection(
            request,
            manifest_profile_sha256,
        )
        parsed_id = _parse_artifact_id(artifact_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=manifest_profile_sha256,
        )
        set_authz_resource(
            request,
            tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
            kind="runtime.artifact.predictive_coverage_diagnostic",
            artifact_id=str(parsed_id),
        )
        if not ctx.allow_candidate_predictive_diagnostic_surface:
            raise conflict(
                "Predictive coverage diagnostics are not admitted on this server",
                code="predictive_coverage_diagnostic_not_admitted",
            )
        route_ref = f"/api/v1/artifacts/{parsed_id}/predictive-coverage-diagnostic"
        try:
            manifest_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                manifest_profile_sha256,
                artifact_ref_or_route=route_ref,
            )
            manifest = manifest_read.manifest
            selected_ref = _artifact_ref_for_manifest(manifest)
            mark_artifact_census(request, store=ctx.store, ref=selected_ref)
            prepare_source_delivery(request, selected_ref)
            _require_json_artifact_profile(manifest, manifest_read.declaration)
            projection = ctx.artifacts.get_predictive_coverage_diagnostic(
                parsed_id,
                manifest=manifest,
            )
            if projection is None:
                raise conflict(
                    "The selected manifest is not a supported predictive report view",
                    code="predictive_coverage_source_unsupported",
                    extensions={"artifact_ref_or_route": route_ref},
                )
            _ensure_predictive_coverage_diagnostic_admission_allowed(
                projection.model_dump(mode="json"),
                artifact_ref_or_route=route_ref,
                artifact_store=ctx.store,
                artifact_id=parsed_id,
                artifact_ref=_artifact_ref_for_manifest(manifest),
            )
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        except CanonicalProfileRefusalError as exc:
            raise _canonical_profile_conflict(exc, artifact_ref_or_route=route_ref) from exc
        except ArtifactIntegrityError as exc:
            raise conflict(
                "The selected predictive report failed CAS integrity verification",
                code="artifact_integrity_failed",
            ) from exc
        except ArtifactSurfaceAdmissionError as exc:
            raise _artifact_surface_admission_conflict(
                exc,
                artifact_ref_or_route=route_ref,
            ) from exc

        selected_profile = projection.source_manifest_profile_sha256
        etag = build_artifact_etag(
            str(parsed_id),
            manifest.integrity.sha256,
            "predictive-coverage-diagnostic",
            selected_profile,
        )
        not_modified = build_not_modified_response(
            request.headers,
            etag=etag,
            last_modified=manifest.created_at,
            profile_selected=manifest_profile_sha256 is not None,
        )
        if not_modified is not None and not source_delivery_marked(request):
            return not_modified
        set_artifact_view_headers(
            response,
            etag=etag,
            last_modified=manifest.created_at,
            profile_selected=manifest_profile_sha256 is not None,
        )
        response.headers["X-Manifest-Profile-SHA256"] = selected_profile
        record_data_access_audit(
            request,
            resource_id=str(parsed_id),
            tenant_id=tenant_id,
            metadata={
                "representation": "predictive_coverage_diagnostic",
                "manifest_profile_sha256": selected_profile,
                "measurement_status": projection.measurement_status,
            },
        )
        return projection

    @router.get(
        "/{artifact_id}/content",
        response_model=ArtifactContentResponse,
        operation_id="get_artifact_content",
        responses=_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
        openapi_extra=_TEMPORARY_ARTIFACT_GRANT_PARAMETERS,
    )
    def get_artifact_content(
        artifact_id: str,
        request: Request,
        response: Response,
        max_bytes: int | None = Query(default=None, ge=1024, le=ARTIFACT_PREVIEW_MAX_BYTES),
        manifest_profile_sha256: str | None = Query(
            default=None,
            description=(
                "Optional exact manifest profile. Supply at most once; repeated values are "
                "ambiguous and rejected."
            ),
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        technical_inspection_evidence_id: str | None = Query(
            default=None, description="Exact technical-inspection evidence artifact ID."
        ),
        technical_inspection_evidence_profile_sha256: str | None = Query(
            default=None,
            description="Exact selected profile of the technical-inspection evidence.",
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        candidate_causal_preview: bool = Query(
            default=False,
            description="Read the verified causal result of an exact candidate decision packet.",
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> ArtifactContentResponse | Response:
        manifest_profile_sha256 = _single_manifest_profile_selection(
            request,
            manifest_profile_sha256,
        )
        evidence_ref = _technical_inspection_evidence_selection(
            request, technical_inspection_evidence_id, technical_inspection_evidence_profile_sha256
        )
        parsed_id = _parse_artifact_id(artifact_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=manifest_profile_sha256,
        )
        temporary_read = prepare_temporary_artifact_read(
            request, artifact_id=parsed_id, manifest_profile_sha256=manifest_profile_sha256
        )
        if len(request.query_params.getlist("candidate_causal_preview")) > 1:
            raise bad_request(
                "candidate_causal_preview must be supplied at most once",
                code="ambiguous_candidate_causal_preview",
            )
        if candidate_causal_preview and (
            manifest_profile_sha256 is None or evidence_ref is not None
        ):
            raise bad_request(
                "Candidate causal preview requires an exact profile without inspection evidence",
                code="candidate_causal_preview_selection_invalid",
            )
        set_authz_resource(
            request,
            tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
            kind="runtime.artifact_content",
            artifact_id=str(parsed_id),
        )
        route_ref = f"/api/v1/artifacts/{parsed_id}/content"
        try:
            manifest_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                manifest_profile_sha256,
                artifact_ref_or_route=route_ref,
                allow_decision_grade_delivery=True,
            )
            manifest = manifest_read.manifest
            declaration = manifest_read.declaration
            benchmark_evaluation_selection = is_benchmark_evaluation_artifact_kind(manifest.kind)
            if benchmark_evaluation_selection and (
                manifest_profile_sha256 is None
                or evidence_ref is not None
                or temporary_read is not None
            ):
                raise conflict(
                    "Benchmark accounting requires one exact selected CAS profile",
                    code="benchmark_evaluation_exact_profile_required",
                )
            if temporary_read is not None and not _accepts_raw_representation(
                request, media_type=manifest.media_type
            ):
                raise not_acceptable(
                    "Requested Accept header does not support exact temporary artifact bytes",
                    code="artifact_representation_not_acceptable",
                )
            raw_representation = temporary_read is not None or _prefers_raw_representation(
                request, media_type=manifest.media_type
            )
            if benchmark_evaluation_selection and raw_representation:
                raise not_acceptable(
                    "Benchmark accounting uses a guarded JSON projection only",
                    code="benchmark_evaluation_raw_unsupported",
                )
            if candidate_causal_preview and raw_representation:
                raise not_acceptable(
                    "The candidate causal preview is a JSON projection",
                    code="candidate_causal_preview_raw_unsupported",
                )
            if candidate_causal_preview and manifest.kind != "scientist.decision_packet":
                raise conflict(
                    "The selected artifact is not a decision packet",
                    code="candidate_causal_preview_kind_unsupported",
                )
            if raw_representation and evidence_ref is not None:
                raise bad_request(
                    "Technical-inspection evidence does not authorize raw downloads",
                    code="inspection_evidence_raw_unsupported",
                )
            if not raw_representation:
                _require_json_artifact_profile(manifest, declaration)
            selected_ref = _artifact_ref_for_manifest(manifest)
            mark_artifact_census(request, store=ctx.store, ref=selected_ref)
            _prepare_artifact_inspector_delivery(
                request,
                selected_ref,
                purpose=temporary_read.grant.purpose if temporary_read is not None else None,
                review_audience=(
                    temporary_read.grant.review.audience
                    if temporary_read is not None and temporary_read.grant.review is not None
                    else None
                ),
                recheck_recipient=manifest.kind == DECISION_GRADE_ROOT_KIND,
            )
            if temporary_read is not None:
                temporary_read.require_ref(selected_ref)
            if evidence_ref is not None:
                prepare_source_delivery(request, evidence_ref)
            selected_profile = artifact_manifest_profile_sha256(manifest)
            if raw_representation:
                etag = build_artifact_etag(
                    str(parsed_id),
                    manifest.integrity.sha256,
                    "content",
                    "raw-bytes@1",
                    f"kind:{manifest.kind}",
                    f"media-type:{manifest.media_type}",
                    selected_profile or "unqualified",
                )
                try:
                    raw_limit = raw_semantic_limit()
                except ValueError as exc:
                    raise service_unavailable(
                        "The raw artifact admission capacity is misconfigured",
                        code="artifact_raw_capacity_invalid",
                    ) from exc
                payload, initial_read_bytes = _bounded_raw_payload(
                    ctx.store, manifest_read, limit=raw_limit
                )
                admission_store = _BoundedRawAdmissionStore(
                    ctx.store, limit=raw_limit, initial_read_bytes=initial_read_bytes
                )
                _ensure_surface_admission_allowed(
                    payload,
                    artifact_ref_or_route=route_ref,
                    surface="artifact",
                    scope="raw artifact content/download routes",
                    artifact_store=admission_store,
                    artifact_id=parsed_id,
                    artifact_ref=selected_ref,
                    require_cas_integrity=True,
                )
                if manifest.kind == DECISION_GRADE_ROOT_KIND:
                    decision = _decision_grade_delivery_context(request, ctx, payload)
                    _mark_decision_grade_delivery(request, decision, manifest, payload)
                not_modified = (
                    build_not_modified_response(
                        request.headers,
                        etag=etag,
                        last_modified=manifest.created_at,
                        profile_selected=manifest_profile_sha256 is not None
                        and evidence_ref is None,
                    )
                    if temporary_read is None and manifest.kind != "scientist.decision_grade_export"
                    else None
                )
                if not_modified is not None and not source_delivery_marked(request):
                    add_artifact_link_relations(
                        not_modified,
                        artifact_id=str(parsed_id),
                        manifest_profile_sha256=selected_profile,
                    )
                    return not_modified
                raw_response = Response(content=payload, media_type=manifest.media_type)
                if manifest.kind == DECISION_GRADE_ROOT_KIND:
                    raw_response.headers["Content-Encoding"] = "identity"
                raw_response.headers["X-PolicyOS-Bounded-Payload-Bytes-Read"] = str(
                    admission_store.observed_payload_bytes
                )
                if temporary_read is None and manifest.kind != "scientist.decision_grade_export":
                    set_artifact_view_headers(
                        raw_response,
                        etag=etag,
                        last_modified=manifest.created_at,
                        profile_selected=(
                            manifest_profile_sha256 is not None and evidence_ref is None
                        ),
                    )
                raw_response.headers["X-Manifest-Profile-SHA256"] = (
                    selected_profile or "unqualified"
                )
                add_artifact_link_relations(
                    raw_response,
                    artifact_id=str(parsed_id),
                    manifest_profile_sha256=selected_profile,
                )
                filename = _raw_delivery_filename(
                    raw_response, str(parsed_id), manifest.kind, manifest.media_type
                )
                raw_response.headers["Content-Disposition"] = f'inline; filename="{filename}"'
                if temporary_read is not None:
                    raw_response.headers["Cache-Control"] = "no-store"
                    raw_response.headers["Content-Encoding"] = "identity"
                    temporary_read.mark_delivery(payload)
                    return raw_response
                record_data_access_audit(
                    request,
                    resource_id=str(parsed_id),
                    tenant_id=tenant_id,
                    metadata={
                        "max_bytes": max_bytes,
                        "representation": "raw",
                        "admission_payload_bytes_read": admission_store.observed_payload_bytes,
                    },
                )
                return raw_response

            histogram: DistributionalHistogramPreview | None = None
            histogram_candidate_admission = False
            if manifest.kind == "ir.discrete_distribution_summary" and evidence_ref is None:
                access_scope = require_access_scope(request)

                def resolve_distribution_run_owner(
                    run_id: str,
                ) -> DistributionalHistogramRunOwner | None:
                    try:
                        indexed_run = ctx.run_index.get_run(run_id)
                    except KeyError:
                        return None
                    enforce_run_tenant_access(request, ctx=ctx, run=indexed_run)
                    if (
                        indexed_run.details.tenant_id != access_scope.tenant_id
                        or indexed_run.details.cell_id != access_scope.cell_id
                    ):
                        return None
                    try:
                        return load_distributional_histogram_run_owner(
                            store=ctx.store,
                            core_runs_root=ctx.core_runs_root,
                            indexed_run=indexed_run,
                            expected_scope=access_scope,
                        )
                    except DistributionalHistogramSourceLimitError:
                        raise
                    except (
                        DistributionalHistogramOwnerError,
                        FileNotFoundError,
                        OSError,
                        RuntimeError,
                        TypeError,
                        ValueError,
                    ):
                        return None

                histogram = distributional_histogram_preview(
                    store=ctx.store,
                    selected_ref=_artifact_ref_for_manifest(manifest),
                    selected_manifest=manifest,
                    expected_scope=access_scope,
                    resolve_run_owner=resolve_distribution_run_owner,
                )
                histogram_candidate_admission = histogram.measurement_status == "measured"

            def can_read_causal_report(source: InputRef) -> bool:
                try:
                    tenant = enforce_artifact_tenant_access(
                        request,
                        ctx=ctx,
                        artifact_id=source.artifact_id,
                        selected_manifest_profile_sha256=source.manifest_profile_sha256,
                        profile_source="lineage",
                    )
                except RuntimeHTTPError as exc:
                    if exc.status_code not in {403, 404}:
                        raise
                    return False
                return tenant is not None

            def can_read_benchmark_accounting_source(source_ref: ArtifactRef) -> bool:
                if source_ref.manifest_profile_sha256 is None:
                    return False
                try:
                    enforce_artifact_tenant_access(
                        request,
                        ctx=ctx,
                        artifact_id=source_ref.artifact_id,
                        selected_manifest_profile_sha256=source_ref.manifest_profile_sha256,
                        profile_source="lineage",
                    )
                    source_read = _resolve_selected_artifact_manifest(
                        ctx.store,
                        source_ref.artifact_id,
                        source_ref.manifest_profile_sha256,
                        artifact_ref_or_route=(
                            f"/api/v1/artifacts/{source_ref.artifact_id}/content"
                        ),
                    )
                except RuntimeHTTPError as exc:
                    if exc.status_code in {403, 404}:
                        return False
                    raise
                except FileNotFoundError:
                    return False
                source_manifest = source_read.manifest
                return (
                    artifact_manifest_profile_sha256(source_manifest)
                    == source_ref.manifest_profile_sha256
                    and source_manifest.kind == source_ref.kind
                    and source_manifest.media_type == source_ref.media_type
                )

            view = ctx.artifacts.get_content_preview(
                parsed_id,
                max_bytes=max_bytes,
                technical_inspection_evidence_ref=evidence_ref,
                manifest=manifest,
                manifest_read=manifest_read,
                allow_candidate_predictive_diagnostic_surface=(
                    ctx.allow_candidate_predictive_diagnostic_surface
                ),
                distributional_histogram_projection=histogram,
                allow_candidate_distributional_histogram_surface=histogram_candidate_admission,
                can_read_causal_report=can_read_causal_report,
                candidate_causal_preview=candidate_causal_preview,
                can_read_benchmark_accounting_source=(
                    can_read_benchmark_accounting_source if benchmark_evaluation_selection else None
                ),
            )
            reads_current_export = manifest.kind == DECISION_GRADE_ROOT_KIND
            current_card_etag: tuple[str, ...] = ()
            decision: _DecisionGradeDeliveryContext | None = None
            verify_decision_projection: (
                Callable[[object, object, object], Awaitable[None]] | None
            ) = None
            if reads_current_export:
                if evidence_ref is not None:
                    raise conflict(
                        "Current decision owners are required for the card preview",
                        code="decision_card_current_owners_unavailable",
                    )
                segment = _selected_segment_export(request, ctx, selected_ref, manifest)
                decision = _decision_grade_delivery_context(
                    request, ctx, view.preview if segment is None else segment[0]
                )
                if segment is not None:
                    binding = segment[1]
                    if (
                        decision.owner_key != binding.owner_key
                        or decision.packet_ref != binding.packet_ref
                        or decision.export.audience != binding.audience
                    ):
                        raise forbidden(
                            "The selected decision binding changed",
                            code="decision_grade_delivery_binding_changed",
                        )
                    decision = replace(decision, segments=binding)
                    # Do not project the index, segment selectors or owner metadata.
                    view = view.model_copy(update={"preview": {"storage": "segmented"}})

                def can_read_packet(packet_id: str) -> bool:
                    try:
                        packet_ref = decision.validity.read_registered_packet_ref(packet_id)
                        if (
                            type(packet_ref) is not ArtifactRef
                            or str(packet_ref.artifact_id) != packet_id
                        ):
                            return False
                        return (
                            enforce_artifact_tenant_access(
                                request,
                                ctx=ctx,
                                artifact_id=packet_ref.artifact_id,
                                selected_manifest_profile_sha256=(
                                    packet_ref.manifest_profile_sha256
                                ),
                                profile_source="lineage",
                            )
                            is not None
                        )
                    except RuntimeHTTPError as exc:
                        if exc.status_code not in {403, 404}:
                            raise
                        return False
                    except (TypeError, ValueError):
                        return False

                try:
                    card = decision.export.current_card(
                        claim_owner=decision.owner,
                        validity=decision.validity,
                        can_read_packet=can_read_packet,
                    )
                except (TypeError, ValueError, OSError, RuntimeError) as exc:
                    raise conflict(
                        "The selected export cannot establish a decision card",
                        code="decision_card_export_invalid",
                    ) from exc
                # Raw downloads retain the original bytes. Only the bounded,
                # redacted inspector view carries a live display projection.
                current_card = replace(card, generated_at=manifest.created_at).to_dict()

                async def verify_decision_projection(
                    current_export: object, head: object, claim_export: object
                ) -> None:
                    from anyio import to_thread

                    from polisyos.scientist.publishing import (
                        decision_grade_export_current_card_from_snapshot,
                    )

                    def recompute() -> dict[str, Any]:
                        if decision is None:
                            raise ValueError("decision_delivery_binding_missing")
                        if (
                            getattr(decision.owner, "completed_batches", None)
                            is not decision.validity
                        ):
                            raise ValueError("decision_validity_owner_changed")
                        fresh = decision_grade_export_current_card_from_snapshot(
                            current_export,
                            head=head,
                            claim_export=claim_export,
                            validity=decision.validity,
                            selected_packet_ref=decision.packet_ref,
                            can_read_packet=can_read_packet,
                        )
                        return replace(fresh, generated_at=manifest.created_at).to_dict()

                    if await to_thread.run_sync(recompute, abandon_on_cancel=True) != current_card:
                        raise conflict(
                            "The current decision projection changed before delivery",
                            code="decision_grade_projection_changed",
                        )

                current_card_etag = (
                    "decision-card@1:"
                    + hashlib.sha256(
                        json.dumps(current_card, sort_keys=True, allow_nan=False).encode()
                    ).hexdigest(),
                )
                view = view.model_copy(
                    update={"preview": {**view.preview, "current_card": current_card}}
                )
            benchmark_accounting_sidecar = view.benchmark_evaluation_accounting
            packet_sidecar = view.decision_packet_preview
            reads_linked_causal_report = (
                packet_sidecar is not None and packet_sidecar.causal_projection_status != "absent"
            )
            causal_etag_part = (
                (f"causal-report-preview@1:{packet_sidecar.causal_projection_status}",)
                if packet_sidecar is not None
                else ()
            )
            reader_policy = (
                CORE_TAG_POLICY_ID
                if _is_json_artifact_media_type(manifest.media_type)
                else "untyped-preview@1"
            )
            schema = manifest.artifact_schema
            benchmark_accounting_etag_part = ()
            if benchmark_accounting_sidecar is not None:
                benchmark_accounting_json = json.dumps(
                    benchmark_accounting_sidecar.model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                benchmark_accounting_etag_part = (
                    "benchmark-evaluation-accounting@1:sha256:"
                    + hashlib.sha256(benchmark_accounting_json).hexdigest(),
                )
            histogram_etag_part = ()
            if view.distributional_histogram is not None and evidence_ref is None:
                histogram_json = json.dumps(
                    view.distributional_histogram.model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                histogram_etag_part = (
                    "distributional-histogram-preview@1:sha256:"
                    + hashlib.sha256(histogram_json).hexdigest(),
                )
            etag = build_artifact_etag(
                str(parsed_id),
                manifest.integrity.sha256,
                "content",
                (
                    "benchmark-evaluation-accounting@1"
                    if benchmark_accounting_sidecar is not None
                    else (
                        "candidate-causal-preview@1"
                        if candidate_causal_preview
                        else "semantic-preview@1"
                    )
                ),
                reader_policy,
                f"kind:{manifest.kind}",
                f"media-type:{manifest.media_type}",
                f"schema:{schema.name if schema is not None else 'absent'}:"
                f"{schema.version if schema is not None else 'absent'}",
                INSPECTOR_BOUNDED_READ_POLICY_ID,
                f"max-bytes:{view.max_bytes}",
                f"max-depth:{INSPECTOR_JSON_MAX_DEPTH}",
                f"max-elements:{INSPECTOR_JSON_MAX_ELEMENTS}",
                f"max-manifest-bytes:{INSPECTOR_MANIFEST_MAX_BYTES}",
                (
                    "candidate-diagnostic:on"
                    if ctx.allow_candidate_predictive_diagnostic_surface
                    else "candidate-diagnostic:off"
                ),
                selected_profile or "unqualified",
                *histogram_etag_part,
                *benchmark_accounting_etag_part,
                *causal_etag_part,
                *current_card_etag,
            )
            if (
                candidate_causal_preview
                or histogram_candidate_admission
                or benchmark_accounting_sidecar is not None
            ):
                _ensure_candidate_descriptive_projection_admission_allowed(
                    view.model_dump(mode="json"),
                    artifact_ref_or_route=route_ref,
                    artifact_store=ctx.store,
                    artifact_id=parsed_id,
                    artifact_ref=selected_ref,
                    refusal_detail=(
                        "Causal result is blocked by composed surface admission"
                        if candidate_causal_preview
                        else (
                            "Benchmark accounting is blocked by composed surface admission"
                            if benchmark_accounting_sidecar is not None
                            else "Distributional histogram is blocked by composed surface admission"
                        )
                    ),
                )
            else:
                _ensure_surface_admission_allowed(
                    view.model_dump(mode="json"),
                    artifact_ref_or_route=route_ref,
                    surface="dashboard",
                    scope="raw artifact content/download routes",
                    technical_inspection_evidence_ref=evidence_ref,
                    artifact_store=ctx.store,
                    artifact_id=parsed_id,
                    artifact_ref=_artifact_ref_for_manifest(manifest),
                )
            not_modified = (
                build_not_modified_response(
                    request.headers,
                    etag=etag,
                    last_modified=manifest.created_at,
                    profile_selected=manifest_profile_sha256 is not None,
                )
                if (
                    not candidate_causal_preview
                    and evidence_ref is None
                    and view.distributional_histogram is None
                    and benchmark_accounting_sidecar is None
                    and not reads_linked_causal_report
                    and not reads_current_export
                )
                else None
            )
            if not_modified is not None and not source_delivery_marked(request):
                add_artifact_link_relations(
                    not_modified,
                    artifact_id=str(parsed_id),
                    manifest_profile_sha256=view.manifest_profile_sha256,
                )
                return not_modified
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        except BenchmarkEvaluationAccountingRefusedError as exc:
            raise conflict(
                "Persisted benchmark accounting could not be verified",
                code="benchmark_evaluation_accounting_readback_unverified",
            ) from exc
        except CanonicalProfileRefusalError as exc:
            raise _canonical_profile_conflict(exc, artifact_ref_or_route=route_ref) from exc
        except ArtifactSurfaceAdmissionError as exc:
            raise _artifact_surface_admission_conflict(
                exc,
                artifact_ref_or_route=route_ref,
            ) from exc
        set_artifact_view_headers(
            response,
            etag=etag,
            last_modified=manifest.created_at,
            profile_selected=manifest_profile_sha256 is not None and evidence_ref is None,
        )
        if (
            candidate_causal_preview
            or view.distributional_histogram is not None
            or view.benchmark_evaluation_accounting is not None
            or reads_linked_causal_report
            or reads_current_export
        ):
            response.headers["Cache-Control"] = "no-store"
        add_artifact_link_relations(
            response,
            artifact_id=str(parsed_id),
            manifest_profile_sha256=view.manifest_profile_sha256,
        )
        record_data_access_audit(
            request,
            resource_id=str(parsed_id),
            tenant_id=tenant_id,
            metadata={
                "max_bytes": max_bytes,
                **(
                    {"representation": "candidate_causal_preview"}
                    if candidate_causal_preview
                    else {}
                ),
                **(
                    {
                        "benchmark_evaluation_accounting_details_visibility": (
                            view.benchmark_evaluation_accounting.details_visibility
                        ),
                        "benchmark_evaluation_accounting_completeness": (
                            view.benchmark_evaluation_accounting.accounting_completeness
                        ),
                        "benchmark_evaluation_accounting_cost_status": (
                            view.benchmark_evaluation_accounting.provider_cost_status
                        ),
                    }
                    if view.benchmark_evaluation_accounting is not None
                    else {}
                ),
                **(
                    {
                        "distributional_histogram_measurement_status": (
                            view.distributional_histogram.measurement_status
                        ),
                        "distributional_histogram_reason_code": (
                            view.distributional_histogram.reason_code
                        ),
                        "distributional_histogram_authority_scope": (
                            view.distributional_histogram.authority_scope
                        ),
                    }
                    if view.distributional_histogram is not None
                    else {}
                ),
                **(
                    {
                        "technical_inspection_subject": _artifact_ref_for_manifest(
                            manifest
                        ).model_dump(mode="json"),
                        "technical_inspection_evidence": evidence_ref.model_dump(mode="json"),
                    }
                    if evidence_ref is not None
                    else {}
                ),
            },
        )
        result = ArtifactContentResponse(meta=build_meta(request), artifact=view)
        if reads_current_export:
            from fastapi.responses import JSONResponse

            if decision is None:
                raise service_unavailable(
                    "Current decision owners are required for delivery",
                    code="decision_grade_delivery_fence_unavailable",
                )
            serialized = JSONResponse(content=result.model_dump(mode="json"))
            for key, value in response.headers.items():
                if key.lower() not in {"content-length", "content-type"}:
                    serialized.headers[key] = value
            serialized.headers["Content-Encoding"] = "identity"
            _mark_decision_grade_delivery(
                request,
                decision,
                manifest,
                serialized.body,
                verify_projection=verify_decision_projection,
            )
            return serialized
        return result

    @router.get(
        "/{artifact_id}/lineage",
        response_model=ArtifactLineageResponse,
        operation_id="get_artifact_lineage",
        responses=_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
    )
    def get_artifact_lineage(
        artifact_id: str,
        request: Request,
        response: Response,
        max_depth: int | None = Query(default=None, ge=1, le=256),
        max_nodes: int | None = Query(default=None, ge=1, le=20000),
        manifest_profile_sha256: str | None = Query(
            default=None,
            description=(
                "Optional exact manifest profile. Supply at most once; repeated values are "
                "ambiguous and rejected."
            ),
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> ArtifactLineageResponse | Response:
        manifest_profile_sha256 = _single_manifest_profile_selection(
            request,
            manifest_profile_sha256,
        )
        parsed_id = _parse_artifact_id(artifact_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=manifest_profile_sha256,
        )
        set_authz_resource(
            request,
            tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
            kind="runtime.artifact_lineage",
            artifact_id=str(parsed_id),
        )
        try:
            manifest_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                manifest_profile_sha256,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/lineage",
                migration_metadata=True,
            )
            manifest = manifest_read.manifest
            selected_ref = _artifact_ref_for_manifest(manifest)
            mark_artifact_census(request, store=ctx.store, ref=selected_ref)
            _prepare_artifact_inspector_delivery(request, selected_ref)
            _require_json_artifact_profile(manifest, manifest_read.declaration)
            lineage = ctx.artifacts.get_lineage_view(
                parsed_id,
                max_depth=max_depth,
                max_nodes=max_nodes,
                manifest=manifest,
                manifest_profile_sha256=manifest_profile_sha256,
            )
        except MigrationInspectionRefusedError as exc:
            raise conflict(
                "Selected migration metadata could not be verified",
                code="migration_inspection_refused",
            ) from exc
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        except ArtifactSurfaceAdmissionError as exc:
            raise _artifact_surface_admission_conflict(
                exc,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/lineage",
            ) from exc
        resolved_profile = manifest_profile_sha256 or next(
            (
                str(ref.manifest_profile_sha256)
                for ref in lineage.root_artifact_refs
                if str(ref.artifact_id) == str(parsed_id)
                and ref.manifest_profile_sha256 is not None
            ),
            None,
        )
        etag = build_artifact_etag(
            str(parsed_id),
            manifest.integrity.sha256,
            "lineage",
            resolved_profile or "unqualified",
        )
        not_modified = build_not_modified_response(
            request.headers,
            etag=etag,
            last_modified=manifest.created_at,
            profile_selected=manifest_profile_sha256 is not None,
        )
        if not_modified is not None and not source_delivery_marked(request):
            add_artifact_link_relations(
                not_modified,
                artifact_id=str(parsed_id),
                manifest_profile_sha256=resolved_profile,
            )
            return not_modified
        if migration_surface(manifest):
            _ensure_candidate_descriptive_projection_admission_allowed(
                lineage.model_dump(mode="json"),
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/lineage",
                artifact_store=ctx.store,
                artifact_id=parsed_id,
                artifact_ref=_artifact_ref_for_manifest(manifest),
                refusal_detail="Migration metadata is restricted to verified audit views",
            )
        else:
            _ensure_surface_admission_allowed(
                lineage.model_dump(mode="json"),
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/lineage",
                surface="lineage",
                scope="dashboard/public/export packets",
                artifact_store=ctx.store,
                artifact_id=parsed_id,
                artifact_ref=_artifact_ref_for_manifest(manifest),
            )
        set_artifact_view_headers(
            response,
            etag=etag,
            last_modified=manifest.created_at,
            profile_selected=manifest_profile_sha256 is not None,
        )
        add_artifact_link_relations(
            response,
            artifact_id=str(parsed_id),
            manifest_profile_sha256=resolved_profile,
        )
        record_data_access_audit(
            request,
            resource_id=str(parsed_id),
            tenant_id=tenant_id,
            metadata={"max_depth": max_depth, "max_nodes": max_nodes},
        )
        return ArtifactLineageResponse(meta=build_meta(request), lineage=lineage)

    @router.get(
        "/{artifact_id}/schema",
        response_model=ArtifactSchemaResponse,
        operation_id="get_artifact_schema",
        responses=_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
    )
    def get_artifact_schema(
        artifact_id: str,
        request: Request,
        response: Response,
        manifest_profile_sha256: str | None = Query(
            default=None,
            description=(
                "Optional exact manifest profile. Supply at most once; repeated values are "
                "ambiguous and rejected."
            ),
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        technical_inspection_evidence_id: str | None = Query(
            default=None, description="Exact technical-inspection evidence artifact ID."
        ),
        technical_inspection_evidence_profile_sha256: str | None = Query(
            default=None,
            description="Exact selected profile of the technical-inspection evidence.",
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> ArtifactSchemaResponse | Response:
        manifest_profile_sha256 = _single_manifest_profile_selection(
            request,
            manifest_profile_sha256,
        )
        evidence_ref = _technical_inspection_evidence_selection(
            request, technical_inspection_evidence_id, technical_inspection_evidence_profile_sha256
        )
        parsed_id = _parse_artifact_id(artifact_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=manifest_profile_sha256,
        )
        set_authz_resource(
            request,
            tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
            kind="runtime.artifact_schema",
            artifact_id=str(parsed_id),
        )
        try:
            manifest_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                manifest_profile_sha256,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/schema",
            )
            manifest = manifest_read.manifest
            selected_ref = _artifact_ref_for_manifest(manifest)
            mark_artifact_census(request, store=ctx.store, ref=selected_ref)
            _prepare_artifact_inspector_delivery(request, selected_ref)
            if evidence_ref is not None:
                prepare_source_delivery(request, evidence_ref)
            declaration = manifest_read.declaration
            _require_json_artifact_profile(manifest, declaration)
            schema_view = ctx.artifacts.get_schema_view(
                parsed_id,
                manifest=manifest,
                manifest_read=manifest_read,
                technical_inspection_evidence_ref=evidence_ref,
            )
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        except CanonicalProfileRefusalError as exc:
            raise _canonical_profile_conflict(
                exc,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/schema",
            ) from exc
        except ArtifactSurfaceAdmissionError as exc:
            raise _artifact_surface_admission_conflict(
                exc,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/schema",
            ) from exc
        etag = build_artifact_etag(
            str(parsed_id),
            manifest.integrity.sha256,
            "schema",
            SCHEMA_INSPECTION_POLICY_ID,
            CORE_TAG_POLICY_ID,
            INSPECTOR_BOUNDED_READ_POLICY_ID,
            f"max-bytes:{preview_limit(max(ctx.max_preview_bytes, 1024))}",
            f"max-depth:{INSPECTOR_JSON_MAX_DEPTH}",
            f"max-elements:{INSPECTOR_JSON_MAX_ELEMENTS}",
            f"max-manifest-bytes:{INSPECTOR_MANIFEST_MAX_BYTES}",
            (
                f"schema:{schema_view.schema_name}:{schema_view.schema_version}"
                if schema_view.schema_name is not None and schema_view.schema_version is not None
                else "schema:absent"
            ),
            schema_view.manifest_profile_sha256 or "unqualified",
        )
        _ensure_surface_admission_allowed(
            schema_view.model_dump(mode="json"),
            artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/schema",
            surface="dashboard",
            scope="dashboard/public/export packets",
            technical_inspection_evidence_ref=evidence_ref,
            artifact_store=ctx.store,
            artifact_id=parsed_id,
            artifact_ref=_artifact_ref_for_manifest(manifest),
        )
        not_modified = (
            build_not_modified_response(
                request.headers,
                etag=etag,
                last_modified=manifest.created_at,
                profile_selected=manifest_profile_sha256 is not None,
            )
            if evidence_ref is None
            else None
        )
        if not_modified is not None and not source_delivery_marked(request):
            add_artifact_link_relations(
                not_modified,
                artifact_id=str(parsed_id),
                manifest_profile_sha256=schema_view.manifest_profile_sha256,
            )
            return not_modified
        set_artifact_view_headers(
            response,
            etag=etag,
            last_modified=manifest.created_at,
            profile_selected=manifest_profile_sha256 is not None and evidence_ref is None,
        )
        add_artifact_link_relations(
            response,
            artifact_id=str(parsed_id),
            manifest_profile_sha256=schema_view.manifest_profile_sha256,
        )
        record_data_access_audit(
            request,
            resource_id=str(parsed_id),
            tenant_id=tenant_id,
            metadata=(
                {
                    "technical_inspection_subject": _artifact_ref_for_manifest(manifest).model_dump(
                        mode="json"
                    ),
                    "technical_inspection_evidence": evidence_ref.model_dump(mode="json"),
                }
                if evidence_ref is not None
                else None
            ),
        )
        return ArtifactSchemaResponse.model_validate(
            {
                "meta": build_meta(request),
                "schema": schema_view.model_dump(mode="json"),
            }
        )

    @router.post(
        "/{packet_id}/render",
        response_model=BureaucraticRenderResponse,
        operation_id="render_bureaucratic_artifact",
        description=(
            "The request must explicitly select genre, jurisdiction and language. The current "
            "template catalog supports the UA jurisdiction only; omitted fields are rejected "
            "even though the shared request DTO keeps legacy defaults for non-route callers."
        ),
        responses={
            **_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
            200: {"headers": EXPORT_REPLAY_RESPONSE_HEADERS},
            400: {
                "description": (
                    "Explicit genre, jurisdiction and language are required; the current "
                    "bureaucratic template catalog supports the UA jurisdiction only."
                ),
                "content": {
                    "application/problem+json": {
                        "schema": {"$ref": "#/components/schemas/RuntimeApiProblem"}
                    }
                },
            },
            406: {
                "description": "The exact editable draft could not be produced.",
                "content": {
                    "application/problem+json": {
                        "schema": {"$ref": "#/components/schemas/RuntimeApiProblem"}
                    },
                },
            },
        },
        dependencies=[Depends(_RENDER_BUREAUCRATIC_ARTIFACT_AUTHZ)],
    )
    def render_bureaucratic_artifact(
        packet_id: str,
        body: BureaucraticRenderRequest,
        request: Request,
        response: Response,
        export_projection_hash: str | None = Query(default=None, max_length=128),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> BureaucraticRenderResponse:
        parsed_id = _parse_artifact_id(packet_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=body.manifest_profile_sha256,
        )
        set_authz_resource(
            request,
            tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
            kind="runtime.artifact_bureaucratic_render",
            artifact_id=str(parsed_id),
        )
        if not {"genre", "jurisdiction", "language"}.issubset(body.model_fields_set):
            raise bad_request(
                "Explicit genre, jurisdiction and language are required for rendering",
                code="bureaucratic_render_scope_required",
            )
        if body.jurisdiction.strip().casefold() != "ua":
            raise bad_request(
                "The requested jurisdiction has no supported bureaucratic render template",
                code="bureaucratic_render_jurisdiction_unsupported",
            )
        if body.jurisdiction != "ua":
            body = body.model_copy(update={"jurisdiction": "ua"})
        try:
            manifest_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                body.manifest_profile_sha256,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/render",
            )
            selected_manifest = manifest_read.manifest
            _require_json_artifact_profile(selected_manifest, manifest_read.declaration)
            selected_ref = _artifact_ref_for_manifest(selected_manifest)
            mark_artifact_census(request, store=ctx.store, ref=selected_ref)
            if body.include_editable_docx:
                _prepare_editable_draft_delivery(request, selected_ref)
                _require_draft_source(
                    _draft_source_issue(ctx, selected_ref, require_access_scope(request))
                )
            else:
                _prepare_artifact_inspector_delivery(request, selected_ref)
                scope = get_access_scope(request)
                if (
                    body.manifest_profile_sha256 is not None
                    and scope is not None
                    and scope.principal_type == "user"
                ):
                    prepare_source_delivery(request, selected_ref, recheck_recipient=True)
            payload = ctx.store.get_bytes(selected_ref)
            _ensure_surface_admission_allowed(
                payload,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/render",
                surface="dashboard",
                scope="raw artifact content/download routes",
                artifact_store=ctx.store,
                artifact_id=parsed_id,
                artifact_ref=selected_ref,
                require_cas_integrity=True,
            )
            document = ctx.bureaucratic_rendering.render_document(
                parsed_id, body, manifest=selected_manifest
            )
            editable_paths: tuple[BureaucraticEditablePath, ...] = ()
            if body.manifest_profile_sha256 is not None and selected_ref.kind in {
                "scientist.decision_packet",
                "decision_packet",
            }:
                try:
                    source_scope, actor_role = _bureaucratic_draft_actor(request)
                except RuntimeHTTPError:
                    pass
                else:
                    if _draft_source_issue(ctx, selected_ref, source_scope) is None:
                        document = ctx.bureaucratic_rendering.with_operator_note_edit_surface(
                            document, actor_role=actor_role
                        )
                        editable_paths = _bureaucratic_editable_paths(
                            request, document, source_current=True
                        )
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        except CanonicalProfileRefusalError as exc:
            raise _canonical_profile_conflict(
                exc,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/render",
            ) from exc
        _ensure_surface_admission_allowed(
            document.model_dump(mode="json"),
            artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/render",
            surface="dashboard",
            scope="dashboard/public/export packets",
            artifact_store=ctx.store,
            artifact_id=parsed_id,
            artifact_ref=selected_ref,
        )
        editable_docx = None
        if body.include_editable_docx:
            try:
                editable_docx = render_editable_policy_draft_docx(document)
            except BureaucraticDocxUnavailableError as exc:
                raise not_acceptable(
                    "The editable draft is unavailable. The authorized HTML draft can be printed.",
                    code="bureaucratic_editable_draft_unavailable",
                ) from exc
            response.headers["Cache-Control"] = "no-store"
        record_data_access_audit(
            request,
            resource_id=str(parsed_id),
            tenant_id=tenant_id,
            metadata={
                "genre": body.genre,
                "jurisdiction": body.jurisdiction,
                "language": body.language,
                "manifest_profile_sha256": body.manifest_profile_sha256,
                "template_version": body.template_version,
                "trust_view": body.trust_view,
                **(
                    {
                        "rendition": "editable_docx",
                        "content_sha256": editable_docx.content_sha256,
                    }
                    if editable_docx is not None
                    else {}
                ),
            },
        )
        render_response = BureaucraticRenderResponse(
            meta=build_meta(request),
            document=document,
            editable_docx=editable_docx,
            editable_paths=editable_paths,
        )
        semantic_projection = _bureaucratic_replay_projection(document.model_dump(mode="json"))
        if editable_docx is not None:
            semantic_projection = {"rendition": "editable_docx", "document": semantic_projection}
        bind_export_replay_or_conflict(
            request=request,
            response=response,
            semantic_projection=semantic_projection,
            as_of=_bureaucratic_replay_as_of(
                temporal_scope=document.temporal_scope,
                observed_at=document.render_timestamp,
            ),
            requested_projection_hash=export_projection_hash,
        )
        return render_response

    @router.post(
        "/{packet_id}/drafts",
        response_model=BureaucraticDraftVersionResponse,
        operation_id="save_bureaucratic_draft_version",
        responses=_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
        status_code=201,
        dependencies=[Depends(_BUREAUCRATIC_DRAFT_AUTHZ)],
    )
    def save_bureaucratic_draft_version(
        packet_id: str,
        body: BureaucraticDraftSaveRequest,
        request: Request,
        response: Response,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> BureaucraticDraftVersionResponse:
        parsed_id = _parse_artifact_id(packet_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=body.manifest_profile_sha256,
        )
        scope, actor_role = _bureaucratic_draft_actor(request)
        set_authz_resource(
            request,
            tenant_id=tenant_id or scope.tenant_id,
            kind="runtime.artifact_bureaucratic_draft",
            artifact_id=str(parsed_id),
        )
        route = f"/api/v1/artifacts/{parsed_id}/drafts"
        try:
            source_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                body.manifest_profile_sha256,
                artifact_ref_or_route=route,
            )
            source_manifest = source_read.manifest
            _require_json_artifact_profile(source_manifest, source_read.declaration)
            source_ref = _artifact_ref_for_manifest(source_manifest)
            _prepare_editable_draft_delivery(request, source_ref)
            _require_draft_source(_draft_source_issue(ctx, source_ref, scope))
            parent = None
            if body.parent_draft_ref is not None:
                with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
                    parent = ctx.bureaucratic_rendering.read_draft(body.parent_draft_ref)
            mark_artifact_census(request, store=ctx.store, ref=source_ref)
            prepared = _run_with_artifact_profile_census(
                ctx.store,
                source_ref,
                lambda: ctx.bureaucratic_rendering.prepare_draft_write(
                    parsed_id,
                    body,
                    source_manifest=source_manifest,
                    actor_sub=scope.user_sub,
                    actor_role=actor_role,
                    tenant_id=scope.tenant_id,
                    cell_id=scope.cell_id,
                    parent=parent,
                ),
            )
            draft_ref, draft = _run_with_artifact_profile_census(
                ctx.store,
                source_ref,
                lambda: ctx.bureaucratic_rendering.persist_prepared_draft(prepared),
                destination_artifact_id=ArtifactID.model_validate(prepared.artifact_id),
            )
            with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
                draft_manifest = ctx.store.get_manifest(draft_ref)
        except BureaucraticDraftConflictError as exc:
            raise conflict(
                "The draft base or parent version changed. Reopen the current saved version.",
                code=str(exc),
            ) from exc
        except BureaucraticDraftUnavailableError as exc:
            raise not_acceptable(
                "The selected draft cannot be saved under the current source and actor scope.",
                code=str(exc),
            ) from exc
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc

        result = _draft_version_response(
            request=request,
            ctx=ctx,
            draft_ref=draft_ref,
            draft=draft,
            draft_manifest=draft_manifest,
        )
        response.headers["Cache-Control"] = "no-store"
        record_data_access_audit(
            request,
            resource_id=str(draft_ref.artifact_id),
            tenant_id=tenant_id,
            metadata={
                "source_ref": source_ref.model_dump(mode="json"),
                "draft_ref": draft_ref.model_dump(mode="json"),
                "draft_version": draft.draft_version,
                "schema_version": draft.schema_version,
                "template_ref": draft.template_ref.model_dump(mode="json"),
                "rule_version_status": draft.rule_version_status,
                "actor_role": actor_role,
                "changed_fields": [
                    change.model_dump(mode="json") for change in draft.changed_fields
                ],
                "content_sha256": str(draft_ref.artifact_id),
                "authored_at": draft.authored_at.isoformat(),
            },
        )
        return result

    @router.get(
        "/{packet_id}/drafts/{draft_id}",
        response_model=BureaucraticDraftVersionResponse,
        operation_id="read_bureaucratic_draft_version",
        responses=_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
        dependencies=[Depends(_BUREAUCRATIC_DRAFT_READ_AUTHZ)],
    )
    def read_bureaucratic_draft_version(
        packet_id: str,
        draft_id: str,
        request: Request,
        response: Response,
        manifest_profile_sha256: str = Query(
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> BureaucraticDraftVersionResponse:
        parsed_packet_id = _parse_artifact_id(packet_id)
        parsed_draft_id = _parse_artifact_id(draft_id)
        scope, _actor_role = _bureaucratic_draft_actor(request)
        try:
            draft_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_draft_id,
                manifest_profile_sha256,
                artifact_ref_or_route=(
                    f"/api/v1/artifacts/{parsed_packet_id}/drafts/{parsed_draft_id}"
                ),
            )
            draft_manifest = draft_read.manifest
            _require_json_artifact_profile(draft_manifest, draft_read.declaration)
            draft_ref = _artifact_ref_for_manifest(draft_manifest)
            if draft_manifest.kind != "runtime.bureaucratic_draft":
                raise not_found("The selected draft was not found", code="artifact_not_found")
            with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
                draft = ctx.bureaucratic_rendering.read_draft(draft_ref)
            if draft.source_ref.artifact_id != parsed_packet_id:
                raise not_found("The selected draft was not found", code="artifact_not_found")
            tenant_id = enforce_artifact_tenant_access(
                request,
                ctx=ctx,
                artifact_id=parsed_packet_id,
                selected_manifest_profile_sha256=draft.source_ref.manifest_profile_sha256,
            )
            set_authz_resource(
                request,
                tenant_id=tenant_id or scope.tenant_id,
                kind="runtime.artifact_bureaucratic_draft",
                artifact_id=str(parsed_draft_id),
            )
            result = _draft_version_response(
                request=request,
                ctx=ctx,
                draft_ref=draft_ref,
                draft=draft,
                draft_manifest=draft_manifest,
            )
        except BureaucraticDraftUnavailableError as exc:
            raise not_found("The selected draft was not found", code="artifact_not_found") from exc
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        response.headers["Cache-Control"] = "no-store"
        response.headers["ETag"] = build_artifact_etag(
            str(draft_ref.artifact_id),
            str(draft_ref.manifest_profile_sha256),
        )
        record_data_access_audit(
            request,
            resource_id=str(draft_ref.artifact_id),
            tenant_id=tenant_id,
            metadata={
                "source_ref": draft.source_ref.model_dump(mode="json"),
                "draft_ref": draft_ref.model_dump(mode="json"),
                "draft_version": draft.draft_version,
                "currentness": result.currentness,
            },
        )
        return result

    @router.get(
        "/{packet_id}/drafts/{draft_id}/export",
        response_model=BureaucraticDraftExportResponse,
        operation_id="export_bureaucratic_draft_version",
        responses=_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
        dependencies=[Depends(_BUREAUCRATIC_DRAFT_READ_AUTHZ)],
    )
    def export_bureaucratic_draft_version(
        packet_id: str,
        draft_id: str,
        request: Request,
        response: Response,
        manifest_profile_sha256: str = Query(
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        format: Literal["html", "docx"] = Query(default="html"),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> BureaucraticDraftExportResponse:
        parsed_packet_id = _parse_artifact_id(packet_id)
        parsed_draft_id = _parse_artifact_id(draft_id)
        scope, _actor_role = _bureaucratic_draft_actor(request)
        try:
            draft_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_draft_id,
                manifest_profile_sha256,
                artifact_ref_or_route=(
                    f"/api/v1/artifacts/{parsed_packet_id}/drafts/{parsed_draft_id}/export"
                ),
            )
            draft_manifest = draft_read.manifest
            _require_json_artifact_profile(draft_manifest, draft_read.declaration)
            draft_ref = _artifact_ref_for_manifest(draft_manifest)
            if draft_manifest.kind != "runtime.bureaucratic_draft":
                raise not_found("The selected draft was not found", code="artifact_not_found")
            with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
                draft = ctx.bureaucratic_rendering.read_draft(draft_ref)
            if draft.source_ref.artifact_id != parsed_packet_id:
                raise not_found("The selected draft was not found", code="artifact_not_found")
            tenant_id = enforce_artifact_tenant_access(
                request,
                ctx=ctx,
                artifact_id=parsed_packet_id,
                selected_manifest_profile_sha256=draft.source_ref.manifest_profile_sha256,
            )
            set_authz_resource(
                request,
                tenant_id=tenant_id or scope.tenant_id,
                kind="runtime.artifact_bureaucratic_draft",
                artifact_id=str(parsed_draft_id),
            )
            prepare_source_delivery(request, draft.source_ref, recheck_recipient=True)
            _require_draft_source(_draft_source_issue(ctx, draft.source_ref, scope))
            with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
                source_payload = ctx.store.get_bytes(draft.source_ref)
            _ensure_surface_admission_allowed(
                source_payload,
                artifact_ref_or_route=(
                    f"/api/v1/artifacts/{parsed_packet_id}/drafts/{parsed_draft_id}/export"
                ),
                surface="export",
                scope="dashboard/public/export packets",
                artifact_store=ctx.store,
                artifact_id=parsed_packet_id,
                artifact_ref=draft.source_ref,
                require_cas_integrity=True,
            )
        except BureaucraticDraftUnavailableError as exc:
            raise not_found("The selected draft was not found", code="artifact_not_found") from exc
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc

        if format == "html":
            content = render_document_html(draft.document)
            encoded = None
            byte_size = len(content.encode("utf-8"))
            content_type = "text/html; charset=utf-8"
            content_sha256 = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
            filename = f"{draft.document.genre}-{str(draft_ref.artifact_id)[7:19]}.html"
        else:
            try:
                docx = render_editable_policy_draft_docx(draft.document)
            except BureaucraticDocxUnavailableError as exc:
                raise not_acceptable(
                    "The saved draft cannot be represented as an editable DOCX.",
                    code="bureaucratic_editable_draft_unavailable",
                ) from exc
            content = None
            encoded = docx.content_base64
            content_type = docx.content_type
            content_sha256 = docx.content_sha256
            filename = docx.filename
            byte_size = docx.byte_size
        result = BureaucraticDraftExportResponse(
            meta=build_meta(request),
            draft_ref=draft_ref,
            draft_version=draft.draft_version,
            schema_version=draft.schema_version,
            source_ref=draft.source_ref,
            source_packet_sha256=draft.source_packet_sha256,
            template_ref=draft.template_ref,
            rule_version_ref=draft.rule_version_ref,
            rule_version_status=draft.rule_version_status,
            changed_fields=draft.changed_fields,
            format=format,
            content_type=content_type,
            filename=filename,
            content=content,
            content_base64=encoded,
            content_sha256=content_sha256,
            byte_size=byte_size,
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["ETag"] = build_artifact_etag(
            str(draft_ref.artifact_id),
            str(draft_ref.manifest_profile_sha256),
        )
        record_data_access_audit(
            request,
            resource_id=str(draft_ref.artifact_id),
            tenant_id=tenant_id,
            metadata={
                "source_ref": draft.source_ref.model_dump(mode="json"),
                "draft_ref": draft_ref.model_dump(mode="json"),
                "draft_version": draft.draft_version,
                "format": format,
                "content_sha256": content_sha256,
                "source_packet_sha256": draft.source_packet_sha256,
                "rule_version_status": draft.rule_version_status,
            },
        )
        return result

    @router.get(
        "/{packet_id}/export",
        response_model=BureaucraticExportResponse,
        operation_id="export_bureaucratic_artifact",
        responses={
            **_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
            200: {"headers": EXPORT_REPLAY_RESPONSE_HEADERS},
            400: {
                "description": (
                    "Explicit genre, jurisdiction and language are required; the legacy "
                    "bureaucratic templates currently support the UA jurisdiction only."
                ),
                "content": {
                    "application/problem+json": {
                        "schema": {"$ref": "#/components/schemas/RuntimeApiProblem"}
                    }
                },
            },
            406: {
                "description": (
                    "PDF and DOCX exports are unavailable. Select HTML for viewing or printing."
                ),
                "content": {
                    "application/problem+json": {
                        "schema": {"$ref": "#/components/schemas/RuntimeApiProblem"}
                    },
                },
            },
        },
    )
    def export_bureaucratic_artifact(
        packet_id: str,
        request: Request,
        response: Response,
        format: BureaucraticExportFormat = Query(
            default="html",
            description="HTML provides a draft. PDF and DOCX return an availability problem.",
        ),
        genre: BureaucraticGenre | None = Query(
            default=None, description="Explicit legacy document genre required for export."
        ),
        jurisdiction: str | None = Query(
            default=None,
            min_length=1,
            description="Explicit jurisdiction; currently only UA templates are available.",
        ),
        template_version: str | None = Query(default=None),
        language: Literal["en", "uk", "uk-UA"] | None = Query(
            default=None, description="Explicit document language required for export."
        ),
        manifest_profile_sha256: str | None = Query(
            default=None,
            description=(
                "Optional exact manifest profile. Supply at most once; repeated values are "
                "ambiguous and rejected."
            ),
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        trust_view: bool = Query(default=False),
        valid_at: datetime | None = Query(default=None),
        tx_at: datetime | None = Query(default=None),
        export_projection_hash: str | None = Query(default=None, max_length=128),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> BureaucraticExportResponse:
        manifest_profile_sha256 = _single_manifest_profile_selection(
            request,
            manifest_profile_sha256,
        )
        parsed_id = _parse_artifact_id(packet_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=manifest_profile_sha256,
        )
        set_authz_resource(
            request,
            tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
            kind="runtime.artifact_bureaucratic_export",
            artifact_id=str(parsed_id),
        )
        temporal_scope = None
        if valid_at is not None or tx_at is not None:
            temporal_scope = TemporalScope(valid_at=valid_at, tx_at=tx_at)
        try:
            manifest_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                manifest_profile_sha256,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/export",
            )
            selected_manifest = manifest_read.manifest
            _require_json_artifact_profile(selected_manifest, manifest_read.declaration)
            selected_ref = _artifact_ref_for_manifest(selected_manifest)
            _prepare_artifact_inspector_delivery(request, selected_ref)
            if selected_ref.kind in {"scientist.decision_packet", "decision_packet"}:
                _require_draft_source(
                    _decision_source_issue(ctx, selected_ref, require_access_scope(request))
                )
            try:
                raw_limit = raw_semantic_limit()
            except ValueError as exc:
                raise service_unavailable(
                    "The raw artifact admission capacity is misconfigured",
                    code="artifact_raw_capacity_invalid",
                ) from exc
            payload, payload_read_bytes = _bounded_raw_payload(
                ctx.store, manifest_read, limit=raw_limit
            )
            admission_store = _BoundedRawAdmissionStore(
                ctx.store, limit=raw_limit, initial_read_bytes=payload_read_bytes
            )
            _ensure_surface_admission_allowed(
                payload,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/export",
                surface="export",
                scope="raw artifact content/download routes",
                artifact_store=admission_store,
                artifact_id=parsed_id,
                artifact_ref=selected_ref,
                require_cas_integrity=True,
            )
            mark_artifact_census(request, store=ctx.store, ref=selected_ref)
            if genre is None or jurisdiction is None or language is None:
                raise bad_request(
                    "Explicit genre, jurisdiction and language are required for export",
                    code="bureaucratic_export_scope_required",
                )
            if jurisdiction.strip().casefold() != "ua":
                raise bad_request(
                    "The requested jurisdiction has no supported bureaucratic export template",
                    code="bureaucratic_export_jurisdiction_unsupported",
                )
            render_request = BureaucraticRenderRequest(
                genre=genre,
                jurisdiction="ua",
                template_version=template_version,
                manifest_profile_sha256=manifest_profile_sha256,
                temporal_scope=temporal_scope,
                trust_view=trust_view,
                language=language,
            )
            export = _run_with_artifact_profile_census(
                ctx.store,
                selected_ref,
                lambda: ctx.bureaucratic_rendering.export_document(
                    parsed_id,
                    render_request,
                    export_format=format,
                    meta=build_meta(request),
                    manifest=selected_manifest,
                ),
            )
        except BureaucraticExportFormatUnavailableError as exc:
            raise not_acceptable(
                str(exc),
                code="bureaucratic_export_format_unavailable",
            ) from exc
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        except CanonicalProfileRefusalError as exc:
            raise _canonical_profile_conflict(
                exc,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/export",
            ) from exc
        _ensure_surface_admission_allowed(
            export.model_dump(mode="json"),
            artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/export",
            surface="export",
            scope="dashboard/public/export packets",
            artifact_store=ctx.store,
            artifact_id=parsed_id,
            artifact_ref=selected_ref,
        )
        record_data_access_audit(
            request,
            resource_id=str(parsed_id),
            tenant_id=tenant_id,
            metadata={
                "format": format,
                "genre": genre,
                "manifest_profile_sha256": manifest_profile_sha256,
                "template_version": template_version,
                "trust_view": trust_view,
            },
        )
        semantic_projection = _bureaucratic_replay_projection(
            export.model_dump(mode="json", exclude={"meta"}),
        )
        render_timestamp = datetime.fromisoformat(
            cast("str", export.metadata["render_timestamp"]),
        )
        bind_export_replay_or_conflict(
            request=request,
            response=response,
            semantic_projection=semantic_projection,
            as_of=_bureaucratic_replay_as_of(
                temporal_scope=temporal_scope,
                observed_at=render_timestamp,
            ),
            requested_projection_hash=export_projection_hash,
        )
        return export

    @router.get(
        "/{artifact_id}/download",
        operation_id="download_artifact_content",
        openapi_extra=_TEMPORARY_ARTIFACT_GRANT_PARAMETERS,
        responses={
            **_ARTIFACT_PROFILE_RESOLUTION_RESPONSES,
            "200": {
                "description": "Raw artifact bytes",
                "content": {
                    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
                },
            },
        },
    )
    def download_artifact_content(
        artifact_id: str,
        request: Request,
        manifest_profile_sha256: str | None = Query(
            default=None,
            description=(
                "Optional exact manifest profile. Supply at most once; repeated values are "
                "ambiguous and rejected."
            ),
            min_length=71,
            max_length=71,
            pattern=r"^sha256:[0-9a-f]{64}$",
        ),
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> Response:
        manifest_profile_sha256 = _single_manifest_profile_selection(
            request,
            manifest_profile_sha256,
        )
        parsed_id = _parse_artifact_id(artifact_id)
        tenant_id = enforce_artifact_tenant_access(
            request,
            ctx=ctx,
            artifact_id=parsed_id,
            selected_manifest_profile_sha256=manifest_profile_sha256,
        )
        temporary_read = prepare_temporary_artifact_read(
            request, artifact_id=parsed_id, manifest_profile_sha256=manifest_profile_sha256
        )
        set_authz_resource(
            request,
            tenant_id=tenant_id or getattr(request.state, "tenant_id", None),
            kind="runtime.artifact_download",
            artifact_id=str(parsed_id),
        )
        try:
            manifest_read = _resolve_selected_artifact_manifest(
                ctx.store,
                parsed_id,
                manifest_profile_sha256,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/download",
                allow_decision_grade_delivery=True,
            )
            manifest = manifest_read.manifest
            if is_benchmark_evaluation_artifact_kind(manifest.kind):
                raise not_acceptable(
                    "Benchmark evaluation artifacts have no raw download representation",
                    code="benchmark_evaluation_raw_unsupported",
                )
            selected_ref = _artifact_ref_for_manifest(manifest)
            mark_artifact_census(request, store=ctx.store, ref=selected_ref)
            _prepare_artifact_inspector_delivery(
                request,
                selected_ref,
                purpose=temporary_read.grant.purpose if temporary_read is not None else None,
                review_audience=(
                    temporary_read.grant.review.audience
                    if temporary_read is not None and temporary_read.grant.review is not None
                    else None
                ),
                recheck_recipient=manifest.kind == DECISION_GRADE_ROOT_KIND,
            )
            if temporary_read is not None:
                temporary_read.require_ref(selected_ref)
            if not _accepts_raw_representation(request, media_type=manifest.media_type):
                raise not_acceptable(
                    "Requested Accept header does not support artifact raw download",
                    code="artifact_representation_not_acceptable",
                )
            try:
                raw_limit = raw_semantic_limit()
            except ValueError as exc:
                raise service_unavailable(
                    "The raw artifact admission capacity is misconfigured",
                    code="artifact_raw_capacity_invalid",
                ) from exc
            payload, initial_read_bytes = _bounded_raw_payload(
                ctx.store, manifest_read, limit=raw_limit
            )
            admission_store = _BoundedRawAdmissionStore(
                ctx.store, limit=raw_limit, initial_read_bytes=initial_read_bytes
            )
        except CanonicalProfileRefusalError as exc:
            raise _canonical_profile_conflict(
                exc,
                artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/download",
            ) from exc
        except FileNotFoundError as exc:
            raise not_found(str(exc), code="artifact_not_found") from exc
        _ensure_surface_admission_allowed(
            payload,
            artifact_ref_or_route=f"/api/v1/artifacts/{parsed_id}/download",
            surface="artifact",
            scope="raw artifact content/download routes",
            artifact_store=admission_store,
            artifact_id=parsed_id,
            artifact_ref=selected_ref,
            require_cas_integrity=True,
        )
        if manifest.kind == DECISION_GRADE_ROOT_KIND:
            decision = _decision_grade_delivery_context(request, ctx, payload)
            _mark_decision_grade_delivery(request, decision, manifest, payload)
        resolved_profile = artifact_manifest_profile_sha256(manifest)
        etag = build_artifact_etag(
            str(parsed_id),
            manifest.integrity.sha256,
            "download",
            resolved_profile,
        )
        not_modified = (
            build_not_modified_response(
                request.headers,
                etag=etag,
                last_modified=manifest.created_at,
                profile_selected=manifest_profile_sha256 is not None,
            )
            if temporary_read is None and manifest.kind != "scientist.decision_grade_export"
            else None
        )
        if not_modified is not None and not source_delivery_marked(request):
            add_artifact_link_relations(
                not_modified,
                artifact_id=str(parsed_id),
                manifest_profile_sha256=resolved_profile,
            )
            return not_modified
        response = Response(content=payload, media_type=manifest.media_type)
        if manifest.kind == DECISION_GRADE_ROOT_KIND:
            response.headers["Content-Encoding"] = "identity"
        response.headers["X-PolicyOS-Bounded-Payload-Bytes-Read"] = str(
            admission_store.observed_payload_bytes
        )
        if temporary_read is None and manifest.kind != "scientist.decision_grade_export":
            set_artifact_view_headers(
                response,
                etag=etag,
                last_modified=manifest.created_at,
                profile_selected=manifest_profile_sha256 is not None,
            )
        add_artifact_link_relations(
            response,
            artifact_id=str(parsed_id),
            manifest_profile_sha256=resolved_profile,
        )
        filename = _raw_delivery_filename(
            response, str(parsed_id), manifest.kind, manifest.media_type
        )
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        if temporary_read is not None:
            response.headers["Cache-Control"] = "no-store"
            response.headers["Content-Encoding"] = "identity"
            temporary_read.mark_delivery(payload)
            return response
        record_data_access_audit(
            request,
            resource_id=str(parsed_id),
            tenant_id=tenant_id,
            metadata={
                "representation": "download",
                "manifest_profile_sha256": resolved_profile,
                "admission_payload_bytes_read": admission_store.observed_payload_bytes,
            },
        )
        return response


def _bureaucratic_replay_projection(value: object) -> object:
    """Remove renderer observation clocks from the semantic replay projection."""
    if isinstance(value, dict):
        mapping = cast("dict[str, object]", value)
        return {
            key: _bureaucratic_replay_projection(item)
            for key, item in mapping.items()
            if key != "render_timestamp"
        }
    if isinstance(value, list):
        return [_bureaucratic_replay_projection(item) for item in value]
    if isinstance(value, str):
        return _BUREAUCRATIC_OBSERVATION_TIMESTAMP.sub("observation-time", value)
    return value


def _bureaucratic_replay_as_of(
    *,
    temporal_scope: TemporalScope | None,
    observed_at: datetime,
) -> datetime:
    """Resolve replay time by semantic role: validity, transaction, observation."""
    if temporal_scope is None:
        return observed_at
    return temporal_scope.valid_at or temporal_scope.tx_at or observed_at


@dataclass(slots=True)
class _ArtifactBatchManifestReadBudget:
    """Track actual Core-reported manifest transfer bytes for one batch request."""

    requested_id_count: int
    limit_source_bytes: int
    consumed_source_bytes: int = 0


def _new_artifact_batch_manifest_read_budget(
    requested_id_count: int,
) -> _ArtifactBatchManifestReadBudget:
    """Derive the batch ceiling from request IDs and the resolver's two bounded reads."""
    if type(requested_id_count) is not int or requested_id_count < 1:
        raise ValueError("artifact_batch_manifest_budget_requires_nonempty_ids")
    max_reads_per_id = 2  # profileless selection reads default metadata, then its exact view
    return _ArtifactBatchManifestReadBudget(
        requested_id_count=requested_id_count,
        limit_source_bytes=(requested_id_count * max_reads_per_id * INSPECTOR_MANIFEST_MAX_BYTES),
    )


def _artifact_batch_manifest_budget_refusal(
    budget: _ArtifactBatchManifestReadBudget,
    *,
    artifact_id: ArtifactID,
    code: str,
    observed_source_bytes: int | None,
) -> Exception:
    """Return an explicit fail-closed batch refusal without exposing a partial batch."""
    return conflict(
        "The selected artifact manifest reads exceed or cannot prove the batch byte budget",
        code=code,
        extensions={
            "artifact_ref_or_route": f"/api/v1/artifacts/{artifact_id}",
            "requested_id_count": budget.requested_id_count,
            "limit_source_bytes": budget.limit_source_bytes,
            "consumed_source_bytes": budget.consumed_source_bytes,
            "observed_source_bytes": observed_source_bytes,
        },
    )


def _consume_artifact_batch_manifest_read(
    budget: _ArtifactBatchManifestReadBudget,
    *,
    artifact_id: ArtifactID,
    observed_source_bytes: int | None,
) -> None:
    """Charge only the immutable physical-transfer receipt returned by Core."""
    if type(observed_source_bytes) is not int or observed_source_bytes < 0:
        raise _artifact_batch_manifest_budget_refusal(
            budget,
            artifact_id=artifact_id,
            code="artifact_batch_manifest_read_usage_unavailable",
            observed_source_bytes=observed_source_bytes,
        )
    budget.consumed_source_bytes += observed_source_bytes
    if budget.consumed_source_bytes > budget.limit_source_bytes:
        raise _artifact_batch_manifest_budget_refusal(
            budget,
            artifact_id=artifact_id,
            code="artifact_batch_manifest_read_budget_exceeded",
            observed_source_bytes=observed_source_bytes,
        )


def _read_selected_artifact_manifest_profile(
    store: ArtifactStore,
    artifact_id: ArtifactID,
    manifest_profile_sha256: str | None,
    *,
    artifact_ref_or_route: str,
    read_budget: _ArtifactBatchManifestReadBudget | None,
) -> CoreJsonManifestBoundedRead:
    """Read one exact metadata selection under both the per-manifest and batch bounds."""
    max_manifest_bytes = INSPECTOR_MANIFEST_MAX_BYTES
    if read_budget is not None:
        remaining_source_bytes = read_budget.limit_source_bytes - read_budget.consumed_source_bytes
        if remaining_source_bytes <= 0:
            raise _artifact_batch_manifest_budget_refusal(
                read_budget,
                artifact_id=artifact_id,
                code="artifact_batch_manifest_read_budget_exceeded",
                observed_source_bytes=0,
            )
        max_manifest_bytes = min(max_manifest_bytes, remaining_source_bytes)

    try:
        manifest_read = read_core_manifest_profile_bounded(
            store,
            artifact_id,
            max_manifest_bytes=max_manifest_bytes,
            manifest_profile_sha256=manifest_profile_sha256,
            allow_profile_absent=True,
        )
    except CoreJsonReadBoundsRefusalError as exc:
        if read_budget is not None:
            observed_source_bytes = exc.observed_source_bytes
            if observed_source_bytes is not None:
                _consume_artifact_batch_manifest_read(
                    read_budget,
                    artifact_id=artifact_id,
                    observed_source_bytes=observed_source_bytes,
                )
            if not exc.source_usage_complete or observed_source_bytes is None:
                raise _artifact_batch_manifest_budget_refusal(
                    read_budget,
                    artifact_id=artifact_id,
                    code="artifact_batch_manifest_read_usage_unavailable",
                    observed_source_bytes=observed_source_bytes,
                ) from exc
            if (
                max_manifest_bytes < INSPECTOR_MANIFEST_MAX_BYTES
                and exc.limit_name == "max_manifest_bytes"
            ):
                raise _artifact_batch_manifest_budget_refusal(
                    read_budget,
                    artifact_id=artifact_id,
                    code="artifact_batch_manifest_read_budget_exceeded",
                    observed_source_bytes=observed_source_bytes,
                ) from exc
        raise
    if read_budget is not None:
        _consume_artifact_batch_manifest_read(
            read_budget,
            artifact_id=artifact_id,
            observed_source_bytes=manifest_read.observed_source_bytes,
        )
    return manifest_read


def _resolve_selected_artifact_manifest(
    store: ArtifactStore,
    artifact_id: ArtifactID,
    manifest_profile_sha256: str | None,
    *,
    artifact_ref_or_route: str,
    read_budget: _ArtifactBatchManifestReadBudget | None = None,
    migration_metadata: bool = False,
    allow_decision_grade_delivery: bool = False,
) -> CoreJsonManifestBoundedRead:
    """Resolve a default or exact view only through Core's owner-bound bounded reader."""
    try:
        default_read: CoreJsonManifestBoundedRead | None = None
        selected_profile = manifest_profile_sha256
        if selected_profile is None:
            default_read = _read_selected_artifact_manifest_profile(
                store,
                artifact_id,
                None,
                artifact_ref_or_route=artifact_ref_or_route,
                read_budget=read_budget,
            )
            selected_profile = artifact_manifest_profile_sha256(default_read.manifest)

        selected_read = _read_selected_artifact_manifest_profile(
            store,
            artifact_id,
            selected_profile,
            artifact_ref_or_route=artifact_ref_or_route,
            read_budget=read_budget,
        )
        if selected_read.manifest.kind in _CLOSED_DECISION_GRADE_SEGMENT_KINDS:
            raise not_found("The selected artifact was not found", code="artifact_not_found")
        if not allow_decision_grade_delivery:
            _require_decision_grade_http_release(selected_read.manifest)
        if default_read is not None and selected_read.manifest != default_read.manifest:
            raise CanonicalProfileRefusalError("canon_profile_selected_manifest_changed")
        if migration_surface(selected_read.manifest) and (
            not migration_metadata or manifest_profile_sha256 is None
        ):
            raise conflict(
                "An exact migration audit view is required",
                code="migration_selected_metadata_required",
            )
        return selected_read
    except CanonicalProfileRefusalError as exc:
        raise _canonical_profile_conflict(
            exc,
            artifact_ref_or_route=artifact_ref_or_route,
        ) from exc
    except FileNotFoundError as exc:
        if not store.has(artifact_id):
            raise not_found(str(exc), code="artifact_not_found") from exc
        raise not_found(
            "Selected artifact manifest profile is unavailable",
            code="artifact_manifest_profile_not_found",
        ) from exc
    except ArtifactIntegrityError as exc:
        raise conflict(
            "The selected artifact failed CAS integrity verification",
            code="artifact_integrity_failed",
        ) from exc
    except ArtifactOwnershipError as exc:
        raise not_found(
            "Selected artifact manifest profile is unavailable",
            code="artifact_manifest_profile_not_found",
        ) from exc
    except (TypeError, ValueError) as exc:
        raise _canonical_profile_conflict(
            CanonicalProfileRefusalError("canon_profile_selected_manifest_invalid"),
            artifact_ref_or_route=artifact_ref_or_route,
        ) from exc


def _parse_artifact_id(value: str) -> ArtifactID:
    try:
        return ArtifactID.model_validate(value)
    except (TypeError, ValueError) as exc:
        raise bad_request(
            "artifact_id must match sha256:<64-hex>",
            code="invalid_artifact_id",
        ) from exc


def _parse_artifact_ids(values: list[str]) -> list[ArtifactID]:
    try:
        return parse_artifact_ids(values)
    except (TypeError, ValueError) as exc:
        raise bad_request(
            "artifact_ids must contain only sha256:<64-hex> references",
            code="invalid_artifact_id",
        ) from exc


def _raw_capacity_refusal(limit: int, declared: int, observed: int | None) -> RuntimeHTTPError:
    return RuntimeHTTPError(
        status_code=413,
        error="payload_too_large",
        code="artifact_raw_admission_capacity_exceeded",
        detail="The selected artifact exceeds the configured whole-object admission capacity",
        extensions={
            "limit_bytes": limit,
            "declared_payload_bytes": declared,
            "observed_payload_bytes": observed,
        },
    )


def _run_with_artifact_profile_census[T](
    store: object,
    ref: ArtifactRef,
    apply: Callable[[], T],
    *,
    destination_artifact_id: ArtifactID | None = None,
) -> T:
    """Run a derivative write only while the owner's protected-profile census holds."""
    try:
        max_manifest_bytes, max_total_manifest_bytes, max_scanned_entries = (
            artifact_profile_census_limits()
        )
    except ValueError as exc:
        raise service_unavailable(
            "The artifact profile census capacity is misconfigured",
            code="artifact_profile_census_capacity_invalid",
        ) from exc
    try:
        return _apply_guarded_artifact_profile_census(
            store,
            ref,
            protected_kinds=DECISION_GRADE_PROTECTED_KINDS,
            allowed_protected_ref=None,
            allowed_same_kind_schema=None,
            max_manifest_bytes=max_manifest_bytes,
            max_total_manifest_bytes=max_total_manifest_bytes,
            max_scanned_entries=max_scanned_entries,
            stop_probe=lambda: None,
            apply=apply,
            destination_artifact_id=destination_artifact_id,
        )
    except ArtifactUnavailableError as exc:
        raise service_unavailable(
            "The current artifact profile census is unavailable",
            code="artifact_profile_census_unavailable",
        ) from exc


def _require_decision_grade_http_release(manifest: ArtifactManifest) -> None:
    """Withhold generic artifact views until the owner fence spans HTTP handoff."""
    if manifest.kind == "scientist.decision_grade_export":
        raise service_unavailable(
            "Decision-grade delivery requires a current Claim and source-rights fence",
            code="decision_grade_delivery_fence_unavailable",
        )


@dataclass(frozen=True, slots=True)
class _DecisionGradeDeliveryContext:
    export: Any
    owner: Any
    owner_key: Any
    packet_ref: ArtifactRef
    validity: Any
    segments: DecisionGradeSegmentBinding | None = None


def _selected_segment_export(
    request: Request,
    ctx: RuntimeApiContext,
    ref: ArtifactRef,
    manifest: ArtifactManifest,
) -> tuple[object, DecisionGradeSegmentBinding] | None:
    """Resolve a segmented decision from an independent owner, never its index."""
    schema = manifest.artifact_schema
    if schema is None or schema.name != DECISION_SEGMENT_ROOT_SCHEMA:
        return None
    from collections.abc import Mapping

    from polisyos.runtime.http.container import get_runtime_container
    from polisyos.scientist.evidence.claims import ClaimLedgerOwnerKey
    from polisyos.scientist.publishing import (
        DecisionGradeExport,
        OutputAudience,
        apply_current_decision_grade_export,
    )

    bindings = getattr(request.app.state, "runtime_decision_segment_bindings", None)
    key = (str(ref.artifact_id), ref.manifest_profile_sha256)
    selected = bindings.get(key) if isinstance(bindings, Mapping) else None
    container = get_runtime_container(request)
    if (
        container is None
        or schema.version != "1"
        or manifest.kind != DECISION_GRADE_ROOT_KIND
        or type(selected) is not DecisionGradeSegmentBinding
        or selected.ref != ref
        or ref.manifest_profile_sha256 is None
        or type(selected.owner_key) is not ClaimLedgerOwnerKey
        or type(selected.audience) is not OutputAudience
        or type(selected.packet_ref) is not ArtifactRef
        or selected.packet_ref.manifest_profile_sha256 is None
        or type(selected.read_limits) is not CoreJsonReadLimits
        or type(selected.segmented_profile) is not SegmentedArtifactProfile
    ):
        raise service_unavailable(
            "The selected decision segment owner is unavailable",
            code="decision_grade_segment_binding_unavailable",
        )
    enforce_artifact_tenant_access(
        request,
        ctx=ctx,
        artifact_id=selected.packet_ref.artifact_id,
        selected_manifest_profile_sha256=selected.packet_ref.manifest_profile_sha256,
        profile_source="lineage",
    )
    try:
        recipient = policy_bundle_audience(require_access_scope(request))
    except PolicyBundleViewRefusedError as exc:
        raise forbidden(
            "The recipient has no admitted decision audience",
            code="decision_grade_audience_forbidden",
        ) from exc
    if (
        selected.audience is not OutputAudience.PUBLIC
        and selected.audience.value != recipient.value
    ):
        raise forbidden(
            "The selected decision audience is not admitted for this recipient",
            code="decision_grade_audience_forbidden",
        )
    try:
        limits = decision_grade_read_limits()
        requested = selected.read_limits
        effective = CoreJsonReadLimits(
            max_bytes=min(limits.max_bytes, requested.max_bytes),
            max_manifest_bytes=min(limits.max_manifest_bytes, requested.max_manifest_bytes),
            max_depth=min(limits.max_depth, requested.max_depth),
            max_elements=min(limits.max_elements, requested.max_elements),
        )
        export = apply_current_decision_grade_export(
            ctx.store,
            ref,
            audience=selected.audience,
            claim_owner=container.claim_ledger_owner,
            claim_owner_key=selected.owner_key,
            expected_packet_ref=selected.packet_ref,
            segmented_profile=selected.segmented_profile,
            read_limits=effective,
            apply=lambda value, _head, _claims: value,
        )
        if type(export) is not DecisionGradeExport:
            raise ValueError("decision_grade_export_non_receipt")
    except (LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise forbidden(
            "The selected decision generation cannot be admitted",
            code="decision_grade_delivery_not_current",
        ) from exc
    return export.model_dump(mode="json"), replace(selected, read_limits=effective)


def _decision_grade_delivery_context(
    request: Request, ctx: RuntimeApiContext, payload: object
) -> _DecisionGradeDeliveryContext:
    """Resolve the candidate binding; the publisher re-verifies it at handoff."""
    from polisyos.runtime.http.container import get_runtime_container
    from polisyos.scientist.evidence.claims import ClaimLedgerOwnerKey
    from polisyos.scientist.publishing import DecisionGradeExport, OutputAudience

    container = get_runtime_container(request)
    validity = ctx.debug.bound_decision_validity_owner
    if container is None or validity is None:
        raise service_unavailable(
            "Current decision owners are required for delivery",
            code="decision_grade_delivery_fence_unavailable",
        )
    try:
        export = (
            DecisionGradeExport.model_validate_json(payload)
            if isinstance(payload, bytes)
            else DecisionGradeExport.model_validate(payload)
        )
        head = export.payload["claim_current_head"]
        report = export.payload["continuous_governance"]
        if not isinstance(head, dict) or not isinstance(report, dict):
            raise ValueError("decision_grade_binding_missing")
        owner_key = ClaimLedgerOwnerKey.model_validate(head["owner_key"])
        supplied_packet = report["decision_packet_ref"]
        if isinstance(supplied_packet, str) and export.audience is OutputAudience.PUBLIC:
            # The public report deliberately redacts the manifest selector.
            # Resolve it only from the registered owner, then require the same
            # selected view under the Claim fence for each delivery.
            packet_ref = validity.read_registered_packet_ref(supplied_packet)
            if (
                type(packet_ref) is not ArtifactRef
                or str(packet_ref.artifact_id) != supplied_packet
            ):
                raise ValueError("decision_grade_packet_not_registered")
        else:
            packet_ref = ArtifactRef.model_validate(supplied_packet)
        if packet_ref.manifest_profile_sha256 is None:
            raise ValueError("decision_grade_packet_profile_missing")
    except (KeyError, TypeError, ValueError) as exc:
        raise conflict(
            "The selected export cannot establish its current decision binding",
            code="decision_grade_delivery_binding_invalid",
        ) from exc
    try:
        audience = policy_bundle_audience(require_access_scope(request))
    except PolicyBundleViewRefusedError as exc:
        raise forbidden(
            "The recipient has no admitted decision audience",
            code="decision_grade_audience_forbidden",
        ) from exc
    if export.audience is not OutputAudience.PUBLIC and export.audience.value != audience.value:
        raise forbidden(
            "The selected decision audience is not admitted for this recipient",
            code="decision_grade_audience_forbidden",
        )
    enforce_artifact_tenant_access(
        request,
        ctx=ctx,
        artifact_id=packet_ref.artifact_id,
        selected_manifest_profile_sha256=packet_ref.manifest_profile_sha256,
        profile_source="lineage",
    )
    return _DecisionGradeDeliveryContext(
        export=export,
        owner=container.claim_ledger_owner,
        owner_key=owner_key,
        packet_ref=packet_ref,
        validity=validity,
    )


def _mark_decision_grade_delivery(
    request: Request,
    decision: _DecisionGradeDeliveryContext,
    manifest: ArtifactManifest,
    body: bytes,
    *,
    verify_projection: Callable[[object, object, object], Awaitable[None]] | None = None,
) -> None:
    try:
        mark_decision_grade_census(
            request,
            claim_owner=decision.owner,
            owner_key=decision.owner_key,
            audience=decision.export.audience,
            packet_ref=decision.packet_ref,
            schema=manifest.artifact_schema,
            export_digest=decision_grade_export_digest(decision.export),
            body_digest=hashlib.sha256(body).hexdigest(),
            segmented_profile=(
                decision.segments.segmented_profile if decision.segments is not None else None
            ),
            read_limits=decision.segments.read_limits if decision.segments is not None else None,
            verify_projection=verify_projection,
        )
    except (ArtifactHandoffClosedError, TypeError, ValueError) as exc:
        raise conflict(
            "The selected decision delivery binding is unavailable",
            code="decision_grade_delivery_binding_invalid",
        ) from exc


def _check_raw_json_structure(payload: bytes) -> None:
    """Check possible JSON before any whole-object semantic parser sees it."""
    decoder = codecs.getincrementaldecoder(json.detect_encoding(payload))(errors="surrogatepass")
    try:
        for offset in range(0, len(payload), 16_384):
            part = payload[offset : offset + 16_384]
            text = decoder.decode(part, final=offset + len(part) == len(payload))
            first = next((char for char in text if char not in " \t\r\n"), "")
            if first:
                if first not in '{["-0123456789tfn':
                    return
                break
        else:
            return
    except UnicodeDecodeError:
        # Opaque bytes still pass through the independent surface admission gate.
        return
    try:
        depth, elements = raw_json_structure_limits()
    except ValueError as exc:
        raise service_unavailable(
            "The raw JSON structure capacity is misconfigured",
            code="artifact_raw_structure_capacity_invalid",
        ) from exc
    try:
        enforce_core_json_structure_bounds(
            payload,
            limits=CoreJsonReadLimits(
                max_bytes=max(len(payload), 1),
                max_depth=depth,
                max_elements=elements,
                max_manifest_bytes=1,
            ),
        )
    except UnicodeDecodeError:
        return
    except CoreJsonReadBoundsRefusalError as exc:
        raise RuntimeHTTPError(
            status_code=413,
            error="payload_too_large",
            code="artifact_raw_structure_capacity_exceeded",
            detail="The selected artifact exceeds the configured JSON structure capacity",
            extensions={
                "max_depth": depth,
                "max_elements": elements,
                "observed_payload_bytes": len(payload),
            },
        ) from exc


def _bounded_raw_payload(
    store: object, manifest_read: CoreJsonManifestBoundedRead, *, limit: int
) -> tuple[bytes, int]:
    """Read one exact view through the owner-enforced bounded member contract."""
    manifest = manifest_read.manifest
    selected_ref = manifest_read.effective_ref
    if manifest.byte_size > limit:
        raise _raw_capacity_refusal(limit, manifest.byte_size, 0)
    open_member = getattr(store, "open_member_bounded", None)
    if not callable(open_member):
        raise service_unavailable(
            "The selected storage owner cannot provide a bounded exact artifact read",
            code="artifact_bounded_raw_reader_unavailable",
        )
    try:
        attempt = open_member(
            selected_ref,
            "blob",
            max_manifest_bytes=manifest_read.max_manifest_bytes,
            expected_manifest_sha256=hashlib.sha256(manifest_read.raw_manifest_bytes).hexdigest(),
            max_member_bytes=limit,
        )
        payload = BytesIO()
        with attempt as source:
            while True:
                remaining = limit - payload.tell()
                chunk = source.read(min(64 * 1024, remaining + 1))
                if type(chunk) is not bytes:
                    raise ArtifactIntegrityError("bounded artifact stream is not bytes")
                if len(chunk) > remaining:
                    raise _raw_capacity_refusal(
                        limit, manifest.byte_size, payload.tell() + len(chunk)
                    )
                if not chunk:
                    break
                payload.write(chunk)
            if (
                source.payload_integrity_verified is not True
                or source.receipt.byte_size != payload.tell()
                or source.receipt.byte_size != manifest.byte_size
                or source.member_size_bytes != manifest.byte_size
                or source.receipt.sha256 != manifest.integrity.sha256
                or source.observed_payload_bytes != payload.tell()
                or hashlib.sha256(payload.getbuffer()).hexdigest() != manifest.integrity.sha256
            ):
                raise ArtifactIntegrityError("bounded artifact receipt mismatch")
    except ArtifactMemberReadBoundsError as exc:
        raise _raw_capacity_refusal(limit, manifest.byte_size, exc.observed_payload_bytes) from exc
    except (AttributeError, NotImplementedError, TypeError) as exc:
        raise service_unavailable(
            "The selected storage owner cannot provide a bounded exact artifact read",
            code="artifact_bounded_raw_reader_unavailable",
        ) from exc
    except ArtifactIntegrityError as exc:
        raise conflict(
            "The selected artifact could not be verified before raw delivery",
            code="artifact_raw_integrity_unverified",
        ) from exc
    result = payload.getvalue()
    payload.close()
    _check_raw_json_structure(result)
    return result, len(result)


class _BoundedRawAdmissionStore:
    """Keep raw surface admission and its dependent reads within one profile."""

    def __init__(self, store: object, *, limit: int, initial_read_bytes: int) -> None:
        self._store = store
        self._limit = limit
        self.observed_payload_bytes = initial_read_bytes

    def __getattr__(self, name: str) -> object:
        return getattr(self._store, name)

    def _manifest_read(
        self, selector: ArtifactID | ArtifactRef | InputRef | str, profile: str | None = None
    ) -> CoreJsonManifestBoundedRead:
        if isinstance(selector, InputRef):
            if profile is not None and profile != selector.manifest_profile_sha256:
                raise CanonicalProfileRefusalError("canon_profile_selected_manifest_changed")
            return read_core_input_manifest_profile_bounded(
                self._store,
                selector,
                max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES,
            )
        if isinstance(selector, str):
            selector = ArtifactID.model_validate(selector)
        return read_core_manifest_profile_bounded(
            self._store,
            selector,
            max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES,
            manifest_profile_sha256=profile,
            allow_profile_absent=True,
        )

    def get_raw_manifest_bytes(
        self,
        selector: ArtifactID | ArtifactRef | InputRef | str,
        *,
        manifest_profile_sha256: str | None = None,
    ) -> bytes:
        return self._manifest_read(selector, manifest_profile_sha256).raw_manifest_bytes

    def get_manifest(self, selector: ArtifactID | ArtifactRef | InputRef | str) -> ArtifactManifest:
        return self._manifest_read(selector).manifest

    def get_manifest_by_profile(
        self, artifact_id: ArtifactID | str, profile: str
    ) -> ArtifactManifest:
        return self._manifest_read(artifact_id, profile).manifest

    def get_bytes(self, selector: ArtifactID | ArtifactRef | InputRef | str) -> bytes:
        manifest_read = self._manifest_read(selector)
        payload, observed = _bounded_raw_payload(self._store, manifest_read, limit=self._limit)
        self.observed_payload_bytes += observed
        return payload

    def verify(self, selector: ArtifactID | ArtifactRef | str) -> object:
        return SelectedProfileVerificationReader(self).verify(selector)


def _accepts_raw_representation(request: Request, *, media_type: str) -> bool:
    accept = str(request.headers.get("accept", "")).strip().lower()
    if not accept or accept == "*/*":
        return True
    accepted = {token.split(";", 1)[0].strip() for token in accept.split(",") if token.strip()}
    normalized_media_type = media_type.lower()
    return (
        "*/*" in accepted
        or "application/octet-stream" in accepted
        or normalized_media_type in accepted
        or ("text/plain" in accepted and normalized_media_type.startswith("text/"))
    )


def _prefers_raw_representation(request: Request, *, media_type: str) -> bool:
    accept = str(request.headers.get("accept", "")).strip().lower()
    if not accept or accept == "*/*":
        return False
    accepted = {token.split(";", 1)[0].strip() for token in accept.split(",") if token.strip()}
    if "application/json" in accepted:
        return False
    if _accepts_raw_representation(request, media_type=media_type):
        return True
    raise not_acceptable(
        "Requested Accept header does not support this artifact representation",
        code="artifact_representation_not_acceptable",
    )


def _raw_delivery_filename(response: Response, artifact_id: str, kind: str, media_type: str) -> str:
    """Identify immutable historical bytes separately from the live inspector view."""
    filename = _artifact_filename(artifact_id, kind, media_type)
    if kind == "scientist.decision_grade_export":
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-PolicyOS-Decision-Scope"] = "historical-only"
        return f"historical-only-{filename}"
    return filename


def _artifact_filename(artifact_id: str, kind: str, media_type: str) -> str:
    suffix = mimetypes.guess_extension(media_type.split(";", 1)[0].strip()) or ".bin"
    safe_kind = re.sub(r"[^a-z0-9._-]+", "-", kind.lower()).strip("-") or "artifact"
    short_id = artifact_id.split(":", 1)[-1][:12]
    return f"{safe_kind}-{short_id}{suffix}"


def _ensure_predictive_coverage_diagnostic_admission_allowed(
    payload: object,
    *,
    artifact_ref_or_route: str,
    artifact_store: object,
    artifact_id: ArtifactID,
    artifact_ref: ArtifactRef,
) -> None:
    """Admit only the limited dashboard projection under its candidate policy.

    The projection deliberately has no authority claim, so one exact missing
    base-surface signal is carried as a downgrade. Any selected manifest
    restriction, failed integrity check, scanner finding, or other downgrade
    remains a refusal.
    """
    _ensure_candidate_descriptive_projection_admission_allowed(
        payload,
        artifact_ref_or_route=artifact_ref_or_route,
        artifact_store=artifact_store,
        artifact_id=artifact_id,
        artifact_ref=artifact_ref,
        refusal_detail=("Predictive coverage diagnostic is blocked by composed surface admission"),
    )


def _ensure_candidate_descriptive_projection_admission_allowed(
    payload: object,
    *,
    artifact_ref_or_route: str,
    artifact_store: object,
    artifact_id: ArtifactID,
    artifact_ref: ArtifactRef,
    refusal_detail: str,
) -> None:
    """Allow only a descriptive projection with the exact missing-signal downgrade."""
    decision = authority_surface_decision(
        cast("Any", payload),
        surface="dashboard",
        purpose="dashboard_display",
        artifact_ref_or_route=artifact_ref_or_route,
        secret_pii_scope=_CANDIDATE_DESCRIPTIVE_PROJECTION_SCAN_SCOPE,
        block_on_secret_findings=True,
        artifact_store=cast("Any", artifact_store),
        artifact_id=artifact_id,
        artifact_ref=artifact_ref,
        require_cas_integrity=True,
        missing_authority_disposition="downgrade",
        missing_boundary_disposition="downgrade",
    )
    base_rows = [row for row in decision.authority_contributors if row.basis == "base_surface"]
    selected_rows = [
        row for row in decision.authority_contributors if row.basis == "selected_manifest"
    ]
    expected_projection_downgrade = (
        len(base_rows) == 1
        and base_rows[0].status == "downgraded"
        and base_rows[0].reason == "authority_surface_signal_missing"
        and not base_rows[0].blocking
    )
    selected_manifest_allows_dashboard = all(
        row.status == "allowed" and not row.blocking for row in selected_rows
    )
    if (
        decision.blocking
        or not expected_projection_downgrade
        or not selected_manifest_allows_dashboard
        or decision.integrity_status != "verified"
        or decision.secret_pii_finding_kinds
        or decision.time_source_dispositions
        or decision.s12_issue_codes
        or decision.candidate_firewall_issue_codes
        or "dashboard_display" in decision.may_not_use_for
    ):
        raise conflict(
            refusal_detail,
            code="authority_surface_admission_blocked",
            extensions={
                "artifact_ref_or_route": artifact_ref_or_route,
                "authority_surface_decision": decision.model_dump(mode="json"),
            },
        )


def _prepare_editable_draft_delivery(request: Request, selected_ref: ArtifactRef) -> None:
    try:
        audience = policy_bundle_audience(require_access_scope(request))
    except PolicyBundleViewRefusedError:
        audience = None
    if audience not in {PolicyBundleAudience.REVIEWER, PolicyBundleAudience.EXPERT}:
        raise forbidden(
            "The current recipient has no editable policy draft",
            code="bureaucratic_editable_draft_forbidden",
        )
    if selected_ref.kind not in {"scientist.decision_packet", "decision_packet"}:
        raise not_acceptable(
            "Select a decision packet to download the editable draft.",
            code="bureaucratic_editable_draft_unavailable",
        )
    prepare_source_delivery(request, selected_ref, recheck_recipient=True)


def _bureaucratic_draft_actor(request: Request) -> tuple[Any, str]:
    """Resolve the human author role from the current server-authorized scope."""
    scope = require_access_scope(request)
    audience = policy_bundle_audience(scope)
    if scope.principal_type != "user" or audience not in {
        PolicyBundleAudience.REVIEWER,
        PolicyBundleAudience.EXPERT,
    }:
        raise forbidden(
            "The current recipient cannot author a bureaucratic draft",
            code="bureaucratic_draft_write_forbidden",
        )
    return scope, "admin" if audience is PolicyBundleAudience.EXPERT else "analyst"


def _bureaucratic_editable_paths(
    request: Request, document: BureaucraticDocument, *, source_current: bool
) -> tuple[BureaucraticEditablePath, ...]:
    """Return the narrow server-owned operator-note edit path for an exact document."""
    if not source_current:
        return ()
    try:
        _scope, _role = _bureaucratic_draft_actor(request)
        language = document.language
        note = next((block for block in document.blocks if block.id == "operator_note"), None)
        current_text = note.text or "" if note is not None else ""
    except (RuntimeHTTPError, PolicyBundleViewRefusedError, AttributeError, ValueError):
        return ()
    digest = "sha256:" + hashlib.sha256(current_text.encode("utf-8")).hexdigest()
    return (
        BureaucraticEditablePath(
            block_id="operator_note",
            field="text",
            base_sha256=digest,
            language=language,
        ),
    )


_DraftSourceIssue = Literal["source_profile_changed", "decision_validity_not_current"]


def _decision_source_issue(
    ctx: RuntimeApiContext, source_ref: ArtifactRef, scope: AccessScope
) -> Literal["decision_validity_not_current"] | None:
    """Honor a registered decision's current verdict without registering draft material."""
    if source_ref.kind not in {"scientist.decision_packet", "decision_packet"}:
        return None
    validity = ctx.debug.bound_decision_validity_owner
    if validity is None:
        return "decision_validity_not_current"
    try:
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            registered = validity.read_registered_packet_ref(str(source_ref.artifact_id))
            # An unregistered draft can still be edited on its own exact
            # profile. This never confers authority for publication.
            if registered is None:
                return None
            if artifact_ref_identity_key(registered) != artifact_ref_identity_key(source_ref):
                return "decision_validity_not_current"
            evaluation = validity.read_run_index_projection(source_ref)
            if (
                not isinstance(evaluation, DecisionValidityEvaluation)
                or evaluation.decision_packet_ref != str(source_ref.artifact_id)
                or not evaluation.is_current_for_use()
            ):
                return "decision_validity_not_current"
    except (ArtifactOwnershipError, OSError, RuntimeError, ValueError, TypeError):
        return "decision_validity_not_current"
    return None


def _draft_source_issue(
    ctx: RuntimeApiContext, source_ref: ArtifactRef, scope: AccessScope
) -> _DraftSourceIssue | None:
    """Keep changed source profiles separate from invalidated decisions."""
    try:
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            current = ctx.store.get_manifest(source_ref.artifact_id)
    except (ArtifactOwnershipError, FileNotFoundError):
        return "source_profile_changed"
    if artifact_manifest_profile_sha256(current) != source_ref.manifest_profile_sha256:
        return "source_profile_changed"
    return _decision_source_issue(ctx, source_ref, scope)


def _require_draft_source(issue: _DraftSourceIssue | None) -> None:
    """Block new drafts and renditions, preserving the historical read."""
    if issue == "decision_validity_not_current":
        raise conflict(
            "The decision is no longer current or its validity could not be confirmed.",
            code="bureaucratic_draft_decision_not_current",
        )
    if issue == "source_profile_changed":
        raise conflict(
            "The draft source profile changed. Reopen it against the current source.",
            code="bureaucratic_draft_source_profile_stale",
        )


def _draft_version_response(
    *,
    request: Request,
    ctx: RuntimeApiContext,
    draft_ref: ArtifactRef,
    draft: BureaucraticDraftArtifact,
    draft_manifest: ArtifactManifest,
) -> BureaucraticDraftVersionResponse:
    """Build a readback DTO after current source access has been rechecked."""
    scope, _role = _bureaucratic_draft_actor(request)
    prepare_source_delivery(request, draft.source_ref, recheck_recipient=True)
    issue = _draft_source_issue(ctx, draft.source_ref, scope)
    current = issue is None
    editable_paths = _bureaucratic_editable_paths(request, draft.document, source_current=current)
    return BureaucraticDraftVersionResponse(
        meta=build_meta(request),
        draft_ref=draft_ref,
        draft_version=draft.draft_version,
        schema_version=draft.schema_version,
        source_ref=draft.source_ref,
        source_packet_sha256=draft.source_packet_sha256,
        parent_draft_ref=draft.parent_draft_ref,
        document=draft.document,
        template_ref=draft.template_ref,
        rule_version_ref=draft.rule_version_ref,
        rule_version_status=draft.rule_version_status,
        changed_fields=draft.changed_fields,
        editable_paths=editable_paths,
        actor_sub=draft.actor_sub,
        actor_role=draft.actor_role,
        authored_at=draft.authored_at,
        created_at=draft_manifest.created_at,
        currentness="current" if current else "stale",
        currentness_reason=issue or "source_profile_matches",
        recheck_status=issue or "selected_source_rechecked",
    )


def _ensure_surface_admission_allowed(
    payload: object,
    *,
    artifact_ref_or_route: str,
    surface: str,
    scope: str,
    artifact_store: object | None = None,
    artifact_id: ArtifactID | None = None,
    artifact_ref: ArtifactRef | None = None,
    require_cas_integrity: bool = False,
    technical_inspection_evidence_ref: ArtifactRef | None = None,
) -> None:
    if (
        artifact_ref is not None
        and artifact_id is not None
        and artifact_ref.artifact_id != artifact_id
    ):
        raise bad_request(
            "artifact_ref does not match artifact_id",
            code="artifact_reference_mismatch",
        )
    decision = authority_surface_decision(
        payload,
        surface=surface,
        purpose=TECHNICAL_INSPECTION_PURPOSE if technical_inspection_evidence_ref else None,
        technical_inspection_evidence_ref=technical_inspection_evidence_ref,
        artifact_ref_or_route=artifact_ref_or_route,
        secret_pii_scope=scope,
        block_on_secret_findings=True,
        artifact_store=artifact_store,
        artifact_id=artifact_id,
        artifact_ref=artifact_ref,
        require_cas_integrity=require_cas_integrity,
    )
    if not (decision.blocking or decision.visible_downgrade):
        return
    raise conflict(
        "Artifact surface blocked or downgraded by composed authority surface admission",
        code="authority_surface_admission_blocked",
        extensions={
            "artifact_ref_or_route": artifact_ref_or_route,
            "authority_surface_decision": decision.model_dump(mode="json"),
        },
    )


def _artifact_surface_admission_conflict(
    exc: ArtifactSurfaceAdmissionError,
    *,
    artifact_ref_or_route: str,
) -> Exception:
    return conflict(
        "Artifact surface blocked or downgraded by composed authority surface admission",
        code="authority_surface_admission_blocked",
        extensions={
            "artifact_ref_or_route": artifact_ref_or_route,
            "authority_surface_decision": exc.decision.model_dump(mode="json"),
        },
    )
