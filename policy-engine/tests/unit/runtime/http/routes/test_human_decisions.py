from __future__ import annotations

from typing import Any

import pytest


class _CaptureAudit:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def append(self, entry: dict[str, Any]) -> None:
        self.entries.append(entry)


def test_producer_missing_gate_response_keeps_run_tenant_and_actor_in_access_audit(
    runtime_api_env,
) -> None:
    app = runtime_api_env["app"]
    container = app.state.runtime_container
    audit = _CaptureAudit()
    app.state.runtime_access_audit = audit
    container.runtime_access_audit = audit
    run_id = str(runtime_api_env["core_run_id"])
    tenant_id = str(runtime_api_env["tenant_a"])

    response = runtime_api_env["client"].get(
        f"/api/v1/runs/{run_id}/human-decision-gate",
        params={"source_kind": "production_approval"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "producer_missing"
    assert payload["operational_authority"] is False
    assert payload["verifier_epoch"] == "producer-missing"
    assert payload["tenant_id"] == tenant_id
    assert payload["run_id"] == run_id

    data_access_events = [
        event
        for event in audit.entries
        if event.get("operation") == "READ runtime.run.human_decision_gate"
    ]
    assert len(data_access_events) == 1
    event = data_access_events[0]
    assert event["outcome"] == "human_decision_gate_producer_missing"
    assert event["tenant_id"] == tenant_id
    assert event["actor"] == "fixture-analyst"
    assert event["endpoint"] == f"/api/v1/runs/{run_id}/human-decision-gate"
    assert event["resource_id"] == run_id


@pytest.mark.parametrize("drop_response", [False, True], ids=["ordinary", "lost-response"])
def test_http_create_response_loss_recovers_pending_and_committed_record(
    tmp_path, monkeypatch, *, drop_response: bool
) -> None:
    """Read back one decision with and without response loss through the same routes."""
    import hashlib
    import json
    import time
    from collections.abc import Callable
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Event

    from fastapi.testclient import TestClient

    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.security import UserIdentityClaims
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http import dev_identity_middleware
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.dependencies import get_human_decision_service
    from polisyos.runtime.http.security import PolicyOSRole, RuntimeSecurityConfig
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.http.step_up import StepUpAssertionVerification, StepUpClass
    from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
    from tests.unit.runtime.http import test_human_decision_service as cases

    fixture = cases._signed_current_gate_fixture(tmp_path)
    tenant_id = fixture.adapter_input.tenant_id
    cell_id = fixture.write_context.cell_id
    run_id = fixture.adapter_input.run_id
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry = build_default_registry_bundle(fixture.store, return_selected_profile=True)
        run = RunContext.start(
            store=fixture.store,
            registry_bundle=registry.bundle_ref,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        run.finalize(status="completed")
    cas = tmp_path / "cas"
    catalog_source_selection = build_isolated_candidate_catalog(tmp_path)
    app = create_runtime_api_app(
        cas_root=cas,
        core_runs_root=cas / "runs",
        allow_fixture_identity=True,
        catalog_source_selection=catalog_source_selection,
    )
    command = cases._contracts().HumanDecisionCreateCommand(
        gate_input=fixture.adapter_input,
        decision_action="approve",
        decision_mode="ordinary",
        accountability_statement="I accept this exact action.",
        dissent_statement="Disconfirming evidence remains retained.",
    )
    body = command.gate_input.model_dump(
        mode="json", exclude={"tenant_id", "run_id", "exposure_session_ref"}
    )
    body.update(command.model_dump(mode="json", exclude={"gate_input", "decision_action"}))
    body["action"] = command.decision_action
    request_body = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body_digest = "sha256:" + hashlib.sha256(request_body).hexdigest()
    exposure_header = command.gate_input.exposure_session_ref
    create_url = f"/api/v1/runs/{run_id}/human-decisions"
    recovery_url = f"{create_url}/recovery"
    step_up_assertion = "test-human-decision-step-up-once"
    create_headers = {
        "Content-Type": "application/json",
        "X-PolicyOS-Human-Decision-Exposure": exposure_header,
        "X-PolicyOS-Step-Up": step_up_assertion,
    }
    recovery_headers = {
        "Content-Type": "application/json",
        "X-PolicyOS-Human-Decision-Exposure": exposure_header,
    }

    identity = dev_identity_middleware.build_fixture_identity_claims

    def authorized_identity(
        *,
        subject: str = "human-reviewer-1",
        tenant: str = tenant_id,
        role: PolicyOSRole = PolicyOSRole.ANALYST,
    ) -> UserIdentityClaims:
        return identity().model_copy(
            update={
                "sub": subject,
                "tenant_id": tenant,
                "cell_id": cell_id,
                "roles": frozenset({role}),
            }
        )

    monkeypatch.setattr(
        dev_identity_middleware,
        "build_fixture_identity_claims",
        authorized_identity,
    )
    monkeypatch.setitem(
        app.dependency_overrides, get_human_decision_service, lambda: fixture.service
    )
    step_up_contexts: list[Any] = []
    expected_route = "/api/v1/runs/{run_id}/human-decisions"
    now = int(time.time())

    class _BoundStepUpVerifier:
        def verify(self, encoded_assertion: str, context: Any) -> StepUpAssertionVerification:
            assert encoded_assertion == step_up_assertion
            assert context.subject == "human-reviewer-1"
            assert context.tenant_id == tenant_id
            assert context.method == "POST"
            assert context.route_path == expected_route
            assert context.permission == "runs.human_decisions.create"
            assert context.resource_kind == "runtime.run.human_decision.ownership_verified"
            assert context.binding_authority == "ownership_verified"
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
        step_up_replay_store=ControlPlaneStore(
            backend="sqlite",
            sqlite_path=tmp_path / "human-decision-step-up.sqlite3",
        ),
    )
    app.state.runtime_security = configured_security
    app.state.runtime_container.runtime_security = configured_security

    original_create = fixture.service.create_record
    create_receipts: list[Any] = []

    def create_with_actual_service(*args: Any, **kwargs: Any) -> Any:
        receipt = original_create(*args, **kwargs)
        create_receipts.append(receipt)
        return receipt

    monkeypatch.setattr(fixture.service, "create_record", create_with_actual_service)
    sink = fixture.service.authority_sink
    paused, release = Event(), Event()
    original_custody = type(sink).run_custody_operation

    def pause_after_reservation(owner: object, operation: Callable[[], Any]) -> Any:
        if owner is sink:
            paused.set()
            assert release.wait(20)
        return original_custody(owner, operation)

    if drop_response:
        monkeypatch.setattr(type(sink), "run_custody_operation", pause_after_reservation)

    class _DropFirstCreateBody:
        """Drop a successful create response body after its handler has committed."""

        def __init__(self, wrapped_app: Any) -> None:
            self._app = wrapped_app
            self.dropped = Event()

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            if (
                scope.get("type") != "http"
                or scope.get("method") != "POST"
                or scope.get("path") != create_url
                or self.dropped.is_set()
            ):
                await self._app(scope, receive, send)
                return
            status_code: int | None = None

            async def drop_body(message: dict[str, Any]) -> None:
                nonlocal status_code
                if message.get("type") == "http.response.start":
                    status_code = message.get("status")
                    await send(message)
                elif message.get("type") == "http.response.body" and status_code == 201:
                    self.dropped.set()
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                else:
                    await send(message)

            await self._app(scope, receive, drop_body)

    response_loss = _DropFirstCreateBody(app)
    with TestClient(
        response_loss if drop_response else app, raise_server_exceptions=False
    ) as client:
        # Recovery accepts the same strict request body without consuming the
        # create step-up assertion. The exact body succeeds below.
        forged = client.post(
            recovery_url,
            content=json.dumps({**body, "operational_authority": True}).encode(),
            headers=recovery_headers,
        )
        assert forged.status_code == 422, forged.text
        assert not create_receipts
        assert not cases._human_decision_record_ids(fixture.store)
        if drop_response:
            with ThreadPoolExecutor(max_workers=1) as executor:
                create_request = executor.submit(
                    client.post,
                    create_url,
                    content=request_body,
                    headers=create_headers,
                )
                try:
                    assert paused.wait(10), "create POST did not reach its reservation"
                    pending = client.post(
                        recovery_url,
                        content=request_body,
                        headers=recovery_headers,
                    )
                    assert pending.status_code == 200, pending.text
                    pending_payload_before_restart = pending.json()
                    assert pending_payload_before_restart["status"] == "pending"
                    assert pending_payload_before_restart["reservation_version"] == 1
                    assert pending_payload_before_restart["operational_authority"] is False
                    assert not cases._human_decision_record_ids(fixture.store)
                finally:
                    release.set()
                creation = create_request.result(timeout=30)

            assert creation.status_code == 201, creation.text
            assert creation.content == b""
            assert response_loss.dropped.is_set()
        else:
            creation = client.post(create_url, content=request_body, headers=create_headers)
            assert creation.status_code == 201, creation.text
            assert not paused.is_set() and not response_loss.dropped.is_set()
        assert len(step_up_contexts) == 1
        assert len(create_receipts) == 1
        receipt = create_receipts[0]
        if not drop_response:
            created = creation.json()
            creation_ids = {
                key: created[key]
                for key in (
                    "run_id",
                    "record_ref",
                    "record_digest",
                    "durable_event_id",
                    "reservation_id",
                    "reservation_version",
                )
            }
            assert creation_ids == {
                "run_id": run_id,
                "record_ref": receipt.record_ref,
                "record_digest": receipt.record_digest,
                "durable_event_id": receipt.durable_event_id,
                "reservation_id": receipt.reservation_id,
                "reservation_version": 1,
            }
        assert cases._human_decision_record_ids(fixture.store) == {receipt.record_ref}
        reservation_before_restart = sink.get_reservation(
            tenant_id=tenant_id,
            governed_action_key=receipt.record.governed_action_key,
        )
        assert reservation_before_restart is not None
        reservation_summary_before_restart = {
            "tenant_id": reservation_before_restart.tenant_id,
            "governed_action_key": reservation_before_restart.governed_action_key,
            "reservation_id": reservation_before_restart.reservation_id,
            "reservation_version": reservation_before_restart.reservation_version,
            "state": reservation_before_restart.state,
            "binding_sha256": reservation_before_restart.binding_sha256,
            "record_ref": reservation_before_restart.record_ref,
            "record_sha256": reservation_before_restart.record_sha256,
            "durable_event_id": reservation_before_restart.durable_event_id,
        }

    # Reopen persistent owners before recovery, mirroring a process restart.
    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from polisyos.runtime.http.services.control.run_lifecycle import HumanDecisionAuthoritySink
    from polisyos.runtime.quality import HumanDecisionRecord
    from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog

    reopened_store = FileSystemCAS(tmp_path / "cas").for_tenant(tenant_id, cell_id=cell_id)
    reopened_control_store = ControlPlaneStore.open_existing_sqlite_for_lease_renewal(
        tmp_path / "control.sqlite3"
    )
    reopened_event_log = RuntimeDiagnosticEventLog(
        store=reopened_control_store,
        artifact_store=reopened_store,
    )
    restarted_sink = HumanDecisionAuthoritySink(
        artifact_store=reopened_store,
        event_log=reopened_event_log,
        reservation_store=reopened_control_store,
    )
    restarted_service = fixture.service_with_authority_sink(
        restarted_sink,
        tmp_path / "restarted-access.jsonl",
    )
    assert reopened_store is not fixture.store
    assert reopened_control_store is not fixture.harness.control_store
    assert reopened_event_log is not fixture.harness.event_log
    assert restarted_sink is not sink
    assert restarted_service is not fixture.service

    signed_record_after_restart = HumanDecisionRecord.model_validate(
        restarted_sink.get_artifact_json(receipt.record_ref)
    )
    assert signed_record_after_restart == receipt.record
    record_signature_after_restart = reopened_store.get_signature(receipt.record_ref)
    assert record_signature_after_restart is not None
    signature_verification_after_restart = restarted_sink.verify_artifact_signature(
        receipt.record_ref,
        restarted_service.custody.verifier,
        strict_identity=True,
    )
    assert signature_verification_after_restart.ok
    assert signature_verification_after_restart.signer_identity == fixture.custody_identity
    signature_public_summary_after_restart = {
        "artifact_ref": receipt.record_ref,
        "signer_identity": record_signature_after_restart.signer_identity,
        "key_id": record_signature_after_restart.key_id,
        "signature_sha256": hashlib.sha256(
            record_signature_after_restart.signature_hex.encode("ascii")
        ).hexdigest(),
        "verified": signature_verification_after_restart.ok,
    }
    assert signature_public_summary_after_restart["key_id"] == fixture.custody_key_id
    assert signature_public_summary_after_restart["verified"] is True

    persisted_events_after_restart = reopened_event_log.list_events(
        event_id=receipt.durable_event_id,
        run_id=run_id,
    )
    assert len(persisted_events_after_restart) == 1

    restarted_app = create_runtime_api_app(
        cas_root=cas,
        core_runs_root=cas / "runs",
        allow_fixture_identity=True,
        catalog_source_selection=catalog_source_selection,
    )
    monkeypatch.setitem(
        restarted_app.dependency_overrides,
        get_human_decision_service,
        lambda: restarted_service,
    )
    original_recover_after_restart = restarted_service.recover_record
    recovery_calls_after_restart: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def recover_using_reopened_service(*args: Any, **kwargs: Any) -> Any:
        recovery_calls_after_restart.append((args, kwargs))
        return original_recover_after_restart(*args, **kwargs)

    monkeypatch.setattr(restarted_service, "recover_record", recover_using_reopened_service)

    with TestClient(restarted_app, raise_server_exceptions=False) as restarted_client:
        committed = restarted_client.post(
            recovery_url,
            content=request_body,
            headers=recovery_headers,
        )
        assert committed.status_code == 200, committed.text
        committed_payload_after_restart = committed.json()
        assert committed_payload_after_restart["status"] == "committed"
        assert committed_payload_after_restart["record_digest"] == receipt.record_ref
        recovered_ref = ArtifactRef.model_validate(committed_payload_after_restart["record_ref"])
        assert recovered_ref.manifest_profile_sha256
        assert str(recovered_ref.artifact_id) == receipt.record_ref
        recovered_digest = (
            "sha256:" + hashlib.sha256(reopened_store.get_bytes(recovered_ref)).hexdigest()
        )
        assert recovered_digest == receipt.record_digest
        assert (
            committed_payload_after_restart["binding_sha256"]
            == reservation_summary_before_restart["binding_sha256"]
        )
        assert committed_payload_after_restart["durable_event_id"] == receipt.durable_event_id
        assert committed_payload_after_restart["reservation_id"] == receipt.reservation_id
        assert committed_payload_after_restart["reservation_version"] == 1
        assert committed_payload_after_restart["operational_authority"] is False

        repeated = restarted_client.post(
            recovery_url,
            content=request_body,
            headers=recovery_headers,
        )
        assert repeated.status_code == 200, repeated.text
        assert repeated.json() == committed_payload_after_restart
        assert len(cases._human_decision_record_ids(reopened_store)) == 1

        reservation_after_restart = restarted_sink.get_reservation(
            tenant_id=tenant_id,
            governed_action_key=receipt.record.governed_action_key,
        )
        assert reservation_after_restart is not None
        reservation_summary_after_restart = {
            "tenant_id": reservation_after_restart.tenant_id,
            "governed_action_key": reservation_after_restart.governed_action_key,
            "reservation_id": reservation_after_restart.reservation_id,
            "reservation_version": reservation_after_restart.reservation_version,
            "state": reservation_after_restart.state,
            "binding_sha256": reservation_after_restart.binding_sha256,
            "record_ref": reservation_after_restart.record_ref,
            "record_sha256": reservation_after_restart.record_sha256,
            "durable_event_id": reservation_after_restart.durable_event_id,
        }
        assert reservation_summary_after_restart == reservation_summary_before_restart
        assert reservation_summary_after_restart["reservation_version"] == 1
        assert reservation_summary_after_restart["state"] == "committed"

        # An otherwise valid request differing by one byte cannot recover this receipt.
        changed_bytes = request_body.replace(
            b"I accept this exact action.", b"I accept this exact action!", 1
        )
        assert sum(a != b for a, b in zip(request_body, changed_bytes, strict=True)) == 1
        changed_digest = "sha256:" + hashlib.sha256(changed_bytes).hexdigest()
        assert changed_digest != body_digest
        changed = restarted_client.post(
            recovery_url,
            content=changed_bytes,
            headers=recovery_headers,
        )
        assert changed.status_code == 200, changed.text
        unestablished = changed.json()
        assert unestablished["status"] == "not_established"
        assert unestablished["operational_authority"] is False
        assert not {
            "record",
            "record_ref",
            "record_digest",
            "reservation_id",
            "durable_event_id",
        }.intersection(unestablished)
        assert receipt.record_ref not in changed.text
        assert receipt.reservation_id not in changed.text
        assert receipt.durable_event_id not in changed.text

        # Inspect the whole isolated reservation table, including any new action key.
        rows_after_recovery = [
            tuple(row)
            for row in reopened_control_store._fetchall(
                "SELECT reservation_id, reservation_version, state, durable_event_id, record_ref, record_sha256 "
                "FROM runtime_human_decision_reservations",
                (),
            )
        ]
        assert rows_after_recovery == [
            (
                receipt.reservation_id,
                1,
                "committed",
                receipt.durable_event_id,
                receipt.record_ref,
                receipt.record_digest,
            )
        ]
        assert cases._human_decision_record_ids(reopened_store) == {receipt.record_ref}
        assert reopened_store.get_signature(receipt.record_ref) == record_signature_after_restart
        assert (
            reopened_event_log.list_events(event_id=receipt.durable_event_id, run_id=run_id)
            == persisted_events_after_restart
        )

        monkeypatch.setattr(
            dev_identity_middleware,
            "build_fixture_identity_claims",
            lambda: authorized_identity(subject="different-reviewer"),
        )
        foreign = restarted_client.post(
            recovery_url,
            content=request_body,
            headers=recovery_headers,
        )
        assert foreign.status_code == 403, foreign.text

        calls_before_scope_denial = len(recovery_calls_after_restart)
        monkeypatch.setattr(
            dev_identity_middleware,
            "build_fixture_identity_claims",
            lambda: authorized_identity(tenant="different-tenant"),
        )
        other_organization = restarted_client.post(
            recovery_url,
            content=request_body,
            headers=recovery_headers,
        )
        assert other_organization.status_code == 403, other_organization.text
        assert len(recovery_calls_after_restart) == calls_before_scope_denial

        monkeypatch.setattr(
            dev_identity_middleware,
            "build_fixture_identity_claims",
            lambda: authorized_identity(role=PolicyOSRole.VIEWER),
        )
        absent_permission = restarted_client.post(
            recovery_url,
            content=request_body,
            headers=recovery_headers,
        )
        assert absent_permission.status_code == 403, absent_permission.text
        assert len(recovery_calls_after_restart) == calls_before_scope_denial
        assert len(create_receipts) == 1
        assert fixture.effects == []
