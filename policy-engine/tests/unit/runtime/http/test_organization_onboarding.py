"""Exercise a self-service trial and successor handoff through the secure runtime."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Event
from time import monotonic
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from httpx import Response

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.fabric import PrivateSourceService, SourceUseRequest
from polisyos.fabric.ingestion.private_source import PrivateSourceLocation
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resource_binding import (
    BindingAuthority,
    authorization_resource_digest_inputs,
)
from polisyos.runtime.http.routes import organization_onboarding
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    OrganizationMandateAction,
    OrganizationMandateTrust,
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
from polisyos.runtime.http.services.organization_onboarding import OrganizationOnboardingProfile
from polisyos.runtime.http.services.source_retirement import SourceRetirementService
from polisyos.runtime.quality.operator_comprehension import CandidateDesign
from tests._helpers.organization_mandates import collection_action, mandate_trust, with_delegation
from tests.unit.runtime.http.test_local_private_source_routes import _signed_materialization
from tests.unit.runtime.http.test_runtime_step_up_authz import _jwt_step_up_verifier
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy
from tests.unit.runtime.quality.test_operator_comprehension import corpus, events

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import Request

_ORG = "/api/v1/organization"
_SOURCE = "/api/v1/fabric/private-sources"
_SOURCE_SELECTORS = ("grant_id", "source_id", "source_sha256", "purpose", "audience", "window")


def _canonical_body(value: object) -> bytes:
    """Encode route JSON with the deterministic bytes bound by this fixture."""
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode()


def _request_composite_action(
    permission: RuntimePermission,
    *,
    resource_kind: str,
    body: bytes,
    selector_fields: tuple[str, ...],
) -> OrganizationMandateAction:
    """Build exact request-bound identity from the resource-binding owner's inputs."""
    request_body = json.loads(body)
    assert isinstance(request_body, dict)
    selectors = tuple(
        sorted((field, _canonical_body(request_body[field]).decode()) for field in selector_fields)
    )

    def digest(value: bytes) -> str:
        return "sha256:" + hashlib.sha256(value).hexdigest()

    resource_digest = digest(
        _canonical_body(
            authorization_resource_digest_inputs(
                permission=permission.value,
                resource_kind=resource_kind,
                authority=BindingAuthority.REQUEST_BOUND.value,
                tenant_id=None,
                body_sha256=digest(body),
                query_sha256=digest(b""),
                selectors=selectors,
                resolved_context=None,
            )
        )
    )
    return OrganizationMandateAction(
        permission=permission,
        effect="allow",
        resource_kind=f"{resource_kind}.{BindingAuthority.REQUEST_BOUND.value}",
        resource_id=("urn:polisyos:runtime-authorization-resource:v1:" + resource_digest),
    )


