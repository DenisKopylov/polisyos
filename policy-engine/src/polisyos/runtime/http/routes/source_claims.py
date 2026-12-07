"""Read a current source claim in a configured, recipient-scoped research profile."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from polisyos.core.artifacts import ArtifactRef, SignatureVerificationStatus
from polisyos.fabric import SourceAccessRefusal
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    ResourceBindingSpec,
    require_action_permission,
)
from polisyos.runtime.http.dependencies import require_access_scope
from polisyos.runtime.http.errors import not_found
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.routes.private_sources import hold_source_recipient
from polisyos.runtime.http.services.source_retirement import SourceDeliveryRefusedError
from polisyos.runtime.http.temporary_artifact_egress import mark_source_use_delivery
from polisyos.scientist.evidence.claims import (
    CausalEstimate,
    ClaimRecord,
    FactualMeasure,
    LegalApplicability,
    read_source_claim_view,
    source_claim_use_request,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import ExitStack

    from polisyos.core.artifacts import Ed25519Verifier, FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.fabric.ingestion import SourceRightsJournal
    from polisyos.runtime.http.services.reviewed_source_claims import (
        ReviewedFactualMeasureRunSelection,
    )
    from polisyos.scientist.evidence.claims import (
        SourceClaimReviewAppointment,
        SourceClaimTarget,
    )


@dataclass(frozen=True, slots=True)
class SourceClaimReadSelection:
    """Deployment-selected candidate and review for one authenticated reader."""

    tenant_id: str
    cell_id: str
    subject: str
    claim_id: str
    candidate_ref: ArtifactRef
    review_ref: ArtifactRef | None
    target: SourceClaimTarget | None = None
    historical_ledger_ref: ArtifactRef | None = None

    def __post_init__(self) -> None:
        """Require full subject and selected-profile identities."""
        if not all((self.tenant_id, self.cell_id, self.subject, self.claim_id)):
            raise ValueError("Source claim read requires an exact recipient and claim.")
        refs = (self.candidate_ref, self.review_ref, self.historical_ledger_ref)
        if any(ref is not None and ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("Source claim read requires every selected manifest profile.")


@dataclass(frozen=True, slots=True)
class SourceClaimReadProfile:
    """Restricted candidate library and independent reviewer appointments."""

    store: FileSystemCAS
    rights: SourceRightsJournal
    verifier: Ed25519Verifier
    appointments: tuple[SourceClaimReviewAppointment, ...]
    selections: tuple[SourceClaimReadSelection, ...]
    run_selections: tuple[ReviewedFactualMeasureRunSelection, ...] = ()

    def __post_init__(self) -> None:
        """Reject ambiguous deployment selections for any claim and recipient."""
        keys = {
            (item.tenant_id, item.cell_id, item.subject, item.claim_id) for item in self.selections
        }
        if not keys or len(keys) != len(self.selections):
            raise ValueError("Source claim read requires unique configured selections.")
        frames = {item.framing_slot for item in self.run_selections}
        if len(frames) != len(self.run_selections) or any(
            item.claim not in self.selections for item in self.run_selections
        ):
            raise ValueError("Reviewed factual inputs require unique frames and selected claims.")


class SourceClaimReadResponse(BaseModel):
    """Current ledger record and bounded application for the configured audience."""

    model_config = ConfigDict(extra="forbid")
    claim: ClaimRecord
    scoped_result: (
        Annotated[FactualMeasure | CausalEstimate | LegalApplicability, Field(discriminator="role")]
        | None
    ) = None
    historical_ledger_ref: ArtifactRef | None = None


class SourceClaimSelectionList(BaseModel):
    """Names explicitly selected for the authenticated reader's current scope."""

    model_config = ConfigDict(extra="forbid")
    claim_ids: list[str]


router = APIRouter(prefix="/api/v1/evidence/source-claims", tags=["runtime-evidence"])
_READ = require_action_permission(
    RuntimePermission.RUNS_REVIEW,
    ResourceBindingSpec(
        source=ResourceBindingSource.TENANT_COLLECTION,
        resource_kind="runtime.evidence.source_claim.read",
        allow_empty_body=True,
    ),
)
_CLAIM_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$"
_ClaimID = Annotated[str, Path(pattern=_CLAIM_ID_PATTERN)]


