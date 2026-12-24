"""Produce and read scoped, unverified model candidates for Atlas Clerk."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.fabric import SourceAccessRefusal
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import require_access_scope
from polisyos.runtime.http.errors import forbidden, not_found
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.routes.private_sources import hold_source_recipient
from polisyos.runtime.http.services.control.model_context import (
    CANDIDATE_KIND,
    ContextCandidateReading,
    hold_candidate_delivery,
    produce_context_candidate,
    read_context_candidate,
)
from polisyos.runtime.http.temporary_artifact_egress import mark_source_use_delivery

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from contextlib import ExitStack

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.llm import LLMProducerOperationBinding
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion import SourceRightsJournal
    from polisyos.runtime.http.services.control.model_context import ContextSelection
    from polisyos.scientist import GatewayDispatch, GatewayLLMConfig, GatewayRouteBudget


@dataclass(frozen=True, slots=True)
class ContextCandidateCase:
    """Server-selected role, evidence edition, recipient, and local model."""

    tenant_id: str
    cell_id: str
    subject: str
    selection: ContextSelection
    gateway: GatewayLLMConfig
    model: str
    route_budgets: Mapping[str, GatewayRouteBudget] | None = None

    def __post_init__(self) -> None:
        """Require an exact recipient and an explicit loopback Gateway profile."""
        targets = (self.gateway.base_url, *self.gateway.fallback_urls)
        if not all((self.tenant_id, self.cell_id, self.subject, self.model)):
            raise ValueError("Model context requires an explicit case recipient and model.")
        if self.gateway.capture_prompt or not all(_is_loopback_gateway(url) for url in targets):
            raise ValueError("Model context requires loopback Gateway without prompt capture.")
        if self.route_budgets is not None:
            object.__setattr__(self, "route_budgets", MappingProxyType(dict(self.route_budgets)))

    @property
    def selected_operation(self) -> LLMProducerOperationBinding | None:
        """Reopen the server-selected primary operation for both creation and reading."""
        budget = (self.route_budgets or {}).get(self.gateway.base_url)
        if budget is None or (budget.tariff.provider_route, budget.tariff.model) != (
            self.gateway.base_url,
            self.model,
        ):
            return None
        return budget.operation_binding

    def admit_gateway_dispatch(self, dispatch: GatewayDispatch) -> None:
        """Confirm the exact model and response format at the POST boundary."""
        budgets = self.route_budgets
        endpoint_allowed = (
            dispatch.url == self.gateway.base_url
            if dispatch.primary
            else budgets is not None
            and dispatch.url in self.gateway.fallback_urls
            and dispatch.url in budgets
        )
        if (
            not endpoint_allowed
            or dispatch.model != self.model
            or dispatch.requires_tools
            or not dispatch.requires_response_format
        ):
            raise LLMSettlementOwnershipError("model_context_route_not_admitted")


@dataclass(frozen=True, slots=True)
class ContextCandidateProfile:
    """Compose the rights-bound candidate library independently of generic artifact reads."""

    cas: FileSystemCAS
    rights: SourceRightsJournal
    cases: tuple[ContextCandidateCase, ...]

    def __post_init__(self) -> None:
        """Require a single owner selection for every recipient and case."""
        keys = {
            (case.tenant_id, case.cell_id, case.subject, case.selection.case_id)
            for case in self.cases
        }
        if not keys or len(keys) != len(self.cases):
            raise ValueError("Model context requires unique configured case selections.")


def _is_loopback_gateway(url: str) -> bool:
    target = urlsplit(url)
    return (
        target.scheme == "http"
        and target.hostname == "127.0.0.1"
        and target.port is not None
        and target.username is None
        and target.password is None
        and not target.query
        and not target.fragment
    )


router = APIRouter(prefix="/api/v1/evidence/context-candidates", tags=["runtime-evidence"])
_CREATE = require_action_permission(
    RuntimePermission.RUNS_LAUNCH,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.evidence.context_candidate.create",
        allow_empty_body=True,
    ),
)
_READ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.evidence.context_candidate.read",
        allow_empty_body=True,
    ),
)
_CaseID = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")]
_SelectedHash = Annotated[str, Query(pattern=r"^sha256:[a-f0-9]{64}$")]


def _configured_case(
    request: Request, case_id: str
) -> tuple[AccessScope, ContextCandidateProfile, ContextCandidateCase]:
    scope = require_access_scope(request)
    profile = getattr(request.app.state, "runtime_context_candidates", None)
    if type(profile) is ContextCandidateProfile and scope.principal_type == "user":
        for case in profile.cases:
            if (scope.tenant_id, scope.cell_id, scope.user_sub, case_id) == (
                case.tenant_id,
                case.cell_id,
                case.subject,
                case.selection.case_id,
            ):
                return scope, profile, case
    raise not_found("The model context case is unavailable in this runtime scope.")


@router.post(
    "/{case_id}",
    response_model=ArtifactRef,
    operation_id="produce_evidence_context_candidate",
    dependencies=[Depends(_CREATE)],
)
async def produce_evidence_context_candidate(
    case_id: _CaseID, request: Request, response: Response
) -> ArtifactRef:
    """Run one selected model attempt and return the exact candidate reference."""
    scope, profile, case = _configured_case(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    try:
        return await produce_context_candidate(
            cas=profile.cas,
            rights=profile.rights,
            scope=scope,
            selection=case.selection,
            config=case.gateway,
            model_name=case.model,
            admit_route=case.admit_gateway_dispatch,
            route_budgets=case.route_budgets,
            operation_binding=case.selected_operation,
        )
    except SourceAccessRefusal as exc:
        raise forbidden("A current source-use right is required for this candidate.") from exc


@router.get(
    "/{case_id}",
    response_model=ContextCandidateReading,
    operation_id="read_evidence_context_candidate",
    dependencies=[Depends(_READ)],
)
async def read_evidence_context_candidate(
    case_id: _CaseID,
    artifact_id: _SelectedHash,
    manifest_profile_sha256: _SelectedHash,
    request: Request,
    response: Response,
) -> ContextCandidateReading:
    """Resolve the exact record for the current caller and recheck displayed citations."""
    scope, profile, case = _configured_case(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    record_ref = ArtifactRef(
        artifact_id=ArtifactID(artifact_id),
        kind=CANDIDATE_KIND,
        media_type="application/json",
        manifest_profile_sha256=manifest_profile_sha256,
    )
    reading = await run_in_threadpool(
        read_context_candidate,
        cas=profile.cas,
        rights=profile.rights,
        scope=scope,
        selection=case.selection,
        record_ref=record_ref,
        expected_operation_binding=case.selected_operation,
    )
    if reading.citations:

        def admit(stack: ExitStack) -> Callable[[], None]:
            check_recipient = hold_source_recipient(request, stack, scope)
            check_source = stack.enter_context(
                hold_candidate_delivery(
                    rights=profile.rights, scope=scope, selection=case.selection, reading=reading
                )
            )

            def check_delivery() -> None:
                check_recipient()
                check_source()

            return check_delivery

        mark_source_use_delivery(request, admit=admit)
    return reading
