"""HTTP producers for governed artifact projections and realtime channel contracts."""

from __future__ import annotations

import os
from datetime import datetime  # noqa: TC003 - FastAPI resolves this annotation at runtime
from functools import lru_cache
from hmac import compare_digest
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from polisyos.core.security import UserIdentityClaims
from polisyos.runtime.http._openapi_contract_helpers import runtime_problem_example
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.container import get_runtime_container
from polisyos.runtime.http.dependencies import (
    get_access_scope,
    get_runtime_api_context,
    require_access_scope,
    set_authz_resource,
)
from polisyos.runtime.http.errors import RuntimeHTTPError, bad_request, conflict
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.security import is_fixture_identity_claims
from polisyos.runtime.http.services.confidence_ledger_risk_spend_contracts import (
    ConfidenceLedgerRiskSpendPacket,
)
from polisyos.runtime.http.services.confidence_ledger_risk_spend_projection import (
    ConfidenceLedgerRiskSpendProjectionService,
)
from polisyos.runtime.http.services.cycle_board_health import (
    CycleBoardHealthProjection,
    build_cycle_board_health,
)
from polisyos.runtime.http.services.cycle_board_projection import (
    CycleBoardExportResponse,
    CycleBoardProjectionPacket,
    CycleBoardProjectionService,
    CycleBoardReplayConflictError,
)
from polisyos.runtime.http.services.cycle_board_sources import HistoricalProducerAvailabilityError
from polisyos.runtime.http.services.governed_projections import (
    CHANNEL_REGISTRY,
    ChannelRegistryResponse,
    GovernedProjectionPacket,
    GovernedProjectionService,
    OwnerValidationTimeoutError,
    ProjectionCatalogResponse,
    ProjectionId,
    ReplayPinMismatchError,
)
from polisyos.runtime.http.services.run_paper_projection import RunPaperProjectionService

if TYPE_CHECKING:
    from fastapi import APIRouter, Depends, Query, Request, Response

    from polisyos.core.contracts import CatalogRunProfile
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import APIRouter, Depends, Query, Request, Response
    except ModuleNotFoundError:  # pragma: no cover
        APIRouter = cast("Any", None)
        Depends = cast("Any", None)
        Query = cast("Any", None)
        Request = cast("Any", Any)
        Response = cast("Any", Any)


def _build_router() -> APIRouter | None:
    if APIRouter is None:  # pragma: no cover - runtime dependency guard
        return None
    return APIRouter(prefix="/api/v1/exports", tags=["runtime-exports"])


router = _build_router()


def _repository_root() -> Path:
    configured_root = os.getenv("POLISYOS_GOVERNED_ARTIFACT_ROOT")
    return Path(configured_root) if configured_root else Path(__file__).resolve().parents[5]


@lru_cache(maxsize=1)
def _get_projection_service() -> GovernedProjectionService:
    return GovernedProjectionService(_repository_root())


@lru_cache(maxsize=8)
def _get_profiled_projection_service(
    root: Path, profile: CatalogRunProfile
) -> GovernedProjectionService:
    return GovernedProjectionService(root, catalog_run_profile=profile)


def _get_projection_service_for_request(
    request: Request,
    *,
    installed_depth: bool = False,
) -> GovernedProjectionService:
    container = get_runtime_container(request)
    profile = container.config.catalog_run_profile if container is not None else None
    installed = container.config.installed_depth_owner if container is not None else None
    if installed_depth and installed is not None:
        return GovernedProjectionService(
            installed.repository_root,
            catalog_run_profile=profile,
            installed_depth_owner=installed,
        )
    if profile is None:
        return _get_projection_service()
    return _get_profiled_projection_service(_repository_root(), profile)


def _get_cycle_board_projection_service(request: Request) -> CycleBoardProjectionService:
    context = get_runtime_api_context(request)
    access_scope = require_access_scope(request)
    container = get_runtime_container(request)
    installed = container.config.installed_depth_owner if container is not None else None
    return CycleBoardProjectionService(
        projection_service=_get_projection_service_for_request(request, installed_depth=True),
        run_index=context.run_index,
        repository_root=installed.repository_root if installed is not None else _repository_root(),
        movement_service=container.acquisition_movement_service if container is not None else None,
        stage_trace_resolver=RunPaperProjectionService(
            store=context.store,
            core_runs_root=context.core_runs_root,
            tenant_id=access_scope.tenant_id,
            decision_validity_reader=(
                container.decision_validity_service if container is not None else None
            ),
            claim_ledger_owner=(container.claim_ledger_owner if container is not None else None),
        ),
    )


@lru_cache(maxsize=1)
def _get_confidence_ledger_risk_spend_projection_service() -> (
    ConfidenceLedgerRiskSpendProjectionService
):
    return ConfidenceLedgerRiskSpendProjectionService(_repository_root())


