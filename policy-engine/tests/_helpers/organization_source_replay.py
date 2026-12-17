"""Build signed organization authority for the local source replay integration."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.security import PolicyOSRole
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    SignedOrganizationAppointment,
)
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityLedger,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from tests._helpers.organization_mandates import (
    collection_action,
    mandate_trust,
    with_delegation,
)

SOURCE_REPLAY_SECOND_TENANT_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_SOURCE_REPLAY_LAUNCH_KIND = "runtime.run_collection.nl"
_ADMIN_GROUP = "groups/source-replay-administrators"
_OBSERVER_GROUP = "groups/source-replay-observers"
_ANALYST_GROUP = "groups/source-replay-analysts"


def _public_key(key: Ed25519PrivateKey) -> str:
    """Return the raw Ed25519 public key in the ledger's configured format."""
    return key.public_key().public_bytes_raw().hex()


def _signed_membership(
    principal: OrganizationPrincipal,
    key: Ed25519PrivateKey,
    *,
    revision: int,
    state: Literal["active", "removed"],
    group_ids: frozenset[str],
    event_at: datetime,
) -> SignedOrganizationMembership:
    """Sign one complete membership snapshot for the local synthetic identity."""
    event = OrganizationMembershipEvent(
        principal=principal,
        revision=revision,
        state=state,
        group_ids=group_ids,
        event_at=event_at,
    )
    return SignedOrganizationMembership(
        event=event,
        signature=key.sign(event.signature_payload()).hex(),
    )


