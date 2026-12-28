"""Semantic checks for non-operational human decision positions."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.runtime.http.services.human_decision_contracts import (
    HumanDecisionPositionEntry,
    HumanDecisionPositionProjection,
    HumanDecisionPositionRecord,
)
from polisyos.runtime.http.services.human_decisions import (
    _position_option_summary,
    _PositionProjectionForAggregation,
)

NOW = datetime(2026, 8, 24, 12, tzinfo=UTC)


def _framing_readback(fixture):
    from polisyos.runtime.quality.problem_framing import (
        ProblemFramingRepository,
        ProblemFramingSubmission,
    )
    from tests.unit.runtime.quality.test_problem_framing import (
        _server_case_context,
        _single_frame_payload,
    )

    payload = _single_frame_payload(question="How should the district allocate the budget?")
    payload["frames"][0]["unknowns"] = [
        {
            "unknown_id": "allocation",
            "question": "Which funding branch should the case consider?",
            "next_work": "Keep each funding branch explicit for review.",
            "resolution_kind": "user_choice",
            "hard": True,
            "affected_scope_ids": ["outcome"],
            "options": [
                {
                    "option_id": "spending",
                    "label": "Include spending",
                    "action_effect": "Use the requested funding route.",
                },
                {
                    "option_id": "no_spending",
                    "label": "Exclude new spending",
                    "action_effect": "Keep the proposal within existing resources.",
                },
            ],
        }
    ]
    request = fixture.source_decision.human_decision_request
    assert request is not None
    payload["case_context"] = (
        _server_case_context(payload["question"], payload["frames"][0])
        .model_copy(update={"case_id": request.case_id})
        .model_dump(mode="json")
    )
    submission = ProblemFramingSubmission.model_validate(payload)
    return ProblemFramingRepository(fixture.store).submit(
        submission,
        tenant_id=fixture.adapter_input.tenant_id,
        cell_id=fixture.write_context.cell_id,
        actor_subject="human-reviewer-1",
    )


def _bound_position_permission(permission, body, *, run_id: str, tenant_id: str, exposure_ref: str):
    """Build the same full frozen request context consumed by the HTTP route."""
    import hashlib

    from starlette.requests import Request

    from polisyos.core import canon
    from polisyos.runtime.http.resource_binding import (
        _HUMAN_DECISION_CREATE_CONTEXT_KIND,
        _RESOLVED_CONTEXT_CANON,
        _build_bound_resource,
        _human_decision_create_selectors,
    )

    body_data = body.model_dump(mode="json")
    raw_body = json.dumps(body_data, ensure_ascii=False, separators=(",", ":")).encode()
    context = {
        "context_version": _HUMAN_DECISION_CREATE_CONTEXT_KIND,
        "body": body_data,
        "exposure_session_ref": exposure_ref,
    }
    bound = _build_bound_resource(
        request=Request({"type": "http", "method": "POST", "path": "/", "query_string": b""}),
        requirement=permission.verification.requirement,
        tenant_id=tenant_id,
        authority=permission.bound_resource.authority,
        body_sha256="sha256:" + hashlib.sha256(raw_body).hexdigest(),
        selectors=_human_decision_create_selectors(
            body=body_data,
            exposure_session_ref=exposure_ref,
            selectors=(("run_id", json.dumps(run_id)),),
        ),
        resolved_context_kind=_HUMAN_DECISION_CREATE_CONTEXT_KIND,
        resolved_context=canon.to_canonical_bytes(context, _RESOLVED_CONTEXT_CANON),
    )
    return type(permission)(
        verification=permission.verification,
        bound_resource=bound,
        _seal=permission._seal,
    )


def _position_projection(
    *,
    actor_ref: str,
    position: str,
    option_id: str,
    currentness: str = "current",
    ordinal: int = 1,
) -> _PositionProjectionForAggregation:
    return _PositionProjectionForAggregation(
        actor_ref=actor_ref,
        projection=HumanDecisionPositionProjection(
            record_ref="sha256:" + sha256(actor_ref.encode()).hexdigest(),
            actor_role="mandate_owner",
            position=position,
            ordinal=ordinal,
            unknown_id="allocation",
            option_id=option_id,
            framing_revision_ref=ArtifactRef(
                artifact_id=ArtifactID.model_validate("sha256:" + "a" * 64),
                kind="runtime.quality.problem_framing_revision",
                media_type="application/json",
                manifest_profile_sha256="sha256:" + "b" * 64,
            ),
            framing_frame_id="budget_case",
            framing_scope_ref="sha256:" + "c" * 64,
            recorded_at=NOW,
            valid_until=NOW + timedelta(hours=1),
            currentness=currentness,
        ),
    )


def _position_copy(
    position: _PositionProjectionForAggregation,
    update: dict[str, object],
) -> _PositionProjectionForAggregation:
    return _PositionProjectionForAggregation(
        actor_ref=position.actor_ref,
        projection=position.projection.model_copy(update=update),
    )


def test_aggregate_projection_rejects_raw_actor_identity() -> None:
    projection = _position_projection(
        actor_ref="participant@example.test",
        position="objection",
        option_id="spending",
    ).projection
    wire_bytes = projection.model_dump_json().encode("utf-8")

    assert b'"actor_ref"' not in wire_bytes
    assert b"participant@example.test" not in wire_bytes
    with pytest.raises(ValidationError, match="actor_ref"):
        HumanDecisionPositionProjection.model_validate(
            {
                **projection.model_dump(mode="json"),
                "actor_ref": "participant@example.test",
            }
        )


def test_objection_contests_only_its_option_and_silence_is_not_consent() -> None:
    positions = (
        _position_projection(actor_ref="agency:health", position="support", option_id="spending"),
        _position_projection(
            actor_ref="agency:transport", position="support", option_id="spending"
        ),
        _position_projection(
            actor_ref="office:budget",
            position="objection",
            option_id="spending",
            ordinal=2,
        ),
    )

    spending = _position_option_summary("allocation", "spending", positions)
    no_spending = _position_option_summary("allocation", "no_spending", positions)

    assert spending.status == "contested"
    assert spending.current_support_count == 2
    assert spending.current_objection_count == 1
    assert no_spending.status == "not_established"
    assert no_spending.current_support_count == 0
    assert no_spending.participant_denominator_status == "not_established"
    assert spending.operational_authority is False
    assert all("statement" not in row.projection.model_dump() for row in positions)


def test_expired_objection_remains_visible_but_cannot_become_current_consensus() -> None:
    summary = _position_option_summary(
        "allocation",
        "spending",
        (
            _position_projection(
                actor_ref="office:budget",
                position="objection",
                option_id="spending",
                currentness="expired",
            ),
        ),
    )

    assert summary.status == "not_established"
    assert summary.current_objection_count == 0
    assert summary.stale_position_count == 1
    assert summary.participant_denominator_status == "not_established"


def test_position_summary_applies_edits_per_actor_and_option_target() -> None:
    prior_support = _position_copy(
        _position_projection(actor_ref="agency:health", position="support", option_id="spending"),
        {"recorded_at": NOW},
    )
    later_other_target = _position_copy(
        _position_projection(
            actor_ref="agency:health", position="objection", option_id="no_spending"
        ),
        {"record_ref": "sha256:" + "d" * 64, "recorded_at": NOW + timedelta(seconds=1)},
    )
    latest_recusal = _position_copy(
        _position_projection(actor_ref="agency:health", position="recusal", option_id="spending"),
        {"record_ref": "sha256:" + "1" * 64, "recorded_at": NOW + timedelta(seconds=2)},
    )
    other_support = _position_copy(
        _position_projection(
            actor_ref="agency:transport", position="support", option_id="spending"
        ),
        {"recorded_at": NOW + timedelta(seconds=1)},
    )
    expired_latest = _position_copy(
        _position_projection(
            actor_ref="office:budget",
            position="objection",
            option_id="spending",
            currentness="expired",
        ),
        {"record_ref": "sha256:" + "e" * 64, "recorded_at": NOW + timedelta(seconds=2)},
    )
    prior_budget_support = _position_copy(
        _position_projection(actor_ref="office:budget", position="support", option_id="spending"),
        {"recorded_at": NOW},
    )

    summary = _position_option_summary(
        "allocation",
        "spending",
        (
            prior_support,
            later_other_target,
            latest_recusal,
            other_support,
            prior_budget_support,
            expired_latest,
        ),
    )

    assert summary.current_support_count == 1
    assert summary.current_objection_count == 0
    assert summary.current_recusal_count == 1
    assert summary.stale_position_count == 1
    assert summary.status == "not_established"
    assert summary.participant_denominator_status == "not_established"

    other_target = _position_option_summary(
        "allocation", "no_spending", (prior_support, later_other_target, latest_recusal)
    )
    assert other_target.current_objection_count == 1
    assert other_target.current_recusal_count == 0
    assert other_target.status == "contested"


def test_position_summary_excludes_actor_with_ambiguous_latest_event_order() -> None:
    first = _position_copy(
        _position_projection(actor_ref="agency:health", position="support", option_id="spending"),
        {"recorded_at": NOW},
    )
    second = _position_copy(
        _position_projection(actor_ref="agency:health", position="objection", option_id="spending"),
        {"record_ref": "sha256:" + "f" * 64, "recorded_at": NOW},
    )

    summary = _position_option_summary("allocation", "spending", (first, second))

    assert summary.current_support_count == 0
    assert summary.current_objection_count == 0
    assert summary.status == "not_established"
    assert summary.participant_denominator_status == "not_established"


def test_position_custody_is_idempotent_scoped_and_separate_from_action(tmp_path: Path) -> None:
    import importlib

    from polisyos.runtime.http.routes.human_decisions import HumanDecisionPositionMutationRequest
    from tests.unit.runtime.http import test_human_decision_service as fixture_module

    fixture = fixture_module._signed_current_gate_fixture(tmp_path)
    framing = _framing_readback(fixture)
    contract = fixture_module._contracts()
    authority = importlib.import_module("polisyos.runtime.quality.agent_action_authority")
    request = fixture.source_decision.human_decision_request
    assert request is not None
    frame = framing.revision.submission.frames[0]
    request = request.model_copy(
        update={
            "framing_revision_ref": framing.revision_ref,
            "framing_frame_id": frame.frame_id,
            "framing_scope_ref": framing.frame_scope_refs[frame.frame_id],
        }
    )
    request = type(request).model_validate(request.model_dump(mode="json"))
    bundle = fixture.resign_request_bundle(request)
    gate_input = fixture.adapter_input.model_copy(
        update={
            **bundle,
            "decision_request_digest": authority.agent_action_content_hash(request),
        }
    )
    entry_type = contract.HumanDecisionPositionEntry
    ordered_positions = (
        entry_type(
            ordinal=1,
            position="support",
            unknown_id="allocation",
            option_id="spending",
        ),
        entry_type(
            ordinal=2,
            position="advice",
            unknown_id="allocation",
            option_id="no_spending",
            statement="Keep the non-spending route visible.",
        ),
    )

    gate = fixture.service.resolve_gate(gate_input, bound_permission=fixture.bound_permission)
    assert gate.status == "available", gate.model_dump(mode="json")
    position_body = HumanDecisionPositionMutationRequest(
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
        action_kind=gate_input.action_kind,
        framing_revision_ref=framing.revision_ref,
        framing_frame_id=frame.frame_id,
        framing_scope_ref=framing.frame_scope_refs[frame.frame_id],
        idempotency_key="participant-position-1",
        ordered_positions=ordered_positions,
    )
    bound_permission = _bound_position_permission(
        fixture.bound_permission,
        position_body,
        tenant_id=gate_input.tenant_id,
        run_id=gate_input.run_id,
        exposure_ref=gate_input.exposure_session_ref,
    )

    receipt = fixture.service.create_position(
        gate_input,
        framing_readback=framing,
        ordered_positions=ordered_positions,
        idempotency_key="participant-position-1",
        bound_permission=bound_permission,
        write_context=fixture.write_context,
    )
    selected_ref = next(
        ref
        for ref, _manifest in fixture.service._sink.human_decision_position_views()
        if str(ref.artifact_id) == receipt.record_ref
    )
    signature = fixture.service._sink.verify_artifact_signature(
        selected_ref,
        fixture.harness.verifier,
        strict_identity=True,
    )
    assert signature.ok, (
        signature.status,
        signature.message,
        signature.signer_identity,
        signature.key_id,
        fixture.custody_identity,
        fixture.custody_key_id,
    )
    try:
        fixture.service._read_position_custody(
            selected_ref,
            tenant_id=gate_input.tenant_id,
            run_id=gate_input.run_id,
        )
    except Exception as exc:
        cause = exc.__cause__
        reason = getattr(cause, "reason", None)
        pytest.fail(
            f"scoped record read failed: {getattr(reason, 'code', None)} "
            f"{getattr(reason, 'message', exc)}",
            pytrace=False,
        )
    replay = fixture.service.create_position(
        gate_input,
        framing_readback=framing,
        ordered_positions=ordered_positions,
        idempotency_key="participant-position-1",
        bound_permission=bound_permission,
        write_context=fixture.write_context,
    )
    readback = fixture.service.read_position_set(
        tenant_id=fixture.adapter_input.tenant_id,
        cell_id=fixture.write_context.cell_id,
        run_id=fixture.adapter_input.run_id,
        case_id=receipt.record.case_id,
        framing_frame_id=frame.frame_id,
        framing_scope_ref=framing.frame_scope_refs[frame.frame_id],
        framing_readback=framing,
    )

    assert replay == receipt
    assert receipt.record.ordered_positions == ordered_positions
    assert receipt.record.actor_subject == "human-reviewer-1"
    assert receipt.record.actor_role == request.required_role
    assert receipt.record.operational_authority is False
    assert "protected_action_permission" in receipt.record.authority_boundary.may_not_use_for
    assert "publication_authority" in receipt.record.authority_boundary.may_not_use_for
    for denied_use in (
        "human_decision_act",
        "protected_action_permission",
        "monitoring_consent",
        "publication_authority",
    ):
        payload = receipt.record.model_dump(mode="json")
        payload["authority_boundary"]["may_not_use_for"].remove(denied_use)
        with pytest.raises(ValidationError):
            HumanDecisionPositionRecord.model_validate_json(json.dumps(payload))

    for change in ("expanded_purpose", "different_rule"):
        payload = receipt.record.model_dump(mode="json")
        if change == "expanded_purpose":
            payload["authority_boundary"]["authoritative_for"].append("publication_authority")
        else:
            payload["authority_boundary"]["rule_version_refs"] = ["other.rule.v1"]
        with pytest.raises(ValidationError):
            HumanDecisionPositionRecord.model_validate_json(json.dumps(payload))
    assert len(readback.positions) == 2
    assert [row.ordinal for row in readback.positions] == [1, 2]
    assert all(row.text_withheld for row in readback.positions)
    assert all("statement" not in row.model_dump() for row in readback.positions)
    assert readback.options[0].status == "not_established"
    assert readback.options[1].status == "not_established"
    assert readback.participant_denominator_status == "not_established"

    def submit_revision(
        key: str,
        positions: tuple[HumanDecisionPositionEntry, ...],
    ) -> None:
        revision_body = position_body.model_copy(
            update={"idempotency_key": key, "ordered_positions": positions}
        )
        revision_permission = _bound_position_permission(
            fixture.bound_permission,
            revision_body,
            tenant_id=gate_input.tenant_id,
            run_id=gate_input.run_id,
            exposure_ref=gate_input.exposure_session_ref,
        )
        fixture.service.create_position(
            gate_input,
            framing_readback=framing,
            ordered_positions=positions,
            idempotency_key=key,
            bound_permission=revision_permission,
            write_context=fixture.write_context,
        )

    submit_revision(
        "participant-position-edit",
        (
            entry_type(
                ordinal=1,
                position="objection",
                unknown_id="allocation",
                option_id="no_spending",
                statement="The no-spending route needs review.",
            ),
        ),
    )
    submit_revision(
        "participant-position-retraction",
        (
            entry_type(
                ordinal=1,
                position="recusal",
                unknown_id="allocation",
                option_id="spending",
            ),
        ),
    )
    revised_readback = fixture.service.read_position_set(
        tenant_id=fixture.adapter_input.tenant_id,
        cell_id=fixture.write_context.cell_id,
        run_id=fixture.adapter_input.run_id,
        case_id=receipt.record.case_id,
        framing_frame_id=frame.frame_id,
        framing_scope_ref=framing.frame_scope_refs[frame.frame_id],
        framing_readback=framing,
    )
    revised_options = {row.option_id: row for row in revised_readback.options}
    spending = revised_options["spending"]
    no_spending = revised_options["no_spending"]
    assert len(revised_readback.positions) == 4
    assert spending.current_support_count == 0
    assert spending.current_objection_count == 0
    assert spending.current_recusal_count == 1
    assert no_spending.current_advice_count == 0
    assert no_spending.current_objection_count == 1
    assert no_spending.status == "contested"
    assert revised_readback.participant_denominator_status == "not_established"

    changed_positions = (
        entry_type(
            ordinal=1,
            position="objection",
            unknown_id="allocation",
            option_id="spending",
            statement="The spending option is contested.",
        ),
    )
    with pytest.raises(
        fixture_module._service_module().HumanDecisionOperationalResolutionError,
        match="DS9-DECISION-PERMISSION-UNVERIFIED",
    ):
        fixture.service.create_position(
            gate_input,
            framing_readback=framing,
            ordered_positions=changed_positions,
            idempotency_key="participant-position-1",
            bound_permission=bound_permission,
            write_context=fixture.write_context,
        )
    changed_body = position_body.model_copy(update={"ordered_positions": changed_positions})
    changed_permission = _bound_position_permission(
        fixture.bound_permission,
        changed_body,
        tenant_id=gate_input.tenant_id,
        run_id=gate_input.run_id,
        exposure_ref=gate_input.exposure_session_ref,
    )
    with pytest.raises(
        fixture_module._service_module().HumanDecisionOperationalResolutionError,
        match="IDEMPOTENCY-CONFLICT",
    ):
        fixture.service.create_position(
            gate_input,
            framing_readback=framing,
            ordered_positions=changed_positions,
            idempotency_key="participant-position-1",
            bound_permission=changed_permission,
            write_context=fixture.write_context,
        )


def test_position_route_does_not_accept_a_protected_action_field() -> None:
    from polisyos.runtime.http.routes.human_decisions import HumanDecisionPositionMutationRequest

    body = {
        "source_kind": "agent_action_authority",
        "source_ref": "sha256:" + "a" * 64,
        "decision_request_ref": "request:case-1",
        "decision_request_digest": "sha256:" + "b" * 64,
        "principal_binding_ref": "sha256:" + "c" * 64,
        "reviewer_separation_ref": "sha256:" + "d" * 64,
        "presentation_contract_ref": "sha256:" + "e" * 64,
        "action_kind": "monitoring.schedule",
        "framing_revision_ref": {
            "artifact_id": "sha256:" + "f" * 64,
            "kind": "runtime.quality.problem_framing_revision",
            "media_type": "application/json",
            "manifest_profile_sha256": "sha256:" + "1" * 64,
        },
        "framing_frame_id": "budget_case",
        "framing_scope_ref": "sha256:" + "2" * 64,
        "idempotency_key": "position-1",
        "ordered_positions": [
            {
                "ordinal": 1,
                "position": "objection",
                "unknown_id": "allocation",
                "option_id": "spending",
                "statement": "The spending branch remains contested.",
            }
        ],
        "action": "approve",
    }

    with pytest.raises(ValidationError, match="extra_forbidden"):
        HumanDecisionPositionMutationRequest.model_validate(body)
