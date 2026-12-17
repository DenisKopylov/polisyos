"""Extract candidate organization roles and require current authority at use.

Document language is evidence for a proposal only. This module never turns a
position, deputy name, scope phrase, term, or requested action into authority.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from polisyos.core.security import PolicyOSRole
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityUnavailable,
    OrganizationPrincipal,
)

if TYPE_CHECKING:
    from polisyos.runtime.http.services.organization_appointments import (
        OrganizationAppointmentRecord,
    )
    from polisyos.runtime.http.services.organization_authority import (
        OrganizationAuthorityLedger,
        OrganizationMembership,
    )

_Id = Annotated[str, StringConstraints(pattern=r"^\S+$", min_length=1, max_length=512)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]

_REQUIRED_FIELDS: tuple[str, ...] = ("title", "deputy", "role", "data_scope", "term", "rights")
_LABEL_FIELDS: dict[str, str] = {
    "title": "title",
    "position": "title",
    "посада": "title",
    "должность": "title",
    "deputy": "deputy",
    "substitute": "deputy",
    "заступник": "deputy",
    "заместитель": "deputy",
    "role": "role",
    "роль": "role",
    "data scope": "data_scope",
    "scope": "data_scope",
    "область даних": "data_scope",
    "обсяг даних": "data_scope",
    "область данных": "data_scope",
    "роль/посада": "role",
    "term": "term",
    "validity": "term",
    "строк дії": "term",
    "срок действия": "term",
    "rights": "rights",
    "permissions": "rights",
    "actions": "rights",
    "права": "rights",
    "разрешения": "rights",
}
_LABEL_RE = re.compile(r"^\s*(?P<label>[^:\uff1a]{1,80})\s*[:\uff1a]\s*(?P<value>.*?)\s*$")
_RIGHTS_SPLIT_RE = re.compile(r"[,;|]")


class _Strict(BaseModel):
    """Base for immutable, closed document review records."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class OrganizationDocumentClaim(_Strict):
    """Retain one exact labeled statement as candidate evidence."""

    field: Literal["title", "deputy", "role", "data_scope", "term", "rights"]
    value: str = Field(max_length=8192)
    first_line: int = Field(ge=1)
    last_line: int = Field(ge=1)
    excerpt: str = Field(max_length=8192)


class OrganizationDocumentReview(_Strict):
    """Hold parsed document claims without asserting an appointment or permission."""

    schema_version: Literal["polisyos.organization.document_role_proposal.v1"] = (
        "polisyos.organization.document_role_proposal.v1"
    )
    tenant_id: _Id
    cell_id: _Id
    source_id: _Id
    revision: int = Field(ge=1, le=2**63 - 1)
    source_document_sha256: _Digest
    claims: tuple[OrganizationDocumentClaim, ...]
    proposed_permissions: tuple[RuntimePermission, ...] = ()
    unmapped_rights: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()
    ambiguous_fields: tuple[str, ...] = ()
    clarifications: tuple[str, ...]
    status: Literal["candidate", "incomplete", "ambiguous"]


class OrganizationDocumentAccessOutcome(_Strict):
    """Report current authorization for one exact resource and document-backed claim."""

    review_status: Literal["candidate", "incomplete", "ambiguous"]
    status: Literal["allowed", "denied", "contested", "review_required"]
    reason_code: str = Field(min_length=1, max_length=160)
    tenant_id: _Id
    cell_id: _Id
    subject: _Id
    required_membership_role: PolicyOSRole
    permission: RuntimePermission
    resource_kind: _Id
    resource_id: _Id
    source_id: _Id
    source_revision: int = Field(ge=1, le=2**63 - 1)
    source_document_sha256: _Digest
    appointment_id: _Id | None = None
    appointment_revision: int | None = Field(default=None, ge=1, le=2**63 - 1)


