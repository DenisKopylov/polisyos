"""Prove issuer-qualified live identity and exact mandates through native consumers."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import perf_counter
from typing import TYPE_CHECKING
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from polisyos.core.artifacts import FileSystemCAS
from polisyos.core.run.context import RunContext
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    PolicyOSRole,
    TenantSpec,
    tenant_scope,
)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.deployment_security import (
    DeploymentIdentityProvider,
    IdentityVerifierConfig,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.control_worker import ControlWorker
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
from tests._helpers.runtime_http import _finalize_fixture_run
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_AUDIENCE = "polisyos-web"
_GROUP = "groups/immutable-local-analysts"


@contextmanager
def _loopback_jwks(keys: tuple[Ed25519PrivateKey, ...]) -> Iterator[tuple[str, ...]]:
    key_documents = {
        f"/issuer-{i}/jwks": json.dumps(
            {
                "keys": [
                    {
                        **jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key(), as_dict=True),
                        "kid": f"local-oidc-{i}",
                    }
                ]
            }
        ).encode()
        for i, key in enumerate(keys)
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            content = key_documents.get(self.path)
            self.send_response(200 if content is not None else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if content is not None:
                self.wfile.write(content)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield tuple(f"http://127.0.0.1:{server.server_port}/issuer-{i}" for i in range(len(keys)))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _token(
    who: OrganizationPrincipal, key: Ed25519PrivateKey, key_index: int, *, now: datetime
) -> dict[str, str]:
    token = jwt.encode(
        {
            "iss": who.issuer,
            "aud": who.audience,
            "sub": who.subject,
            "tenant_id": who.tenant_id,
            "cell_id": who.cell_id,
            "iat": now - timedelta(seconds=1),
            "exp": now + timedelta(hours=1),
            "jti": uuid4().hex,
            "amr": ["mfa"],
        },
        key,
        algorithm="EdDSA",
        headers={"kid": f"local-oidc-{key_index}"},
    )
    return {"Authorization": f"Bearer {token}"}


def _member(
    who: OrganizationPrincipal,
    key: Ed25519PrivateKey,
    *,
    revision: int,
    state: str = "active",
    groups: frozenset[str] = frozenset({_GROUP}),
) -> SignedOrganizationMembership:
    event = OrganizationMembershipEvent.model_validate(
        {
            "principal": who,
            "revision": revision,
            "state": state,
            "group_ids": groups,
            "event_at": datetime.now(UTC),
        }
    )
    return SignedOrganizationMembership(
        event=event, signature=key.sign(event.signature_payload()).hex()
    )


def _public_key(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes_raw().hex()


def test_live_oidc_membership_and_mandates_use_native_http_and_worker(
    runtime_api_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    tenant_id = runtime_api_env["tenant_a"]
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=5)
    registry = CellRegistry()
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant_id, name="org-test", region=cell.region), cell.cell_id
    )
    oidc_keys = (Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate())
    feeds = (Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate())
    signer = Ed25519PrivateKey.generate()
    verifier = Ed25519PrivateKey.generate()
    now = datetime.now(UTC)
    launch = RuntimePermission.RUNS_LAUNCH
    review = RuntimePermission.RUNS_REVIEW
    reissue = RuntimePermission.RUNS_REISSUE
    edit = RuntimePermission.SCENARIOS_CREATE
    render = RuntimePermission.ARTIFACTS_RENDER
    trust = OrganizationMandateTrust(
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
        institutional_issuer="training-governance-office",
        issuer_key=_public_key(signer),
        independent_verifier="independent-training-clerk",
        verifier_key=_public_key(verifier),
        competent_actions=frozenset({launch, review, reissue, edit, render}),
    )
    with _loopback_jwks(oidc_keys) as issuers:
        first, second = (
            OrganizationPrincipal(
                issuer=issuer,
                audience=_AUDIENCE,
                subject="same-external-sub",
                tenant_id=tenant_id,
                cell_id=cell.cell_id,
            )
            for issuer in issuers
        )
        sources = tuple(
            OrganizationMembershipSource(
                tenant_id=tenant_id,
                cell_id=cell.cell_id,
                issuer=who.issuer,
                audience=_AUDIENCE,
                verification_key=_public_key(key),
                group_bindings=(
                    MembershipGroupBinding(group_id=_GROUP, role=PolicyOSRole.ANALYST),
                    MembershipGroupBinding(
                        group_id="groups/immutable-viewers", role=PolicyOSRole.VIEWER
                    ),
                ),
            )
            for who, key in zip((first, second), feeds, strict=True)
        )
        ledger_path = tmp_path / "organizations.sqlite3"
        directory = OrganizationAuthorityLedger(
            ledger_path, membership_sources=sources, mandate_trust=(trust,)
        )
        original = _member(first, feeds[0], revision=1)
        assert directory.apply_membership(original).roles == frozenset({PolicyOSRole.ANALYST})
        directory.apply_membership(_member(second, feeds[1], revision=1))
        owner = first.model_copy(update={"subject": "independent-org-administrator"})
        directory.create_organization(owner)
        with pytest.raises(OrganizationAuthorityDenied, match="signature_invalid"):
            directory.apply_membership(_member(first, feeds[1], revision=2))

        def appointment(
            who: OrganizationPrincipal,
            name: str,
            actions: dict[RuntimePermission, str],
            *,
            verified: bool = True,
            revision: int = 1,
            future: bool = False,
            cancelled: bool = False,
        ) -> tuple[SignedOrganizationAppointment, str]:
            document = (
                f"Training resolution {name}\nExternal actor {who.subject} in {who.tenant_id}.\n"
            )
            order = OrganizationAppointment(
                appointment_id=name,
                revision=revision,
                institutional_issuer=trust.institutional_issuer,
                principal=who,
                source_document_sha256=hashlib.sha256(document.encode()).hexdigest(),
                first_line=2,
                last_line=2,
                selected_fragment=document.splitlines()[1],
                delegation_ref="training-delegation-doc-v1" if verified else None,
                actions=tuple(
                    OrganizationMandateAction.model_validate(
                        {"permission": permission, "effect": effect}
                    )
                    for permission, effect in actions.items()
                ),
                issued_at=now - timedelta(minutes=2),
                effective_at=now + timedelta(minutes=4) if future else now - timedelta(minutes=1),
                expires_at=now + timedelta(hours=1),
                cancelled=cancelled,
            )
            proof = (
                verifier.sign(order.verification_payload(trust.independent_verifier)).hex()
                if verified
                else None
            )
            return SignedOrganizationAppointment(
                appointment=order,
                issuer_signature=signer.sign(order.signature_payload()).hex(),
                verification_signature=proof,
            ), document

        approved, source = appointment(
            first,
            "appointment-a",
            {launch: "allow", review: "allow", reissue: "allow", edit: "allow"},
        )
        assert directory.appointments.record(approved, source_document=source).outcome == "verified"
        with pytest.raises(OrganizationAuthorityDenied, match="source_mismatch"):
            directory.appointments.record(approved, source_document=source + "changed")
        alternate, source = appointment(first, "appointment-b", {review: "allow", reissue: "deny"})
        directory.appointments.record(alternate, source_document=source)
        pending, source = appointment(second, "appointment-c", {launch: "allow"}, verified=False)
        with pytest.raises(OrganizationAuthorityDenied, match="issuer_untrusted"):
            directory.appointments.record(
                pending.model_copy(update={"issuer_signature": "0" * 128}),
                source_document=source,
            )
        assert (
            directory.appointments.record(pending, source_document=source).outcome
            == "review_required"
        )
        approved_review, source = appointment(second, "appointment-d", {review: "allow"})
        directory.appointments.record(approved_review, source_document=source)
        future, source = appointment(
            first, "appointment-a", {launch: "deny"}, revision=2, future=True
        )
        directory.appointments.record(future, source_document=source)

        verifier_configs = tuple(
            IdentityVerifierConfig.model_validate(
                {
                    "issuer": issuer,
                    "audience": _AUDIENCE,
                    "algorithms": ["EdDSA"],
                    "jwks_uri": issuer + "/jwks",
                    "allowed_key_ids": [f"local-oidc-{i}"],
                    "provenance": {
                        "source": "training-local-oidc",
                        "reference": f"training-local-oidc-{i}",
                    },
                }
            )
            for i, issuer in enumerate(issuers)
        )
        saved = runtime_api_env["app"].state.runtime_container.config
        baseline_run_id = "R_organization_mandate_baseline"
        store = FileSystemCAS(
            runtime_api_env["cas_root"], tenant_id=tenant_id, cell_id=cell.cell_id
        )
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id):
            baseline = RunContext.start(
                store=store,
                registry_bundle=runtime_api_env["registry_bundle_ref"],
                run_id=baseline_run_id,
                tenant_id=tenant_id,
                cell_id=cell.cell_id,
            )
            baseline_ref = _finalize_fixture_run(
                baseline, tenant_id=tenant_id, cell_id=cell.cell_id, status="completed"
            )
        fixture_run = runtime_api_env["core_run_id"]
        quantity = next(
            item
            for item in runtime_api_env["client"]
            .get(f"/api/v1/runs/{fixture_run}/quantities")
            .json()["quantities"]
            if item["metric_id"] == "policy_cost"
        )

        def runtime(current: OrganizationAuthorityLedger):
            return create_runtime_api_app(
                cas_root=runtime_api_env["cas_root"],
                core_runs_root=runtime_api_env["cas_root"] / "runs",
                enable_security_middlewares=True,
                identity_provider=DeploymentIdentityProvider(
                    verifier_configs[0], additional=verifier_configs[1:]
                ),
                cell_registry=registry,
                opa_client=_LocalPolicy(),
                repo_root=saved.repo_root,
                catalog_source_selection=saved.catalog_source_selection,
                organization_authority=current,
            )

        headers_a, headers_b = (
            _token(who, key, i, now=now)
            for i, (who, key) in enumerate(zip((first, second), oidc_keys, strict=True))
        )
        with TestClient(runtime(directory)) as client:
            a = client.get("/api/v1/auth/me", headers=headers_a)
            b = client.get("/api/v1/auth/me", headers=headers_b)
            assert a.status_code == b.status_code == 200, (a.text, b.text)
            assert (
                a.json()["user_id"]
                == first.effective_subject
                != second.effective_subject
                == b.json()["user_id"]
            )
            assert a.json()["organization_authority"]["action_status"] == {
                launch.value: "organization_appointment_verified",
                review.value: "organization_appointment_verified",
                reissue.value: "organization_appointment_conflict",
                edit.value: "organization_appointment_verified",
                render.value: "organization_appointment_not_current",
            }
            assert (
                b.json()["organization_authority"]["action_status"][launch.value]
                == "organization_appointment_review_required"
            )
            assert (
                a.json()["organization_authority"]["appointments"][0]["document_sha256"]
                == approved.appointment.source_document_sha256
            )
            admin = client.get("/api/v1/auth/me", headers=_token(owner, oidc_keys[0], 0, now=now))
            assert admin.status_code == 200, admin.text
            assert any(
                row["appointment_id"] == pending.appointment.appointment_id
                and row["status"] == "review_required"
                for row in admin.json()["organization_authority"]["appointments"]
            )
            forged = client.get("/api/v1/auth/me", headers=_token(second, oidc_keys[0], 1, now=now))
            assert forged.status_code == 401, forged.text
            reissue_denied = client.post(
                f"/api/v1/control/runs/{baseline_run_id}/reissue",
                headers=headers_a,
            )
            assert reissue_denied.status_code == 403, reissue_denied.text
            assert reissue_denied.json()["code"] == "organization_appointment_conflict"
            outward_denied = client.post(
                f"/api/v1/artifacts/{baseline_ref.artifact_id}/render",
                headers=headers_a,
                json={},
            )
            assert outward_denied.status_code == 403, outward_denied.text
            assert outward_denied.json()["code"] == "organization_appointment_not_current"
            edited = client.post(
                f"/api/v1/runs/{baseline_run_id}/scenarios",
                headers=headers_a,
                json={
                    "id": "scn_organization_appointment_draft",
                    "policy_question": "What changes when the policy cost is capped?",
                    "author": first.effective_subject,
                    "interventions": [
                        {
                            "field": "policy_cost",
                            "operator": "set",
                            "value": quantity,
                            "baseline_value": quantity,
                            "constraint_ids": [],
                        }
                    ],
                    "assumptions": [
                        {
                            "id": "asm_organization_owner_fixture",
                            "label": "Unchanged contribution terms",
                            "status": "operator_assumption",
                            "lineage": {
                                "id": "scenario:organization:assumption",
                                "status": "pending",
                                "freshness": "current",
                                "summary": {"source": "synthetic-local-scope"},
                            },
                        }
                    ],
                },
            )
            assert edited.status_code == 200 and edited.json()["scenario"]["status"] == "draft", (
                edited.text
            )
            payload = {
                "request": "Compare two local household cash support proposals.",
                "llm_model": "simulated-qwen",
                "max_iterations": 1,
            }
            blocked = client.post(
                "/api/v1/control/runs/nl",
                headers={**headers_b, "Idempotency-Key": uuid4().hex},
                json=payload,
            )
            assert (
                blocked.status_code == 403
                and blocked.json()["code"] == "organization_appointment_review_required"
            ), blocked.text
            admitted = client.post(
                "/api/v1/control/runs/nl",
                headers={**headers_a, "Idempotency-Key": uuid4().hex},
                json=payload,
            )
            assert admitted.status_code == 200, admitted.text
            job_id = admitted.json()["job_id"]
            changed = directory.apply_membership(
                _member(first, feeds[0], revision=2, groups=frozenset({"groups/immutable-viewers"}))
            )
            assert directory.apply_membership(original) == changed
            live = client.get("/api/v1/auth/me", headers=headers_a)
            assert live.status_code == 200 and live.json()["roles"] == ["viewer"], live.text
            path = "/api/v1/review/live?channel=review.presence&review_id=training-case"
            with client.websocket_connect(path, headers=headers_a) as old_socket:
                assert old_socket.receive_json()["review_id"] == "training-case"
                revoked_started = perf_counter()
                removed = directory.apply_membership(
                    _member(first, feeds[0], revision=3, state="removed", groups=frozenset())
                )
                assert directory.apply_membership(original) == removed
                stopped = client.get("/api/v1/auth/me", headers=headers_a)
                seconds_to_denial = perf_counter() - revoked_started
                assert (
                    stopped.status_code == 403
                    and stopped.json()["code"] == "organization_membership_inactive"
                ), stopped.text
                assert seconds_to_denial < 5
                assert client.get("/api/v1/auth/me", headers=headers_b).status_code == 200
                with client.websocket_connect(path, headers=headers_b) as current_socket:
                    assert current_socket.receive_json()["review_id"] == "training-case"
                    with pytest.raises(WebSocketDisconnect) as closed:
                        old_socket.receive_json()
                    assert closed.value.code == 4403
                    seconds_to_socket_close = perf_counter() - revoked_started

        reopened = OrganizationAuthorityLedger(
            ledger_path, membership_sources=sources, mandate_trust=(trust,)
        )
        fresh = runtime(reopened)
        with TestClient(fresh):
            service = fresh.state._control_service
            worker = ControlWorker(
                store=service._control_store,
                handler=service._process_control_job,
                worker_id="organization-identity-review",
            )
            try:
                assert worker.dispatch_once()
            finally:
                assert worker.stop()
            record = service._control_store.get_job(job_id)
            assert (
                record.state == "failed"
                and record.progress["failure_code"] == "organization_membership_inactive"
            ), record
            event = service._control_store.get_job_created_event_payload(job_id)
            assert event["execution_scope"]["actor_subject"] == first.effective_subject

        rotated = OrganizationAuthorityLedger(ledger_path, membership_sources=sources)
        assert launch in rotated.appointments.governed_actions(tenant_id, cell.cell_id)
        old_claim = rotated.appointments.decide(
            tenant_id, cell.cell_id, first.effective_subject, launch
        )
        assert old_claim is not None and old_claim.status == "review_required"
        (tmp_path / "organization-authority-witness.json").write_text(
            json.dumps(
                {
                    "issuer_qualified_subjects": [
                        first.effective_subject,
                        second.effective_subject,
                    ],
                    "same_tenant": tenant_id,
                    "cell_id": cell.cell_id,
                    "group_revision": changed.source_revision,
                    "revoked_revision": removed.source_revision,
                    "api_revocation_seconds": seconds_to_denial,
                    "websocket_revocation_seconds": seconds_to_socket_close,
                    "websocket_close_code": closed.value.code,
                    "editorial_draft": edited.json()["scenario"]["id"],
                    "outward_render_denial": outward_denied.json()["code"],
                    "reissue_denial": reissue_denied.json()["code"],
                    "job_state": record.state,
                    "worker_revocation_reason": record.progress["failure_code"],
                    "appointment_decisions": a.json()["organization_authority"]["action_status"],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
