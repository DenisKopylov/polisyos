"""Produce and read scoped, unverified model candidates for Atlas Clerk."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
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
from polisyos.runtime.http.errors import conflict, forbidden, not_found
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.routes.private_sources import hold_source_recipient
from polisyos.runtime.http.services.control.context_confirmation import (
    ContextCandidateCancellation,
    ContextCandidateConfirmation,
    ContextCandidateConfirmations,
    ContextCandidateProposal,
    ContextCandidateTerms,
)
from polisyos.runtime.http.services.control.context_policy_target import (
    PolicyTargetContextBinding,
    PolicyTargetContextLocalReading,
    PolicyTargetContextProjection,
    local_policy_target_reading,
    read_policy_target_context,
)
from polisyos.runtime.http.services.control.context_source_claims import (
    persist_context_source_claim_candidate,
)
from polisyos.runtime.http.services.control.model_context import (
    CANDIDATE_KIND,
    ContextCandidateReading,
    context_candidate_terms,
    hold_candidate_delivery,
    preview_context_candidate,
    produce_context_candidate,
    read_context_candidate,
)
from polisyos.runtime.http.temporary_artifact_egress import mark_source_use_delivery
from polisyos.scientist.evidence.claims import SourceClaimSemantics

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
    policy_target_context: PolicyTargetContextBinding | None = None
    context_mode: Literal["model_candidate", "local_policy_target_read_only"] = "model_candidate"
    confirmations: ContextCandidateConfirmations = field(
        default_factory=ContextCandidateConfirmations,
        init=False,
        compare=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        """Require an exact recipient and an explicit loopback Gateway profile."""
        targets = (self.gateway.base_url, *self.gateway.fallback_urls)
        if not all((self.tenant_id, self.cell_id, self.subject, self.model)):
            raise ValueError("Model context requires an explicit case recipient and model.")
        if self.gateway.capture_prompt or not all(_is_loopback_gateway(url) for url in targets):
            raise ValueError("Model context requires loopback Gateway without prompt capture.")
        if self.context_mode not in {"model_candidate", "local_policy_target_read_only"}:
            raise ValueError("Unsupported model context mode.")
        if (self.context_mode == "local_policy_target_read_only") != (
            self.policy_target_context is not None
        ):
            raise ValueError("Policy-target local context requires its exact binding.")
        if self.route_budgets is not None:
            object.__setattr__(self, "route_budgets", MappingProxyType(dict(self.route_budgets)))

    def current_selection(self, cas: FileSystemCAS) -> ContextSelection:
        """Return a model selection only for cases without local-only target data."""
        if self.context_mode == "local_policy_target_read_only":
            raise ValueError("policy_target_context_is_local_read_only")
        return self.selection

    def current_local_policy_target_projection(
        self, cas: FileSystemCAS
    ) -> PolicyTargetContextProjection:
        """Read the pinned policy comparison for its configured local recipient."""
        binding = self.policy_target_context
        if binding is None or (binding.tenant_id, binding.cell_id, binding.subject) != (
            self.tenant_id,
            self.cell_id,
            self.subject,
        ):
            raise ValueError("policy_target_context_recipient_mismatch")
        return read_policy_target_context(cas=cas, binding=binding)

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
        if (
            not dispatch.primary
            or dispatch.url != self.gateway.base_url
            or self.gateway.fallback_urls
            or self.gateway.max_retries != 0
            or dispatch.operation_binding is None
            or dispatch.operation_binding != self.selected_operation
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
        for case in self.cases:
            if case.context_mode == "local_policy_target_read_only":
                case.current_local_policy_target_projection(self.cas)

    def read_policy_target_for_case(
        self, *, scope: AccessScope, case_id: str
    ) -> PolicyTargetContextProjection:
        """Read one target projection for the exact configured local recipient."""
        if scope.principal_type != "user" or not scope.user_sub:
            raise LookupError("policy_target_context_case_unavailable")
        case = next(
            (
                item
                for item in self.cases
                if (item.tenant_id, item.cell_id, item.subject, item.selection.case_id)
                == (scope.tenant_id, scope.cell_id, scope.user_sub, case_id)
            ),
            None,
        )
        if case is None:
            raise LookupError("policy_target_context_case_unavailable")
        return case.current_local_policy_target_projection(self.cas)


class ContextSourceClaimCandidateRequest(BaseModel):
    """User-entered typed assertion to bind to one exact current context citation."""

    model_config = ConfigDict(extra="forbid", strict=True)

    claim_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$",
    )
    revision: int = Field(ge=1)
    citation_id: str = Field(pattern=r"^span-[1-9][0-9]?$")
    assertion: SourceClaimSemantics


class ContextSourceClaimCandidateResponse(BaseModel):
    """Persisted unverified claim-candidate reference, without a support result."""

    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["candidate_unverified"]
    candidate_ref: ArtifactRef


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
_READ_POLICY_TARGET = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.evidence.policy_target.local_read",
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


async def _configured_case_for_route(
    request: Request, case_id: str
) -> tuple[AccessScope, ContextCandidateProfile, ContextCandidateCase]:
    """Recheck local policy data off the event loop and refuse provider dispatch."""
    scope, profile, case = _configured_case(request, case_id)
    if case.context_mode == "local_policy_target_read_only":
        try:
            await run_in_threadpool(case.current_local_policy_target_projection, profile.cas)
        except (LookupError, OSError, RuntimeError, ValueError) as exc:
            raise forbidden("The selected local policy comparison is unavailable.") from exc
        raise forbidden("This policy comparison is restricted to local read-only use.")
    return scope, profile, case


def _current_terms(
    scope: AccessScope, profile: ContextCandidateProfile, case: ContextCandidateCase
) -> ContextCandidateTerms:
    if case.selected_operation is None or case.route_budgets is None:
        raise forbidden("A configured model operation and its budget are required.")
    try:
        selection = case.current_selection(profile.cas)
        return preview_context_candidate(
            cas=profile.cas,
            rights=profile.rights,
            scope=scope,
            selection=selection,
            config=case.gateway,
            budget=case.route_budgets[case.gateway.base_url],
        )
    except (LookupError, OSError, RuntimeError, ValueError) as exc:
        raise forbidden("This model choice is no longer available.") from exc


@router.post(
    "/{case_id}/proposal",
    response_model=ContextCandidateProposal,
    operation_id="preview_evidence_context_candidate",
    dependencies=[Depends(_CREATE)],
)
async def preview_evidence_context_candidate(
    case_id: _CaseID, request: Request, response: Response
) -> ContextCandidateProposal:
    """Display current recipient, grant and charge terms without running the model."""
    scope, profile, case = await _configured_case_for_route(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    terms = await run_in_threadpool(_current_terms, scope, profile, case)
    return case.confirmations.preview(terms)


@router.post(
    "/{case_id}/cancel",
    response_model=ContextCandidateCancellation,
    operation_id="cancel_evidence_context_candidate",
    dependencies=[Depends(_CREATE)],
)
async def cancel_evidence_context_candidate(
    case_id: _CaseID, request: Request, response: Response, selection: ContextCandidateConfirmation
) -> ContextCandidateCancellation:
    """Withdraw a pending choice without implying that a sent request can be recalled."""
    _, _, case = await _configured_case_for_route(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    return ContextCandidateCancellation(cancelled=case.confirmations.cancel(selection))


@router.post(
    "/{case_id}",
    response_model=ArtifactRef,
    operation_id="produce_evidence_context_candidate",
    dependencies=[Depends(_CREATE)],
    deprecated=True,
)
async def produce_evidence_context_candidate(
    case_id: _CaseID, request: Request, response: Response
) -> ArtifactRef:
    """Refuse legacy requests without a one-use grant and direct callers to confirmation."""
    await _configured_case_for_route(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    raise forbidden("Obtain a preview at /proposal and approve it at /confirm.")


@router.post(
    "/{case_id}/confirm",
    response_model=ArtifactRef,
    operation_id="confirm_evidence_context_candidate",
    dependencies=[Depends(_CREATE)],
)
async def confirm_evidence_context_candidate(
    case_id: _CaseID,
    request: Request,
    response: Response,
    selection: ContextCandidateConfirmation,
) -> ArtifactRef:
    """Run one selected model attempt and return the exact candidate reference."""
    scope, profile, case = await _configured_case_for_route(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    terms = await run_in_threadpool(_current_terms, scope, profile, case)
    try:
        proposal = case.confirmations.claim(selection, terms)
    except LLMSettlementOwnershipError as exc:
        raise forbidden("Select a fresh proposal for this recipient and operation.") from exc
    if case.route_budgets is None:
        raise forbidden("The selected budget is unavailable.")
    budget = case.route_budgets[case.gateway.base_url]
    selected_context = case.current_selection(profile.cas)

    def confirm(release: bool) -> None:
        try:
            live = context_candidate_terms(
                budget=budget,
                provider=case.gateway.default_provider or "",
                selection=case.current_selection(profile.cas),
                classes=terms.source_classes,
            )
            if live.binding_sha256 != terms.binding_sha256:
                raise ValueError("model_context_selection_changed")
            case.confirmations.check(proposal, live, release=release)
        except (LookupError, OSError, ValueError) as exc:
            raise LLMSettlementOwnershipError("model_context_budget_changed") from exc

    try:
        return await produce_context_candidate(
            cas=profile.cas,
            rights=profile.rights,
            scope=scope,
            selection=selected_context,
            config=case.gateway,
            model_name=case.model,
            admit_route=case.admit_gateway_dispatch,
            route_budgets=case.route_budgets,
            operation_binding=case.selected_operation,
            confirmed_proposal=proposal,
            confirm_dispatch=confirm,
        )
    except SourceAccessRefusal as exc:
        raise forbidden("A current source-use right is required for this candidate.") from exc
    finally:
        case.confirmations.cancel(selection)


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
    scope, profile, case = await _configured_case_for_route(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    selected_context = case.current_selection(profile.cas)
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
        selection=selected_context,
        record_ref=record_ref,
        expected_operation_binding=case.selected_operation,
        confirmed_budget=(case.route_budgets or {}).get(case.gateway.base_url),
    )
    if reading.citations:

        def admit(stack: ExitStack) -> Callable[[], None]:
            check_recipient = hold_source_recipient(request, stack, scope)
            check_source = stack.enter_context(
                hold_candidate_delivery(
                    rights=profile.rights,
                    scope=scope,
                    selection=case.current_selection(profile.cas),
                    reading=reading,
                )
            )

            def check_delivery() -> None:
                check_recipient()
                check_source()

            return check_delivery

        mark_source_use_delivery(request, admit=admit)
    return reading


@router.post(
    "/{case_id}/source-claim-candidate",
    response_model=ContextSourceClaimCandidateResponse,
    operation_id="materialize_evidence_source_claim_candidate",
    dependencies=[Depends(_CREATE)],
)
async def materialize_evidence_source_claim_candidate(
    case_id: _CaseID,
    artifact_id: _SelectedHash,
    manifest_profile_sha256: _SelectedHash,
    request: Request,
    response: Response,
    selection: ContextSourceClaimCandidateRequest,
) -> ContextSourceClaimCandidateResponse:
    """Persist one user-entered typed assertion against its current exact citation."""
    scope, profile, case = await _configured_case_for_route(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    selected_context = case.current_selection(profile.cas)
    context_candidate_ref = ArtifactRef(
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
        selection=selected_context,
        record_ref=context_candidate_ref,
        expected_operation_binding=case.selected_operation,
        confirmed_budget=(case.route_budgets or {}).get(case.gateway.base_url),
    )
    if reading.status != "candidate_unverified":
        raise conflict(
            "A current unverified context candidate is required.",
            code="context_source_claim_reading_unavailable",
        )
    try:
        candidate_ref = await run_in_threadpool(
            persist_context_source_claim_candidate,
            store=profile.cas.for_tenant(scope.tenant_id, scope.cell_id),
            rights=profile.rights,
            scope=scope,
            selection=selected_context,
            reading=reading,
            context_candidate_ref=context_candidate_ref,
            claim_id=selection.claim_id,
            revision=selection.revision,
            citation_id=selection.citation_id,
            assertion=selection.assertion,
        )
    except SourceAccessRefusal as exc:
        raise forbidden(
            "The current source grant does not permit storing this claim candidate."
        ) from exc
    except ValueError as exc:
        raise conflict(
            "The selected context does not bind this claim candidate to an exact source span.",
            code="context_source_claim_binding_refused",
        ) from exc

    def admit(stack: ExitStack) -> Callable[[], None]:
        check_recipient = hold_source_recipient(request, stack, scope)
        check_source = stack.enter_context(
            hold_candidate_delivery(
                rights=profile.rights,
                scope=scope,
                selection=case.current_selection(profile.cas),
                reading=reading,
            )
        )

        def check_delivery() -> None:
            check_recipient()
            check_source()

        return check_delivery

    mark_source_use_delivery(request, admit=admit)
    return ContextSourceClaimCandidateResponse(
        status="candidate_unverified", candidate_ref=candidate_ref
    )


@router.get(
    "/{case_id}/policy-target",
    response_model=PolicyTargetContextLocalReading,
    operation_id="read_local_policy_target_context",
    dependencies=[Depends(_READ_POLICY_TARGET)],
)
async def read_local_policy_target_context(
    case_id: _CaseID, request: Request, response: Response
) -> PolicyTargetContextLocalReading:
    """Read one revalidated policy comparison for its configured local recipient."""
    scope, profile, case = _configured_case(request, case_id)
    response.headers["Cache-Control"] = "no-store"
    if case.context_mode != "local_policy_target_read_only":
        raise not_found("The local policy comparison is unavailable for this case.")
    try:
        projection = await run_in_threadpool(
            profile.read_policy_target_for_case, scope=scope, case_id=case_id
        )
        return local_policy_target_reading(projection)
    except (LookupError, OSError, RuntimeError, ValueError) as exc:
        raise forbidden("The selected local policy comparison is unavailable.") from exc
