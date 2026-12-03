"""Authenticated control and replay of scoped observation work."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.security import AccessScope
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import require_access_scope
from polisyos.runtime.http.errors import conflict, forbidden, not_found, service_unavailable
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.control.observation_lifecycle import (
    ObservationConflictError,
    ObservationLifecycleRead,
    ObservationLifecycleService,
    ObservationRecheckCommand,
    ObservationRevisionCommand,
    ObservationScopeError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

router = APIRouter(prefix="/api/v1/control/observation-lifecycle", tags=["runtime-observation"])
_RESOURCE = ResourceBindingSpec(
    source=ResourceBindingSource.TENANT_COLLECTION,
    resource_kind="runtime.observation_lifecycle",
    allow_empty_body=True,
)
_READ = require_action_permission(RuntimePermission.RUNS_VIEW, _RESOURCE)
_WRITE = require_action_permission(RuntimePermission.RUNS_LAUNCH, _RESOURCE)
_Scope = Annotated[AccessScope, Depends(require_access_scope)]
_Plan = Annotated[str, Path(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,95}$")]


class ObservationSnapshotSelection(SelectedArtifactRef):
    """Select the exact dated snapshot for a revision command."""


class ObservationRevisionRequest(ObservationRevisionCommand):
    """Carry the snapshot selection through the HTTP input contract."""

    snapshot_ref: ObservationSnapshotSelection


def _observation_response_example(
    *, pending_recheck: bool = False
) -> dict[int | str, dict[str, object]]:
    """Render a local snapshot or its outstanding recheck through the response DTO."""
    at = "2026-12-03T09:00:00Z"
    selection = {
        "artifact_id": "sha256:" + "a" * 64,
        "media_type": "application/json",
        "manifest_profile_sha256": "sha256:" + "b" * 64,
    }
    scope = {
        "plan_id": "local-plan",
        "tenant_id": "local-tenant",
        "cell_id": "local-cell",
        "audience": "local-review",
    }
    edition = {
        **selection,
        "artifact_id": "sha256:" + "c" * 64,
        "kind": "runtime.observation_lifecycle.edition",
    }
    basis = {
        "source_id": "delivery-register",
        "basis_ref": {
            **selection,
            "artifact_id": "sha256:" + "d" * 64,
            "kind": "example.observation_source",
        },
        "requested_through": 1,
    }
    operations = (
        [
            {
                "intent": {
                    **scope,
                    "event_id": "observation:local-recheck",
                    "revision": 1,
                    "edition_ref": edition,
                    "mode": "recheck",
                    "basis": basis,
                    "due_at": at,
                    "provider_profile_sha256": "e" * 64,
                    "quoted_usd": "0.125",
                },
                "status": "awaiting_receipt",
            }
        ]
        if pending_recheck
        else []
    )
    result = ObservationLifecycleRead.model_validate(
        {
            **scope,
            "recipients": ["local-operator"],
            "as_of": at,
            "revision": 1,
            "mode": "snapshot",
            "status": "snapshot",
            "edition_ref": edition,
            "historical": False,
            "issued_at": at,
            "snapshot_ref": {**selection, "kind": "example.dated_observation"},
            "basis": [basis],
            "start_at": None,
            "end_at": None,
            "cadence_seconds": None,
            "paid_future_operations": 0,
            "paid_future_price_usd": "0",
            "operations": operations,
            "source_progress": [{**basis, "verified_through": 0, "has_gap": True}],
            "accounting": {
                "ordinary_limit_usd": "0.500",
                "spent_usd": "0",
                "pending_usd": "0.125" if pending_recheck else "0",
                "protected_reserve_usd": "0.750",
                "protected_available_usd": "0.750",
                "ledger_revision": int(pending_recheck),
            },
            "custody_obligation_refs": [],
            "custody_reactions": [],
        }
    )
    return {200: {"content": {"application/json": {"example": result.model_dump(mode="json")}}}}


def _owner(request: Request) -> ObservationLifecycleService:
    owner = request.app.state.runtime_container.config.overrides.observation_lifecycle_service
    if type(owner) is not ObservationLifecycleService:
        raise service_unavailable(
            "The observation lifecycle owner is not configured",
            code="observation_owner_not_configured",
        )
    return owner


def _control(action: Callable[[], ObservationLifecycleRead]) -> ObservationLifecycleRead:
    try:
        return action()
    except ObservationScopeError as exc:
        raise forbidden("The observation lifecycle scope is unavailable", code=str(exc)) from exc
    except ObservationConflictError as exc:
        raise conflict("The observation lifecycle history does not match", code=str(exc)) from exc
    except KeyError as exc:
        raise not_found(
            "The selected observation edition is unavailable",
            code="observation_edition_unavailable",
        ) from exc


@router.get(
    "/{plan_id}",
    response_model=ObservationLifecycleRead,
    operation_id="read_observation_lifecycle",
    responses=_observation_response_example(),
    dependencies=[Depends(_READ)],
)
def read_observation_lifecycle(
    request: Request,
    response: Response,
    plan_id: _Plan,
    scope: _Scope,
    revision: Annotated[int | None, Query(ge=1)] = None,
) -> ObservationLifecycleRead:
    """Read current or explicitly selected historical observation state."""
    response.headers["Cache-Control"] = "no-store"
    return _control(lambda: _owner(request).read(scope, plan_id, revision))


@router.post(
    "/{plan_id}/revisions",
    response_model=ObservationLifecycleRead,
    operation_id="revise_observation_lifecycle",
    responses=_observation_response_example(),
    dependencies=[Depends(_WRITE)],
)
def revise_observation_lifecycle(
    request: Request,
    plan_id: _Plan,
    scope: _Scope,
    command: ObservationRevisionRequest,
) -> ObservationLifecycleRead:
    """Issue a dated snapshot, change the watch schedule or close paid work."""
    revision = ObservationRevisionCommand.model_validate(command.model_dump())
    return _control(lambda: _owner(request).revise(scope, plan_id, revision))


@router.post(
    "/{plan_id}/rechecks",
    response_model=ObservationLifecycleRead,
    operation_id="recheck_observation_lifecycle",
    responses=_observation_response_example(pending_recheck=True),
    dependencies=[Depends(_WRITE)],
)
def recheck_observation_lifecycle(
    request: Request,
    plan_id: _Plan,
    scope: _Scope,
    command: ObservationRecheckCommand,
) -> ObservationLifecycleRead:
    """Request one paid recheck for an admitted source under the current edition."""
    return _control(lambda: _owner(request).recheck(scope, plan_id, command))


@router.post(
    "/{plan_id}/advance",
    response_model=ObservationLifecycleRead,
    operation_id="advance_observation_lifecycle",
    responses=_observation_response_example(),
    dependencies=[Depends(_WRITE)],
)
def advance_observation_lifecycle(
    request: Request,
    plan_id: _Plan,
    scope: _Scope,
) -> ObservationLifecycleRead:
    """Advance due work or reconcile a pending receipt on the owner clock."""
    return _control(lambda: _owner(request).advance(scope, plan_id))