def propose_organization_document_roles(
    document: str,
    *,
    tenant_id: str,
    cell_id: str,
    source_id: str,
    revision: int,
) -> OrganizationDocumentReview:
    """Extract explicit labeled claims while preserving candidate-only authority.

    Args:
        document: Exact UTF-8 organization document text from a controlled source.
        tenant_id: Organization tenant scope selected by the caller.
        cell_id: Organization cell scope selected by the caller.
        source_id: Stable identity of the selected document source.
        revision: Current source revision supplied by the caller.

    Returns:
        Immutable source-bound proposal with exact lines, unknowns, and clarifications.

    Raises:
        ValueError: If the document is empty or exceeds the bounded source size.
    """
    if not document or len(document.encode("utf-8")) > 65_536:
        raise ValueError("organization_document_size_invalid")

    claims: list[OrganizationDocumentClaim] = []
    for line_number, line in enumerate(document.splitlines(), start=1):
        match = _LABEL_RE.fullmatch(line)
        if match is None:
            continue
        field = _LABEL_FIELDS.get(" ".join(match.group("label").casefold().split()))
        if field is None:
            continue
        value = match.group("value").strip()
        claims.append(
            OrganizationDocumentClaim(
                field=field,
                value=value,
                first_line=line_number,
                last_line=line_number,
                excerpt=line,
            )
        )

    claims_by_field = {
        field: tuple(claim for claim in claims if claim.field == field)
        for field in _REQUIRED_FIELDS
    }
    missing_fields = tuple(
        field
        for field in _REQUIRED_FIELDS
        if not claims_by_field[field] or all(not claim.value for claim in claims_by_field[field])
    )
    ambiguous_fields = tuple(
        field for field in _REQUIRED_FIELDS if field != "rights" and len(claims_by_field[field]) > 1
    )

    proposed_permissions: set[RuntimePermission] = set()
    unmapped_rights: list[str] = []
    for claim in claims_by_field["rights"]:
        for raw_token in _RIGHTS_SPLIT_RE.split(claim.value):
            token = raw_token.strip()
            if not token:
                continue
            try:
                proposed_permissions.add(RuntimePermission(token))
            except ValueError:
                unmapped_rights.append(token)

    clarifications = [f"missing:{field}" for field in missing_fields] + [
        f"ambiguous:{field}" for field in ambiguous_fields
    ]
    clarifications.extend(f"unmapped_right:{value}" for value in unmapped_rights)
    clarifications.extend(
        (
            "deputy:bind_to_current_principal_and_signed_delegation",
            "role:do_not_infer_membership_role_from_title_or_document_text",
            "data_scope:provide_exact_resource_kind_and_id",
            "term:confirm_aware_effective_and_expiry_interval",
            "appointment:require_trusted_issuer_and_independent_verifier",
        )
    )
    status: Literal["candidate", "incomplete", "ambiguous"]
    if ambiguous_fields:
        status = "ambiguous"
    elif missing_fields or unmapped_rights:
        status = "incomplete"
    else:
        status = "candidate"

    return OrganizationDocumentReview(
        tenant_id=tenant_id,
        cell_id=cell_id,
        source_id=source_id,
        revision=revision,
        source_document_sha256=hashlib.sha256(document.encode("utf-8")).hexdigest(),
        claims=tuple(claims),
        proposed_permissions=tuple(sorted(proposed_permissions, key=lambda item: item.value)),
        unmapped_rights=tuple(unmapped_rights),
        missing_fields=missing_fields,
        ambiguous_fields=ambiguous_fields,
        clarifications=tuple(clarifications),
        status=status,
    )


def decide_organization_document_access(
    review: OrganizationDocumentReview,
    ledger: OrganizationAuthorityLedger,
    principal: OrganizationPrincipal,
    *,
    required_membership_role: PolicyOSRole,
    permission: RuntimePermission,
    resource_kind: str,
    resource_id: str,
) -> OrganizationDocumentAccessOutcome:
    """Require current membership and a verified appointment for this exact source/resource.

    Args:
        review: Candidate-only extracted claims tied to exact source bytes.
        ledger: Canonical current membership and appointment owner.
        principal: Exact authenticated organization principal.
        required_membership_role: Role required by the caller, independent of document text.
        permission: One exact runtime permission requested by the operation.
        resource_kind: Exact resource family selected by the caller.
        resource_id: Exact resource identity selected by the caller.

    Returns:
        Typed effective outcome. Candidate text never grants access by itself.
    """
    try:
        with ledger.hold_active_subject(
            principal.tenant_id, principal.cell_id, principal.effective_subject
        ) as member:
            return _assess(
                review,
                ledger,
                principal,
                member,
                required_membership_role,
                permission,
                resource_kind,
                resource_id,
            )
    except (OrganizationAuthorityDenied, OrganizationAuthorityUnavailable) as exc:
        return _assess(
            review,
            ledger,
            principal,
            exc,
            required_membership_role,
            permission,
            resource_kind,
            resource_id,
        )