@pytest.mark.parametrize("owner_subject", ["first-owner", "alternate-owner"])
def test_operator_activates_workspace_consumes_real_result_and_hands_off_open_case(
    runtime_api_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_subject: str,
) -> None:
    """Bind elapsed observations to real API actions and independently signed material."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "local-training-only")
    issuer, audience, kid = "https://org-onboarding.test/oidc", "polisyos-web", "onboarding-jwt"
    login_key, directory_key, holder_key = [Ed25519PrivateKey.generate() for _ in range(3)]
    issuing_key, verification_key = [Ed25519PrivateKey.generate() for _ in range(2)]
    assert login_key != directory_key
    tenant, foreign_tenant = runtime_api_env["tenant_a"], runtime_api_env["tenant_b"]
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1")
    registry = CellRegistry()
    registry.register_cell(cell)
    for key in (tenant, foreign_tenant):
        registry.register_tenant(
            TenantSpec(tenant_id=key, name=f"onboarding-{key[:8]}", region=cell.region),
            cell.cell_id,
        )

    def principal(name: str, tenant_id: str = tenant) -> OrganizationPrincipal:
        return OrganizationPrincipal(
            issuer=issuer,
            audience=audience,
            subject=name,
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
        )

    initial, successor, unrelated, support = (
        principal(owner_subject),
        principal("standby"),
        principal("unrelated-member"),
        principal("support"),
    )
    foreign = principal(owner_subject, foreign_tenant)
    now = datetime.now(UTC)
    source_file_bytes = b"observed_on,indicator,holder_only\n2025-01-10,8,PRIVATE_CONTROL\n"
    use = SourceUseRequest(
        grant_id="training-source-grant",
        source_id="training-closed-indicator",
        source_sha256=f"sha256:{hashlib.sha256(source_file_bytes).hexdigest()}",
        purpose="local-onboarding",
        audience="authorized-research",
        window=SourceDateWindow(start=date(2025, 1, 1), end=date(2025, 1, 31)),
    )
    source_payload = _canonical_body(use.model_dump(mode="json"))
    auth = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({kid}),
    )
    keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=login_key.public_key())
    )
    monkeypatch.setattr(auth, "_get_jwks_client", lambda _: keys)
    facts = tuple(
        OrganizationMembershipSource(
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            issuer=issuer,
            audience=audience,
            verification_key=directory_key.public_key().public_bytes_raw().hex(),
            group_bindings=(
                MembershipGroupBinding(group_id="owner-team", role=PolicyOSRole.ADMIN),
                MembershipGroupBinding(group_id="observer-team", role=PolicyOSRole.VIEWER),
            ),
        )
        for tenant_id in (tenant, foreign_tenant)
    )
    if owner_subject == "alternate-owner":
        documents = (
            (
                "launch-order",
                RuntimePermission.RUNS_LAUNCH,
                "Training council order\nAuthorized to launch.\nThe source grant limits execution.",
                2,
                3,
                True,
            ),
            (
                "scenario-order",
                RuntimePermission.SCENARIOS_CREATE,
                "Annex A\nCreate scenarios within the training workspace.",
                2,
                2,
                True,
            ),
            (
                "review-proposal",
                RuntimePermission.RUNS_REVIEW,
                "Annex B\nDraft assignment\nReview appointment awaits independent approval.",
                3,
                3,
                False,
            ),
        )
    else:
        documents = (
            (
                "research-task",
                RuntimePermission.RUNS_LAUNCH,
                "Appoint the local operator for research-task.",
                1,
                1,
                True,
            ),
            (
                "review-task",
                RuntimePermission.RUNS_REVIEW,
                "Appoint the local operator for review-task.",
                1,
                1,
                False,
            ),
        )
    actions = {
        label: OrganizationMandateAction(
            permission=permission,
            effect="allow",
            resource_kind="runtime.training.assignment",
            resource_id=label,
        )
        for label, permission, *_ in documents
    }
    handoff = {"expected_revision": 1}
    stale_handoff = {"expected_revision": 2}
    initial_revision = 1
    # Activation records the owner once. The subsequent transfer records
    # withdrawal of that membership before the explicit revoke request.
    active_owner_revision = initial_revision + 1
    support_revision = 1
    revoke_former_owner = {
        "target": initial.model_dump(mode="json"),
        "expected_revision": active_owner_revision + 1,
    }
    revoke_support = {
        "target": support.model_dump(mode="json"),
        "expected_revision": support_revision,
    }
    actions.update(
        {
            "onboarding": collection_action(
                permission=RuntimePermission.ORGANIZATION_ONBOARD,
                tenant_id=tenant,
                resource_kind="runtime.organization.onboarding.create",
                body=b"",
            ),
            "successor-onboarding-read": collection_action(
                permission=RuntimePermission.ORGANIZATION_ONBOARD,
                tenant_id=tenant,
                resource_kind="runtime.organization.onboarding.read",
                body=b"",
            ),
            "private-source-discover": _request_composite_action(
                RuntimePermission.EVIDENCE_DISCOVER,
                resource_kind="runtime.fabric.private_source.discover",
                body=source_payload,
                selector_fields=_SOURCE_SELECTORS,
            ),
            "private-source-materialize": _request_composite_action(
                RuntimePermission.EVIDENCE_ACQUIRE,
                resource_kind="runtime.fabric.private_source.materialize",
                body=source_payload,
                selector_fields=_SOURCE_SELECTORS,
            ),
            "successor-transfer": collection_action(
                permission=RuntimePermission.ORGANIZATION_TRANSFER,
                tenant_id=tenant,
                resource_kind="runtime.organization.ownership.transfer",
                body=_canonical_body(handoff),
            ),
            "successor-transfer-stale-revision": collection_action(
                permission=RuntimePermission.ORGANIZATION_TRANSFER,
                tenant_id=tenant,
                resource_kind="runtime.organization.ownership.transfer",
                body=_canonical_body(stale_handoff),
            ),
            "successor-revoke-former-owner": collection_action(
                permission=RuntimePermission.ORGANIZATION_EMERGENCY_REVOKE,
                tenant_id=tenant,
                resource_kind="runtime.organization.members.emergency_revoke",
                body=_canonical_body(revoke_former_owner),
            ),
            "successor-revoke-support": collection_action(
                permission=RuntimePermission.ORGANIZATION_EMERGENCY_REVOKE,
                tenant_id=tenant,
                resource_kind="runtime.organization.members.emergency_revoke",
                body=_canonical_body(revoke_support),
            ),
        }
    )
    initial_route_action_labels = (
        "onboarding",
        "private-source-discover",
        "private-source-materialize",
    )
    successor_route_action_labels = (
        "successor-onboarding-read",
        "successor-transfer",
        "successor-transfer-stale-revision",
        "successor-revoke-former-owner",
        "successor-revoke-support",
    )

    def issue_trust() -> OrganizationMandateTrust:
        return mandate_trust(
            tenant_id=tenant,
            cell_id=cell.cell_id,
            institutional_issuer="signed-appointments-office",
            issuer_key=issuing_key.public_key().public_bytes_raw().hex(),
            independent_verifier="independent-delegation-checker",
            verifier_key=verification_key.public_key().public_bytes_raw().hex(),
            actions=tuple(actions.values()),
        )

    trust = issue_trust()

    def directory() -> OrganizationAuthorityLedger:
        return OrganizationAuthorityLedger(
            tmp_path / "organizations.sqlite3", membership_sources=facts, mandate_trust=(trust,)
        )

    ledger = directory()

    def enroll(who: OrganizationPrincipal, group: str, revision: int = 1) -> None:
        event = OrganizationMembershipEvent(
            principal=who,
            revision=revision,
            state="active",
            group_ids=frozenset({group}),
            event_at=datetime.now(UTC),
        )
        ledger.apply_membership(
            SignedOrganizationMembership(
                event=event, signature=directory_key.sign(event.signature_payload()).hex()
            )
        )

    enroll(initial, "owner-team")
    enroll(successor, "owner-team")
    enroll(unrelated, "observer-team")
    enroll(support, "observer-team")
    enroll(foreign, "owner-team")
    assert (
        ledger.require_active_subject(tenant, cell.cell_id, initial.effective_subject).revision
        == initial_revision
    )
    assert (
        ledger.require_active_subject(tenant, cell.cell_id, support.effective_subject).revision
        == support_revision
    )

    def record_route_appointment(
        who: OrganizationPrincipal, label: str, action: OrganizationMandateAction
    ) -> Any:
        appointment_id = f"route-{who.subject}-{label}"
        source_document = (
            f"Training authorization {appointment_id}\n"
            f"Exact action {action.permission.value} on {action.resource_kind}:{action.resource_id}"
        )
        order = OrganizationAppointment(
            schema_version="polisyos.organization.appointment.v2",
            source_id=f"source-{appointment_id}",
            appointment_id=appointment_id,
            revision=1,
            institutional_issuer=trust.institutional_issuer,
            principal=who,
            source_document_sha256=hashlib.sha256(source_document.encode()).hexdigest(),
            first_line=2,
            last_line=2,
            selected_fragment=source_document.splitlines()[1],
            actions=(action,),
            issued_at=now - timedelta(minutes=5),
            effective_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(minutes=40),
        )
        delegated = with_delegation(ledger, trust, issuing_key, verification_key, order)
        signed = SignedOrganizationAppointment(
            appointment=delegated,
            issuer_signature=issuing_key.sign(delegated.signature_payload()).hex(),
            verification_signature=verification_key.sign(
                delegated.verification_payload(trust.independent_verifier)
            ).hex(),
        )
        record = ledger.appointments.record(signed, source_document=source_document)
        assert record.outcome == "verified", record.reason
        return record

    mandates = []
    for label, _permission, source_card, first_line, last_line, checked in documents:
        mandate = OrganizationAppointment(
            schema_version="polisyos.organization.appointment.v2",
            source_id=f"training-card-{label}",
            appointment_id=label,
            revision=1,
            institutional_issuer=trust.institutional_issuer,
            principal=initial,
            source_document_sha256=hashlib.sha256(source_card.encode()).hexdigest(),
            first_line=first_line,
            last_line=last_line,
            selected_fragment="\n".join(source_card.splitlines()[first_line - 1 : last_line]),
            actions=(actions[label],),
            issued_at=now - timedelta(minutes=5),
            effective_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(minutes=40),
        )
        if checked:
            mandate = with_delegation(ledger, trust, issuing_key, verification_key, mandate)
        check = (
            verification_key.sign(mandate.verification_payload(trust.independent_verifier)).hex()
            if checked
            else None
        )
        row = ledger.appointments.record(
            SignedOrganizationAppointment(
                appointment=mandate,
                issuer_signature=issuing_key.sign(mandate.signature_payload()).hex(),
                verification_signature=check,
            ),
            source_document=source_card,
        )
        assert row.outcome == ("verified" if checked else "review_required")
        mandates.append(row)
    base_mandates = tuple(mandates)
    for label in initial_route_action_labels:
        mandates.append(record_route_appointment(initial, label, actions[label]))
    successor_mandates = [
        record_route_appointment(successor, label, actions[label])
        for label in successor_route_action_labels
    ]

    holder = SourceHolder(
        issuer_id="training-holder", tenant_id=foreign_tenant, cell_id=cell.cell_id
    )
    holder_folder = tmp_path / "holder"
    holder_folder.mkdir()
    file = holder_folder / "sample.csv"
    file.write_bytes(source_file_bytes)
    journal = SourceRightsJournal(
        tmp_path / "source-rights.sqlite3",
        holder_keys={holder: holder_key.public_key().public_bytes_raw()},
    )
    assert use.source_sha256 == f"sha256:{hashlib.sha256(file.read_bytes()).hexdigest()}"
    grant = SourceUseGrant(
        **use.model_dump(),
        holder=holder,
        recipient=SourceRecipient(
            tenant_id=tenant, cell_id=cell.cell_id, subject=initial.effective_subject
        ),
        effects=("discover", "read", "derive", "store", "release", "model"),
        rights_revision=1,
        legal_profile="local-signed-rights",
        storage_profile="local-approved-projection",
        issued_at=now - timedelta(minutes=5),
        effective_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=40),
    )
    journal.issue(
        SignedSourceUseGrant(
            grant=grant, signature=holder_key.sign(grant.signature_payload()).hex()
        )
    )
    private_source = PrivateSourceService(
        journal,
        [
            PrivateSourceLocation(
                approved_folder=holder_folder,
                relative_file=file.relative_to(holder_folder),
                holder=holder,
                source_id=use.source_id,
                storage_profile=grant.storage_profile,
                date_column="observed_on",
                value_column="indicator",
            )
        ],
    )
    spec = corpus()
    profile = OrganizationOnboardingProfile(
        initial_owner=initial,
        standby=successor,
        enrollment_expires_at=now + timedelta(minutes=40),
        corpus=spec,
        trial_design=CandidateDesign(
            alpha=0.05,
            population="one independently initialized local operator",
            horizon="one training session",
            assumptions="bounded diagnostic receipt",
        ),
    )
    cas_root = runtime_api_env["cas_root"]
    retirement = SourceRetirementService(
        cas=FileSystemCAS(cas_root),
        rights=journal,
        served_scopes=frozenset({(tenant, cell.cell_id)}),
        use_purpose=use.purpose,
        use_audience=use.audience,
    )
    fixture = runtime_api_env["app"].state.runtime_container.config

    def open_app() -> Any:
        app = create_runtime_api_app(
            cas_root=cas_root,
            core_runs_root=cas_root / "runs",
            enable_security_middlewares=True,
            identity_provider=auth,
            cell_registry=registry,
            opa_client=_LocalPolicy(),
            step_up_verifier=_jwt_step_up_verifier(now=int(now.timestamp())),
            organization_authority=directory(),
            local_organization_onboarding=profile,
            private_source_service=private_source,
            source_retirement=retirement,
            repo_root=fixture.repo_root,
            catalog_source_selection=fixture.catalog_source_selection,
        )
        app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
            [
                (
                    (issuer, audience, support.effective_subject, tenant, cell.cell_id),
                    frozenset({RuntimePermission.CONTROL_SUPPORT_STATUS_VIEW}),
                )
            ]
        )
        return app

    def headers(actor: OrganizationPrincipal, *, token_generation: int = 1) -> dict[str, str]:
        token = jwt.encode(
            {
                "iss": issuer,
                "aud": audience,
                "sub": actor.subject,
                "tenant_id": actor.tenant_id,
                "cell_id": actor.cell_id,
                "jti": f"onboarding-{actor.subject}-{actor.tenant_id}-{token_generation}",
                "realm_access": {"roles": ["admin"]},
                "amr": ["mfa"],
                "iat": now - timedelta(seconds=1),
                "exp": now + timedelta(hours=1),
            },
            login_key,
            algorithm="EdDSA",
            headers={"kid": kid},
        )
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": actor.tenant_id}

    timeline: list[dict[str, object]] = []
    started = monotonic()

    def mark(step: str, reply: Response, accepted: int = 200) -> Any:
        timeline.append(
            {
                "step": step,
                "elapsed_seconds": round(monotonic() - started, 6),
                "status": reply.status_code,
            }
        )
        assert reply.status_code == accepted, reply.text
        return reply.json() if reply.content else None

    first = headers(initial)
    next_owner = headers(successor)
    with TestClient(open_app()) as client:
        mark(
            "wrong tenant bootstrap",
            client.post(f"{_ORG}/onboarding", headers=headers(foreign)),
            403,
        )
        operator_started = monotonic()
        workspace = mark(
            "self-service activation", client.post(f"{_ORG}/onboarding", headers=first)
        )
        assert (
            workspace["owner_subject"] == initial.effective_subject
            and workspace["ownership_revision"] == 1
        )
        assert (
            ledger.require_active_subject(tenant, cell.cell_id, initial.effective_subject).revision
            == active_owner_revision
        )
        authority = mark(
            "operator reads mandate dispositions",
            client.get(
                "/api/v1/auth/me", params={"include_appointment_fragments": True}, headers=first
            ),
        )
        # The administrator can inspect both staff members' documents.
        # Only the current subject's appointments authorize this session.
        visible = authority["organization_authority"]["appointments"]
        by_order = {(row["issuer"], row["appointment_id"], row["revision"]): row for row in visible}
        assert len(visible) == len(by_order) == len(mandates) + len(successor_mandates)
        projected = {}
        for row in [*mandates, *successor_mandates]:
            mandate = row.appointment
            readback = by_order[
                mandate.institutional_issuer, mandate.appointment_id, mandate.revision
            ]
            assert (
                readback["subject"],
                readback["document_sha256"],
                readback["selected_fragment"],
                readback["status"],
                readback["reason"],
            ) == (
                mandate.principal.effective_subject,
                mandate.source_document_sha256,
                mandate.selected_fragment,
                row.outcome,
                row.reason,
            )
            (action,) = mandate.actions
            if mandate.principal == initial:
                projected[mandate.appointment_id] = readback
                assert (action.permission.value in authority["permissions"]) == (
                    row.outcome == "verified"
                )
            else:
                assert mandate.principal == successor
                assert row.outcome == "verified"
        assert RuntimePermission.ORGANIZATION_TRANSFER.value not in authority["permissions"]
        assert RuntimePermission.ORGANIZATION_EMERGENCY_REVOKE.value not in authority["permissions"]
        verified_count = sum(row["status"] == "verified" for row in projected.values())
        expected_base_counts = (2, 3) if owner_subject == "alternate-owner" else (1, 2)
        assert (
            sum(row.outcome == "verified" for row in base_mandates),
            len(base_mandates),
        ) == expected_base_counts
        assert (verified_count, len(projected)) == (
            expected_base_counts[0] + len(initial_route_action_labels),
            expected_base_counts[1] + len(initial_route_action_labels),
        )
        mark(
            "permitted catalog",
            client.post(
                f"{_SOURCE}/discover",
                headers={**first, "Content-Type": "application/json"},
                content=source_payload,
            ),
        )
        signed_source_payload, step_up, bound_source_id = _signed_materialization(
            use.model_dump(mode="json"),
            subject=initial.effective_subject,
            tenant_id=tenant,
            now=now,
            assertion_id="l03-08-fresh-acquisition-assertion",
        )
        assert signed_source_payload == source_payload
        assert bound_source_id == actions["private-source-materialize"].resource_id
        assert (
            projected[f"route-{initial.subject}-private-source-materialize"]["actions"][0][
                "resource_id"
            ]
            == bound_source_id
        )
        snapshot = mark(
            "permitted first result",
            client.post(
                f"{_SOURCE}/materialize",
                headers={
                    **first,
                    "Content-Type": "application/json",
                    "X-PolicyOS-Step-Up": step_up,
                },
                content=source_payload,
            ),
        )
        first_result_seconds = round(monotonic() - operator_started, 6)
        assert snapshot["kind"] == "fabric.data_snapshot"
        assert "PRIVATE_CONTROL" not in json.dumps(snapshot)
        assert (
            mark(
                "retry activation without a duplicate workspace",
                client.post(f"{_ORG}/onboarding", headers=first),
            )
            == workspace
        )
        mark(
            "acquisition without fresh proof is refused",
            client.post(
                f"{_SOURCE}/materialize",
                headers={**first, "Content-Type": "application/json"},
                content=source_payload,
            ),
            403,
        )
        missing_trial = f"{_ORG}/operator-trials/local-operator-trial:unexecuted-registered-command"
        mark("instrument call removed", client.get(missing_trial, headers=first), 404)
    observations = [
        {key: value for key, value in row.items() if key != "event_id"} for row in events(spec)
    ]
    trial_input = {
        "source_request": use.model_dump(mode="json"),
        "snapshot_ref": snapshot,
        "events": observations,
    }
    wrong_profile = {**snapshot, "manifest_profile_sha256": "sha256:" + "f" * 64}
    trial_payload = _canonical_body(trial_input)
    wrong_profile_trial_input = {**trial_input, "snapshot_ref": wrong_profile}
    wrong_profile_trial_payload = _canonical_body(wrong_profile_trial_input)
    actions["operator-trial"] = collection_action(
        permission=RuntimePermission.ORGANIZATION_OPERATOR_TRIAL,
        tenant_id=tenant,
        resource_kind="runtime.organization.operator_trial.create",
        body=trial_payload,
    )
    actions["operator-trial-unadmitted-snapshot"] = collection_action(
        permission=RuntimePermission.ORGANIZATION_OPERATOR_TRIAL,
        tenant_id=tenant,
        resource_kind="runtime.organization.operator_trial.create",
        body=wrong_profile_trial_payload,
    )
    actions["successor-operator-trial-read"] = collection_action(
        permission=RuntimePermission.ORGANIZATION_OPERATOR_TRIAL,
        tenant_id=tenant,
        resource_kind="runtime.organization.operator_trial.read",
        body=b"",
    )
    trust = issue_trust()
    ledger = directory()
    record_route_appointment(initial, "operator-trial", actions["operator-trial"])
    record_route_appointment(
        initial,
        "operator-trial-unadmitted-snapshot",
        actions["operator-trial-unadmitted-snapshot"],
    )
    record_route_appointment(
        successor,
        "successor-operator-trial-read",
        actions["successor-operator-trial-read"],
    )
    record_route_appointment(
        initial,
        "operator-trial-read-before-handoff",
        actions["successor-operator-trial-read"],
    )
    with TestClient(open_app()) as client:
        mark(
            "same snapshot bytes but unadmitted manifest",
            client.post(
                f"{_ORG}/operator-trials",
                headers={**first, "Content-Type": "application/json"},
                content=wrong_profile_trial_payload,
            ),
            403,
        )
        receipt = mark(
            "operator trial",
            client.post(
                f"{_ORG}/operator-trials",
                headers={**first, "Content-Type": "application/json"},
                content=trial_payload,
            ),
        )
        assert receipt["result"] == "instrument_demonstrated"
        assert (
            receipt["production_sample_credit"]
            is receipt["human_comprehension_established"]
            is False
        )
        trial_path = f"{_ORG}/operator-trials/{receipt['receipt']['event_id']}"
    # Only now is the acquired snapshot known. Bind the new order to its actual
    # request bytes and reopen the installation with the additional exact scope.
    launch_body = json.dumps(
        {
            "request": "Compile a candidate local indicator review.",
            "llm_model": "simulated-qwen",
            "max_iterations": 1,
            "data_source": {"data_snapshot_ref": snapshot},
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    actions["open-training-case"] = collection_action(
        permission=RuntimePermission.RUNS_LAUNCH,
        tenant_id=tenant,
        resource_kind="runtime.run_collection.nl",
        body=launch_body,
    )
    trust = issue_trust()
    ledger = directory()
    source = "Open the training case for the selected snapshot " + snapshot["artifact_id"]
    order = OrganizationAppointment(
        schema_version="polisyos.organization.appointment.v2",
        source_id="training-case-open-order",
        appointment_id="open-training-case",
        revision=1,
        institutional_issuer=trust.institutional_issuer,
        principal=initial,
        source_document_sha256=hashlib.sha256(source.encode()).hexdigest(),
        first_line=1,
        last_line=1,
        selected_fragment=source,
        actions=(actions["open-training-case"],),
        issued_at=now - timedelta(minutes=5),
        effective_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=40),
    )
    order = with_delegation(ledger, trust, issuing_key, verification_key, order)
    signed = SignedOrganizationAppointment(
        appointment=order,
        issuer_signature=issuing_key.sign(order.signature_payload()).hex(),
        verification_signature=verification_key.sign(
            order.verification_payload(trust.independent_verifier)
        ).hex(),
    )
    assert ledger.appointments.record(signed, source_document=source).outcome == "verified"
    with TestClient(open_app()) as client:
        opened = mark(
            "open case through ordinary API",
            client.post(
                "/api/v1/control/runs/nl",
                headers={
                    **first,
                    "Content-Type": "application/json",
                    "Idempotency-Key": "l03-08-open-training-case",
                },
                content=launch_body,
            ),
        )
        job_path = f"/api/v1/control/jobs/{opened['job_id']}/support-status"
        pending_before = mark(
            "support reads pending case", client.get(job_path, headers=headers(support))
        )
        assert pending_before["job_id"] == opened["job_id"] and pending_before["state"] == "pending"
        mark(
            "unrelated viewer cannot take ownership",
            client.post(
                f"{_ORG}/ownership/transfer",
                headers={**headers(unrelated), "Content-Type": "application/json"},
                content=_canonical_body(handoff),
            ),
            403,
        )
        mark(
            "standby cannot select a different revision",
            client.post(
                f"{_ORG}/ownership/transfer",
                headers={**next_owner, "Content-Type": "application/json"},
                content=_canonical_body(stale_handoff),
            ),
            409,
        )
        release = Event()
        read_prepared = Event()
        release_read = Event()
        mark_fence = organization_onboarding.mark_source_use_delivery

        def pause_prepared_old_read(request: Request, **kwargs: Any) -> None:
            mark_fence(request, **kwargs)
            if (
                request.method == "GET"
                and request.url.path == trial_path
                and not read_prepared.is_set()
            ):
                read_prepared.set()
                assert release_read.wait(timeout=15)

        def delayed_feed() -> None:
            assert release.wait(timeout=10)
            enroll(initial, "owner-team", revision=2)

        observed_former_revision = ledger.require_active_subject(
            tenant, cell.cell_id, initial.effective_subject
        ).revision
        assert observed_former_revision == active_owner_revision
        with monkeypatch.context() as boundary, ThreadPoolExecutor(max_workers=2) as pool:
            boundary.setattr(
                organization_onboarding, "mark_source_use_delivery", pause_prepared_old_read
            )
            pending = pool.submit(delayed_feed)
            held_read = pool.submit(client.get, trial_path, headers=first)
            try:
                assert read_prepared.wait(timeout=15)
                transferred = mark(
                    "standby accepts handoff",
                    client.post(
                        f"{_ORG}/ownership/transfer",
                        headers={**next_owner, "Content-Type": "application/json"},
                        content=_canonical_body(handoff),
                    ),
                )
                assert transferred["ownership_revision"] == 2
                assert transferred["owner_subject"] == successor.effective_subject
                mark(
                    "successor uses emergency revocation before the late directory revision",
                    client.post(
                        f"{_ORG}/members/emergency-revoke",
                        headers={**next_owner, "Content-Type": "application/json"},
                        content=_canonical_body(revoke_former_owner),
                    ),
                    204,
                )
                mark(
                    "old token denied before delayed feed",
                    client.get(trial_path, headers=first),
                    403,
                )
            finally:
                release.set()
                release_read.set()
            pending.result(timeout=10)
            fenced = held_read.result(timeout=10)
            mark("prepared protected read denied during handoff", fenced, 403)
            assert snapshot["artifact_id"].encode() not in fenced.content
        mark("old token denied after delayed event", client.get(trial_path, headers=first), 403)
        pending_after = mark(
            "support reads same open case after handoff",
            client.get(job_path, headers=headers(support)),
        )
        assert {key: value for key, value in pending_before.items() if key != "meta"} == {
            key: value for key, value in pending_after.items() if key != "meta"
        }

    with TestClient(open_app()) as fresh:
        new_bearer = headers(successor, token_generation=2)
        assert new_bearer != next_owner
        current = mark(
            "fresh bearer and runtime ownership",
            fresh.get(f"{_ORG}/onboarding", headers=new_bearer),
        )
        assert current == transferred
        replay = mark("fresh runtime receipt readback", fresh.get(trial_path, headers=new_bearer))
        assert replay == receipt
        mark(
            "old user cannot recover with fresh bearer after restart",
            fresh.get(trial_path, headers=headers(initial, token_generation=2)),
            403,
        )
        support_state = ledger.require_active_subject(
            tenant, cell.cell_id, support.effective_subject
        )
        assert support_state.revision == support_revision
        mark(
            "operator emergency revoke",
            fresh.post(
                f"{_ORG}/members/emergency-revoke",
                headers={**next_owner, "Content-Type": "application/json"},
                content=_canonical_body(revoke_support),
            ),
            204,
        )
        mark(
            "revoked support loses case status", fresh.get(job_path, headers=headers(support)), 403
        )

    (tmp_path / "onboarding-witness.json").write_text(
        json.dumps(
            {
                "profile": "local_organization_training",
                "operator_subject": initial.effective_subject,
                "first_result_seconds_from_bootstrap": first_result_seconds,
                "timeline": timeline,
                "mandate_denominator": len(projected),
                "verified_mandates": verified_count,
                "mandates": list(projected.values()),
                "self_service_steps": [
                    "self-service activation",
                    "operator reads mandate dispositions",
                    "permitted catalog",
                    "permitted first result",
                ],
                "engineer_steps_in_self_service_path": 0,
                "preconfigured_external_inputs": [
                    "OIDC keys",
                    "directory feed",
                    "mandate forms",
                    "holder grant",
                ],
                "job_id": opened["job_id"],
                "first_result": snapshot,
                "fresh_trial": replay,
                "ownership_after": transferred,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
