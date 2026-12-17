"""Exercise exact-scope signed appointments and current delegation resolution."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services import organization_appointments as appointments_module
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    OrganizationDelegation,
    OrganizationDelegationRef,
    OrganizationDelegationScope,
    OrganizationMandateAction,
    OrganizationMandateTrust,
    SignedOrganizationAppointment,
    SignedOrganizationDelegation,
)
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityDenied,
    OrganizationAuthorityLedger,
    OrganizationMembershipSource,
    OrganizationPrincipal,
)

_TENANT = "appointments-tenant"
_CELL = "appointments-cell"
_ISSUER = "https://authority.example.test"
_VERIFIER = "https://independent.example.test"
_PERMISSION = RuntimePermission.ARTIFACTS_RENDER
_RESOURCE_KIND = "artifact.tenant_collection"
_RESOURCE_ID = "urn:polisyos:runtime-authorization-resource:v1:" + "a" * 64


def _public_key(key: Ed25519PrivateKey) -> str:
    return (
        key.public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        .hex()
    )


class _Context:
    def __init__(
        self,
        path: Path,
        effects: frozenset[str] = frozenset({"allow", "deny"}),
        *,
        issuer: str = _ISSUER,
    ) -> None:
        self.path = path
        self.issuer = issuer
        self.issuer_key = Ed25519PrivateKey.generate()
        self.verifier_key = Ed25519PrivateKey.generate()
        self.root = OrganizationPrincipal(
            issuer="https://institution.example.test",
            audience="appointment-authority",
            subject=self.issuer,
            tenant_id=_TENANT,
            cell_id=_CELL,
        )
        self.principal = OrganizationPrincipal(
            issuer="https://identity.example.test",
            audience="policy-runtime",
            subject="analyst-17",
            tenant_id=_TENANT,
            cell_id=_CELL,
        )
        root_scope = OrganizationDelegationScope(
            permission=_PERMISSION,
            resource_kind=_RESOURCE_KIND,
            resource_id=_RESOURCE_ID,
            effects=effects,
            may_delegate=True,
        )
        self.trust = OrganizationMandateTrust(
            tenant_id=_TENANT,
            cell_id=_CELL,
            institutional_issuer=self.issuer,
            issuer_key=_public_key(self.issuer_key),
            independent_verifier=_VERIFIER,
            verifier_key=_public_key(self.verifier_key),
            competent_actions=frozenset({_PERMISSION}),
            root_delegator=self.root,
            root_delegation_scopes=(root_scope,),
        )
        self.ledger = OrganizationAuthorityLedger(path, mandate_trust=(self.trust,))

    def record_root_grant(
        self,
        *,
        delegate: OrganizationPrincipal | None = None,
        revision: int = 1,
        effects: frozenset[str] = frozenset({"allow", "deny"}),
        may_delegate: bool = True,
        resource_id: str = _RESOURCE_ID,
        expires_at: datetime | None = None,
        delegation_id: str = "root-grant-1",
    ) -> OrganizationDelegationRef:
        now = datetime.now(UTC)
        recipient = delegate or self.principal
        grant_scope = OrganizationDelegationScope(
            permission=_PERMISSION,
            resource_kind=_RESOURCE_KIND,
            resource_id=resource_id,
            effects=effects,
            may_delegate=may_delegate,
        )
        document = f"Delegation {delegation_id} revision {revision}\nExact scope {_RESOURCE_KIND}:{resource_id}"
        order = OrganizationDelegation(
            delegation_id=delegation_id,
            revision=revision,
            institutional_issuer=self.issuer,
            delegator=self.root,
            delegate=recipient,
            parent_ref=None,
            scopes=(grant_scope,),
            source_id=f"source:{delegation_id}:{revision}",
            source_document_sha256=hashlib.sha256(document.encode()).hexdigest(),
            first_line=2,
            last_line=2,
            selected_fragment=f"Exact scope {_RESOURCE_KIND}:{resource_id}",
            issued_at=now - timedelta(hours=2),
            effective_at=now - timedelta(hours=1),
            expires_at=expires_at or now + timedelta(hours=2),
        )
        signed = SignedOrganizationDelegation(
            delegation=order,
            issuer_signature=self.issuer_key.sign(order.signature_payload()).hex(),
            verification_signature=self.verifier_key.sign(
                order.verification_payload(_VERIFIER)
            ).hex(),
        )
        record = self.ledger.appointments.record_delegation(signed, source_document=document)
        assert record.outcome == "verified", record.reason
        return OrganizationDelegationRef.from_order(order)

    def appointment(
        self,
        *,
        appointment_id: str,
        revision: int = 1,
        principal: OrganizationPrincipal | None = None,
        delegation_ref: OrganizationDelegationRef | None,
        effect: str = "allow",
        verifier: bool = True,
        resource_id: str = _RESOURCE_ID,
        expires_at: datetime | None = None,
        cancelled: bool = False,
    ) -> tuple[SignedOrganizationAppointment, str]:
        now = datetime.now(UTC)
        actor = principal or self.principal
        fragment = f"Exact request: {_RESOURCE_KIND}/{resource_id}; effect={effect}"
        document = f"Appointment {appointment_id} revision {revision}\n{fragment}"
        order = OrganizationAppointment(
            schema_version="polisyos.organization.appointment.v2",
            appointment_id=appointment_id,
            revision=revision,
            institutional_issuer=self.issuer,
            principal=actor,
            source_id=f"source:{appointment_id}:{revision}",
            source_document_sha256=hashlib.sha256(document.encode()).hexdigest(),
            first_line=2,
            last_line=2,
            selected_fragment=fragment,
            delegation_ref=delegation_ref,
            actions=(
                OrganizationMandateAction(
                    permission=_PERMISSION,
                    effect=effect,
                    resource_kind=_RESOURCE_KIND,
                    resource_id=resource_id,
                ),
            ),
            issued_at=now - timedelta(minutes=4),
            effective_at=now - timedelta(minutes=3),
            expires_at=expires_at or now + timedelta(minutes=30),
            cancelled=cancelled,
        )
        signed = SignedOrganizationAppointment(
            appointment=order,
            issuer_signature=self.issuer_key.sign(order.signature_payload()).hex(),
            verification_signature=(
                self.verifier_key.sign(order.verification_payload(_VERIFIER)).hex()
                if verifier
                else None
            ),
        )
        return signed, document

    def record_appointment(
        self,
        *,
        appointment_id: str,
        revision: int = 1,
        principal: OrganizationPrincipal | None = None,
        delegation_ref: OrganizationDelegationRef | None,
        effect: str = "allow",
        verifier: bool = True,
        resource_id: str = _RESOURCE_ID,
        expires_at: datetime | None = None,
        cancelled: bool = False,
    ) -> SignedOrganizationAppointment:
        signed, document = self.appointment(
            appointment_id=appointment_id,
            revision=revision,
            principal=principal,
            delegation_ref=delegation_ref,
            effect=effect,
            verifier=verifier,
            resource_id=resource_id,
            expires_at=expires_at,
            cancelled=cancelled,
        )
        self.ledger.appointments.record(signed, source_document=document)
        return signed

    def decide(
        self,
        principal: OrganizationPrincipal | None = None,
        *,
        resource_kind: str | None = _RESOURCE_KIND,
        resource_id: str | None = _RESOURCE_ID,
    ):
        actor = principal or self.principal
        return self.ledger.appointments.decide(
            _TENANT,
            _CELL,
            actor.effective_subject,
            _PERMISSION,
            resource_kind=resource_kind,
            resource_id=resource_id,
        )


def test_exact_delegation_authorizes_only_bound_resource_after_reopen(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    record = context.record_appointment(appointment_id="appointment-a", delegation_ref=reference)
    assert (
        context.ledger.appointments.current_records(
            _TENANT, _CELL, context.principal.effective_subject
        )[0].outcome
        == "verified"
    )

    reopened = OrganizationAuthorityLedger(context.path, mandate_trust=(context.trust,))
    exact = reopened.appointments.decide(
        _TENANT,
        _CELL,
        context.principal.effective_subject,
        _PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID,
    )
    assert exact is not None and exact.status == "allowed"
    other = reopened.appointments.decide(
        _TENANT,
        _CELL,
        context.principal.effective_subject,
        _PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID + ":other",
    )
    assert other is not None and other.status == "denied"
    missing = reopened.appointments.decide(
        _TENANT, _CELL, context.principal.effective_subject, _PERMISSION
    )
    assert missing is not None and missing.status == "review_required"
    projection = reopened.appointments.project_current_scopes(
        _TENANT, _CELL, context.principal.effective_subject
    )
    assert len(projection) == 1 and projection[0].status == "verified"
    assert projection[0].resource_id == record.appointment.actions[0].resource_id
    assert projection[0].authority_purpose == "projection_only"
    assert not hasattr(projection[0], "allowed")


def test_confirmed_action_refs_reconcile_current_signed_exact_grants(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    owner_grant = context.record_root_grant(delegation_id="owner-root-grant")
    context.record_appointment(appointment_id="z-grant", delegation_ref=owner_grant)
    context.record_appointment(appointment_id="a-grant", delegation_ref=owner_grant)
    peer = OrganizationPrincipal(
        issuer="https://identity.example.test",
        audience="policy-runtime",
        subject="analyst-18",
        tenant_id=_TENANT,
        cell_id=_CELL,
    )
    peer_grant = context.record_root_grant(delegate=peer, delegation_id="peer-root-grant")
    context.record_appointment(
        appointment_id="peer-grant", delegation_ref=peer_grant, principal=peer
    )

    reopened = OrganizationAuthorityLedger(context.path, mandate_trust=(context.trust,))
    book = reopened.appointments
    owner_decision = book.decide(
        _TENANT,
        _CELL,
        context.principal.effective_subject,
        _PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID,
    )
    peer_decision = book.decide(
        _TENANT,
        _CELL,
        peer.effective_subject,
        _PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID,
    )
    assert owner_decision is not None and owner_decision.status == "allowed"
    assert peer_decision is not None and peer_decision.status == "allowed"
    assert book.confirmed_action_refs(
        _TENANT,
        _CELL,
        context.principal.effective_subject,
        _PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID,
        decision=owner_decision,
    ) == ((_ISSUER, "a-grant", 1), (_ISSUER, "z-grant", 1))

    with pytest.raises(
        OrganizationAuthorityDenied,
        match="organization_appointment_confirmation_not_current",
    ):
        book.confirmed_action_refs(
            _TENANT,
            _CELL,
            context.principal.effective_subject,
            _PERMISSION,
            resource_kind=_RESOURCE_KIND,
            resource_id=_RESOURCE_ID,
            decision=peer_decision,
        )

    denied = book.decide(
        _TENANT,
        _CELL,
        context.principal.effective_subject,
        _PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID + ":other",
    )
    assert denied is not None and denied.status == "denied"
    forged = denied.model_copy(update={"status": "allowed"})
    with pytest.raises(
        OrganizationAuthorityDenied,
        match="organization_appointment_confirmation_decision_mismatch",
    ):
        book.confirmed_action_refs(
            _TENANT,
            _CELL,
            context.principal.effective_subject,
            _PERMISSION,
            resource_kind=_RESOURCE_KIND,
            resource_id=_RESOURCE_ID + ":other",
            decision=forged,
        )

    for appointment_id in ("a-grant", "z-grant"):
        context.record_appointment(
            appointment_id=appointment_id,
            revision=2,
            delegation_ref=owner_grant,
            cancelled=True,
        )
    revoked = book.decide(
        _TENANT,
        _CELL,
        context.principal.effective_subject,
        _PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID,
    )
    assert revoked is not None and revoked.status == "denied"
    with pytest.raises(
        OrganizationAuthorityDenied,
        match="organization_appointment_confirmation_not_current",
    ):
        book.confirmed_action_refs(
            _TENANT,
            _CELL,
            context.principal.effective_subject,
            _PERMISSION,
            resource_kind=_RESOURCE_KIND,
            resource_id=_RESOURCE_ID,
            decision=owner_decision,
        )


def test_confirmed_action_refs_disambiguate_same_local_ref_from_two_issuers(
    tmp_path: Path,
) -> None:
    path = tmp_path / "appointments.sqlite3"
    second_issuer = "https://second-authority.example.test"
    first = _Context(path, issuer=_ISSUER)
    second = _Context(path, issuer=second_issuer)
    first_delegation = first.record_root_grant(delegation_id="shared-local-root-first")
    second_delegation = second.record_root_grant(delegation_id="shared-local-root-second")
    first.record_appointment(
        appointment_id="shared-local-appointment",
        revision=1,
        delegation_ref=first_delegation,
    )
    second.record_appointment(
        appointment_id="shared-local-appointment",
        revision=1,
        delegation_ref=second_delegation,
    )

    reopened = OrganizationAuthorityLedger(
        path,
        mandate_trust=(first.trust, second.trust),
    )
    book = reopened.appointments
    current = book.current_records(_TENANT, _CELL, first.principal.effective_subject)
    verified_refs = {
        (
            record.appointment.institutional_issuer,
            record.appointment.appointment_id,
            record.appointment.revision,
        )
        for record in current
        if record.outcome == "verified"
    }
    expected_refs = tuple(
        sorted(
            (
                (_ISSUER, "shared-local-appointment", 1),
                (second_issuer, "shared-local-appointment", 1),
            )
        )
    )
    assert verified_refs == set(expected_refs)

    decision = book.decide(
        _TENANT,
        _CELL,
        first.principal.effective_subject,
        _PERMISSION,
        resource_kind=_RESOURCE_KIND,
        resource_id=_RESOURCE_ID,
    )
    assert decision is not None and decision.status == "allowed"
    assert (
        book.confirmed_action_refs(
            _TENANT,
            _CELL,
            first.principal.effective_subject,
            _PERMISSION,
            resource_kind=_RESOURCE_KIND,
            resource_id=_RESOURCE_ID,
            decision=decision,
        )
        == expected_refs
    )


def test_pending_same_id_revision_suppresses_old_grant_and_newer_verified_restores(
    tmp_path: Path,
) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    context.record_appointment(appointment_id="same-order", delegation_ref=reference)
    assert context.decide().status == "allowed"

    context.record_appointment(
        appointment_id="same-order",
        revision=2,
        delegation_ref=None,
        verifier=False,
        cancelled=True,
    )
    assert context.decide().status == "review_required"

    context.record_appointment(appointment_id="same-order", revision=3, delegation_ref=reference)
    assert context.decide().status == "allowed"


def test_distinct_conflict_and_pending_scope_compose_fail_closed(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    context.record_appointment(appointment_id="allow-order", delegation_ref=reference)
    context.record_appointment(appointment_id="deny-order", delegation_ref=reference, effect="deny")
    assert context.decide().status == "contested"

    context.record_appointment(appointment_id="pending-order", delegation_ref=None, verifier=False)
    assert context.decide().status == "review_required"


def test_untrusted_delegation_revision_cannot_erase_verified_grant(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    context.record_appointment(appointment_id="surviving-order", delegation_ref=reference)
    now = datetime.now(UTC)
    document = "Revoked root grant\nUntrusted issuer must not replace the signed revision"
    order = OrganizationDelegation(
        delegation_id=reference.delegation_id,
        revision=2,
        institutional_issuer=_ISSUER,
        delegator=context.root,
        delegate=context.principal,
        parent_ref=None,
        scopes=(
            OrganizationDelegationScope(
                permission=_PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                effects=frozenset({"allow", "deny"}),
                may_delegate=True,
            ),
        ),
        source_id="source:untrusted-revocation",
        source_document_sha256=hashlib.sha256(document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment="Untrusted issuer must not replace the signed revision",
        issued_at=now - timedelta(hours=2),
        effective_at=now - timedelta(hours=1),
        expires_at=now + timedelta(hours=1),
        cancelled=True,
    )
    forged = SignedOrganizationDelegation(
        delegation=order,
        issuer_signature="0" * 128,
        verification_signature=context.verifier_key.sign(
            order.verification_payload(_VERIFIER)
        ).hex(),
    )
    with pytest.raises(OrganizationAuthorityDenied, match="issuer_untrusted"):
        context.ledger.appointments.record_delegation(forged, source_document=document)
    assert context.decide().status == "allowed"


def test_child_delegation_requires_exact_scope_holder_and_explicit_right(
    tmp_path: Path,
) -> None:
    context = _Context(tmp_path / "appointments.sqlite3", effects=frozenset({"allow"}))
    parent_ref = context.record_root_grant(effects=frozenset({"allow"}), may_delegate=True)
    child = OrganizationPrincipal(
        issuer="https://identity.example.test",
        audience="policy-runtime",
        subject="analyst-18",
        tenant_id=_TENANT,
        cell_id=_CELL,
    )
    now = datetime.now(UTC)
    expanded_document = "Child grant\nAttempts to add an ungranted deny effect"
    expanded = OrganizationDelegation(
        delegation_id="child-expanded-grant",
        revision=1,
        institutional_issuer=_ISSUER,
        delegator=context.principal,
        delegate=child,
        parent_ref=parent_ref,
        scopes=(
            OrganizationDelegationScope(
                permission=_PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                effects=frozenset({"deny"}),
                may_delegate=False,
            ),
        ),
        source_id="source:child-expanded-grant",
        source_document_sha256=hashlib.sha256(expanded_document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment="Attempts to add an ungranted deny effect",
        issued_at=now - timedelta(minutes=10),
        effective_at=now - timedelta(minutes=9),
        expires_at=now + timedelta(minutes=20),
    )
    expanded_signed = SignedOrganizationDelegation(
        delegation=expanded,
        issuer_signature=context.issuer_key.sign(expanded.signature_payload()).hex(),
        verification_signature=context.verifier_key.sign(
            expanded.verification_payload(_VERIFIER)
        ).hex(),
    )
    expanded_record = context.ledger.appointments.record_delegation(
        expanded_signed, source_document=expanded_document
    )
    assert expanded_record.outcome == "review_required"

    valid_document = "Child grant\nCan pass only the inherited allow action to analyst-18"
    valid_child = OrganizationDelegation(
        delegation_id="child-valid-grant",
        revision=1,
        institutional_issuer=_ISSUER,
        delegator=context.principal,
        delegate=child,
        parent_ref=parent_ref,
        scopes=(
            OrganizationDelegationScope(
                permission=_PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                effects=frozenset({"allow"}),
                may_delegate=False,
            ),
        ),
        source_id="source:child-valid-grant",
        source_document_sha256=hashlib.sha256(valid_document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment="Can pass only the inherited allow action to analyst-18",
        issued_at=now - timedelta(minutes=10),
        effective_at=now - timedelta(minutes=9),
        expires_at=now + timedelta(hours=1),
    )
    valid_signed = SignedOrganizationDelegation(
        delegation=valid_child,
        issuer_signature=context.issuer_key.sign(valid_child.signature_payload()).hex(),
        verification_signature=context.verifier_key.sign(
            valid_child.verification_payload(_VERIFIER)
        ).hex(),
    )
    valid_record = context.ledger.appointments.record_delegation(
        valid_signed, source_document=valid_document
    )
    assert valid_record.outcome == "verified"
    overlong = valid_child.model_copy(
        update={"delegation_id": "long-child", "expires_at": now + timedelta(hours=3)}
    )
    overlong_record = context.ledger.appointments.record_delegation(
        SignedOrganizationDelegation(
            delegation=overlong,
            issuer_signature=context.issuer_key.sign(overlong.signature_payload()).hex(),
            verification_signature=context.verifier_key.sign(
                overlong.verification_payload(_VERIFIER)
            ).hex(),
        ),
        source_document=valid_document,
    )
    assert overlong_record.outcome == "review_required"
    assert overlong_record.reason == "delegation_child_scope_or_holder_mismatch"
    child_ref = OrganizationDelegationRef.from_order(valid_child)
    wrong_holder = context.record_appointment(
        appointment_id="wrong-holder",
        principal=context.principal,
        delegation_ref=child_ref,
    )
    assert (
        context.ledger.appointments.current_records(
            _TENANT, _CELL, context.principal.effective_subject
        )[0].outcome
        == "review_required"
    )
    assert wrong_holder.appointment.principal == context.principal
    context.record_appointment(
        appointment_id="exact-child-holder", principal=child, delegation_ref=child_ref
    )
    assert context.decide(child).status == "allowed"

    no_delegate = _Context(tmp_path / "no-delegation.sqlite3", effects=frozenset({"allow"}))
    no_delegate_ref = no_delegate.record_root_grant(
        effects=frozenset({"allow"}), may_delegate=False
    )
    no_delegate_order = OrganizationDelegation(
        delegation_id="child-without-explicit-right",
        revision=1,
        institutional_issuer=_ISSUER,
        delegator=no_delegate.principal,
        delegate=child,
        parent_ref=no_delegate_ref,
        scopes=(
            OrganizationDelegationScope(
                permission=_PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                effects=frozenset({"allow"}),
                may_delegate=False,
            ),
        ),
        source_id="source:child-without-explicit-right",
        source_document_sha256=hashlib.sha256(valid_document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment="Can pass only the inherited allow action to analyst-18",
        issued_at=now - timedelta(minutes=10),
        effective_at=now - timedelta(minutes=9),
        expires_at=now + timedelta(minutes=20),
    )
    no_delegate_signed = SignedOrganizationDelegation(
        delegation=no_delegate_order,
        issuer_signature=no_delegate.issuer_key.sign(no_delegate_order.signature_payload()).hex(),
        verification_signature=no_delegate.verifier_key.sign(
            no_delegate_order.verification_payload(_VERIFIER)
        ).hex(),
    )
    no_delegate_record = no_delegate.ledger.appointments.record_delegation(
        no_delegate_signed, source_document=valid_document
    )
    assert no_delegate_record.outcome == "review_required"


def test_expiry_is_recomputed_without_sleeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    t0 = datetime.now(UTC)
    context.record_appointment(
        appointment_id="short-lived-order",
        delegation_ref=reference,
        expires_at=t0 + timedelta(minutes=2),
    )
    assert context.decide().status == "allowed"

    class _FrozenDateTime(datetime):
        instant = t0 + timedelta(minutes=3)

        @classmethod
        def now(cls, tz=None):
            return cls.instant if tz is None else cls.instant.astimezone(tz)

    monkeypatch.setattr(appointments_module, "datetime", _FrozenDateTime)
    assert context.decide().status == "denied"


def test_bounded_offline_orders_require_review_until_resynchronized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown or stale evidence cannot substitute for a current signed appointment."""
    context = _Context(tmp_path / "offline.sqlite3")
    actor = context.principal
    source = OrganizationMembershipSource(
        tenant_id=_TENANT,
        cell_id=_CELL,
        issuer=actor.issuer,
        audience=actor.audience,
        verification_key=_public_key(Ed25519PrivateKey.generate()),
        group_bindings=(),
        max_event_age_seconds=3600,
    )
    adjacent = RuntimePermission.ARTIFACTS_BATCH_READ
    trust = OrganizationMandateTrust.model_validate(
        {
            **context.trust.model_dump(),
            "competent_actions": frozenset({_PERMISSION, adjacent}),
        }
    )
    context.ledger = OrganizationAuthorityLedger(
        context.path, membership_sources=(source,), mandate_trust=(trust,)
    )

    def adjacent_order():
        return context.ledger.appointments.decide(
            _TENANT,
            _CELL,
            actor.effective_subject,
            adjacent,
            resource_kind=_RESOURCE_KIND,
            resource_id=_RESOURCE_ID,
        )

    unknown = context.decide()
    assert unknown.status == "review_required"
    assert not unknown.records
    unseen = adjacent_order()
    assert unseen is not None and unseen.status == "review_required"
    reference = context.record_root_grant()
    deadline = datetime.now(UTC) + timedelta(minutes=2)
    context.record_appointment(
        appointment_id="offline-order", delegation_ref=reference, expires_at=deadline
    )
    current = context.decide()
    assert current.status == "allowed"
    assert adjacent_order() == unseen
    wrong = context.decide(resource_id=_RESOURCE_ID + ":elsewhere")
    assert wrong.status == "denied"

    class AtDeadline(datetime):
        @classmethod
        def now(cls, tz=None):
            return deadline if tz is None else deadline.astimezone(tz)

    monkeypatch.setattr(appointments_module, "datetime", AtDeadline)
    expired = context.decide()
    assert adjacent_order() == unseen
    assert (expired.status, expired.reason) == (
        "review_required",
        "organization_appointment_not_current",
    )
    assert [row.appointment.appointment_id for row in expired.records] == ["offline-order"]
    for decision in (current, expired):
        with pytest.raises(
            OrganizationAuthorityDenied, match="organization_appointment_confirmation"
        ):
            context.ledger.appointments.confirmed_action_refs(
                _TENANT,
                _CELL,
                actor.effective_subject,
                _PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                decision=decision,
            )


