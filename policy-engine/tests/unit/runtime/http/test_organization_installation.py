"""Prove approved organization packages install through the authenticated runtime."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import ValidationError

from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.fabric.ingestion import SourceRightsJournal
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.execution_policy import RuntimeBootstrapError
from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationActionDecision,
    OrganizationAppointment,
    OrganizationAppointmentBook,
    OrganizationDelegation,
    OrganizationDelegationRef,
    OrganizationDelegationScope,
    SignedOrganizationAppointment,
    SignedOrganizationDelegation,
)
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityDenied,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from polisyos.runtime.http.services.organization_installation import (
    ApprovedOrganizationPackage,
    OrganizationInstallation,
    OrganizationProfilePackage,
)
from polisyos.runtime.http.services.organization_onboarding import (
    OrganizationOnboardingProfile,
    OrganizationOnboardingService,
)
from tests._helpers.organization_mandates import collection_action, mandate_trust
from tests.unit.runtime.http.test_runtime_step_up_authz import _jwt_step_up_verifier
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy
from tests.unit.runtime.quality.test_operator_comprehension import corpus

_ORGANIZATION = "/api/v1/organization"
_AUTH_ME = "/api/v1/auth/me"
_ISSUER = "https://organization-installation.example.test/oidc"
_AUDIENCE = "polisyos-installation-test"


class _RecordingPolicy:
    """Keep the exact native OPA inputs while preserving the local policy result."""

    def __init__(self) -> None:
        self.inputs: list[dict[str, Any]] = []
        self._delegate = _LocalPolicy()

    async def check(self, authz_input: Any) -> Any:
        self.inputs.append(authz_input.to_opa_input())
        return await self._delegate.check(authz_input)


def _signed_package(
    tenant_id: str,
    cell_id: str,
    suffix: str,
    now: datetime,
    *,
    membership_key: Ed25519PrivateKey,
    appointment_key: Ed25519PrivateKey,
    verifier_key: Ed25519PrivateKey,
) -> ApprovedOrganizationPackage:
    owner = OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject=f"owner-{suffix}",
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    standby = OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject=f"standby-{suffix}",
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    employee = OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject=f"employee-{suffix}",
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    member_source = OrganizationMembershipSource(
        tenant_id=tenant_id,
        cell_id=cell_id,
        issuer=_ISSUER,
        audience=_AUDIENCE,
        verification_key=membership_key.public_key().public_bytes_raw().hex(),
        group_bindings=(
            MembershipGroupBinding(group_id="group/owners", role=PolicyOSRole.ADMIN),
            MembershipGroupBinding(group_id="group/standby", role=PolicyOSRole.VIEWER),
            MembershipGroupBinding(group_id="group/employees", role=PolicyOSRole.ANALYST),
        ),
        max_event_age_seconds=3_600,
    )
    members = []
    for principal, group in (
        (owner, "group/owners"),
        (standby, "group/standby"),
        (employee, "group/employees"),
    ):
        event = OrganizationMembershipEvent(
            principal=principal,
            revision=1,
            state="active",
            group_ids=frozenset({group}),
            event_at=now - timedelta(seconds=5),
        )
        members.append(
            SignedOrganizationMembership(
                event=event,
                signature=membership_key.sign(event.signature_payload()).hex(),
            )
        )

    permission = RuntimePermission.ORGANIZATION_ONBOARD
    create = collection_action(
        permission=permission,
        tenant_id=tenant_id,
        resource_kind="runtime.organization.onboarding.create",
        body=b"",
    )
    read = collection_action(
        permission=permission,
        tenant_id=tenant_id,
        resource_kind="runtime.organization.onboarding.read",
        body=b"",
    )
    actions = (create, read)
    institution = f"installation-office-{suffix}"
    trust = mandate_trust(
        tenant_id=tenant_id,
        cell_id=cell_id,
        institutional_issuer=institution,
        issuer_key=appointment_key.public_key().public_bytes_raw().hex(),
        independent_verifier=f"installation-verifier-{suffix}",
        verifier_key=verifier_key.public_key().public_bytes_raw().hex(),
        actions=actions,
    )
    assert trust.root_delegator is not None
    delegation_document = (
        "Signed installation delegation\n"
        "The owner may perform only the two named onboarding actions."
    )
    delegation = OrganizationDelegation(
        delegation_id=f"bootstrap-delegation-{suffix}",
        revision=1,
        institutional_issuer=institution,
        delegator=trust.root_delegator,
        delegate=owner,
        parent_ref=None,
        scopes=tuple(
            OrganizationDelegationScope(
                permission=action.permission,
                resource_kind=action.resource_kind,
                resource_id=action.resource_id,
                effects=frozenset({action.effect}),
                may_delegate=False,
            )
            for action in actions
        ),
        source_id=f"source:bootstrap-delegation-{suffix}",
        source_document_sha256=hashlib.sha256(delegation_document.encode()).hexdigest(),
        first_line=2,
        last_line=2,
        selected_fragment=delegation_document.splitlines()[1],
        issued_at=now - timedelta(minutes=6),
        effective_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(days=2),
    )
    signed_delegation = SignedOrganizationDelegation(
        delegation=delegation,
        issuer_signature=appointment_key.sign(delegation.signature_payload()).hex(),
        verification_signature=verifier_key.sign(
            delegation.verification_payload(trust.independent_verifier)
        ).hex(),
    )

    owner_document_id = f"source:owner-appointment-{suffix}"
    start = (now.date() - timedelta(days=1)).isoformat()
    end = (now.date() + timedelta(days=2)).isoformat()
    appointment_document = "\n".join(
        (
            f"Title: Initial organization administrator {suffix}",
            f"Deputy: {owner.subject}",
            "Role: organization administrator",
            (f"Data scope: resource_kind={create.resource_kind};resource_id={create.resource_id}"),
            f"Term: {start} through {end}",
            f"Rights: {permission.value}",
        )
    )
    appointment = OrganizationAppointment(
        schema_version="polisyos.organization.appointment.v2",
        appointment_id=f"initial-owner-appointment-{suffix}",
        revision=1,
        institutional_issuer=institution,
        principal=owner,
        source_id=owner_document_id,
        source_document_sha256=hashlib.sha256(appointment_document.encode()).hexdigest(),
        first_line=1,
        last_line=len(appointment_document.splitlines()),
        selected_fragment=appointment_document,
        delegation_ref=OrganizationDelegationRef.from_order(delegation),
        actions=actions,
        issued_at=now - timedelta(minutes=4),
        effective_at=now - timedelta(minutes=3),
        expires_at=now + timedelta(days=1),
    )
    signed_appointment = SignedOrganizationAppointment(
        appointment=appointment,
        issuer_signature=appointment_key.sign(appointment.signature_payload()).hex(),
        verification_signature=verifier_key.sign(
            appointment.verification_payload(trust.independent_verifier)
        ).hex(),
    )

    profile = OrganizationOnboardingProfile(
        initial_owner=owner,
        standby=standby,
        enrollment_expires_at=now + timedelta(hours=2),
        corpus=corpus(),
        trial_design={
            "alpha": 0.05,
            "population": "one local organization owner",
            "horizon": "one onboarding session",
            "assumptions": "synthetic local trial only",
        },
    )
    package = OrganizationProfilePackage(
        revision=1,
        profile=profile,
        membership_source=member_source,
        members=tuple(members),
        mandate_trust=trust,
        owner_delegation=signed_delegation,
        delegation_document=delegation_document,
        owner_appointment=signed_appointment,
        appointment_document=appointment_document,
        permitted_source_ids=(owner_document_id, f"source:local-training-{suffix}"),
    )
    payload = package.model_dump_json().encode("utf-8")
    return ApprovedOrganizationPackage(
        payload=payload,
        sha256=hashlib.sha256(payload).hexdigest(),
    )


def _app(
    runtime_api_env: dict[str, Any],
    *,
    installation: OrganizationInstallation,
    identity: SPIFFEIdentityProvider,
    registry: CellRegistry,
    now: datetime,
    opa_client: Any | None = None,
) -> Any:
    fixture_config = runtime_api_env["app"].state.runtime_container.config
    cas_root = Path(runtime_api_env["cas_root"])
    return create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
        enable_security_middlewares=True,
        identity_provider=identity,
        cell_registry=registry,
        opa_client=opa_client if opa_client is not None else _LocalPolicy(),
        step_up_verifier=_jwt_step_up_verifier(now=int(now.timestamp())),
        organization_installation=installation,
        repo_root=fixture_config.repo_root,
        catalog_source_selection=fixture_config.catalog_source_selection,
    )


def _headers(
    actor: OrganizationPrincipal,
    *,
    login_key: Ed25519PrivateKey,
    now: datetime,
    token_generation: int = 1,
) -> dict[str, str]:
    token = jwt.encode(
        {
            "iss": actor.issuer,
            "aud": actor.audience,
            "sub": actor.subject,
            "tenant_id": actor.tenant_id,
            "cell_id": actor.cell_id,
            "jti": f"organization-installation-{actor.tenant_id}-{actor.subject}-{token_generation}",
            "realm_access": {"roles": ["admin"]},
            "amr": ["mfa"],
            "iat": int(now.timestamp()) - 1,
            "exp": int((now + timedelta(hours=1)).timestamp()),
        },
        login_key,
        algorithm="EdDSA",
        headers={"kid": "installation-login"},
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": actor.tenant_id}


def _installed_events(path: Path) -> list[tuple[str, str, dict[str, Any]]]:
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT tenant,cell,record_json FROM organization_operator_events "
            "WHERE kind='profile_installed' ORDER BY tenant,cell"
        ).fetchall()
    return [(tenant, cell, json.loads(payload)) for tenant, cell, payload in rows]


def _event_counts(path: Path) -> dict[str, int]:
    with closing(sqlite3.connect(path)) as connection:
        return dict(
            connection.execute(
                "SELECT kind,count(*) FROM organization_operator_events GROUP BY kind"
            ).fetchall()
        )


def test_two_approved_profiles_install_through_api_and_reopen_idempotently(
    runtime_api_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Install two signed directories, use their real routes, then reopen the exact pins."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    now = datetime.now(UTC)
    login_key, *profile_keys = [Ed25519PrivateKey.generate() for _ in range(7)]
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
    registry = CellRegistry()
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=2)
    registry.register_cell(cell)
    tenants = (runtime_api_env["tenant_a"], runtime_api_env["tenant_b"])
    for index, tenant in enumerate(tenants):
        registry.register_tenant(
            TenantSpec(
                tenant_id=tenant,
                name=f"approved-installation-{index}",
                region=cell.region,
            ),
            cell.cell_id,
        )
    packages = tuple(
        _signed_package(
            tenant,
            cell.cell_id,
            suffix,
            now,
            membership_key=profile_keys[index * 3],
            appointment_key=profile_keys[index * 3 + 1],
            verifier_key=profile_keys[index * 3 + 2],
        )
        for index, (tenant, suffix) in enumerate(zip(tenants, ("a", "b"), strict=True))
    )
    ledger_path = tmp_path / "installed-organizations.sqlite3"
    installation = OrganizationInstallation(ledger_path=ledger_path, packages=packages)
    principals = [
        principal
        for approved in packages
        for principal in (
            approved.read().profile.initial_owner,
            approved.read().profile.standby,
            next(
                member.event.principal
                for member in approved.read().members
                if member.event.principal.subject.startswith("employee-")
            ),
        )
    ]
    expected_receipts = {
        (
            approved.read().membership_source.tenant_id,
            approved.read().membership_source.cell_id,
        ): {
            "revision": 1,
            "sha256": approved.sha256,
            "permitted_source_ids": list(approved.read().permitted_source_ids),
        }
        for approved in packages
    }

    recording_opa = _RecordingPolicy()
    with TestClient(
        _app(
            runtime_api_env,
            installation=installation,
            identity=identity,
            registry=registry,
            now=now,
            opa_client=recording_opa,
        )
    ) as client:
        open_calls: list[str] = []
        revoke_calls: list[tuple[str, str, int]] = []
        injected_decisions: list[tuple[RuntimePermission, str | None, str | None]] = []
        original_open_workspace = OrganizationOnboardingService.open_workspace
        original_revoke_member = OrganizationOnboardingService.revoke_member

        def observe_open_workspace(service: Any, actor: OrganizationPrincipal) -> Any:
            open_calls.append(actor.effective_subject)
            return original_open_workspace(service, actor)

        def observe_revoke_member(
            service: Any,
            actor: OrganizationPrincipal,
            target: OrganizationPrincipal,
            expected_revision: int,
        ) -> None:
            revoke_calls.append((actor.subject, target.subject, expected_revision))
            original_revoke_member(service, actor, target, expected_revision)

        def allow_without_records(
            book: OrganizationAppointmentBook,
            tenant_id: str,
            cell_id: str,
            subject: str,
            permission: RuntimePermission,
            *,
            resource_kind: str | None = None,
            resource_id: str | None = None,
        ) -> OrganizationActionDecision:
            del book, tenant_id, cell_id, subject
            injected_decisions.append((permission, resource_kind, resource_id))
            return OrganizationActionDecision(
                permission=permission,
                resource_kind=resource_kind,
                resource_id=resource_id,
                status="allowed",
                reason="organization_appointment_verified",
                records=(),
            )

        for profile_index, approved in enumerate(packages):
            package = approved.read()
            owner = package.profile.initial_owner
            employee = next(
                member.event.principal
                for member in package.members
                if member.event.principal.subject.startswith("employee-")
            )
            owner_headers = _headers(owner, login_key=login_key, now=now)
            employee_headers = _headers(employee, login_key=login_key, now=now)
            auth = client.get(_AUTH_ME, headers=owner_headers)
            assert auth.status_code == 200, auth.text
            assert set(auth.json()["roles"]) == {PolicyOSRole.ADMIN.value}
            projected = {
                item["appointment_id"]: item
                for item in auth.json()["organization_authority"]["appointments"]
            }
            assert (
                projected[package.owner_appointment.appointment.appointment_id]["status"]
                == "verified"
            )

            employee_auth = client.get(_AUTH_ME, headers=employee_headers)
            assert employee_auth.status_code == 200, employee_auth.text
            assert set(employee_auth.json()["roles"]) == {PolicyOSRole.ANALYST.value}
            assert (
                client.get(f"{_ORGANIZATION}/onboarding", headers=employee_headers).status_code
                == 403
            )

            activation_request_id = f"organization-onboarding-{owner.subject}"
            activation_headers = {
                **owner_headers,
                "X-Request-ID": activation_request_id,
            }
            if profile_index == 0:
                directory = client.app.state.runtime_organization_authority
                with monkeypatch.context() as probes:
                    probes.setattr(
                        OrganizationOnboardingService, "open_workspace", observe_open_workspace
                    )
                    probes.setattr(
                        OrganizationOnboardingService, "revoke_member", observe_revoke_member
                    )
                    assert RuntimePermission.ORGANIZATION_EMERGENCY_REVOKE in permissions_for_roles(
                        frozenset({PolicyOSRole.ADMIN})
                    )
                    denied_revoke = client.post(
                        f"{_ORGANIZATION}/members/emergency-revoke",
                        headers={
                            **owner_headers,
                            "X-Request-ID": f"unmandated-revoke-{owner.subject}",
                        },
                        json={
                            "target": employee.model_dump(mode="json"),
                            "expected_revision": 1,
                        },
                    )
                    assert denied_revoke.status_code == 403, denied_revoke.text
                    assert revoke_calls == []
                    still_active = directory.require_active_subject(
                        employee.tenant_id, employee.cell_id, employee.effective_subject
                    )
                    assert still_active.principal == employee

                    with monkeypatch.context() as no_records:
                        no_records.setattr(
                            OrganizationAppointmentBook, "decide", allow_without_records
                        )
                        denied_without_records = client.post(
                            f"{_ORGANIZATION}/onboarding",
                            headers={
                                **owner_headers,
                                "X-Request-ID": f"empty-appointment-records-{owner.subject}",
                            },
                        )
                    assert denied_without_records.status_code == 403, denied_without_records.text
                    assert open_calls == []
                    assert injected_decisions
                    expected_action = package.owner_appointment.appointment.actions[0]
                    assert expected_action.permission is RuntimePermission.ORGANIZATION_ONBOARD
                    assert set(injected_decisions) == {
                        (
                            expected_action.permission,
                            expected_action.resource_kind,
                            expected_action.resource_id,
                        )
                    }, injected_decisions
                    still_active = directory.require_active_subject(
                        employee.tenant_id, employee.cell_id, employee.effective_subject
                    )
                    assert still_active.principal == employee

                    # Keep the real principal and grant intact, but make the audit sink
                    # unwritable as a file. No handler may run without admission.
                    with monkeypatch.context() as unavailable:
                        trail = client.app.state.runtime_container.runtime_access_audit
                        unavailable.setattr(trail, "_path", tmp_path)
                        audit_failure = client.post(
                            f"{_ORGANIZATION}/onboarding",
                            headers={**owner_headers, "X-Request-ID": "audit-append-failure"},
                        )
                    assert audit_failure.status_code == 503
                    assert open_calls == []
                    policy_start = len(recording_opa.inputs)
                    activated = client.post(
                        f"{_ORGANIZATION}/onboarding", headers=activation_headers
                    )
                    assert open_calls == [owner.effective_subject]
                    assert revoke_calls == []
            else:
                policy_start = len(recording_opa.inputs)
                activated = client.post(f"{_ORGANIZATION}/onboarding", headers=activation_headers)
            positive_opa_inputs = [
                item
                for item in recording_opa.inputs[policy_start:]
                if item.get("request", {}).get("method") == "POST"
                and item.get("request", {}).get("path") == f"{_ORGANIZATION}/onboarding"
                and item.get("action", {}).get("permission")
                == RuntimePermission.ORGANIZATION_ONBOARD.value
            ]
            assert len(positive_opa_inputs) == 1
            assert (
                positive_opa_inputs[0]["resource"]["class"]
                == "runtime.organization.onboarding.create"
            )
            audit = client.app.state.runtime_container.runtime_access_audit.scan_read_only()
            assert audit.audit_read_error_count == 0
            authorization_events = [
                entry
                for entry in audit.entries
                if entry.get("event_type") == "runtime.authorization.decision"
                and entry.get("request_id") == activation_request_id
            ]
            assert len(authorization_events) == 1
            allowed_event = authorization_events[0]
            assert allowed_event["outcome"] == "allow"
            explanation = allowed_event["organization"]
            assert explanation["cell_id"] == owner.cell_id
            assert explanation["status"] == "allowed"
            assert explanation["subject"] == owner.effective_subject
            order = package.owner_appointment.appointment
            assert any(
                record["issuer"] == order.institutional_issuer
                and record["revision"] == order.revision
                and record["source_document_sha256"] == order.source_document_sha256
                and record["independent_verifier"]
                and record["outcome"] == "verified"
                for record in explanation["records"]
            )
            assert all(
                "source_document" not in record and "selected_fragment" not in record
                for record in explanation["records"]
            )
            assert audit.invalid_authorization_event_count == 0
            assert allowed_event["permission"] == RuntimePermission.ORGANIZATION_ONBOARD.value
            assert allowed_event["opa_policy"] == "polisyos/authz/decision"
            assert allowed_event["organization_appointments"] == [
                [
                    package.owner_appointment.appointment.institutional_issuer,
                    package.owner_appointment.appointment.appointment_id,
                    1,
                ]
            ]
            assert activated.status_code == 200, activated.text
            state = activated.json()
            assert state["tenant_id"] == owner.tenant_id
            assert state["cell_id"] == owner.cell_id
            assert state["owner_subject"] == owner.effective_subject
            assert state["ownership_revision"] == 1
            readback = client.get(f"{_ORGANIZATION}/onboarding", headers=owner_headers)
            assert readback.status_code == 200, readback.text
            assert readback.json() == state

    installed = _installed_events(ledger_path)
    assert len(installed) == 2
    assert {
        (tenant, cell): {
            "revision": record["revision"],
            "sha256": record["sha256"],
            "permitted_source_ids": record["permitted_source_ids"],
        }
        for tenant, cell, record in installed
    } == expected_receipts
    assert _event_counts(ledger_path) == {
        "organization_created": 2,
        "profile_installed": 2,
    }

    # The second runtime reads the same signed package snapshots and ledger heads.
    with TestClient(
        _app(
            runtime_api_env,
            installation=installation,
            identity=identity,
            registry=registry,
            now=now,
        )
    ) as reopened:
        for principal in principals:
            reply = reopened.get(
                _ORGANIZATION + "/onboarding",
                headers=_headers(principal, login_key=login_key, now=now, token_generation=2),
            )
            if principal.subject.startswith("owner-"):
                assert reply.status_code == 200, reply.text
                assert reply.json()["ownership_revision"] == 1
            else:
                assert reply.status_code == 403
    assert len(_installed_events(ledger_path)) == 2
    assert _event_counts(ledger_path) == {
        "organization_created": 2,
        "profile_installed": 2,
    }

    # Two consumers may independently reopen the same rights store. Installation
    # must claim the store once and reproduce its ceiling across process restarts.
    source_path = tmp_path / "source-permissions.sqlite"
    for _ in range(2):
        journals = tuple(SourceRightsJournal(source_path, holder_keys={}) for _ in range(2))
        installation.install(registry, identity, source_journals=journals)
    assert len(_installed_events(ledger_path)) == 2
    with pytest.raises(OrganizationAuthorityDenied, match="separate_source_store"):
        installation.install(
            registry, identity, source_journals=(SourceRightsJournal(ledger_path, holder_keys={}),)
        )

    # A different signed package revision is visible as a conflict and changes no head.
    first = packages[0].read()
    revised = OrganizationProfilePackage.model_validate(
        {**first.model_dump(mode="python"), "revision": 2}
    )
    revised_payload = revised.model_dump_json().encode("utf-8")
    conflicting = ApprovedOrganizationPackage(
        payload=revised_payload,
        sha256=hashlib.sha256(revised_payload).hexdigest(),
    )
    with pytest.raises(RuntimeBootstrapError) as conflict:
        _app(
            runtime_api_env,
            installation=OrganizationInstallation(
                ledger_path=ledger_path,
                packages=(conflicting, packages[1]),
            ),
            identity=identity,
            registry=registry,
            now=now,
        )
    assert isinstance(conflict.value.__cause__, OrganizationAuthorityDenied)
    assert str(conflict.value.__cause__) == "organization_package_revision_conflict"
    assert len(_installed_events(ledger_path)) == 2
    assert _event_counts(ledger_path) == {
        "organization_created": 2,
        "profile_installed": 2,
    }


@pytest.mark.parametrize("corruption", ["membership-key", "member-signature", "owner-document"])
def test_invalid_second_profile_rolls_back_the_complete_installation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    """A bad second package leaves no first-package membership or owner behind."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    now = datetime.now(UTC)
    login_key, *keys = [Ed25519PrivateKey.generate() for _ in range(7)]
    identity = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({"installation-login"}),
    )
    monkeypatch.setattr(
        identity,
        "_get_jwks_client",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=login_key.public_key())
        ),
    )
    registry = CellRegistry()
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=2)
    registry.register_cell(cell)
    tenants = ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    for index, tenant in enumerate(tenants):
        registry.register_tenant(
            TenantSpec(
                tenant_id=tenant,
                name=f"rollback-installation-{index}",
                region=cell.region,
            ),
            cell.cell_id,
        )
    valid_first, valid_second = (
        _signed_package(
            tenant,
            cell.cell_id,
            suffix,
            now,
            membership_key=keys[index * 3],
            appointment_key=keys[index * 3 + 1],
            verifier_key=keys[index * 3 + 2],
        )
        for index, (tenant, suffix) in enumerate(zip(tenants, ("a", "b"), strict=True))
    )
    package = valid_second.read()
    if corruption == "membership-key":
        wrong_membership_key = Ed25519PrivateKey.generate()
        package = package.model_copy(
            update={
                "membership_source": package.membership_source.model_copy(
                    update={
                        "verification_key": wrong_membership_key.public_key()
                        .public_bytes_raw()
                        .hex()
                    }
                )
            }
        )
    elif corruption == "member-signature":
        bad_member = package.members[-1].model_copy(update={"signature": "0" * 128})
        package = package.model_copy(update={"members": (*package.members[:-1], bad_member)})
    else:
        package = package.model_copy(
            update={
                "appointment_document": package.appointment_document + "\nChanged after signing"
            }
        )
    damaged_payload = package.model_dump_json().encode("utf-8")
    damaged_second = ApprovedOrganizationPackage(
        payload=damaged_payload,
        sha256=hashlib.sha256(damaged_payload).hexdigest(),
    )
    ledger_path = tmp_path / f"rollback-{corruption}.sqlite3"
    with pytest.raises(RuntimeBootstrapError) as refusal:
        create_runtime_api_app(
            cas_root=tmp_path / "isolated-cas",
            enable_security_middlewares=True,
            opa_client=_LocalPolicy(),
            step_up_verifier=_jwt_step_up_verifier(now=int(now.timestamp())),
            organization_installation=OrganizationInstallation(
                ledger_path=ledger_path,
                packages=(valid_first, damaged_second),
            ),
            identity_provider=identity,
            cell_registry=registry,
        )
    assert isinstance(refusal.value.__cause__, OrganizationAuthorityDenied)
    with closing(sqlite3.connect(ledger_path)) as db:
        assert db.execute("SELECT count(*) FROM organization_operator_events").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM organization_owners").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM organization_members").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM organization_membership_events").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM organization_appointment_events").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM organization_delegation_events").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM organization_managed_scopes").fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM organization_appointment_governance"
        ).fetchone() == (0,)


def test_package_pin_and_tenant_scope_changes_are_refused_before_activation(
    tmp_path: Path,
) -> None:
    """A host pin and a package's signed tenant scope must both agree before install."""
    now = datetime.now(UTC)
    membership_key, appointment_key, verifier_key = (Ed25519PrivateKey.generate() for _ in range(3))
    cell_id = "synthetic-registered-cell"
    package = _signed_package(
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        cell_id,
        "pin",
        now,
        membership_key=membership_key,
        appointment_key=appointment_key,
        verifier_key=verifier_key,
    )
    with pytest.raises(OrganizationAuthorityDenied, match="organization_package_digest_mismatch"):
        ApprovedOrganizationPackage(
            payload=package.payload,
            sha256="0" * 64,
        ).read()

    untrusted = json.loads(package.payload)
    untrusted["membership_source"]["tenant_id"] = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    with pytest.raises(ValidationError, match="organization_package_scope_mismatch"):
        OrganizationProfilePackage.model_validate_json(json.dumps(untrusted))
