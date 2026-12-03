"""Open and confirm exact candidate policy edits in an owned Runtime run."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from polisyos.core.security import AccessScope
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import (
    RuntimeApiContext,
    enforce_run_tenant_access,
    get_runtime_api_context,
    require_access_scope,
)
from polisyos.runtime.http.errors import RuntimeHTTPError, conflict, forbidden, not_found
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.control.policy_revision import (
    PolicyRevisionConflictError,
    PolicyRevisionDocument,
    PolicyRevisionForbiddenError,
    PolicyRevisionLocator,
    PolicyRevisionOutcome,
    PolicyRevisionPreview,
    PolicyRevisionRead,
    PolicyRevisionService,
    PolicyRevisionSubmission,
    PolicyRevisionUnavailableError,
)

if TYPE_CHECKING:
    from pydantic import BaseModel

router = APIRouter(prefix="/api/v1/control/policy-revisions", tags=["runtime-policy-revisions"])
_READ = require_action_permission(
    RuntimePermission.RUNS_VIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.policy_revision.read",
        allow_empty_body=True,
    ),
)
_EDIT = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.policy_revision.edit",
    ),
)
_Scope = Annotated[AccessScope, Depends(require_access_scope)]
_Context = Annotated[RuntimeApiContext, Depends(get_runtime_api_context)]
_Run = Annotated[str, Path(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,159}$")]

_EXAMPLE_LOCATOR = PolicyRevisionLocator(
    artifact_id="sha256:" + "a" * 64, manifest_profile_sha256="sha256:" + "b" * 64
)
_EXAMPLE_DOCUMENT = PolicyRevisionDocument(
    run_id="district-access-local",
    base_edition=1,
    base=_EXAMPLE_LOCATOR,
    variant_id="shorter-intake",
    stage="intake",
    district="north",
    group="resident",
    channel="counter",
    title="District access review",
    maximum_wait_days=4,
)
_EXAMPLE_READ = PolicyRevisionRead(
    document=_EXAMPLE_DOCUMENT,
    current_edition=1,
    predecessor_edition=None,
    comparison=_EXAMPLE_LOCATOR,
    outcome=PolicyRevisionOutcome(
        selected_cases=250,
        completed_cases=180,
        altered_cases=250,
        latest_projected_completion_on="2026-01-19",
        limitations=("candidate_timing_requires_process_owner_confirmation",),
        next_action="Confirm the scoped timing change with the named process owner.",
    ),
    selected_by=None,
    selected_at=None,
    can_edit=True,
)
_EXAMPLE_PREVIEW = PolicyRevisionPreview(
    preview=_EXAMPLE_LOCATOR,
    effect="recalculation",
    before=_EXAMPLE_DOCUMENT,
    after=_EXAMPLE_DOCUMENT.model_copy(update={"maximum_wait_days": 2}),
    selected_cases=250,
    affected_readers=("case_reviewer", "decision_reader"),
)


def _response(example: BaseModel) -> dict[int | str, dict[str, object]]:
    return {200: {"content": {"application/json": {"example": example.model_dump(mode="json")}}}}


def _owner(request: Request, context: RuntimeApiContext, run_id: str) -> PolicyRevisionService:
    service = request.app.state.runtime_container.policy_revision_service
    if not isinstance(service, PolicyRevisionService):
        raise not_found("Policy revision is unavailable.", code="policy_revision_run_unavailable")
    run = context.run_index.get_run(run_id)
    enforce_run_tenant_access(request, ctx=context, run=run)
    if service.initial_comparison not in run.details.root_artifacts:
        raise not_found("Policy revision is unavailable.", code="policy_revision_run_unavailable")
    return service


def _response_error(exc: ValueError) -> RuntimeHTTPError:
    if isinstance(exc, PolicyRevisionForbiddenError):
        return forbidden("The current account cannot use this policy revision.", code=str(exc))
    if isinstance(exc, PolicyRevisionUnavailableError):
        return not_found("Policy revision is unavailable.", code=str(exc))
    return conflict("Reopen the selected revision and review the proposed change.", code=str(exc))


@router.get(
    "/{run_id}",
    operation_id="read_policy_revision",
    response_model=PolicyRevisionRead,
    responses=_response(_EXAMPLE_READ),
    dependencies=[Depends(_READ)],
)
def read_policy_revision(
    run_id: _Run,
    request: Request,
    response: Response,
    scope: _Scope,
    context: _Context,
    revision: Annotated[int | None, Query(ge=1)] = None,
) -> PolicyRevisionRead:
    """Read the exact current or historical candidate through the owned run."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return _owner(request, context, run_id).read(scope, run_id, revision)
    except (
        PolicyRevisionConflictError,
        PolicyRevisionForbiddenError,
        PolicyRevisionUnavailableError,
    ) as exc:
        raise _response_error(exc) from exc


@router.post(
    "/{run_id}/preview",
    operation_id="preview_policy_revision",
    response_model=PolicyRevisionPreview,
    responses=_response(_EXAMPLE_PREVIEW),
    dependencies=[Depends(_EDIT)],
)
def preview_policy_revision(
    run_id: _Run,
    body: PolicyRevisionSubmission,
    request: Request,
    response: Response,
    scope: _Scope,
    context: _Context,
) -> PolicyRevisionPreview:
    """Inspect and bind a proposed diff to the authenticated editor."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return _owner(request, context, run_id).preview(scope, run_id, body)
    except (
        PolicyRevisionConflictError,
        PolicyRevisionForbiddenError,
        PolicyRevisionUnavailableError,
    ) as exc:
        raise _response_error(exc) from exc


@router.post(
    "/{run_id}/confirm",
    operation_id="confirm_policy_revision",
    response_model=PolicyRevisionRead,
    responses=_response(_EXAMPLE_READ),
    dependencies=[Depends(_EDIT)],
)
def confirm_policy_revision(
    run_id: _Run,
    body: PolicyRevisionLocator,
    request: Request,
    response: Response,
    scope: _Scope,
    context: _Context,
) -> PolicyRevisionRead:
    """Record the choice and recalculate a still-current material edit."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return _owner(request, context, run_id).confirm(scope, run_id, body)
    except (
        PolicyRevisionConflictError,
        PolicyRevisionForbiddenError,
        PolicyRevisionUnavailableError,
    ) as exc:
        raise _response_error(exc) from exc