@router.get(
    "",
    response_model=SourceClaimSelectionList,
    operation_id="list_selected_source_claims",
    dependencies=[Depends(_READ)],
    responses={200: {"content": {"application/json": {"example": {"claim_ids": ["local-factual-r1"]}}}}},
)
async def list_selected_source_claims(
    request: Request, response: Response
) -> SourceClaimSelectionList:
    """List only the claim identifiers selected for this exact authenticated reader."""
    scope = require_access_scope(request)
    profile = getattr(request.app.state, "runtime_source_claim_read_profile", None)
    response.headers["Cache-Control"] = "no-store"
    if type(profile) is not SourceClaimReadProfile or scope.principal_type != "user":
        return SourceClaimSelectionList(claim_ids=[])

    identifiers = sorted(
        item.claim_id
        for item in profile.selections
        if (item.tenant_id, item.cell_id, item.subject)
        == (scope.tenant_id, scope.cell_id, scope.user_sub)
        and re.fullmatch(_CLAIM_ID_PATTERN, item.claim_id) is not None
    )
    if identifiers:

        def admit(stack: ExitStack) -> Callable[[], None]:
            return hold_source_recipient(request, stack, scope)

        mark_source_use_delivery(request, admit=admit)
    return SourceClaimSelectionList(claim_ids=identifiers)


def _selected_claim(
    request: Request, claim_id: str
) -> tuple[AccessScope, SourceClaimReadProfile, SourceClaimReadSelection]:
    scope = require_access_scope(request)
    profile = getattr(request.app.state, "runtime_source_claim_read_profile", None)
    if type(profile) is SourceClaimReadProfile and scope.principal_type == "user":
        for item in profile.selections:
            if (item.tenant_id, item.cell_id, item.subject, item.claim_id) == (
                scope.tenant_id,
                scope.cell_id,
                scope.user_sub,
                claim_id,
            ):
                return scope, profile, item
    raise not_found("The source claim is unavailable in this runtime scope.")


@router.get(
    "/{claim_id}",
    response_model=SourceClaimReadResponse,
    operation_id="get_current_source_claim",
    dependencies=[Depends(_READ)],
)
async def get_current_source_claim(
    claim_id: _ClaimID, request: Request, response: Response
) -> SourceClaimReadResponse:
    """Recompute the configured source claim and fence evidence through delivery."""
    scope, profile, selection = _selected_claim(request, claim_id)
    response.headers["Cache-Control"] = "no-store"
    claim, scoped_result = await run_in_threadpool(
        read_source_claim_view,
        profile.store,
        selection.candidate_ref,
        review_ref=selection.review_ref,
        rights=profile.rights,
        scope=scope,
        verifier=profile.verifier,
        appointments=profile.appointments,
        target=selection.target,
    )
    if claim.claim_id != claim_id:
        raise not_found("The source claim is unavailable in this runtime scope.")
    use_request = source_claim_use_request(profile.store, selection.candidate_ref)
    historical_ref = selection.historical_ledger_ref
    if historical_ref is not None:
        prior = profile.rights.source_binding_for_ref(historical_ref)
        if prior is None or prior.grant_id != use_request.grant_id:
            historical_ref = None

    if claim.reviewer_refs:

        def admit(stack: ExitStack) -> Callable[[], None]:
            check_recipient = hold_source_recipient(request, stack, scope)
            try:
                head = stack.enter_context(
                    profile.rights.admit(scope, use_request, ("read", "derive", "release"))
                )
            except SourceAccessRefusal as exc:
                raise SourceDeliveryRefusedError("source_claim_source_unavailable") from exc

            def check_delivery() -> None:
                check_recipient()
                now = datetime.now(UTC)
                review_result = profile.store.verify_signature(
                    claim.reviewer_refs[0], profile.verifier, strict_identity=True
                )
                if (
                    now >= head.grant.expires_at
                    or review_result.status is not SignatureVerificationStatus.VALID
                    or not any(
                        entry.tenant_id == scope.tenant_id
                        and entry.cell_id == scope.cell_id
                        and entry.reviewer_id == review_result.signer_identity
                        and entry.holder_issuer_id == head.grant.holder.issuer_id
                        and entry.role == claim.metadata.get("source_evidence_role")
                        and entry.purpose == use_request.purpose
                        and entry.audience == use_request.audience
                        and now < entry.valid_until
                        for entry in profile.appointments
                    )
                ):
                    raise SourceDeliveryRefusedError("source_claim_authority_unavailable")

            return check_delivery

        mark_source_use_delivery(request, admit=admit)
    else:
        claim.provenance_ref = None
    return SourceClaimReadResponse(
        claim=claim, scoped_result=scoped_result, historical_ledger_ref=historical_ref
    )
