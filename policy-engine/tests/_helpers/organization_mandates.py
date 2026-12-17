"""Issue synthetic institutional mandates with actual Ed25519 delegation evidence."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import TYPE_CHECKING

from polisyos.runtime.http.resource_binding import (
    BindingAuthority,
    authorization_resource_digest_inputs,
)
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    OrganizationDelegation,
    OrganizationDelegationRef,
    OrganizationDelegationScope,
    OrganizationMandateAction,
    OrganizationMandateTrust,
    SignedOrganizationDelegation,
)
from polisyos.runtime.http.services.organization_authority import OrganizationPrincipal

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from polisyos.runtime.http.permissions import RuntimePermission
    from polisyos.runtime.http.services.organization_authority import OrganizationAuthorityLedger


def _scopes(
    actions: tuple[OrganizationMandateAction, ...], *, root: bool
) -> tuple[OrganizationDelegationScope, ...]:
    keys = sorted(
        {(action.permission, action.resource_kind, action.resource_id) for action in actions}
    )
    return tuple(
        OrganizationDelegationScope(
            permission=permission,
            resource_kind=kind,
            resource_id=identifier,
            effects=frozenset(
                action.effect
                for action in actions
                if (action.permission, action.resource_kind, action.resource_id)
                == (permission, kind, identifier)
            ),
            may_delegate=root,
        )
        for permission, kind, identifier in keys
    )


def mandate_trust(
    *,
    tenant_id: str,
    cell_id: str,
    institutional_issuer: str,
    issuer_key: str,
    independent_verifier: str,
    verifier_key: str,
    actions: tuple[OrganizationMandateAction, ...],
) -> OrganizationMandateTrust:
    """Pin a synthetic institutional principal and just the listed action/object pairs."""
    office = OrganizationPrincipal(
        tenant_id=tenant_id,
        cell_id=cell_id,
        issuer="https://appointments.invalid",
        audience="local-office",
        subject=institutional_issuer,
    )
    return OrganizationMandateTrust(
        tenant_id=tenant_id,
        cell_id=cell_id,
        institutional_issuer=institutional_issuer,
        issuer_key=issuer_key,
        independent_verifier=independent_verifier,
        verifier_key=verifier_key,
        competent_actions=frozenset(action.permission for action in actions),
        root_delegator=office,
        root_delegation_scopes=_scopes(actions, root=True),
    )


def with_delegation(
    ledger: OrganizationAuthorityLedger,
    trust: OrganizationMandateTrust,
    signer: Ed25519PrivateKey,
    verifier: Ed25519PrivateKey,
    order: OrganizationAppointment,
) -> OrganizationAppointment:
    """Record a signed non-transferable root grant before signing its exact appointment."""
    assert order.delegation_ref is None
    assert trust.root_delegator is not None
    reference = hashlib.sha256(order.signature_payload()).hexdigest()
    scopes = _scopes(order.actions, root=False)
    text = "\n".join(scope.model_dump_json() for scope in scopes)
    principal = order.principal
    paragraph = f"Delegate to {principal.effective_subject} in {principal.tenant_id}/{principal.cell_id}:\n{text}"
    grant = OrganizationDelegation(
        delegation_id=reference,
        revision=1,
        institutional_issuer=trust.institutional_issuer,
        delegator=trust.root_delegator,
        delegate=principal,
        parent_ref=None,
        scopes=scopes,
        source_id=f"grant-{reference}",
        source_document_sha256=hashlib.sha256(paragraph.encode()).hexdigest(),
        first_line=1,
        last_line=len(paragraph.splitlines()),
        selected_fragment=paragraph,
        issued_at=order.issued_at - timedelta(minutes=1),
        effective_at=order.issued_at,
        expires_at=order.expires_at + timedelta(hours=1),
    )
    signed = SignedOrganizationDelegation(
        delegation=grant,
        issuer_signature=signer.sign(grant.signature_payload()).hex(),
        verification_signature=verifier.sign(
            grant.verification_payload(trust.independent_verifier)
        ).hex(),
    )
    record = ledger.appointments.record_delegation(signed, source_document=paragraph)
    assert record.outcome == "verified"
    return OrganizationAppointment.model_validate(
        {
            **order.model_dump(),
            "delegation_ref": OrganizationDelegationRef.from_order(grant),
        }
    )


def collection_action(
    *,
    permission: RuntimePermission,
    tenant_id: str,
    resource_kind: str,
    body: bytes,
) -> OrganizationMandateAction:
    """Sign only the tenant collection and request bytes used by this synthetic issuer."""

    def digest(data: bytes) -> str:
        return "sha256:" + hashlib.sha256(data).hexdigest()

    authority = BindingAuthority.TENANT_COLLECTION
    inputs = authorization_resource_digest_inputs(
        permission=permission.value,
        resource_kind=resource_kind,
        authority=authority.value,
        tenant_id=tenant_id,
        body_sha256=digest(body),
        query_sha256=digest(b""),
        selectors=(("tenant_id", json.dumps(tenant_id)),),
        resolved_context=None,
    )
    fingerprint = digest(
        json.dumps(inputs, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    )
    return OrganizationMandateAction(
        permission=permission,
        effect="allow",
        resource_kind=f"{resource_kind}.{authority.value}",
        resource_id=f"urn:polisyos:runtime-authorization-resource:v1:{fingerprint}",
    )