def source_replay_directory(
    path: Path,
    principal: OrganizationPrincipal,
    bodies: tuple[bytes, ...],
) -> tuple[OrganizationAuthorityLedger, Callable[[int, bool], None]]:
    """Persist exact launch authority and return its signed membership revision writer.

    The primary organization receives one independently verified appointment whose
    delegation covers only the three supplied request bodies. A second tenant shares
    the OIDC subject but has its own signed analyst/observer membership and no launch
    appointment.

    Args:
        path: SQLite path for this synthetic organization's authority ledger.
        principal: Synthetic OIDC principal for the organization being granted launch.
        bodies: The three exact serialized HTTP request bodies covered by the grant.

    Returns:
        The persisted authority ledger and a callback that signs and applies a new
        primary membership revision. Pass ``active=False`` for removal and a later
        revision with ``active=True`` for reactivation.
    """
    if type(principal) is not OrganizationPrincipal:
        raise TypeError("source replay requires an OrganizationPrincipal")
    if (
        type(bodies) is not tuple
        or len(bodies) != 3
        or any(type(body) is not bytes or not body for body in bodies)
        or len(set(bodies)) != 3
    ):
        raise ValueError("source replay requires three distinct non-empty HTTP request bodies")
    if principal.tenant_id == SOURCE_REPLAY_SECOND_TENANT_ID:
        raise ValueError("source replay primary and secondary organizations must be distinct")

    membership_key = Ed25519PrivateKey.generate()
    second_membership_key = Ed25519PrivateKey.generate()
    appointment_signer = Ed25519PrivateKey.generate()
    appointment_verifier = Ed25519PrivateKey.generate()

    actions = tuple(
        collection_action(
            permission=RuntimePermission.RUNS_LAUNCH,
            tenant_id=principal.tenant_id,
            resource_kind=_SOURCE_REPLAY_LAUNCH_KIND,
            body=body,
        )
        for body in bodies
    )

    trust = mandate_trust(
        tenant_id=principal.tenant_id,
        cell_id=principal.cell_id,
        institutional_issuer="source-replay-governance-office",
        issuer_key=_public_key(appointment_signer),
        independent_verifier="source-replay-independent-verifier",
        verifier_key=_public_key(appointment_verifier),
        actions=actions,
    )
    primary_source = OrganizationMembershipSource(
        tenant_id=principal.tenant_id,
        cell_id=principal.cell_id,
        issuer=principal.issuer,
        audience=principal.audience,
        verification_key=_public_key(membership_key),
        group_bindings=(MembershipGroupBinding(group_id=_ADMIN_GROUP, role=PolicyOSRole.ADMIN),),
    )
    second_principal = principal.model_copy(update={"tenant_id": SOURCE_REPLAY_SECOND_TENANT_ID})
    second_source = OrganizationMembershipSource(
        tenant_id=second_principal.tenant_id,
        cell_id=second_principal.cell_id,
        issuer=second_principal.issuer,
        audience=second_principal.audience,
        verification_key=_public_key(second_membership_key),
        group_bindings=(
            MembershipGroupBinding(group_id=_OBSERVER_GROUP, role=PolicyOSRole.VIEWER),
            MembershipGroupBinding(group_id=_ANALYST_GROUP, role=PolicyOSRole.ANALYST),
        ),
    )
    ledger = OrganizationAuthorityLedger(
        path,
        membership_sources=(primary_source, second_source),
        mandate_trust=(trust,),
    )

    now = datetime.now(UTC)
    primary_membership = _signed_membership(
        principal,
        membership_key,
        revision=1,
        state="active",
        group_ids=frozenset({_ADMIN_GROUP}),
        event_at=now,
    )
    primary_record = ledger.apply_membership(primary_membership)
    if primary_record.roles != frozenset({PolicyOSRole.ADMIN}):
        raise AssertionError("signed primary membership did not resolve to organization admin")

    ledger.apply_membership(
        _signed_membership(
            principal.model_copy(update={"subject": "different-source-recipient"}),
            membership_key,
            revision=1,
            state="active",
            group_ids=frozenset({_ADMIN_GROUP}),
            event_at=now,
        )
    )
    second_membership = _signed_membership(
        second_principal,
        second_membership_key,
        revision=1,
        state="active",
        group_ids=frozenset({_OBSERVER_GROUP, _ANALYST_GROUP}),
        event_at=now,
    )
    second_record = ledger.apply_membership(second_membership)
    if second_record.roles != frozenset({PolicyOSRole.VIEWER, PolicyOSRole.ANALYST}):
        raise AssertionError("signed secondary membership did not resolve to observer/analyst")

    scope_lines = tuple(
        f"{index}. {action.permission.value} {action.effect} "
        f"{action.resource_kind} {action.resource_id}"
        for index, action in enumerate(actions, start=1)
    )
    source_lines = (
        "Synthetic source replay appointment",
        "",
        "Exact permitted HTTP request scopes:",
        *scope_lines,
    )
    source_document = "\n".join(source_lines) + "\n"
    selected_fragment = "\n".join(source_lines[3:])
    source_digest = hashlib.sha256(source_document.encode("utf-8")).hexdigest()
    appointment_id = (
        "source-replay-"
        + hashlib.sha256(
            "\n".join(action.resource_id or "" for action in actions).encode("utf-8")
        ).hexdigest()[:32]
    )
    issued_at = now - timedelta(seconds=1)
    expires_at = now + timedelta(hours=8)
    order = OrganizationAppointment(
        schema_version="polisyos.organization.appointment.v2",
        appointment_id=appointment_id,
        revision=1,
        institutional_issuer=trust.institutional_issuer,
        principal=principal,
        source_id=f"{appointment_id}-source",
        source_document_sha256=source_digest,
        first_line=4,
        last_line=3 + len(scope_lines),
        selected_fragment=selected_fragment,
        actions=actions,
        issued_at=issued_at,
        effective_at=issued_at,
        expires_at=expires_at,
    )
    delegated = with_delegation(ledger, trust, appointment_signer, appointment_verifier, order)
    signed_appointment = SignedOrganizationAppointment(
        appointment=delegated,
        issuer_signature=appointment_signer.sign(delegated.signature_payload()).hex(),
        verification_signature=appointment_verifier.sign(
            delegated.verification_payload(trust.independent_verifier)
        ).hex(),
    )
    appointment_record = ledger.appointments.record(
        signed_appointment,
        source_document=source_document,
    )
    if appointment_record.outcome != "verified":
        raise AssertionError("synthetic exact launch appointment did not verify")

    last_event_at = [now]

    def apply_membership_revision(revision: int, active: bool) -> None:
        """Apply a newly signed removal or reactivation snapshot for the primary user."""
        if type(revision) is not int or revision < 2:
            raise ValueError("membership update revision must be an integer of at least two")
        if type(active) is not bool:
            raise TypeError("membership update active flag must be bool")
        event_at = max(datetime.now(UTC), last_event_at[0] + timedelta(microseconds=1))
        signed = _signed_membership(
            principal,
            membership_key,
            revision=revision,
            state="active" if active else "removed",
            group_ids=frozenset({_ADMIN_GROUP}) if active else frozenset(),
            event_at=event_at,
        )
        ledger.apply_membership(signed)
        last_event_at[0] = event_at

    return ledger, apply_membership_revision
