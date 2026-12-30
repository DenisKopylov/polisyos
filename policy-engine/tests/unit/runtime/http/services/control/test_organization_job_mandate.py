"""Prove worker launch mandates use the exact authenticated route resource."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.contracts import WorkflowRunRequest
from polisyos.core.security import PolicyOSRole, tenant_scope
from polisyos.core.security.cell import CellSpec, CellTier
from polisyos.runtime.http.execution_policy import RuntimePrincipal
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobExecutionAdmission,
    ControlJobExecutionAdmissionError,
)
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    OrganizationMandateAction,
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
from tests._helpers import runtime_http
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.organization_mandates import (
    collection_action,
    mandate_trust,
    with_delegation,
)
from tests.unit.runtime.http.test_runtime_api_authz import (
    _build_secure_client,
    _CaptureOPA,
    _claims,
    _fixture_bearer,
)

_ANALYST_GROUP = "groups/organization-launch-test-analysts"
_IDENTITY_ISSUER = "https://idp.example/realms/polisyos"
_IDENTITY_AUDIENCE = "polisyos-web"


def _admission_for(service: Any, job_id: str) -> ControlJobExecutionAdmission:
    job = service._control_store.get_job(job_id)
    assert job is not None
    scope, manifest_ref, _event = service._control_store._read_control_job_creation_envelope(job)
    pointer_state = (
        "missing_current"
        if job.capability_manifest_ref is None
        else "admission_current"
        if job.capability_manifest_ref == manifest_ref
        else "refreshed_current"
    )
    return ControlJobExecutionAdmission(
        job=job,
        scope=scope,
        admission_capability_manifest_ref=manifest_ref,
        attempt=job.attempt,
        manifest_pointer_state=pointer_state,
    )


@pytest.mark.parametrize(
    ("replacement", "expected_reason"),
    [
        ("cancelled", "organization_appointment_not_current"),
        ("pending_deny", "organization_appointment_review_required"),
        ("verified_deny", "organization_appointment_denied"),
    ],
)
def test_workflow_worker_rechecks_durable_exact_launch_resource(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
    expected_reason: str,
) -> None:
    """A route-bound workflow stays scoped through its durable worker admission."""
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    env = runtime_http.build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=False,
        app_kwargs={"repo_root": Path(pytestconfig.rootpath).resolve(strict=True)},
        monkeypatch=monkeypatch,
    )
    try:
        tenant_id = env["tenant_a"]
        subject = "organization-exact-launcher"
        token = _fixture_bearer("organization-exact-launch")
        opa = _CaptureOPA()
        cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
        claims = _claims(
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            jti="organization-exact-launch",
        ).model_copy(update={"sub": subject})
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Tenant-ID": tenant_id,
            "Content-Type": "application/json",
            "Idempotency-Key": "organization-exact-launch-first",
        }
        principal = OrganizationPrincipal.from_claims(claims)
        membership_key = Ed25519PrivateKey.generate()
        membership_source = OrganizationMembershipSource(
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            issuer=_IDENTITY_ISSUER,
            audience=_IDENTITY_AUDIENCE,
            verification_key=membership_key.public_key().public_bytes_raw().hex(),
            group_bindings=(
                MembershipGroupBinding(group_id=_ANALYST_GROUP, role=PolicyOSRole.ANALYST),
            ),
            max_event_age_seconds=300,
        )

        first_body = {
            "data_source": {"data_snapshot_ref": env["root_artifact_id"]},
            "params": {"launch_case": "first"},
        }
        second_body = {
            "data_source": {"data_snapshot_ref": env["root_artifact_id"]},
            "params": {"launch_case": "separate-allowed-case"},
        }

        def body_bytes(value: dict[str, object]) -> bytes:
            return json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")

        first_bytes = body_bytes(first_body)
        second_bytes = body_bytes(second_body)
        first_action = collection_action(
            permission=RuntimePermission.RUNS_LAUNCH,
            tenant_id=tenant_id,
            resource_kind="runtime.run_collection",
            body=first_bytes,
        )
        second_action = collection_action(
            permission=RuntimePermission.RUNS_LAUNCH,
            tenant_id=tenant_id,
            resource_kind="runtime.run_collection",
            body=second_bytes,
        )
        first_deny = first_action.model_copy(update={"effect": "deny"})
        pending_other = second_action.model_copy(
            update={"permission": RuntimePermission.RUNS_REISSUE, "effect": "deny"}
        )
        issuer_key = Ed25519PrivateKey.generate()
        verifier_key = Ed25519PrivateKey.generate()
        trust = mandate_trust(
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            institutional_issuer="signed-workflow-office",
            issuer_key=issuer_key.public_key().public_bytes_raw().hex(),
            independent_verifier="independent-workflow-reviewer",
            verifier_key=verifier_key.public_key().public_bytes_raw().hex(),
            actions=(first_action, first_deny, second_action, pending_other),
        )
        directory = OrganizationAuthorityLedger(
            tmp_path / "organization.sqlite3",
            membership_sources=(membership_source,),
            mandate_trust=(trust,),
        )
        event = OrganizationMembershipEvent(
            principal=principal,
            revision=1,
            state="active",
            group_ids=frozenset({_ANALYST_GROUP}),
            event_at=datetime.now(UTC),
        )
        directory.apply_membership(
            SignedOrganizationMembership(
                event=event,
                signature=membership_key.sign(event.signature_payload()).hex(),
            )
        )

        def record_appointment(
            appointment_id: str,
            action: OrganizationMandateAction,
            *,
            revision: int = 1,
            cancelled: bool = False,
            verified: bool = True,
        ) -> None:
            now = datetime.now(UTC)
            source = (
                f"Training order {appointment_id} revision {revision}.\n"
                f"Exact launch request {action.resource_id}."
            )
            order = OrganizationAppointment(
                schema_version="polisyos.organization.appointment.v2",
                appointment_id=appointment_id,
                revision=revision,
                institutional_issuer=trust.institutional_issuer,
                principal=principal,
                source_id=f"source:{appointment_id}:{revision}",
                source_document_sha256=hashlib.sha256(source.encode()).hexdigest(),
                first_line=2,
                last_line=2,
                selected_fragment=source.splitlines()[1],
                actions=(action,),
                issued_at=now - timedelta(minutes=2),
                effective_at=now - timedelta(minutes=1),
                expires_at=now + timedelta(hours=1),
                cancelled=cancelled,
            )
            if verified:
                order = with_delegation(directory, trust, issuer_key, verifier_key, order)
            signed = SignedOrganizationAppointment(
                appointment=order,
                issuer_signature=issuer_key.sign(order.signature_payload()).hex(),
                verification_signature=verifier_key.sign(
                    order.verification_payload(trust.independent_verifier)
                ).hex()
                if verified
                else None,
            )
            record = directory.appointments.record(signed, source_document=source)
            assert record.outcome == ("verified" if verified else "review_required")

        record_appointment("launch-first", first_action)
        record_appointment("launch-second", second_action)
        record_appointment("review-unrelated", pending_other, verified=False)
        client, cell, _ = _build_secure_client(
            env,
            opa_client=opa,
            claims_by_token={token: claims},
            organization_authority=directory,
            cell_spec=cell,
            repo_root=Path(pytestconfig.rootpath).resolve(strict=True),
            catalog_source_selection=(
                env["app"].state.runtime_container.config.catalog_source_selection
            ),
        )

        with client:
            service = client.app.state._control_service
            stop_embedded_control_worker(service)
            assert service._organization_authority is directory

            first = client.post("/api/v1/control/runs", headers=headers, content=first_bytes)
            assert first.status_code == 200, first.text
            first_job = first.json()["job_id"]
            first_event = service._control_store.get_job_created_event_payload(first_job)
            first_creator = first_event["creator_evidence"]
            assert first_creator["membership_revision"] == first_creator["directory_revision"] == 1
            assert first_creator["appointments"] == [["signed-workflow-office", "launch-first", 1]]
            first_receipt = first_event.get("workflow_launch_authorization_receipt")
            assert isinstance(first_receipt, dict)
            assert first_receipt["resource_kind"] == first_action.resource_kind
            assert first_receipt["resource_id"] == first_action.resource_id
            assert first_receipt["payload_ref"] == first_event["payload_ref"]
            service._verify_organization_job_actor(_admission_for(service, first_job))

            first_replay = client.post("/api/v1/control/runs", headers=headers, content=first_bytes)
            assert first_replay.status_code == 200, first_replay.text
            assert first_replay.headers.get("X-Idempotent-Replay") == "true"
            assert first_replay.json() == first.json()
            assert first_replay.json()["job_id"] == first_job

            conflicting_replay = client.post(
                "/api/v1/control/runs", headers=headers, content=second_bytes
            )
            assert conflicting_replay.status_code == 409, conflicting_replay.text
            assert conflicting_replay.json()["code"] == "idempotency_key_reused"

            second_headers = {
                **headers,
                "Idempotency-Key": "organization-exact-launch-second",
            }
            second = client.post(
                "/api/v1/control/runs", headers=second_headers, content=second_bytes
            )
            assert second.status_code == 200, second.text
            second_job = second.json()["job_id"]
            second_event = service._control_store.get_job_created_event_payload(second_job)
            second_receipt = second_event.get("workflow_launch_authorization_receipt")
            assert isinstance(second_receipt, dict)
            assert second_receipt["resource_id"] == second_action.resource_id
            service._verify_organization_job_actor(_admission_for(service, second_job))

            changed_body = body_bytes(
                {
                    **first_body,
                    "params": {"launch_case": "changed-after-signing"},
                }
            )
            changed_headers = {
                **headers,
                "Idempotency-Key": "organization-exact-launch-changed",
            }
            changed = client.post(
                "/api/v1/control/runs", headers=changed_headers, content=changed_body
            )
            assert changed.status_code == 403, changed.text
            assert changed.json()["code"] == "organization_appointment_not_current"

            # Commit an actual withdrawal in the interval between the original
            # worker admission and the first input read. Neither step is mocked.
            admitted = service._process_control_job_admitted
            reads = []
            transitions = []
            load_payload = service._load_payload_ref

            def withdraw_then_continue(**kwargs: Any) -> None:
                assert kwargs["job"].job_id == first_job
                record_appointment(
                    "launch-first",
                    first_action if replacement == "cancelled" else first_deny,
                    revision=2,
                    cancelled=replacement == "cancelled",
                    verified=replacement != "pending_deny",
                )
                transitions.append(first_job)
                admitted(**kwargs)

            def observe_read(*args: Any, **kwargs: Any) -> Any:
                if kwargs.get("kind") == "runtime.control_job_payload.workflow_run":
                    reads.append(args[0])
                return load_payload(*args, **kwargs)

            with monkeypatch.context() as during_dispatch:
                during_dispatch.setattr(
                    service, "_process_control_job_admitted", withdraw_then_continue
                )
                during_dispatch.setattr(service, "_load_payload_ref", observe_read)
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=first_job,
                )
            assert transitions == [first_job]
            assert not reads
            stopped = service._control_store.get_job(first_job)
            assert stopped is not None and stopped.state == "failed"
            assert stopped.progress["state"] == "failed"
            assert stopped.progress["phase"] == "job_admission"
            assert stopped.progress["failure_code"] == expected_reason
            assert stopped.error_message == stopped.progress["failure_code"]
            revoked = directory.appointments.decide(
                tenant_id,
                cell.cell_id,
                principal.effective_subject,
                RuntimePermission.RUNS_LAUNCH,
                resource_kind=first_action.resource_kind,
                resource_id=first_action.resource_id,
            )
            still_allowed = directory.appointments.decide(
                tenant_id,
                cell.cell_id,
                principal.effective_subject,
                RuntimePermission.RUNS_LAUNCH,
                resource_kind=second_action.resource_kind,
                resource_id=second_action.resource_id,
            )
            assert revoked is not None and revoked.status == (
                "review_required" if replacement == "pending_deny" else "denied"
            )
            assert revoked.reason == expected_reason
            assert still_allowed is not None and still_allowed.status == "allowed"
            with pytest.raises(ControlJobExecutionAdmissionError) as denied:
                service._verify_organization_job_actor(_admission_for(service, first_job))
            assert denied.value.code == expected_reason
            service._verify_organization_job_actor(_admission_for(service, second_job))

            replay_after_revocation = client.post(
                "/api/v1/control/runs", headers=headers, content=first_bytes
            )
            assert replay_after_revocation.status_code == 403, replay_after_revocation.text
            assert replay_after_revocation.json()["code"] == expected_reason

            with (
                tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id),
                pytest.raises(ControlJobExecutionAdmissionError) as missing,
            ):
                service.launch_workflow_run(
                    WorkflowRunRequest.model_validate(first_body),
                    principal=RuntimePrincipal(
                        subject=principal.effective_subject,
                        tenant_id=tenant_id,
                        cell_id=cell.cell_id,
                        roles=frozenset({"analyst"}),
                        authenticated=True,
                    ),
                )
            assert missing.value.code == "organization_job_launch_resource_not_established"
    finally:
        runtime_http.close_runtime_api_env(env)