def read_organization_document(
    ledger: OrganizationAuthorityLedger,
    principal: OrganizationPrincipal,
    *,
    document_id: str,
    required_membership_role: PolicyOSRole,
) -> bytes:
    """Read an exact institutional source from the signed book under the membership lock."""
    key = principal.tenant_id, principal.cell_id, principal.effective_subject
    with ledger.hold_active_subject(*key) as member:
        matches = [
            record
            for record in ledger.appointments.current_records(*key)
            if record.appointment.source_id == document_id
        ]
        if len(matches) != 1:
            raise OrganizationAuthorityDenied("organization_document_source_not_unique")
        record = matches[0]
        review = propose_organization_document_roles(
            record.source_document,
            tenant_id=principal.tenant_id,
            cell_id=principal.cell_id,
            source_id=document_id,
            revision=record.appointment.revision,
        )
        verified = _assess(
            review,
            ledger,
            principal,
            member,
            required_membership_role,
            RuntimePermission.ARTIFACTS_RENDER,
            "document",
            document_id,
        )
        if verified.status != "allowed":
            raise OrganizationAuthorityDenied(verified.reason_code)
        return record.source_document.encode("utf-8")


def _term_bounds(value: str) -> tuple[datetime, datetime] | None:
    """Use UTC calendar boundaries. Unrecognized terms require an explicit review."""
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}) (?:—|through) ([0-9]{4}-[0-9]{2}-[0-9]{2})",
        value,
    )
    if match is None:
        return None
    try:
        start, end = (datetime.fromisoformat(day).replace(tzinfo=UTC) for day in match.groups())
    except ValueError:
        return None
    return (start, end) if start < end else None


