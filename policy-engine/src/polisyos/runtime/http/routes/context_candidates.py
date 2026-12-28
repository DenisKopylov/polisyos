"""Produce and read scoped, unverified model candidates for Atlas Clerk."""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import LLMSettlementOwnershipError
from polisyos.fabric import SourceAccessRefusal
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import require_access_scope
from polisyos.runtime.http.errors import (
    bad_request,
    conflict,
    forbidden,
    not_found,
    unprocessable_entity,
)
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
from polisyos.runtime.http.services.control.context_windows import (
    ContextWindowPage,
    ContextWindowReading,
    ContextWindowSetReading,
    context_window_rights_fingerprint,
    context_window_set_identity,
    hold_context_window_delivery,
    read_context_window_set,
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
from polisyos.runtime.http.services.source_retirement import SourceDeliveryRefusedError
from polisyos.runtime.http.temporary_artifact_egress import mark_source_use_delivery
from polisyos.scientist.evidence.claims import SourceClaimSemantics

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from contextlib import ExitStack

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.llm import LLMProducerOperationBinding
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion import SourceRightsJournal
    from polisyos.runtime.http.services.control.context_windows import ContextWindowSourceAccess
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

    @property
    def recipient_type(self) -> Literal["user", "service"]:
        """Return the bound local target principal type or the model's user type."""
        if self.policy_target_context is not None:
            return self.policy_target_context.principal_type
        return "user"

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
class ContextWindowCase:
    """Server-selected, recipient-scoped retained context-window set."""

    tenant_id: str
    cell_id: str
    subject: str
    case_id: str
    case_edition: str
    set_ref: SelectedArtifactRef
    sources: ContextWindowSourceAccess
    budget: GatewayRouteBudget

    def __post_init__(self) -> None:
        """Require an exact selected set and a server-owned source accessor."""
        if (
            not all((self.tenant_id, self.cell_id, self.subject, self.case_id, self.case_edition))
            or type(self.set_ref) is not SelectedArtifactRef
            or (not callable(self.sources) and type(self.sources) is not tuple)
        ):
            raise ValueError("context_windows_case_invalid")


@dataclass(frozen=True, slots=True)
class ContextWindowHTTPPolicy:
    """Deployment-specific bounds for context-window pages and continuations."""

    max_page_items: int = 8
    max_page_bytes: int = 1024 * 1024
    max_active_cursors: int = 2048
    cursor_ttl_seconds: int = 900

    def __post_init__(self) -> None:
        """Require explicit positive capacities, without a universal case-size ceiling."""
        if any(
            type(value) is not int or value < 1
            for value in (
                self.max_page_items,
                self.max_page_bytes,
                self.max_active_cursors,
                self.cursor_ttl_seconds,
            )
        ):
            raise ValueError("context_windows_http_policy_invalid")


@dataclass(frozen=True, slots=True)
class _ContextWindowCursor:
    recipient_fingerprint: str
    case_id: str
    case_edition: str
    set_ref: SelectedArtifactRef
    snapshot_fingerprint: str
    policy: ContextWindowHTTPPolicy
    kind: Literal["windows", "unresolved"]
    position: int
    limit: int
    expires_at: float


class _ContextWindowCursorStore:
    """Bounded process-local snapshots; eviction and restart invalidate explicitly."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, _ContextWindowCursor] = OrderedDict()
        self._lock = threading.Lock()

    def issue(self, cursor: _ContextWindowCursor) -> str:
        """Retain an unguessable, capacity-bounded continuation."""
        with self._lock:
            now = time.monotonic()
            for key in tuple(self._entries):
                if self._entries[key].expires_at <= now:
                    del self._entries[key]
            while len(self._entries) >= cursor.policy.max_active_cursors:
                self._entries.popitem(last=False)
            token = secrets.token_urlsafe(32)
            self._entries[token] = cursor
            return token

    def read(self, token: str) -> _ContextWindowCursor | None:
        """Resolve a live continuation without consuming it, allowing safe retry."""
        with self._lock:
            cursor = self._entries.get(token)
            if cursor is None:
                return None
            if cursor.expires_at <= time.monotonic():
                del self._entries[token]
                return None
            return cursor


class ContextWindowPageResponse(BaseModel):
    """Scoped page of candidate windows or unresolved case fragment keys."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    status: Literal["candidate_unverified", "blocked"]
    reason: str | None = None
    coverage_scope: Literal["declared_fragments_only"] = "declared_fragments_only"
    expected_fragments: int
    covered_fragments: int
    unresolved_count: int
    total_windows: int
    page_kind: Literal["windows", "unresolved"]
    page_start: int
    page_limit: int
    page_byte_limit: int
    unresolved_source_keys: tuple[str, ...] = ()
    windows: tuple[ContextWindowReading, ...] = ()
    next_cursor: str | None = None
    maximum_reserved_usd: str | None
    verified_billed_usd: str | None = None
    authoritative_for: tuple[()] = ()


@dataclass(frozen=True, slots=True)
class ContextCandidateProfile:
    """Compose the rights-bound candidate library independently of generic artifact reads."""

    cas: FileSystemCAS
    rights: SourceRightsJournal
    cases: tuple[ContextCandidateCase, ...]
    window_cases: tuple[ContextWindowCase, ...] = ()
    window_http_policy: ContextWindowHTTPPolicy = field(default_factory=ContextWindowHTTPPolicy)
    _window_cursors: _ContextWindowCursorStore = field(
        default_factory=_ContextWindowCursorStore, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Require a single owner selection for every recipient and case."""
        if type(self.window_http_policy) is not ContextWindowHTTPPolicy:
            raise ValueError("context_windows_http_policy_invalid")
        keys = {
            (
                case.tenant_id,
                case.cell_id,
                case.subject,
                case.selection.case_id,
                case.recipient_type,
            )
            for case in self.cases
        }
        if not keys or len(keys) != len(self.cases):
            raise ValueError("Model context requires unique configured case selections.")
        window_keys = {
            (case.tenant_id, case.cell_id, case.subject, case.case_id, "user")
            for case in self.window_cases
        }
        if len(window_keys) != len(self.window_cases) or not window_keys.issubset(keys):
            raise ValueError("Model context window sets require a unique configured case.")
        for window_case in self.window_cases:
            base = next(
                case
                for case in self.cases
                if (case.tenant_id, case.cell_id, case.subject, case.selection.case_id)
                == (
                    window_case.tenant_id,
                    window_case.cell_id,
                    window_case.subject,
                    window_case.case_id,
                )
                and case.recipient_type == "user"
            )
            if base.selection.case_edition != window_case.case_edition:
                raise ValueError("Model context window set must use the configured case edition.")
        for case in self.cases:
            if case.context_mode == "local_policy_target_read_only":
                case.current_local_policy_target_projection(self.cas)

    def read_policy_target_for_case(
        self, *, scope: AccessScope, case_id: str
    ) -> PolicyTargetContextProjection:
        """Read one target projection for the exact configured local recipient."""
        recipient = _scope_recipient(scope)
        if recipient is None:
            raise LookupError("policy_target_context_case_unavailable")
        case = next(
            (
                item
                for item in self.cases
                if (
                    item.tenant_id,
                    item.cell_id,
                    item.recipient_type,
                    item.subject,
                    item.selection.case_id,
                )
                == (scope.tenant_id, scope.cell_id, *recipient, case_id)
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


def _scope_recipient(scope: AccessScope) -> tuple[str, str] | None:
    """Use the identity field belonging to the authenticated principal type."""
    if scope.principal_type == "user" and scope.user_sub:
        return "user", scope.user_sub
    if scope.principal_type == "service" and scope.spiffe_id and not scope.user_sub:
        return "service", scope.spiffe_id
    return None


def _configured_case(
    request: Request, case_id: str
) -> tuple[AccessScope, ContextCandidateProfile, ContextCandidateCase]:
    scope = require_access_scope(request)
    profile = getattr(request.app.state, "runtime_context_candidates", None)
    if type(profile) is ContextCandidateProfile and scope.principal_type == "user":
        for case in profile.cases:
            if case.recipient_type == "user" and (
                scope.tenant_id,
                scope.cell_id,
                scope.user_sub,
                case_id,
            ) == (
                case.tenant_id,
                case.cell_id,
                case.subject,
                case.selection.case_id,
            ):
                return scope, profile, case
    raise not_found("The model context case is unavailable in this runtime scope.")


def _configured_policy_target_case(
    request: Request, case_id: str
) -> tuple[AccessScope, ContextCandidateProfile, ContextCandidateCase]:
    """Select only the exact configured user or service for the local target read."""
    scope = require_access_scope(request)
    profile = getattr(request.app.state, "runtime_context_candidates", None)
    recipient = _scope_recipient(scope)
    if type(profile) is ContextCandidateProfile and recipient is not None:
        for case in profile.cases:
            if case.context_mode == "local_policy_target_read_only" and (
                scope.tenant_id,
                scope.cell_id,
                *recipient,
                case_id,
            ) == (
                case.tenant_id,
                case.cell_id,
                case.recipient_type,
                case.subject,
                case.selection.case_id,
            ):
                return scope, profile, case
    raise not_found("The local policy comparison is unavailable in this runtime scope.")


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


def _window_recipient_fingerprint(scope: AccessScope) -> str:
    """Bind an audience and its effective roles without binding a refreshable JWT."""
    identity = scope.to_dict()
    identity.pop("jwt_jti", None)
    data = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return sha256(data).hexdigest()


def _window_snapshot_fingerprint(reading: ContextWindowSetReading, rights_fingerprint: str) -> str:
    """Bind coverage, current grant revisions and observed costs across pages."""
    digest = sha256(b"polisyos.context-window-snapshot.v1\0")

    def add(value: object) -> None:
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)

    for value in (
        rights_fingerprint,
        reading.status,
        reading.reason,
        reading.expected_fragments,
        reading.covered_fragments,
        reading.total_windows,
        reading.maximum_reserved_usd,
        reading.verified_billed_usd,
    ):
        add(value)
    for key in reading.unresolved_source_keys:
        add(("unresolved", key))
    for grant in reading.grants:
        add(("grant", grant.grant_id, grant.grant_event_sha256))
    return digest.hexdigest()


def _window_page_projection(
    *,
    reading: ContextWindowSetReading,
    profile: ContextCandidateProfile,
    selected: ContextWindowCase,
    recipient_fingerprint: str,
    snapshot_fingerprint: str,
    kind: Literal["windows", "unresolved"],
    position: int,
    limit: int,
) -> ContextWindowPageResponse:
    """Fit one honest page in the configured byte and item budgets."""
    policy = profile.window_http_policy
    total = reading.total_windows if kind == "windows" else len(reading.unresolved_source_keys)
    items = (
        reading.windows
        if kind == "windows"
        else reading.unresolved_source_keys[position : position + limit]
    )
    if position >= total or not items:
        raise conflict("The selected continuation no longer has a page.", code="cursor_invalidated")

    def project(count: int) -> ContextWindowPageResponse:
        has_next = position + count < total
        return ContextWindowPageResponse(
            status=reading.status,
            reason=reading.reason,
            expected_fragments=reading.expected_fragments,
            covered_fragments=reading.covered_fragments,
            unresolved_count=len(reading.unresolved_source_keys),
            total_windows=reading.total_windows,
            page_kind=kind,
            page_start=position,
            page_limit=limit,
            page_byte_limit=policy.max_page_bytes,
            unresolved_source_keys=tuple(items[:count]) if kind == "unresolved" else (),
            windows=tuple(items[:count]) if kind == "windows" else (),
            next_cursor="x" * 43 if has_next else None,
            maximum_reserved_usd=reading.maximum_reserved_usd,
            verified_billed_usd=reading.verified_billed_usd,
        )

    def fits(candidate: ContextWindowPageResponse) -> bool:
        return len(candidate.model_dump_json().encode("utf-8")) <= policy.max_page_bytes

    count = len(items)
    projection = project(count)
    if not fits(projection):
        low, high, count = 1, count - 1, 0
        while low <= high:
            middle = (low + high) // 2
            if fits(project(middle)):
                count, low = middle, middle + 1
            else:
                high = middle - 1
        if count == 0:
            raise conflict(
                "One selected item exceeds the configured page byte capacity.",
                code="context_windows_page_capacity",
            )
        projection = project(count)
    if projection.next_cursor is not None:
        next_token = profile._window_cursors.issue(
            _ContextWindowCursor(
                recipient_fingerprint=recipient_fingerprint,
                case_id=selected.case_id,
                case_edition=selected.case_edition,
                set_ref=selected.set_ref,
                snapshot_fingerprint=snapshot_fingerprint,
                policy=policy,
                kind=kind,
                position=position + count,
                limit=limit,
                expires_at=time.monotonic() + policy.cursor_ttl_seconds,
            )
        )
        projection = projection.model_copy(update={"next_cursor": next_token})
    return projection


_CONTEXT_WINDOWS_SUCCESS_EXAMPLE = ContextWindowPageResponse(
    status="blocked",
    reason="context_windows_incomplete_or_stale",
    expected_fragments=13,
    covered_fragments=0,
    unresolved_count=13,
    total_windows=2,
    page_kind="unresolved",
    page_start=0,
    page_limit=3,
    page_byte_limit=1024 * 1024,
    unresolved_source_keys=("fragment-0", "fragment-1", "fragment-2"),
    next_cursor="x" * 43,
    maximum_reserved_usd="0.02",
).model_dump(mode="json")


@router.get(
    "/{case_id}/windows",
    response_model=ContextWindowPageResponse,
    operation_id="read_evidence_context_windows",
    dependencies=[Depends(_READ)],
    responses={
        200: {"content": {"application/json": {"example": _CONTEXT_WINDOWS_SUCCESS_EXAMPLE}}}
    },
)
async def read_evidence_context_windows(
    case_id: _CaseID,
    request: Request,
    response: Response,
    cursor: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9_-]{43}$")] = None,
    limit: Annotated[int | None, Query(ge=1)] = None,
) -> ContextWindowPageResponse:
    """Read a bounded page, reopening the exact case and current source rights.

    Unresolved keys are case-declared fragment identifiers, not source contents.
    Their complete ordered list is available only to this configured case reader.
    """
    scope, profile, case = await _configured_case_for_route(request, case_id)
    if "start" in request.query_params:
        raise bad_request("Use the returned cursor to continue a selected window set.")
    selected = next(
        (
            item
            for item in profile.window_cases
            if (item.tenant_id, item.cell_id, item.subject, item.case_id, item.case_edition)
            == (
                scope.tenant_id,
                scope.cell_id,
                scope.user_sub,
                case_id,
                case.selection.case_edition,
            )
        ),
        None,
    )
    if selected is None:
        raise not_found("The selected context windows are unavailable in this runtime scope.")
    policy = profile.window_http_policy
    if limit is not None and limit > policy.max_page_items:
        raise unprocessable_entity(
            "The requested page exceeds this runtime's configured item capacity.",
            code="context_windows_page_limit",
        )
    recipient = _window_recipient_fingerprint(scope)
    continuation = profile._window_cursors.read(cursor) if cursor is not None else None
    if cursor is not None and (
        continuation is None
        or continuation.recipient_fingerprint != recipient
        or continuation.case_id != case_id
        or continuation.case_edition != case.selection.case_edition
        or continuation.set_ref != selected.set_ref
        or continuation.policy != policy
        or (limit is not None and limit != continuation.limit)
    ):
        raise conflict(
            "The selected context continuation expired or changed; start again.",
            code="cursor_invalidated",
        )
    page_limit = (
        continuation.limit if continuation is not None else (limit or policy.max_page_items)
    )
    position = continuation.position if continuation is not None else 0
    kind = continuation.kind if continuation is not None else None
    page = ContextWindowPage(
        start=position if kind != "unresolved" else 0,
        limit=page_limit if kind != "unresolved" else 1,
    )
    try:
        identity = await run_in_threadpool(
            context_window_set_identity, cas=profile.cas, scope=scope, set_ref=selected.set_ref
        )
        if identity != (case_id, case.selection.case_edition):
            raise ValueError("context_windows_case_edition_mismatch")
        reading = await run_in_threadpool(
            read_context_window_set,
            cas=profile.cas,
            rights=profile.rights,
            scope=scope,
            set_ref=selected.set_ref,
            sources=selected.sources,
            budget=selected.budget,
            page=page,
        )
        rights_fingerprint = await run_in_threadpool(
            context_window_rights_fingerprint,
            cas=profile.cas,
            rights=profile.rights,
            scope=scope,
            set_ref=selected.set_ref,
            sources=selected.sources,
        )
    except (LookupError, OSError, RuntimeError, ValueError) as exc:
        raise forbidden("The selected context windows are unavailable.") from exc
    snapshot = _window_snapshot_fingerprint(reading, rights_fingerprint)
    if continuation is not None and snapshot != continuation.snapshot_fingerprint:
        raise conflict(
            "The selected context or source rights changed; start again.",
            code="cursor_invalidated",
        )
    page_kind = kind or ("windows" if reading.status == "candidate_unverified" else "unresolved")
    projection = _window_page_projection(
        reading=reading,
        profile=profile,
        selected=selected,
        recipient_fingerprint=recipient,
        snapshot_fingerprint=snapshot,
        kind=page_kind,
        position=position,
        limit=page_limit,
    )
    response.headers["Cache-Control"] = "no-store"

    def admit(stack: ExitStack) -> Callable[[], None]:
        check_recipient = hold_source_recipient(request, stack, scope)
        if reading.status == "candidate_unverified":
            current, check_source = stack.enter_context(
                hold_context_window_delivery(
                    cas=profile.cas,
                    rights=profile.rights,
                    scope=scope,
                    set_ref=selected.set_ref,
                    sources=selected.sources,
                    budget=selected.budget,
                    page=page,
                )
            )
        else:
            current = read_context_window_set(
                cas=profile.cas,
                rights=profile.rights,
                scope=scope,
                set_ref=selected.set_ref,
                sources=selected.sources,
                budget=selected.budget,
                page=page,
            )

            def check_source() -> None:
                pass

        try:
            current_rights = context_window_rights_fingerprint(
                cas=profile.cas,
                rights=profile.rights,
                scope=scope,
                set_ref=selected.set_ref,
                sources=selected.sources,
            )
        except (LookupError, OSError, RuntimeError, ValueError) as exc:
            raise SourceDeliveryRefusedError("context_windows_rights_unavailable") from exc
        if current != reading or current_rights != rights_fingerprint:
            raise SourceDeliveryRefusedError("context_windows_changed_before_delivery")

        def check_delivery() -> None:
            check_recipient()
            check_source()

        return check_delivery

    mark_source_use_delivery(request, admit=admit)
    return projection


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
    scope, profile, case = _configured_policy_target_case(request, case_id)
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
