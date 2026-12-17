"""Exercise current organization decisions through the native runtime and audit reader."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from httpx import Response

from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.runtime.http.access_audit import (
    RuntimeAuthorizationAuditError,
    RuntimeDataAccessAuditTrail,
    read_organization_authorization_decisions,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resource_binding import BindingAuthority
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    OrganizationMandateAction,
    OrganizationMandateTrust,
    SignedOrganizationAppointment,
)
from polisyos.runtime.http.services.organization_authority import (
    OrganizationAuthorityLedger,
    OrganizationPrincipal,
)
from polisyos.runtime.http.services.organization_onboarding import (
    OrganizationOnboardingService,
)
from polisyos.runtime.http.step_up import StepUpClass
from tests._helpers.organization_mandates import (
    collection_action,
    mandate_trust,
    with_delegation,
)
from tests.unit.runtime.http.test_organization_authority import _sign_action
from tests.unit.runtime.http.test_organization_installation import (
    _AUDIENCE,
    _ISSUER,
    _headers,
    _LocalPolicy,
    _signed_package,
)
from tests.unit.runtime.http.test_runtime_step_up_authz import _jwt_step_up_verifier

_TENANT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_OTHER_TENANT = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_REVOKE_PATH = "/api/v1/organization/members/emergency-revoke"
_REVOKE_KIND = "runtime.organization.members.emergency_revoke"
_OFFICE = "audit-governance-office"
_VERIFIER = "audit-independent-verifier"
_SOURCE_MARKER = "synthetic-private-appointment-text-not-for-audit"
_ALLOW_APPOINTMENT = "audit-revoke-allow"
_DENY_APPOINTMENT = "audit-revoke-deny"
_PENDING_APPOINTMENT = "audit-revoke-pending"


def _body(target: OrganizationPrincipal) -> bytes:
    """Encode the exact request bytes covered by the mandate and step-up proof."""
    payload = {"target": target.model_dump(mode="json"), "expected_revision": 1}
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode()


def _record_appointment(
    ledger: OrganizationAuthorityLedger,
    trust: OrganizationMandateTrust,
    principal: OrganizationPrincipal,
    action: OrganizationMandateAction,
    signer: Ed25519PrivateKey,
    verifier: Ed25519PrivateKey,
    *,
    appointment_id: str,
    revision: int,
    now: datetime,
    cancelled: bool = False,
    independently_verified: bool = True,
) -> tuple[str, str]:
    """Persist one exact synthetic source appointment and return only its safe binding."""
    source_document = (
        f"{_SOURCE_MARKER} {appointment_id} revision {revision}\n"
        "Synthetic appointment source for this test."
    )
    source_id = f"source:{appointment_id}:{revision}"
    source_digest = hashlib.sha256(source_document.encode()).hexdigest()
    order = OrganizationAppointment(
        schema_version="polisyos.organization.appointment.v2",
        appointment_id=appointment_id,
        revision=revision,
        institutional_issuer=trust.institutional_issuer,
        principal=principal,
        source_id=source_id,
        source_document_sha256=source_digest,
        first_line=1,
        last_line=len(source_document.splitlines()),
        selected_fragment=source_document,
        delegation_ref=None,
        actions=(action,),
        issued_at=now - timedelta(minutes=5),
        effective_at=now - timedelta(minutes=4),
        expires_at=now + timedelta(hours=1),
        cancelled=cancelled,
    )
    if independently_verified:
        order = with_delegation(ledger, trust, signer, verifier, order)
    signed = SignedOrganizationAppointment(
        appointment=order,
        issuer_signature=signer.sign(order.signature_payload()).hex(),
        verification_signature=(
            verifier.sign(order.verification_payload(_VERIFIER)).hex()
            if independently_verified
            else None
        ),
    )
    record = ledger.appointments.record(signed, source_document=source_document)
    assert record.outcome == ("verified" if independently_verified else "review_required")
    return source_id, source_digest


@pytest.mark.integration
def test_native_organization_decisions_are_complete_scoped_and_source_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconcile one admitted mutation and four distinct refusals from the runtime trail."""
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY": "0",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite3"),
        "POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE": "1",
    }.items():
        monkeypatch.setenv(name, value)

    now = datetime.now(UTC)
    login_key = Ed25519PrivateKey.generate()
    membership_key = Ed25519PrivateKey.generate()
    appointment_key = Ed25519PrivateKey.generate()
    verifier_key = Ed25519PrivateKey.generate()
    verifier_public = verifier_key.public_key().public_bytes_raw().hex()

    registry = CellRegistry()
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=2)
    registry.register_cell(cell)
    for tenant, name in (
        (_TENANT, "organization-audit"),
        (_OTHER_TENANT, "foreign-audit-reader"),
    ):
        registry.register_tenant(
            TenantSpec(tenant_id=tenant, name=name, region=cell.region), cell.cell_id
        )

    identity = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({"installation-login"}),
    )
    key_record = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=login_key.public_key())
    )
    monkeypatch.setattr(identity, "_get_jwks_client", lambda _: key_record)

    approved = _signed_package(
        _TENANT,
        cell.cell_id,
        "decision-audit",
        now,
        membership_key=membership_key,
        appointment_key=appointment_key,
        verifier_key=verifier_key,
    )
    package = approved.read()
    owner = package.profile.initial_owner
    standby = package.profile.standby
    employee = next(
        member.event.principal
        for member in package.members
        if member.event.principal.subject.startswith("employee-")
    )

    permission = RuntimePermission.ORGANIZATION_EMERGENCY_REVOKE
    employee_body = _body(employee)
    allow_action = collection_action(
        permission=permission,
        tenant_id=_TENANT,
        resource_kind=_REVOKE_KIND,
        body=employee_body,
    )
    deny_action = allow_action.model_copy(update={"effect": "deny"})
    trust = mandate_trust(
        tenant_id=_TENANT,
        cell_id=cell.cell_id,
        institutional_issuer=_OFFICE,
        issuer_key=appointment_key.public_key().public_bytes_raw().hex(),
        independent_verifier=_VERIFIER,
        verifier_key=verifier_public,
        actions=(allow_action, deny_action),
    )
    ledger = OrganizationAuthorityLedger(
        tmp_path / "organization-authority.sqlite3",
        membership_sources=(package.membership_source,),
        mandate_trust=(trust,),
    )
    for member in package.members:
        ledger.apply_membership(member)
    ledger.create_organization(owner, successor=standby)
    current_membership = ledger.require_active_subject(
        owner.tenant_id, owner.cell_id, owner.effective_subject
    )

    allow_source, allow_digest = _record_appointment(
        ledger,
        trust,
        owner,
        allow_action,
        appointment_key,
        verifier_key,
        appointment_id=_ALLOW_APPOINTMENT,
        revision=1,
        now=now,
    )
    cas_root = tmp_path / "cas"
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=tmp_path / "runs",
        enable_security_middlewares=True,
        identity_provider=identity,
        cell_registry=registry,
        opa_client=_LocalPolicy(),
        allow_fixture_identity=False,
        step_up_verifier=_jwt_step_up_verifier(now=int(now.timestamp())),
        organization_authority=ledger,
        local_organization_onboarding=package.profile,
        repo_root=Path(__file__).resolve().parents[4],
    )

    mutation_calls: list[tuple[str, str, int]] = []
    original_revoke = OrganizationOnboardingService.revoke_member

    def observe_revoke(
        service: OrganizationOnboardingService,
        actor: OrganizationPrincipal,
        target: OrganizationPrincipal,
        expected_revision: int,
    ) -> None:
        mutation_calls.append(
            (actor.effective_subject, target.effective_subject, expected_revision)
        )
        original_revoke(service, actor, target, expected_revision)

    monkeypatch.setattr(OrganizationOnboardingService, "revoke_member", observe_revoke)

    def submit(
        client: TestClient, target: OrganizationPrincipal, request_id: str, generation: int
    ) -> tuple[Response, OrganizationMandateAction]:
        request_body = _body(target)
        bound_action = collection_action(
            permission=permission,
            tenant_id=_TENANT,
            resource_kind=_REVOKE_KIND,
            body=request_body,
        )
        assertion = _sign_action(
            owner,
            now=now,
            permission=permission,
            resource_kind=_REVOKE_KIND,
            authority=BindingAuthority.TENANT_COLLECTION,
            path=_REVOKE_PATH,
            step_up_class=StepUpClass.REVOCATION,
            body=request_body,
            selectors=(("tenant_id", _TENANT),),
        )
        return (
            client.post(
                _REVOKE_PATH,
                content=request_body,
                headers={
                    **_headers(
                        owner,
                        login_key=login_key,
                        now=now,
                        token_generation=generation,
                    ),
                    "Content-Type": "application/json",
                    "X-PolicyOS-Step-Up": assertion,
                    "X-Request-ID": request_id,
                },
            ),
            bound_action,
        )

    request_ids = (
        "organization-audit-allowed",
        "organization-audit-contested",
        "organization-audit-denied",
        "organization-audit-review-required",
        "organization-audit-neighbor-scope",
    )
    with TestClient(app) as client:
        allowed, allowed_binding = submit(client, employee, request_ids[0], 1)
        assert allowed.status_code == 204, allowed.text
        assert (allowed_binding.resource_kind, allowed_binding.resource_id) == (
            allow_action.resource_kind,
            allow_action.resource_id,
        )

        deny_source, deny_digest = _record_appointment(
            ledger,
            trust,
            owner,
            deny_action,
            appointment_key,
            verifier_key,
            appointment_id=_DENY_APPOINTMENT,
            revision=1,
            now=now,
        )
        contested, contested_binding = submit(client, employee, request_ids[1], 2)
        assert contested.status_code == 403, contested.text

        cancelled_allow, cancelled_allow_digest = _record_appointment(
            ledger,
            trust,
            owner,
            allow_action,
            appointment_key,
            verifier_key,
            appointment_id=_ALLOW_APPOINTMENT,
            revision=2,
            now=now,
            cancelled=True,
        )
        assert cancelled_allow != allow_source and cancelled_allow_digest != allow_digest
        denied, denied_binding = submit(client, employee, request_ids[2], 3)
        assert denied.status_code == 403, denied.text

        pending_action = allow_action
        pending_source, pending_digest = _record_appointment(
            ledger,
            trust,
            owner,
            pending_action,
            appointment_key,
            verifier_key,
            appointment_id=_PENDING_APPOINTMENT,
            revision=1,
            now=now,
            independently_verified=False,
        )
        review_required, review_binding = submit(client, employee, request_ids[3], 4)
        assert review_required.status_code == 403, review_required.text

        neighbor_body = _body(standby)
        neighbor_binding = collection_action(
            permission=permission,
            tenant_id=_TENANT,
            resource_kind=_REVOKE_KIND,
            body=neighbor_body,
        )
        neighbor, observed_neighbor = submit(client, standby, request_ids[4], 5)
        assert neighbor.status_code == 403, neighbor.text
        assert observed_neighbor.resource_id == neighbor_binding.resource_id
        assert neighbor_binding.resource_id != allow_action.resource_id
        assert mutation_calls == [(owner.effective_subject, employee.effective_subject, 1)]

        trail = client.app.state.runtime_container.runtime_access_audit
        statuses = ("allowed", "contested", "denied", "review_required", "denied")
        bindings = (
            allow_action,
            contested_binding,
            denied_binding,
            review_binding,
            neighbor_binding,
        )
        expected: dict[str, tuple[str, str, str, str, str, str, str]] = {}
        for request_id, status, action in zip(request_ids, statuses, bindings, strict=True):
            assert action.resource_kind and action.resource_id
            expected[request_id] = (
                owner.effective_subject,
                permission.value,
                status,
                action.resource_kind,
                action.resource_id,
                "POST",
                _REVOKE_PATH,
            )
        events = read_organization_authorization_decisions(
            trail,
            tenant_id=_TENANT,
            cell_id=cell.cell_id,
            expected=expected,
        )

    assert len(events) == 5
    assert tuple(event.request_id for event in events) == request_ids
    assert tuple(event.outcome.value for event in events) == (
        "allow",
        "deny",
        "deny",
        "deny",
        "deny",
    )
    for event, status in zip(events, statuses, strict=True):
        evidence = event.organization
        assert evidence is not None
        assert evidence.tenant_id == _TENANT
        assert evidence.cell_id == cell.cell_id
        assert evidence.subject == owner.effective_subject
        assert evidence.membership_revision == current_membership.revision
        assert all(record.issuer == _OFFICE for record in evidence.records)
        assert all(record.source_id is not None for record in evidence.records)
        assert all(len(record.source_document_sha256) == 64 for record in evidence.records)
        assert all(record.exact_resource for record in evidence.records)
        assert evidence.status == status

    allowed_records = events[0].organization.records
    assert len(allowed_records) == 1
    assert (
        allowed_records[0].appointment_id,
        allowed_records[0].revision,
        allowed_records[0].source_id,
        allowed_records[0].source_document_sha256,
        allowed_records[0].effect,
        allowed_records[0].outcome,
        allowed_records[0].independent_verifier,
    ) == (_ALLOW_APPOINTMENT, 1, allow_source, allow_digest, "allow", "verified", _VERIFIER)

    contested_records = events[1].organization.records
    assert {record.effect for record in contested_records} == {"allow", "deny"}
    assert {record.appointment_id for record in contested_records} == {
        _ALLOW_APPOINTMENT,
        _DENY_APPOINTMENT,
    }
    assert all(record.outcome == "verified" for record in contested_records)
    assert {record.source_document_sha256 for record in contested_records} == {
        allow_digest,
        deny_digest,
    }

    denied_records = events[2].organization.records
    assert any(
        record.appointment_id == _ALLOW_APPOINTMENT
        and record.source_id == cancelled_allow
        and record.revision == 2
        and record.cancelled
        and record.effect == "allow"
        and record.source_document_sha256 == cancelled_allow_digest
        for record in denied_records
    )
    assert any(
        record.appointment_id == _DENY_APPOINTMENT
        and record.source_id == deny_source
        and record.effect == "deny"
        and not record.cancelled
        and record.outcome == "verified"
        for record in denied_records
    )

    pending_record = next(
        record
        for record in events[3].organization.records
        if record.appointment_id == _PENDING_APPOINTMENT
    )
    assert (
        pending_record.source_id,
        pending_record.source_document_sha256,
        pending_record.effect,
        pending_record.outcome,
        pending_record.independent_verifier,
    ) == (pending_source, pending_digest, "allow", "review_required", None)
    assert events[4].organization.records == ()
    assert events[4].organization.reason == "organization_appointment_not_current"

    scan = trail.scan_read_only()
    assert scan.audit_read_error_count == 0
    assert scan.malformed_json_line_count == 0
    assert scan.invalid_authorization_event_count == 0
    assert len(scan.authorization_decisions) == 5
    assert {event.request_id for event in scan.authorization_decisions} == set(request_ids)
    audit_bytes = trail._path.read_bytes()
    assert _SOURCE_MARKER.encode() not in audit_bytes
    assert b'"source_document":' not in audit_bytes
    assert b'"selected_fragment":' not in audit_bytes

    wrong_resource = dict(expected)
    original_expected = expected[request_ids[0]]
    wrong_resource[request_ids[0]] = (
        *original_expected[:4],
        "urn:polisyos:runtime-authorization-resource:v1:" + "f" * 64,
        *original_expected[5:],
    )
    with pytest.raises(RuntimeAuthorizationAuditError, match="organization_audit_request_mismatch"):
        read_organization_authorization_decisions(
            trail,
            tenant_id=_TENANT,
            cell_id=cell.cell_id,
            expected=wrong_resource,
        )

    with pytest.raises(RuntimeAuthorizationAuditError, match="organization_audit_request_mismatch"):
        read_organization_authorization_decisions(
            trail,
            tenant_id=_OTHER_TENANT,
            cell_id=cell.cell_id,
            expected=expected,
        )

    # Drop only the contested refusal, preserving the original bytes of all other events.
    lines = audit_bytes.splitlines(keepends=True)
    without_refusal = [line for line in lines if json.loads(line)["request_id"] != request_ids[1]]
    assert len(without_refusal) == len(lines) - 1
    reduced_path = tmp_path / "incomplete.jsonl"
    reduced_path.write_bytes(b"".join(without_refusal))
    incomplete = RuntimeDataAccessAuditTrail(path=reduced_path)
    assert len(incomplete.scan_read_only().authorization_decisions) == 4
    with pytest.raises(RuntimeAuthorizationAuditError, match="organization_audit_request_missing"):
        read_organization_authorization_decisions(
            incomplete,
            tenant_id=_TENANT,
            cell_id=cell.cell_id,
            expected=expected,
        )
    duplicate_path = tmp_path / "duplicate.jsonl"
    duplicate_path.write_bytes(audit_bytes + lines[0])
    with pytest.raises(RuntimeAuthorizationAuditError, match="organization_audit_request_mismatch"):
        read_organization_authorization_decisions(
            RuntimeDataAccessAuditTrail(path=duplicate_path),
            tenant_id=_TENANT,
            cell_id=cell.cell_id,
            expected=expected,
        )
    projected = [event.model_dump(mode="json") for event in events]
    assert projected == [json.loads(line) for line in lines]
