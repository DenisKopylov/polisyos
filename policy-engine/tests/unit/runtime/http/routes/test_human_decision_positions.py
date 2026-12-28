"""HTTP custody and redacted readback tests for participant positions."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from typing import Any

from fastapi.testclient import TestClient

from tests.unit.runtime.http import test_human_decision_positions as position_cases
from tests.unit.runtime.http import test_human_decision_service as decision_cases


def test_position_route_binds_actor_body_and_returns_redacted_readback(
    tmp_path,
    monkeypatch,
) -> None:
    """Custody one exact actor submission and read its scope through HTTP."""
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.security import UserIdentityClaims
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http import dev_identity_middleware
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.dependencies import get_human_decision_service
    from polisyos.runtime.http.routes.human_decisions import HumanDecisionPositionMutationRequest
    from polisyos.runtime.http.security import PolicyOSRole
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.http.step_up import StepUpAssertionVerification, StepUpClass
    from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog

    fixture = decision_cases._signed_current_gate_fixture(tmp_path)
    tenant_id = fixture.adapter_input.tenant_id
    cell_id = fixture.write_context.cell_id
    run_id = fixture.adapter_input.run_id
    framing = position_cases._framing_readback(fixture)
    request = fixture.source_decision.human_decision_request
    assert request is not None
    frame = framing.revision.submission.frames[0]
    request = type(request).model_validate(
        request.model_copy(
            update={
                "framing_revision_ref": framing.revision_ref,
                "framing_frame_id": frame.frame_id,
                "framing_scope_ref": framing.frame_scope_refs[frame.frame_id],
            }
        ).model_dump(mode="json")
    )
    bundle = fixture.resign_request_bundle(request)
    from polisyos.runtime.quality.agent_action_authority import agent_action_content_hash

    gate_input = fixture.adapter_input.model_copy(
        update={
            **bundle,
            "decision_request_digest": agent_action_content_hash(request),
        }
    )
    entries = (
        decision_cases._contracts().HumanDecisionPositionEntry(
            ordinal=1,
            position="objection",
            unknown_id="allocation",
            option_id="spending",
            statement="The spending route needs a distinct review.",
        ),
    )
    body = HumanDecisionPositionMutationRequest(
        source_kind=gate_input.source_kind,
        source_ref=gate_input.source_ref,
        production_packet_ref=getattr(gate_input, "production_packet_ref", None),
        decision_request_ref=gate_input.decision_request_ref,
        decision_request_digest=gate_input.decision_request_digest,
        basis_ref=gate_input.basis_ref,
        basis_digest=gate_input.basis_digest,
        principal_binding_ref=gate_input.principal_binding_ref,
        reviewer_separation_ref=gate_input.reviewer_separation_ref,
        presentation_contract_ref=gate_input.presentation_contract_ref,
        action_kind=getattr(gate_input, "action_kind", None),
        framing_revision_ref=framing.revision_ref,
        framing_frame_id=frame.frame_id,
        framing_scope_ref=framing.frame_scope_refs[frame.frame_id],
        idempotency_key="http-position-1",
        ordered_positions=entries,
    )
    body_bytes = json.dumps(
        body.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    body_digest = "sha256:" + hashlib.sha256(body_bytes).hexdigest()
    exposure_ref = gate_input.exposure_session_ref
    assert exposure_ref is not None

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
    app = create_runtime_api_app(
        cas_root=cas,
        core_runs_root=cas / "runs",
        allow_fixture_identity=True,
        catalog_source_selection=build_isolated_candidate_catalog(tmp_path),
    )

    identity_factory = dev_identity_middleware.build_fixture_identity_claims
    identity_scope = {"sub": "human-reviewer-1", "cell_id": cell_id}

    def authorized_identity() -> UserIdentityClaims:
        return identity_factory().model_copy(
            update={
                "sub": identity_scope["sub"],
                "tenant_id": tenant_id,
                "cell_id": identity_scope["cell_id"],
                "roles": frozenset({PolicyOSRole.ANALYST}),
            }
        )

    monkeypatch.setattr(
        dev_identity_middleware, "build_fixture_identity_claims", authorized_identity
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_human_decision_service,
        lambda: fixture.service,
    )
    step_up_contexts: list[Any] = []
    step_up_assertion = "test-position-step-up"
    now = int(time.time())

    class _PositionStepUpVerifier:
        def verify(self, encoded_assertion: str, context: Any) -> StepUpAssertionVerification:
            assert encoded_assertion == step_up_assertion
            assert context.subject == "human-reviewer-1"
            assert context.tenant_id == tenant_id
            assert context.permission == "runs.human_decisions.create"
            assert context.resource_kind == "runtime.run.human_decision.ownership_verified"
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

    configured = replace(
        app.state.runtime_security,
        step_up_verifier=_PositionStepUpVerifier(),
        step_up_replay_store=ControlPlaneStore(
            backend="sqlite",
            sqlite_path=tmp_path / "human-position-step-up.sqlite3",
        ),
    )
    app.state.runtime_security = configured
    app.state.runtime_container.runtime_security = configured

    create_url = f"/api/v1/runs/{run_id}/human-decision-positions"
    with TestClient(app, raise_server_exceptions=False) as client:
        created = client.post(
            create_url,
            content=body_bytes,
            headers={
                "Content-Type": "application/json",
                "X-PolicyOS-Human-Decision-Exposure": exposure_ref,
                "X-PolicyOS-Step-Up": step_up_assertion,
            },
        )
        assert created.status_code == 201, created.text
        assert len(step_up_contexts) == 1
        assert created.json()["record"]["actor_subject"] == "human-reviewer-1"
        assert created.json()["record"]["ordered_positions"][0]["position"] == "objection"
        assert created.json()["record"]["operational_authority"] is False

        readback = client.get(
            create_url,
            params={
                "case_id": created.json()["record"]["case_id"],
                "framing_revision_id": str(framing.revision_ref.artifact_id),
                "manifest_profile_sha256": framing.revision_ref.manifest_profile_sha256,
                "framing_frame_id": frame.frame_id,
                "framing_scope_ref": framing.frame_scope_refs[frame.frame_id],
            },
        )
        assert readback.status_code == 200, readback.text
        payload = readback.json()
        raw_actor_ref = created.json()["record"]["actor_ref"]
        assert payload["participant_denominator_status"] == "not_established"
        assert payload["options"][0]["status"] == "contested"
        assert len(payload["positions"]) == 1
        assert payload["positions"][0]["text_withheld"] is True
        assert payload["positions"][0]["actor_role"] == "mandate_owner"
        assert payload["positions"][0]["record_ref"]
        assert "actor_ref" not in payload["positions"][0]
        assert b'"actor_ref"' not in readback.content
        assert raw_actor_ref.encode("utf-8") not in readback.content
        assert "statement" not in payload["positions"][0]

        identity_scope["sub"] = "peer-reviewer-2"
        peer_readback = client.get(
            create_url,
            params={
                "case_id": created.json()["record"]["case_id"],
                "framing_revision_id": str(framing.revision_ref.artifact_id),
                "manifest_profile_sha256": framing.revision_ref.manifest_profile_sha256,
                "framing_frame_id": frame.frame_id,
                "framing_scope_ref": framing.frame_scope_refs[frame.frame_id],
            },
        )
        assert peer_readback.status_code in {403, 404}, peer_readback.text

        identity_scope.update({"sub": "human-reviewer-1", "cell_id": "another-cell"})
        cross_cell_readback = client.get(
            create_url,
            params={
                "case_id": created.json()["record"]["case_id"],
                "framing_revision_id": str(framing.revision_ref.artifact_id),
                "manifest_profile_sha256": framing.revision_ref.manifest_profile_sha256,
                "framing_frame_id": frame.frame_id,
                "framing_scope_ref": framing.frame_scope_refs[frame.frame_id],
            },
        )
        assert cross_cell_readback.status_code == 403, cross_cell_readback.text