def _assess(
    review: OrganizationDocumentReview,
    ledger: OrganizationAuthorityLedger,
    principal: OrganizationPrincipal,
    membership: OrganizationMembership
    | OrganizationAuthorityDenied
    | OrganizationAuthorityUnavailable,
    required_membership_role: PolicyOSRole,
    permission: RuntimePermission,
    resource_kind: str,
    resource_id: str,
) -> OrganizationDocumentAccessOutcome:
    identity = {
        "review_status": review.status,
        "tenant_id": review.tenant_id,
        "cell_id": review.cell_id,
        "subject": principal.effective_subject,
        "required_membership_role": required_membership_role,
        "permission": permission,
        "resource_kind": resource_kind,
        "resource_id": resource_id,
        "source_id": review.source_id,
        "source_revision": review.revision,
        "source_document_sha256": review.source_document_sha256,
    }

    def outcome(
        status: Literal["allowed", "denied", "contested", "review_required"],
        reason: str,
        *,
        appointment_id: str | None = None,
        appointment_revision: int | None = None,
    ) -> OrganizationDocumentAccessOutcome:
        return OrganizationDocumentAccessOutcome(
            **identity,
            status=status,
            reason_code=reason,
            appointment_id=appointment_id,
            appointment_revision=appointment_revision,
        )

    if (principal.tenant_id, principal.cell_id) != (review.tenant_id, review.cell_id):
        return outcome("denied", "organization_document_scope_mismatch")
    if review.status != "candidate" or permission not in review.proposed_permissions:
        return outcome("review_required", "organization_document_claim_not_resolved")

    scope_claims = tuple(claim for claim in review.claims if claim.field == "data_scope")
    proposal_claims = tuple(claim for claim in review.claims if claim.field != "rights")
    right_claims = tuple(
        claim
        for claim in review.claims
        if claim.field == "rights"
        and permission.value in {token.strip() for token in _RIGHTS_SPLIT_RE.split(claim.value)}
    )
    if len(scope_claims) != 1 or len(proposal_claims) != 5 or len(right_claims) != 1:
        return outcome("review_required", "organization_document_claim_binding_ambiguous")
    if scope_claims[0].value != f"resource_kind={resource_kind};resource_id={resource_id}":
        return outcome("review_required", "organization_document_resource_scope_not_exact")
    signed_claims = (*proposal_claims, right_claims[0])

    if isinstance(membership, OrganizationAuthorityDenied):
        return outcome("denied", str(membership))
    if isinstance(membership, OrganizationAuthorityUnavailable):
        return outcome("review_required", str(membership))
    if membership.principal != principal:
        return outcome("denied", "organization_membership_subject_mismatch")
    if required_membership_role not in membership.roles:
        return outcome("denied", "organization_membership_role_not_current")
    fields = {claim.field: claim.value for claim in proposal_claims}
    if fields.get("deputy") != principal.subject:
        return outcome("review_required", "organization_document_deputy_not_bound")
    term = _term_bounds(fields.get("term", ""))
    if term is None:
        return outcome("review_required", "organization_document_term_not_bound")
    now = datetime.now(UTC)
    decision = ledger.appointments.decide(
        review.tenant_id,
        review.cell_id,
        principal.effective_subject,
        permission,
        resource_kind=resource_kind,
        resource_id=resource_id,
    )
    if decision is None:
        return outcome("denied", "organization_appointment_not_current")
    if (
        decision.permission != permission
        or decision.resource_kind != resource_kind
        or decision.resource_id != resource_id
    ):
        return outcome("denied", "organization_appointment_decision_resource_mismatch")

    bound_records = tuple(
        record
        for record in decision.records
        if record.outcome == "verified"
        and record.independent_verifier is not None
        and record.appointment.schema_version == "polisyos.organization.appointment.v2"
        and record.appointment.delegation_ref is not None
        and record.appointment.principal == principal
        and record.appointment.revision == review.revision
        and not record.appointment.cancelled
        and term[0] <= record.appointment.effective_at <= now
        and now < record.appointment.expires_at <= term[1]
        and record.appointment.source_id == review.source_id
        and record.appointment.source_document_sha256 == review.source_document_sha256
        and all(_claim_matches_selected_source(record, claim) for claim in signed_claims)
        and _record_source_reproduces_review(record.source_document, review)
        and any(
            action.permission == permission
            and action.effect == "allow"
            and action.resource_kind == resource_kind
            and action.resource_id == resource_id
            for action in record.appointment.actions
        )
    )
    if decision.status != "allowed":
        status = decision.status
        if status not in {"denied", "contested", "review_required"}:
            status = "review_required"
        return outcome(status, decision.reason)
    if not bound_records:
        return outcome("denied", "organization_appointment_source_or_resource_mismatch")

    selected = max(bound_records, key=lambda record: record.appointment.revision)
    return outcome(
        "allowed",
        decision.reason,
        appointment_id=selected.appointment.appointment_id,
        appointment_revision=selected.appointment.revision,
    )


def _claim_matches_selected_source(
    record: OrganizationAppointmentRecord, claim: OrganizationDocumentClaim
) -> bool:
    """Match a proposal excerpt to its exact line in the verified appointment source."""
    appointment = record.appointment
    if claim.first_line != claim.last_line:
        return False
    offset = claim.first_line - appointment.first_line
    lines = appointment.selected_fragment.splitlines()
    return 0 <= offset < len(lines) and lines[offset] == claim.excerpt


def _record_source_reproduces_review(
    source_document: str, review: OrganizationDocumentReview
) -> bool:
    """Reparse persisted signed-source bytes and reject a caller-built proposal."""
    try:
        reproduced = propose_organization_document_roles(
            source_document,
            tenant_id=review.tenant_id,
            cell_id=review.cell_id,
            source_id=review.source_id,
            revision=review.revision,
        )
    except (UnicodeError, ValueError):
        return False
    return reproduced == review
