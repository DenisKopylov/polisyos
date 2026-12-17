"""Public routes debug module API."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from polisyos.core.contracts.runtime import (
    GovernanceDebugResponse,
    NodeDebugResponse,
    RunCompareResponse,
    RunEquilibriaResponse,
    RunErrorsResponse,
    RunFeedbackResponse,
    SimulationResultCandidateResponse,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    build_meta,
    enforce_run_tenant_access,
    get_runtime_api_context,
    record_data_access_audit,
    require_access_scope,
    set_authz_resource,
)
from polisyos.runtime.http.errors import (
    CANONICAL_PROFILE_REFUSAL_RESPONSES,
    conflict,
    forbidden,
    not_found,
)
from polisyos.runtime.http.routes.auth import _project_auth_me_identity
from polisyos.runtime.http.services.debug import SimulationResultProjectionError
from polisyos.runtime.http.services.source_retirement import (
    hold_source_recipient,
    prepare_source_delivery,
)
from polisyos.runtime.http.temporary_artifact_egress import mark_source_use_delivery

if TYPE_CHECKING:
    from fastapi import APIRouter, Depends, Request, Response
else:
    try:  # pragma: no cover - optional runtime dependency
        from fastapi import APIRouter, Depends, Request, Response
    except ModuleNotFoundError:  # pragma: no cover
        APIRouter = cast("Any", None)
        Depends = cast("Any", None)
        Request = cast("Any", Any)
        Response = cast("Any", Any)


def _build_router() -> APIRouter:
    if APIRouter is None:  # pragma: no cover - runtime dependency guard
        raise RuntimeError("runtime HTTP routes require FastAPI to be installed")
    return APIRouter(prefix="/api/v1/debug/runs", tags=["runtime-debug"])


router = _build_router()


if router is not None:

    @router.get(
        "/{run_id}/nodes/{alias}",
        response_model=NodeDebugResponse,
        operation_id="get_node_debug",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_node_debug(
        run_id: str,
        alias: str,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> NodeDebugResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.node_debug",
        )
        debug_view = ctx.debug.get_node_debug(run, alias=alias)
        return NodeDebugResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            debug=debug_view,
        )

    @router.get(
        "/{run_id}/nodes/{alias}/simulation-result",
        response_model=SimulationResultCandidateResponse,
        operation_id="get_node_simulation_result_candidate",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_node_simulation_result_candidate(
        run_id: str,
        alias: str,
        request: Request,
        response: Response,
        artifact_id: str | None = None,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> SimulationResultCandidateResponse:
        """Read a verified candidate result without opening generic authority surfaces."""
        response.headers["Cache-Control"] = "no-store"
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.simulation_result_candidate",
        )
        try:
            debug_view = ctx.debug.get_simulation_result_candidate(
                run,
                alias=alias,
                artifact_id=artifact_id,
            )
        except KeyError as exc:
            raise not_found(
                "The named workflow node was not found in the persisted run",
                code="simulation_result_node_not_found",
            ) from exc
        except SimulationResultProjectionError as exc:
            raise conflict(exc.detail, code=exc.code) from exc
        artifact_id_text = str(debug_view.artifact_ref.artifact_id)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.simulation_result_candidate",
            artifact_id=artifact_id_text,
        )
        record_data_access_audit(
            request,
            resource_id=f"{run_id}:{alias}:{artifact_id_text}",
            resource_kind="runtime.simulation_result_candidate",
            tenant_id=run.details.tenant_id,
            metadata={
                "run_id": run_id,
                "node_alias": alias,
                "artifact_id": artifact_id_text,
                "projection_class": debug_view.projection_class,
            },
        )
        return SimulationResultCandidateResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            debug=debug_view,
        )

    @router.get(
        "/{run_id}/governance",
        response_model=GovernanceDebugResponse,
        operation_id="get_governance_debug",
        responses={
            **CANONICAL_PROFILE_REFUSAL_RESPONSES,
            200: {
                "headers": {
                    "Cache-Control": {
                        "description": "Private runtime response is not stored.",
                        "schema": {"type": "string", "const": "no-store"},
                    },
                    "X-PolicyOS-Reader-Revision": {
                        "description": (
                            "Current /auth/me authority revision for a verified reader; "
                            "omitted without a verified owner."
                        ),
                        "schema": {
                            "type": "string",
                            "pattern": r"^sha256:[0-9a-f]{64}$",
                        },
                    },
                    "X-PolicyOS-Reader-Cell": {
                        "description": (
                            "Exact routed cell ID for a verified reader; omitted without "
                            "a verified owner."
                        ),
                        "schema": {"type": "string", "minLength": 1},
                    },
                }
            },
        },
    )
    def get_governance_debug(
        run_id: str,
        request: Request,
        response: Response,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> GovernanceDebugResponse:
        response.headers["Cache-Control"] = "no-store"
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        credential = getattr(request.state, "auth_me_verified_credential", None)
        routed_cell_id = getattr(request.state, "cell_id", None)
        verified = isinstance(credential, str) and bool(credential)
        if verified:
            identity = _project_auth_me_identity(request)
            scope = require_access_scope(request)
            if (
                scope.principal_type != "user"
                or scope.delegation_jti
                or scope.user_sub != identity.user_id
                or scope.tenant_id != identity.tenant_id
                or scope.cell_id != identity.cell_id
                or (routed_cell_id is not None and identity.cell_id != routed_cell_id)
            ):
                raise forbidden(
                    "Reader does not match this request", code="governance_reader_mismatch"
                )
            if identity.auth_session_revision is not None and isinstance(routed_cell_id, str):
                response.headers["X-PolicyOS-Reader-Revision"] = identity.auth_session_revision
                response.headers["X-PolicyOS-Reader-Cell"] = routed_cell_id
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.governance_debug",
        )
        # Both the report and the packet fallback can contribute to the same response.
        selected = (run.experiment_state_ref, run.decision_packet_ref)
        for ref in selected:
            if ref is not None:
                prepare_source_delivery(request, ref, recheck_recipient=verified)
        debug_view = ctx.debug.get_governance_debug(run)
        if debug_view.report_ref is not None:
            prepare_source_delivery(request, debug_view.report_ref, recheck_recipient=verified)
        elif verified and not any(selected):
            recipient = require_access_scope(request)
            mark_source_use_delivery(
                request, admit=lambda stack: hold_source_recipient(request, stack, recipient)
            )
        return GovernanceDebugResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            debug=debug_view,
        )

    @router.get(
        "/{run_id}/errors",
        response_model=RunErrorsResponse,
        operation_id="get_run_errors",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_errors(
        run_id: str,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunErrorsResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_errors",
        )
        errors, notes = ctx.debug.get_run_errors_with_notes(run)
        return RunErrorsResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            run_id=run_id,
            errors=errors,
            notes=notes,
        )

    @router.get(
        "/{run_id}/feedback",
        response_model=RunFeedbackResponse,
        operation_id="get_run_feedback",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_feedback(
        run_id: str,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunFeedbackResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_feedback",
        )
        feedback = ctx.feedback.get_run_feedback(run)
        return RunFeedbackResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            feedback=feedback,
        )

    @router.get(
        "/{run_id}/equilibria",
        response_model=RunEquilibriaResponse,
        operation_id="get_run_equilibria",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_equilibria(
        run_id: str,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunEquilibriaResponse:
        run = ctx.run_index.get_run(run_id)
        enforce_run_tenant_access(request, ctx=ctx, run=run)
        set_authz_resource(
            request,
            tenant_id=run.details.tenant_id,
            kind="runtime.run_equilibria",
        )
        equilibria = ctx.feedback.get_run_equilibria(run)
        return RunEquilibriaResponse(
            meta=build_meta(request, source_kinds=[run.source_kind]),
            equilibria=equilibria,
        )

    @router.get(
        "/{left_run_id}/compare/{right_run_id}",
        response_model=RunCompareResponse,
        operation_id="get_run_compare",
        responses=CANONICAL_PROFILE_REFUSAL_RESPONSES,
    )
    def get_run_compare(
        left_run_id: str,
        right_run_id: str,
        request: Request,
        ctx: RuntimeApiContext = Depends(get_runtime_api_context),
    ) -> RunCompareResponse:
        left_run = ctx.run_index.get_run(left_run_id)
        right_run = ctx.run_index.get_run(right_run_id)
        if left_run.details.tenant_id != right_run.details.tenant_id:
            raise forbidden(
                "Cross-tenant run comparison requires an explicit privileged capability",
                code="cross_tenant_compare_forbidden",
            )
        enforce_run_tenant_access(request, ctx=ctx, run=left_run)
        enforce_run_tenant_access(request, ctx=ctx, run=right_run)
        set_authz_resource(
            request,
            tenant_id=left_run.details.tenant_id,
            kind="runtime.run_compare",
        )
        compare = ctx.feedback.compare_runs(left_run, right_run)
        return RunCompareResponse(
            meta=build_meta(request, source_kinds=[left_run.source_kind, right_run.source_kind]),
            compare=compare,
        )