_CYCLE_BOARD_EXPORT_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.governed_projection.depth_n_cycle_board",
        allow_empty_body=True,
    ),
)

_CONFIDENCE_LEDGER_RISK_SPEND_AUTHZ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.governed_projection.confidence_ledger_risk_spend",
        allow_empty_body=True,
    ),
)


if router is not None:
    _CYCLE_BOARD_SERVICE_DEPENDENCY = Depends(_get_cycle_board_projection_service)
    _CONFIDENCE_LEDGER_RISK_SPEND_SERVICE_DEPENDENCY = Depends(
        _get_confidence_ledger_risk_spend_projection_service
    )

    @router.get(
        "/governed-projections",
        response_model=ProjectionCatalogResponse,
        operation_id="list_governed_projections",
        summary="List governed artifact projection contracts",
    )
    def list_governed_projections(request: Request) -> ProjectionCatalogResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="runtime.governed_projection_catalog",
        )
        return ProjectionCatalogResponse(projections=_get_projection_service().catalog())

    @router.get(
        "/governed-projections/depth-n-cycle-board",
        response_model=CycleBoardExportResponse,
        operation_id="get_depth_n_cycle_board_projection",
        summary="Get the reviewer Cycle Board or replay its raw owner packet",
        dependencies=[Depends(_CYCLE_BOARD_EXPORT_AUTHZ)],
    )
    def get_depth_n_cycle_board_projection(
        request: Request,
        replay_target: Literal["raw_v1", "composed_v2"] | None = Query(default=None),
        artifact_content_hash: str | None = Query(default=None, max_length=128),
        projection_hash: str | None = Query(default=None, max_length=128),
        source_dependency_hash: str | None = Query(default=None, max_length=128),
        source_as_of: Annotated[datetime | None, Query()] = None,
        projection_rule_version: str | None = Query(default=None, max_length=128),
        composition_manifest_hash: str | None = Query(default=None, max_length=128),
        service: CycleBoardProjectionService = _CYCLE_BOARD_SERVICE_DEPENDENCY,
    ) -> CycleBoardExportResponse | Response:
        try:
            result = service.get(
                replay_target=replay_target,
                artifact_content_hash=artifact_content_hash,
                projection_hash=projection_hash,
                source_dependency_hash=source_dependency_hash,
                source_as_of=source_as_of,
                projection_rule_version=projection_rule_version,
                composition_manifest_hash=composition_manifest_hash,
            )
        except CycleBoardReplayConflictError as exc:
            raise conflict(str(exc), code="cycle_board_replay_conflict") from exc
        except OwnerValidationTimeoutError as exc:
            raise RuntimeHTTPError(
                status_code=503,
                error="service_unavailable",
                detail=str(exc),
                code="cycle_board_owner_validation_timeout",
                extensions={
                    "projection_id": exc.projection_id.value,
                    "timeout_seconds": exc.timeout_seconds,
                },
            ) from exc
        except HistoricalProducerAvailabilityError as exc:
            raise RuntimeHTTPError(
                status_code=503,
                error="service_unavailable",
                detail=str(exc),
                code="cycle_board_historical_source_invalid",
                extensions={"read_receipt": exc.read_receipt.model_dump(mode="json")},
            ) from exc
        if isinstance(result, CycleBoardProjectionPacket):
            return result
        return Response(
            content=result.model_dump_json().encode("utf-8"),
            media_type="application/json",
        )

    @router.get(
        "/governed-projections/confidence-ledger-risk-spend",
        response_model=ConfidenceLedgerRiskSpendPacket,
        operation_id="get_confidence_ledger_risk_spend_projection",
        summary="Get owner-validated confidence-ledger risk spend",
        dependencies=[Depends(_CONFIDENCE_LEDGER_RISK_SPEND_AUTHZ)],
    )
    def get_confidence_ledger_risk_spend_projection(
        artifact_content_hash: str | None = Query(default=None, max_length=128),
        projection_hash: str | None = Query(default=None, max_length=128),
        source_dependency_hash: str | None = Query(default=None, max_length=128),
        source_as_of: Annotated[datetime | None, Query()] = None,
        projection_rule_version: str | None = Query(default=None, max_length=128),
        service: ConfidenceLedgerRiskSpendProjectionService = (
            _CONFIDENCE_LEDGER_RISK_SPEND_SERVICE_DEPENDENCY
        ),
    ) -> ConfidenceLedgerRiskSpendPacket:
        try:
            return service.get(
                artifact_content_hash=artifact_content_hash,
                projection_hash=projection_hash,
                source_dependency_hash=source_dependency_hash,
                source_as_of=source_as_of,
                projection_rule_version=projection_rule_version,
            )
        except ReplayPinMismatchError as exc:
            raise conflict(
                str(exc),
                code="governed_projection_replay_pin_mismatch",
                extensions={
                    "field": exc.field,
                    "expected": exc.expected,
                    "actual": exc.actual,
                },
            ) from exc

    @router.get(
        "/governed-projections/cycle-board-health",
        response_model=CycleBoardHealthProjection,
        operation_id="get_cycle_board_health_projection",
        summary="Get bounded G8 health observations for the Cycle Board",
        responses={
            409: {
                "description": "The Cycle Board health replay no longer matches its sources.",
                "content": {
                    "application/problem+json": {
                        "schema": {"$ref": "#/components/schemas/RuntimeApiProblem"},
                        "examples": {
                            "cycle_board_health_replay_conflict": {
                                "summary": "The stored Cycle Board health source changed.",
                                "value": runtime_problem_example(
                                    status_code=409,
                                    code="cycle_board_health_replay_conflict",
                                    path=(
                                        "/api/v1/exports/governed-projections/cycle-board-health"
                                    ),
                                    request_id="req_cycle_board_health_replay_conflict",
                                ),
                            }
                        },
                    }
                },
            }
        },
        dependencies=[Depends(_CYCLE_BOARD_EXPORT_AUTHZ)],
    )
    def get_cycle_board_health_projection(
        request: Request,
        response: Response,
        export_projection_hash: str | None = Query(default=None, pattern=r"^sha256:[0-9a-f]{64}$"),
    ) -> CycleBoardHealthProjection:
        root = _repository_root()
        selection = os.getenv("POLISYOS_CYCLE_BOARD_LOCAL_HISTORY_SHA256")
        scope = get_access_scope(request)
        claims = getattr(request.state, "user_claims", None)
        local = None
        if (
            selection is not None
            and scope is not None
            and isinstance(claims, UserIdentityClaims)
            and not is_fixture_identity_claims(claims)
            and (claims.tenant_id, claims.cell_id, claims.sub)
            == (scope.tenant_id, scope.cell_id, scope.user_sub)
        ):
            from polisyos.runtime.http.services.cycle_board_local_history import (
                read_cycle_board_local_observation,
            )

            context = get_runtime_api_context(request)
            local = read_cycle_board_local_observation(
                root,
                selection,
                scope=scope,
                issuer=claims.iss,
                store=context.store,
                core_runs_root=context.core_runs_root,
            )
        result = build_cycle_board_health(root, local_selection_digest=selection, local=local)
        if export_projection_hash is not None and not compare_digest(
            export_projection_hash, result.projection_hash
        ):
            raise conflict(
                "Cycle Board health replay no longer matches its sources",
                code="cycle_board_health_replay_conflict",
            )
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.get(
        "/governed-projections/{projection_id}",
        response_model=GovernedProjectionPacket,
        operation_id="get_governed_projection",
        summary="Get a replayable governed artifact projection",
    )
    def get_governed_projection(
        projection_id: ProjectionId,
        request: Request,
        payload_schema_version: Literal["v1", "v2"] = Query(default="v1"),
        artifact_content_hash: str | None = Query(default=None, max_length=128),
        projection_hash: str | None = Query(default=None, max_length=128),
        source_dependency_hash: str | None = Query(default=None, max_length=128),
        source_as_of: Annotated[datetime | None, Query()] = None,
    ) -> GovernedProjectionPacket:
        if payload_schema_version == "v2" and projection_id is not ProjectionId.ACQUISITION_GROWTH:
            raise bad_request(
                "payload_schema_version_v2_only_supported_for_acquisition_growth",
                code="governed_projection_payload_version_unsupported",
            )
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind=f"runtime.governed_projection.{projection_id.value}",
        )
        try:
            return _get_projection_service_for_request(
                request,
                installed_depth=projection_id is ProjectionId.DEPTH_N_CYCLE_BOARD,
            ).get(
                projection_id,
                artifact_content_hash=artifact_content_hash,
                projection_hash=projection_hash,
                source_dependency_hash=source_dependency_hash,
                source_as_of=source_as_of,
                payload_schema_version=payload_schema_version,
            )
        except ReplayPinMismatchError as exc:
            raise conflict(
                str(exc),
                code="governed_projection_replay_pin_mismatch",
                extensions={
                    "field": exc.field,
                    "expected": exc.expected,
                    "actual": exc.actual,
                },
            ) from exc

    @router.get(
        "/channel-registry",
        response_model=ChannelRegistryResponse,
        operation_id="get_runtime_channel_registry",
        summary="Get governed non-OpenAPI runtime channels",
    )
    def get_runtime_channel_registry(request: Request) -> ChannelRegistryResponse:
        set_authz_resource(
            request,
            tenant_id=getattr(request.state, "tenant_id", None),
            kind="runtime.channel_registry",
        )
        return ChannelRegistryResponse(channels=CHANNEL_REGISTRY)


__all__ = ["router"]
