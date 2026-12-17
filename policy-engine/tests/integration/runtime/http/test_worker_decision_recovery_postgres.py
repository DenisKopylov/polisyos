"""Join a PostgreSQL worker result to a signed human-decision recovery receipt."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, artifact_manifest_profile_sha256
from tests.unit.runtime.http import test_human_decision_service as gate_fixtures

_DSN = os.getenv("POLISYOS_TEST_C57_DISPOSABLE_PG_DSN")
pytest_plugins = ("tests._helpers.runtime_http",)
pytestmark = pytest.mark.skipif(not _DSN, reason="isolated PostgreSQL test DSN not supplied")


class _DropFirstDecisionBody:
    """Suppress only the successful body of the first decision POST."""

    def __init__(self, app: Any, path: str) -> None:
        self.app = app
        self.path = path
        self.dropped = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if (
            scope.get("type") != "http"
            or scope.get("method") != "POST"
            or scope.get("path") != self.path
            or self.dropped
        ):
            await self.app(scope, receive, send)
            return
        status = 0

        async def suppress(message: dict[str, Any]) -> None:
            nonlocal status
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 0))
                await send(message)
            elif message.get("type") == "http.response.body" and status == 201:
                self.dropped = True
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            else:
                await send(message)

        await self.app(scope, receive, suppress)


def test_postgres_worker_result_binds_signed_decision_recovery(
    postgres_control_runtime_api_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recover one signed receipt for the exact run/result produced by a PostgreSQL worker."""
    from polisyos.core.security import UserIdentityClaims
    from polisyos.runtime.http import dev_identity_middleware
    from polisyos.runtime.http.dependencies import get_human_decision_service
    from polisyos.runtime.http.security import PolicyOSRole, RuntimeSecurityConfig
    from polisyos.runtime.http.services.adapters.core_run import load_terminal_core_run_source
    from polisyos.runtime.http.step_up import StepUpAssertionVerification, StepUpClass
    from tests._helpers.runtime_http import submit_ordinary_nl_post

    runtime_api_env = postgres_control_runtime_api_env
    app = runtime_api_env["app"]
    control = app.state._control_service
    cas_root = runtime_api_env["cas_root"]
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = runtime_api_env["cell_a"]
    cas = FileSystemCAS(cas_root).for_tenant(tenant_id, cell_id=cell_id)
    store = control._control_store
    client = runtime_api_env["client"]
    produced = submit_ordinary_nl_post(runtime_api_env)
    queued = produced["launch"]
    job_id = produced["job_id"]
    completed = store.get_job(job_id)
    assert completed is not None and completed.state == "completed"
    assert completed.attempt == 1 and completed.run_id == queued["run_id"]
    core_run_id = str(produced["run_id"])
    assert produced["binding"].control_job_id == job_id
    worker_ref = ArtifactRef.model_validate(
        completed.progress["core_manifest_artifact_ref"], strict=True
    )
    worker_bytes = cas.get_bytes(worker_ref)
    assert str(worker_ref.artifact_id) == "sha256:" + hashlib.sha256(worker_bytes).hexdigest()
    assert worker_ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(
        cas.get_manifest(worker_ref)
    )
    terminal_source = load_terminal_core_run_source(
        store=cas, core_runs_root=produced["run"].run_dir.parent, run_id=core_run_id
    )
    assert terminal_source.manifest_ref == worker_ref
    assert terminal_source.manifest.control_job_id == job_id
    terminal_event = store.get_job_terminal_source_event_record(job_id)
    outbox_event = store.get_job_completed_outbox_event(job_id)
    assert terminal_event.payload["attempt"] == completed.attempt
    assert outbox_event is not None and outbox_event.payload["attempt"] == completed.attempt
    assert outbox_event.payload["progress"]["core_manifest_artifact_ref"] == worker_ref.model_dump(
        mode="json"
    )

    gate = gate_fixtures._signed_current_gate_fixture(
        tmp_path / "signed-gate",
        run_id=core_run_id,
        job_id=job_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        cas_root=cas_root,
        reservation_store=store,
        worker_artifact_ref=worker_ref,
    )
    app.dependency_overrides[get_human_decision_service] = lambda: gate.service
    identity = dev_identity_middleware.build_fixture_identity_claims
    step_up_assertion = "worker-decision-step-up"

    def authorized_identity() -> UserIdentityClaims:
        return identity().model_copy(
            update={
                "sub": "human-reviewer-1",
                "tenant_id": tenant_id,
                "cell_id": cell_id,
                "roles": frozenset({PolicyOSRole.ANALYST}),
            }
        )

    monkeypatch.setattr(
        dev_identity_middleware,
        "build_fixture_identity_claims",
        authorized_identity,
    )
    step_up_contexts: list[Any] = []
    now = int(time.time())

    class _BoundStepUpVerifier:
        def verify(self, encoded_assertion: str, context: Any) -> StepUpAssertionVerification:
            assert encoded_assertion == step_up_assertion
            assert context.subject == "human-reviewer-1"
            assert context.tenant_id == tenant_id
            assert context.method == "POST"
            assert context.route_path == "/api/v1/runs/{run_id}/human-decisions"
            assert context.permission == "runs.human_decisions.create"
            assert context.body_sha256 == body_digest
            assert context.step_up_class is StepUpClass.HUMAN_DECISION
            step_up_contexts.append(context)
            return StepUpAssertionVerification(
                context=context,
                assertion_id=encoded_assertion,
                issuer="https://step-up.test",
                audience="polisyos-runtime-step-up",
                issued_at=now - 1,
                expires_at=now + 120,
                assurance="fresh_mfa",
            )

    existing_security = app.state.runtime_security
    assert isinstance(existing_security, RuntimeSecurityConfig)
    configured_security = replace(
        existing_security,
        step_up_verifier=_BoundStepUpVerifier(),
        step_up_replay_store=store,
    )
    app.state.runtime_security = configured_security
    app.state.runtime_container.runtime_security = configured_security
    gate_params = {
        key: value
        for key, value in gate.adapter_input.model_dump(mode="json").items()
        if key not in {"tenant_id", "run_id", "exposure_session_ref"} and value is not None
    }
    signed_read = client.get(
        f"/api/v1/runs/{core_run_id}/human-decision-gate",
        params=gate_params,
        headers={"X-Tenant-ID": runtime_api_env["tenant_a"]},
    )
    assert signed_read.status_code == 200, signed_read.text
    assert signed_read.json()["run_id"] == core_run_id
    assert signed_read.json()["operational_authority"] is False
    assert len(step_up_contexts) == 0
    worker_artifact_id = str(worker_ref.artifact_id)
    request_provenance = gate.source_decision.human_decision_request.provenance_refs
    required_information = (
        gate.source_decision.human_decision_request.five_rights_binding.required_information_refs
    )
    assert worker_artifact_id in request_provenance
    assert worker_artifact_id in required_information

    resolved = gate.resolve()
    assert resolved.status == "available", resolved.reasons
    command = gate_fixtures._contracts().HumanDecisionCreateCommand(
        gate_input=gate.adapter_input,
        decision_action="approve",
        decision_mode="ordinary",
        accountability_statement="I reviewed the exact worker output.",
        dissent_statement="The source remains contestable.",
    )
    body = command.gate_input.model_dump(
        mode="json", exclude={"tenant_id", "run_id", "exposure_session_ref"}
    )
    body.update(command.model_dump(mode="json", exclude={"gate_input", "decision_action"}))
    body["action"] = command.decision_action
    request_body = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    body_digest = "sha256:" + hashlib.sha256(request_body).hexdigest()
    path = f"/api/v1/runs/{core_run_id}/human-decisions"
    exposure = command.gate_input.exposure_session_ref
    headers = {
        "Content-Type": "application/json",
        "X-PolicyOS-Human-Decision-Exposure": exposure,
        "X-PolicyOS-Step-Up": step_up_assertion,
    }
    lost_transport = _DropFirstDecisionBody(app, path)
    with TestClient(lost_transport, raise_server_exceptions=False) as retry_client:
        created = retry_client.post(path, content=request_body, headers=headers)
        assert created.status_code == 201, (created.text, gate.resolve().reasons)
        assert created.content == b"" and lost_transport.dropped
        reservation = store.get_human_decision_reservation(
            tenant_id=tenant_id, governed_action_key=gate.resolve().governed_action_key
        )
        assert reservation is not None and reservation.state == "committed"
        assert len(step_up_contexts) == 1
        before_records = gate_fixtures._human_decision_record_ids(cas)
        recovery_path = f"{path}/recovery"
        recovery_headers = {
            "Content-Type": "application/json",
            "X-PolicyOS-Human-Decision-Exposure": exposure,
            "X-Tenant-ID": tenant_id,
        }
        recovered = retry_client.post(recovery_path, content=request_body, headers=recovery_headers)
        assert recovered.status_code == 200, recovered.text
        receipt = recovered.json()
        assert receipt["status"] == "committed" and receipt["operational_authority"] is False
        recovered_ref = ArtifactRef.model_validate(receipt["record_ref"], strict=True)
        assert str(recovered_ref.artifact_id) == reservation.record_ref
        assert before_records == {reservation.record_ref}
        assert recovered_ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(
            cas.get_manifest(recovered_ref)
        )
        recovered_digest = "sha256:" + hashlib.sha256(cas.get_bytes(recovered_ref)).hexdigest()
        assert recovered_digest == reservation.record_ref
        assert receipt["reservation_id"] == reservation.reservation_id
        assert receipt["reservation_version"] == reservation.reservation_version == 1
        assert receipt["binding_sha256"] == reservation.binding_sha256
        assert receipt["record_digest"] == reservation.record_sha256
        assert receipt["durable_event_id"] == reservation.durable_event_id
        changed_body = request_body.replace(
            b"I reviewed the exact worker output.",
            b"I reviewed the exact worker output!",
            1,
        )
        assert changed_body != request_body
        assert sum(a != b for a, b in zip(request_body, changed_body, strict=True)) == 1
        changed = retry_client.post(
            recovery_path,
            content=changed_body,
            headers=recovery_headers,
        )
        assert changed.status_code == 200 and changed.json()["status"] == "not_established"
        assert reservation.record_ref not in changed.text
        assert reservation.durable_event_id not in changed.text
        final_reservation = store.get_human_decision_reservation(
            tenant_id=tenant_id, governed_action_key=resolved.governed_action_key
        )
        assert reservation == final_reservation
        decisive_events = gate.harness.event_log.list_events(
            event_id=reservation.durable_event_id, run_id=core_run_id
        )
        assert len(decisive_events) == 1
        assert len(step_up_contexts) == 1
        assert before_records == gate_fixtures._human_decision_record_ids(cas)
        changed_digest = "sha256:" + hashlib.sha256(changed_body).hexdigest()
        assert body_digest != changed_digest
    assert produced["run"].summary.control_job_id == job_id
    assert gate.adapter_input.run_id == core_run_id