def test_parent_revocation_after_child_effective_time_blocks_the_old_child_chain(
    tmp_path: Path,
) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    parent_ref = context.record_root_grant()
    child = OrganizationPrincipal(
        issuer="https://identity.example.test",
        audience="policy-runtime",
        subject="analyst-19",
        tenant_id=_TENANT,
        cell_id=_CELL,
    )
    now = datetime.now(UTC)
    child_document = "Child grant\nExact child action for analyst-19"
    child_order = OrganizationDelegation(
        delegation_id="child-before-parent-revocation",
        revision=1,
        institutional_issuer=_ISSUER,
        delegator=context.principal,
        delegate=child,
        parent_ref=parent_ref,
        scopes=(
            OrganizationDelegationScope(
                permission=_PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                effects=frozenset({"allow"}),
                may_delegate=False,
            ),
        ),
        source_id="source:child-before-parent-revocation",
        source_document_sha256=hashlib.sha256(child_document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment="Exact child action for analyst-19",
        issued_at=now - timedelta(minutes=40),
        effective_at=now - timedelta(minutes=30),
        expires_at=now + timedelta(hours=1),
    )
    child_signed = SignedOrganizationDelegation(
        delegation=child_order,
        issuer_signature=context.issuer_key.sign(child_order.signature_payload()).hex(),
        verification_signature=context.verifier_key.sign(
            child_order.verification_payload(_VERIFIER)
        ).hex(),
    )
    child_record = context.ledger.appointments.record_delegation(
        child_signed, source_document=child_document
    )
    assert child_record.outcome == "verified"
    child_ref = OrganizationDelegationRef.from_order(child_order)
    context.record_appointment(
        appointment_id="child-effective-before-revocation",
        principal=child,
        delegation_ref=child_ref,
    )
    assert context.decide(child).status == "allowed"

    revocation_document = "Institutional revocation\nParent grant held pending independent review"
    revocation = OrganizationDelegation(
        delegation_id=parent_ref.delegation_id,
        revision=2,
        institutional_issuer=_ISSUER,
        delegator=context.root,
        delegate=context.principal,
        parent_ref=None,
        scopes=(
            OrganizationDelegationScope(
                permission=_PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                effects=frozenset({"allow", "deny"}),
                may_delegate=True,
            ),
        ),
        source_id="source:parent-revocation-2",
        source_document_sha256=hashlib.sha256(revocation_document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment="Parent grant held pending independent review",
        issued_at=now - timedelta(hours=1),
        effective_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        cancelled=True,
    )
    signed_revocation = SignedOrganizationDelegation(
        delegation=revocation,
        issuer_signature=context.issuer_key.sign(revocation.signature_payload()).hex(),
    )
    pending = context.ledger.appointments.record_delegation(
        signed_revocation, source_document=revocation_document
    )
    assert pending.outcome == "review_required"
    assert context.decide(child).status == "review_required"


def test_delegation_chain_cannot_loop_back_to_an_earlier_principal(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    parent_ref = context.record_root_grant()
    now = datetime.now(UTC)
    document = "Looping grant\nReturns the delegation to the institutional root actor"
    order = OrganizationDelegation(
        delegation_id="principal-loop-to-root",
        revision=1,
        institutional_issuer=_ISSUER,
        delegator=context.principal,
        delegate=context.root,
        parent_ref=parent_ref,
        scopes=(
            OrganizationDelegationScope(
                permission=_PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                effects=frozenset({"allow"}),
                may_delegate=False,
            ),
        ),
        source_id="source:principal-loop-to-root",
        source_document_sha256=hashlib.sha256(document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment="Returns the delegation to the institutional root actor",
        issued_at=now - timedelta(minutes=20),
        effective_at=now - timedelta(minutes=10),
        expires_at=now + timedelta(minutes=20),
    )
    signed = SignedOrganizationDelegation(
        delegation=order,
        issuer_signature=context.issuer_key.sign(order.signature_payload()).hex(),
        verification_signature=context.verifier_key.sign(
            order.verification_payload(_VERIFIER)
        ).hex(),
    )
    record = context.ledger.appointments.record_delegation(signed, source_document=document)
    assert record.outcome == "review_required"
    assert record.reason == "delegation_principal_cycle"


@pytest.mark.parametrize("verified", [True, False])
def test_relabelled_future_revocation_cannot_restore_earlier_permission(
    tmp_path: Path, verified: bool
) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    context.record_appointment(appointment_id="time-relabel", delegation_ref=reference)
    context.record_appointment(
        appointment_id="time-relabel",
        revision=2,
        delegation_ref=reference,
        verifier=verified,
        cancelled=True,
    )
    assert context.decide().status != "allowed"
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    with context.ledger.connection(locked=True) as connection:
        changed = connection.execute(
            "UPDATE organization_appointment_events SET "
            "proof_json=json_set(proof_json,'$.appointment.effective_at',?), "
            "record_json=json_set(record_json,'$.appointment.effective_at',?) "
            "WHERE appointment=? AND revision=2",
            (future, future, "time-relabel"),
        )
        assert changed.rowcount == 1
    with pytest.raises(OrganizationAuthorityDenied, match="appointment_signature_changed"):
        context.decide()


def test_appointment_row_revision_relabel_cannot_resurface_prior_allow(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    context.record_appointment(appointment_id="index-relabel", delegation_ref=reference)
    context.record_appointment(
        appointment_id="index-relabel",
        revision=2,
        delegation_ref=None,
        verifier=False,
        cancelled=True,
    )
    with context.ledger.connection(locked=True) as connection:
        result = connection.execute(
            "UPDATE organization_appointment_events SET revision=? WHERE tenant=? AND cell=? "
            "AND subject=? AND issuer=? AND appointment=? AND revision=?",
            (
                3,
                _TENANT,
                _CELL,
                context.principal.effective_subject,
                _ISSUER,
                "index-relabel",
                1,
            ),
        )
        assert result.rowcount == 1
    with pytest.raises(OrganizationAuthorityDenied, match="appointment_index_binding_changed"):
        context.decide()


def test_delegation_row_revision_relabel_cannot_resurface_prior_grant(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    context.record_appointment(appointment_id="delegation-index-relabel", delegation_ref=reference)
    now = datetime.now(UTC)
    document = "Pending revocation\nA higher signed revision requires independent review"
    pending_order = OrganizationDelegation(
        delegation_id=reference.delegation_id,
        revision=2,
        institutional_issuer=_ISSUER,
        delegator=context.root,
        delegate=context.principal,
        parent_ref=None,
        scopes=(
            OrganizationDelegationScope(
                permission=_PERMISSION,
                resource_kind=_RESOURCE_KIND,
                resource_id=_RESOURCE_ID,
                effects=frozenset({"allow", "deny"}),
                may_delegate=True,
            ),
        ),
        source_id="source:pending-revocation",
        source_document_sha256=hashlib.sha256(document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment="A higher signed revision requires independent review",
        issued_at=now - timedelta(hours=1),
        effective_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        cancelled=True,
    )
    pending_signed = SignedOrganizationDelegation(
        delegation=pending_order,
        issuer_signature=context.issuer_key.sign(pending_order.signature_payload()).hex(),
    )
    pending_record = context.ledger.appointments.record_delegation(
        pending_signed, source_document=document
    )
    assert pending_record.outcome == "review_required"
    with context.ledger.connection(locked=True) as connection:
        result = connection.execute(
            "UPDATE organization_delegation_events SET revision=? WHERE tenant=? AND cell=? "
            "AND delegation=? AND revision=?",
            (3, _TENANT, _CELL, reference.delegation_id, 1),
        )
        assert result.rowcount == 1
    with pytest.raises(OrganizationAuthorityDenied, match="delegation_index_binding_changed"):
        context.decide()


def test_reopened_book_rejects_tampered_source_projection(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    reference = context.record_root_grant()
    signed = context.record_appointment(appointment_id="tamper-checked", delegation_ref=reference)
    key = (
        _TENANT,
        _CELL,
        signed.appointment.principal.effective_subject,
        _ISSUER,
        signed.appointment.appointment_id,
        signed.appointment.revision,
    )
    with context.ledger.connection(locked=True) as connection:
        row = connection.execute(
            "SELECT record_json FROM organization_appointment_events WHERE tenant=? AND cell=? "
            "AND subject=? AND issuer=? AND appointment=? AND revision=?",
            key,
        ).fetchone()
        payload = json.loads(row[0])
        payload["source_document"] += "\nAltered after record"
        connection.execute(
            "UPDATE organization_appointment_events SET record_json=? WHERE tenant=? AND cell=? "
            "AND subject=? AND issuer=? AND appointment=? AND revision=?",
            (json.dumps(payload), *key),
        )
    reopened = OrganizationAuthorityLedger(context.path, mandate_trust=(context.trust,))
    with pytest.raises(OrganizationAuthorityDenied, match="history_binding_changed"):
        reopened.appointments.decide(
            _TENANT,
            _CELL,
            context.principal.effective_subject,
            _PERMISSION,
            resource_kind=_RESOURCE_KIND,
            resource_id=_RESOURCE_ID,
        )


def test_changed_delegation_source_limits_only_the_bound_resource(tmp_path: Path) -> None:
    context = _Context(tmp_path / "appointments.sqlite3")
    other_id = _RESOURCE_ID.replace("a" * 64, "b" * 64)
    scope = context.trust.root_delegation_scopes[0]
    other_scope = scope.model_copy(update={"resource_id": other_id})
    trust = OrganizationMandateTrust.model_validate(
        {**context.trust.model_dump(), "root_delegation_scopes": (scope, other_scope)}
    )
    context.ledger = OrganizationAuthorityLedger(context.path, mandate_trust=(trust,))
    grant = context.record_root_grant()
    peer = context.record_root_grant(delegation_id="independent", resource_id=other_id)
    context.record_appointment(appointment_id="one", delegation_ref=grant)
    context.record_appointment(appointment_id="two", delegation_ref=peer, resource_id=other_id)
    assert context.decide().status == context.decide(resource_id=other_id).status == "allowed"
    with context.ledger.connection(locked=True) as connection:
        updated = connection.execute(
            "UPDATE organization_delegation_events SET record_json="
            "json_set(record_json,'$.source_document',?) "
            "WHERE tenant=? AND cell=? AND delegation=? AND revision=?",
            ("different source", _TENANT, _CELL, grant.delegation_id, 1),
        )
        assert updated.rowcount == 1
    context.ledger = OrganizationAuthorityLedger(context.path, mandate_trust=(trust,))
    independent = context.decide(resource_id=other_id)
    affected = context.decide()
    assert independent.status == "allowed"
    assert affected.status == "review_required"
    assert affected.records[0].appointment.delegation_ref == grant
    scopes = context.ledger.appointments.project_current_scopes(
        _TENANT, _CELL, context.principal.effective_subject
    )
    assert {s.resource_id: s.status for s in scopes} == {
        other_id: "verified",
        _RESOURCE_ID: "review_required",
    }
