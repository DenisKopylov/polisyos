"""Exercise source-bound organization role proposals and current authorization."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.security import PolicyOSRole
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    OrganizationMandateAction,
    OrganizationMandateTrust,
    SignedOrganizationAppointment,
)
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from polisyos.runtime.http.services.organization_document_review import (
    OrganizationDocumentAccessOutcome,
    OrganizationDocumentReview,
    decide_organization_document_access,
    propose_organization_document_roles,
    read_organization_document,
)
from tests._helpers.organization_mandates import mandate_trust, with_delegation

_RESOURCE_KIND = "document"
_RESOURCE_ID = "quarterly-report-2026"
_PERMISSION = RuntimePermission.ARTIFACTS_RENDER
_ISSUER = "https://directory.example.test"
_AUDIENCE = "policyos-organization-review-tests"
_GROUP_ANALYST = "group/analysts"
_GROUP_VIEWER = "group/viewers"

_UKRAINIAN_DOCUMENT = "\n".join(
    (
        "Посада: Керівник обробки даних",
        "Заступник: analyst-uk-01",
        "Роль: регіональний адміністратор",
        f"Область даних: resource_kind={_RESOURCE_KIND};resource_id={_RESOURCE_ID}",
        "Строк дії: 2000-01-01 — 2100-01-01",
        f"Права: {_PERMISSION.value}",
    )
)
_ENGLISH_DOCUMENT = "\n".join(
    (
        "Title: Reporting deputy",
        "Deputy: analyst-uk-01",
        "Role: data administrator",
        f"Data scope: resource_kind={_RESOURCE_KIND};resource_id={_RESOURCE_ID}",
        "Term: 2000-01-01 through 2100-01-01",
        f"Rights: {_PERMISSION.value}",
    )
)


class _Context(NamedTuple):
    path: Path
    principal: OrganizationPrincipal
    ledger: OrganizationAuthorityLedger
    membership_source: OrganizationMembershipSource
    membership_key: Ed25519PrivateKey
    trust: OrganizationMandateTrust
    issuer_key: Ed25519PrivateKey
    verifier_key: Ed25519PrivateKey


def _context(
    tmp_path: Path, tenant_id: str, cell_id: str, *, subject: str = "analyst-uk-01"
) -> _Context:
    principal = OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject=subject,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    membership_key = Ed25519PrivateKey.generate()
    membership_source = OrganizationMembershipSource(
        tenant_id=tenant_id,
        cell_id=cell_id,
        issuer=_ISSUER,
        audience=_AUDIENCE,
        verification_key=membership_key.public_key().public_bytes_raw().hex(),
        group_bindings=(
            MembershipGroupBinding(group_id=_GROUP_ANALYST, role=PolicyOSRole.ANALYST),
            MembershipGroupBinding(group_id=_GROUP_VIEWER, role=PolicyOSRole.VIEWER),
        ),
        max_event_age_seconds=300,
    )
    issuer_key = Ed25519PrivateKey.generate()
    verifier_key = Ed25519PrivateKey.generate()
    action = OrganizationMandateAction(
        permission=_PERMISSION,
        effect="allow",
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID,
        may_delegate=False,
    )
    trust = mandate_trust(
        tenant_id=tenant_id,
        cell_id=cell_id,
        institutional_issuer=f"office-{tenant_id}",
        issuer_key=issuer_key.public_key().public_bytes_raw().hex(),
        independent_verifier=f"reviewer-{tenant_id}",
        verifier_key=verifier_key.public_key().public_bytes_raw().hex(),
        actions=(action,),
    )
    path = tmp_path / f"{tenant_id}-{cell_id}.sqlite3"
    ledger = OrganizationAuthorityLedger(
        path,
        membership_sources=(membership_source,),
        mandate_trust=(trust,),
    )
    _apply_membership(
        ledger,
        principal,
        membership_key,
        revision=1,
        group_ids=frozenset({_GROUP_ANALYST}),
    )
    return _Context(
        path,
        principal,
        ledger,
        membership_source,
        membership_key,
        trust,
        issuer_key,
        verifier_key,
    )


def _apply_membership(
    ledger: OrganizationAuthorityLedger,
    principal: OrganizationPrincipal,
    key: Ed25519PrivateKey,
    *,
    revision: int,
    group_ids: frozenset[str],
) -> None:
    event = OrganizationMembershipEvent(
        principal=principal,
        revision=revision,
        state="active",
        group_ids=group_ids,
        event_at=datetime.now(UTC),
    )
    ledger.apply_membership(
        SignedOrganizationMembership(
            event=event, signature=key.sign(event.signature_payload()).hex()
        )
    )


def _review(
    context: _Context,
    document: str = _UKRAINIAN_DOCUMENT,
    *,
    revision: int = 1,
) -> OrganizationDocumentReview:
    return propose_organization_document_roles(
        document,
        tenant_id=context.principal.tenant_id,
        cell_id=context.principal.cell_id,
        source_id=_RESOURCE_ID,
        revision=revision,
    )


def _record_appointment(
    context: _Context,
    document: str = _UKRAINIAN_DOCUMENT,
    *,
    appointment_id: str = "report-access",
    revision: int = 1,
    cancelled: bool = False,
) -> OrganizationAppointment:
    now = datetime.now(UTC)
    lines = document.splitlines()
    order = OrganizationAppointment(
        schema_version="polisyos.organization.appointment.v2",
        appointment_id=appointment_id,
        revision=revision,
        institutional_issuer=context.trust.institutional_issuer,
        principal=context.principal,
        source_id=_RESOURCE_ID,
        source_document_sha256=hashlib.sha256(document.encode("utf-8")).hexdigest(),
        first_line=1,
        last_line=len(lines),
        selected_fragment="\n".join(lines),
        delegation_ref=None,
        actions=(
            OrganizationMandateAction(
                permission=_PERMISSION,
                effect="allow",
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                may_delegate=False,
            ),
        ),
        issued_at=now - timedelta(minutes=2),
        effective_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        cancelled=cancelled,
    )
    order = with_delegation(
        context.ledger,
        context.trust,
        context.issuer_key,
        context.verifier_key,
        order,
    )
    signed = SignedOrganizationAppointment(
        appointment=order,
        issuer_signature=context.issuer_key.sign(order.signature_payload()).hex(),
        verification_signature=context.verifier_key.sign(
            order.verification_payload(context.trust.independent_verifier)
        ).hex(),
    )
    record = context.ledger.appointments.record(signed, source_document=document)
    assert record.outcome == "verified"
    return record.appointment


def _access(
    context: _Context,
    review: OrganizationDocumentReview,
    *,
    resource_id: str = _RESOURCE_ID,
) -> OrganizationDocumentAccessOutcome:
    return decide_organization_document_access(
        review,
        context.ledger,
        context.principal,
        required_membership_role=PolicyOSRole.ANALYST,
        permission=_PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=resource_id,
    )


def _reopen(context: _Context) -> OrganizationAuthorityLedger:
    return OrganizationAuthorityLedger(
        context.path,
        membership_sources=(context.membership_source,),
        mandate_trust=(context.trust,),
    )


def test_document_review_keeps_exact_multilingual_claims_and_unknown_rights_candidate_only(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path, "tenant-uk", "cell-west")
    review = _review(context)
    claims = {claim.field: claim for claim in review.claims if claim.field != "rights"}
    rights = next(claim for claim in review.claims if claim.field == "rights")

    assert review.status == "candidate"
    assert (
        review.source_document_sha256
        == hashlib.sha256(_UKRAINIAN_DOCUMENT.encode("utf-8")).hexdigest()
    )
    assert review.proposed_permissions == (_PERMISSION,)
    assert claims["title"].excerpt == "Посада: Керівник обробки даних"
    assert claims["deputy"].value == context.principal.subject
    assert claims["role"].value == "регіональний адміністратор"
    assert claims["data_scope"].first_line == 4
    assert claims["term"].first_line == 5
    assert rights.first_line == 6
    assert context.ledger.require_active_subject(
        context.principal.tenant_id,
        context.principal.cell_id,
        context.principal.effective_subject,
    ).roles == frozenset({PolicyOSRole.ANALYST})
    assert _access(context, review).status != "allowed"

    unknown = _review(context, _UKRAINIAN_DOCUMENT.replace(_PERMISSION.value, "document.admin"))
    assert unknown.status == "incomplete"
    assert unknown.proposed_permissions == ()
    assert unknown.unmapped_rights == ("document.admin",)
    assert _access(context, unknown).status == "review_required"

    ambiguous_document = _UKRAINIAN_DOCUMENT + "\n\u0420оль: заступник директора"
    ambiguous = _review(context, ambiguous_document)
    assert ambiguous.status == "ambiguous"
    assert ambiguous.ambiguous_fields == ("role",)
    assert _access(context, ambiguous).status == "review_required"


def test_current_signed_appointment_binds_source_excerpt_and_exact_resource(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path, "tenant-uk", "cell-west")
    review = _review(context)
    _record_appointment(context)

    allowed = _access(context, review)
    assert allowed.status == "allowed"
    assert allowed.appointment_id == "report-access"
    assert _access(context, _review(context, revision=2)).status != "allowed"
    assert _read(context) == _UKRAINIAN_DOCUMENT.encode()
    with pytest.raises(OrganizationAuthorityDenied):
        read_organization_document(
            context.ledger,
            context.principal,
            document_id="other",
            required_membership_role=PolicyOSRole.ANALYST,
        )
    assert allowed.source_id == review.source_id
    assert allowed.source_revision == review.revision
    assert allowed.source_document_sha256 == review.source_document_sha256
    assert _access(context, review, resource_id="another-document").status != "allowed"

    renamed_document = _UKRAINIAN_DOCUMENT.replace(
        "Посада: Керівник обробки даних",
        "Посада: Старший керівник обробки даних",
    )
    renamed = _review(context, renamed_document, revision=2)
    assert renamed.proposed_permissions == review.proposed_permissions
    assert _access(context, renamed).status != "allowed"

    wrong_source = review.model_copy(update={"source_id": "another-source"})
    wrong_digest = review.model_copy(update={"source_document_sha256": "f" * 64})
    assert _access(context, wrong_source).status != "allowed"
    assert _access(context, wrong_digest).status != "allowed"


def _read(context: _Context) -> bytes:
    return read_organization_document(
        context.ledger,
        context.principal,
        document_id=_RESOURCE_ID,
        required_membership_role=PolicyOSRole.ANALYST,
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("analyst-uk-01", "another-subject"),
        ("2000-01-01", "2099-01-01"),
        ("2000-01-01", "unknown"),
        ("2100-01-01", "2001-01-01"),
    ],
)
def test_signed_document_must_name_the_current_deputy_and_cover_the_term(
    tmp_path: Path, old: str, new: str
) -> None:
    context = _context(tmp_path, "tenant-source", "cell-west")
    document = _UKRAINIAN_DOCUMENT.replace(old, new)
    _record_appointment(context, document)
    decision = _access(context, _review(context, document))
    assert decision.status != "allowed"
    with pytest.raises(OrganizationAuthorityDenied):
        _read(context)


def test_active_transfer_to_ineligible_group_blocks_reopened_access(tmp_path: Path) -> None:
    context = _context(tmp_path, "tenant-transfer", "cell-central")
    review = _review(context)
    _record_appointment(context)
    assert _access(context, review).status == "allowed"
    assert _read(context) == _UKRAINIAN_DOCUMENT.encode()

    _apply_membership(
        context.ledger,
        context.principal,
        context.membership_key,
        revision=2,
        group_ids=frozenset({_GROUP_VIEWER}),
    )
    reopened = _reopen(context)
    member = reopened.require_active_subject(
        context.principal.tenant_id,
        context.principal.cell_id,
        context.principal.effective_subject,
    )
    assert member.state == "active"
    assert member.roles == frozenset({PolicyOSRole.VIEWER})
    with pytest.raises(OrganizationAuthorityDenied):
        _read(context._replace(ledger=reopened))
    assert _access(context._replace(ledger=reopened), review).status == "denied"


def test_cancelled_appointment_stays_denied_after_reopening_ledger(tmp_path: Path) -> None:
    context = _context(tmp_path, "tenant-revoked", "cell-east")
    review = _review(context)
    current = _record_appointment(context)
    assert _access(context, review).status == "allowed"
    assert _read(context) == _UKRAINIAN_DOCUMENT.encode()

    revoked = current.model_copy(update={"revision": 2, "cancelled": True})
    signed = SignedOrganizationAppointment(
        appointment=revoked,
        issuer_signature=context.issuer_key.sign(revoked.signature_payload()).hex(),
        verification_signature=context.verifier_key.sign(
            revoked.verification_payload(context.trust.independent_verifier)
        ).hex(),
    )
    context.ledger.appointments.record(signed, source_document=_UKRAINIAN_DOCUMENT)

    reopened = _reopen(context)
    with pytest.raises(OrganizationAuthorityDenied):
        _read(context._replace(ledger=reopened))
    assert _access(context._replace(ledger=reopened), review).status != "allowed"


def test_two_organizations_keep_proposals_and_current_rights_separate(tmp_path: Path) -> None:
    first = _context(tmp_path, "tenant-one", "cell-one")
    second = _context(tmp_path, "tenant-two", "cell-two")
    first_review = _review(first, _UKRAINIAN_DOCUMENT)
    second_review = _review(second, _ENGLISH_DOCUMENT)
    _record_appointment(first, _UKRAINIAN_DOCUMENT)
    _record_appointment(second, _ENGLISH_DOCUMENT)

    assert first.principal.effective_subject == second.principal.effective_subject
    assert _access(first, first_review).status == "allowed"
    assert _access(second, second_review).status == "allowed"
    assert _read(first) == _UKRAINIAN_DOCUMENT.encode()
    assert _read(second) == _ENGLISH_DOCUMENT.encode()
    cross_scope = decide_organization_document_access(
        first_review,
        second.ledger,
        second.principal,
        required_membership_role=PolicyOSRole.ANALYST,
        permission=_PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID,
    )
    assert cross_scope.status == "denied"
    assert cross_scope.reason_code == "organization_document_scope_mismatch"
