"""Exercise scoped institutional change through the live Runtime validity boundary."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    load_core_json_artifact,
)
from polisyos.core.contracts.decision_validity import (
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.core.security.identity import PolicyOSRole
from polisyos.runtime.quality.decision_basis_reissue import (
    DecisionBasisClaim,
    DecisionBasisRegistration,
    DecisionBasisReissueRequest,
    DecisionBasisReissueTrust,
    DecisionBasisRevalidation,
    DecisionBasisSelector,
    execute_decision_basis_reissue,
    persist_decision_basis_registration,
    persist_decision_basis_revalidation,
    read_decision_basis_reissue,
)
from polisyos.runtime.quality.institutional_event_intake import (
    InstitutionalCorrection,
    InstitutionalEventScope,
)
from polisyos.scientist import DecisionValidityService
from polisyos.scientist.evidence.claims import (
    AppendOnlyClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.evidence.claims.audit import _persist_append_only_claim_ledger
from polisyos.scientist.governance.continuous import (
    load_lifecycle_bridge_result,
    load_reissue_packet,
    resolve_governance_monitor_event,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness
from polisyos.scientist.validation.local_decision_custody import (
    LOCAL_DECISION_CUSTODY_ASSIGNMENT_KIND,
    LOCAL_DECISION_CUSTODY_ASSIGNMENT_SCHEMA,
    LOCAL_DECISION_CUSTODY_PROFILE_ENV,
    LocalDecisionCustodyAssignment,
)
from tests._helpers import runtime_http as _runtime_http
from tests._helpers.institutional_event_intake import (
    EVENT_FIXTURE_START,
    InstitutionalIntakeFixture,
    InstitutionalTestSigner,
)
from tests.integration.runtime.http.test_local_decision_custody import _policy_bundle
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
    _install_bound_test_step_up,
)

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

    from polisyos.core.contracts.decision_validity import DecisionDependencyEvent

runtime_api_env = _runtime_http.runtime_api_env
runtime_http_cache_isolation = _runtime_http.runtime_http_cache_isolation
_AFFECTED = ("claim-permit-timing", "claim-permit-conditions")
_INDEPENDENT = "claim-benefit-assessment"
_INITIAL_RULE = "synthetic-revision-v1"
_START = EVENT_FIXTURE_START


def _exact(store: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
    return ref.model_copy(
        update={
            "manifest_profile_sha256": artifact_manifest_profile_sha256(store.get_manifest(ref)),
        }
    )


def _write(
    store: FileSystemCAS, payload: object, kind: str, *, schema_name: str | None = None
) -> ArtifactRef:
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=schema_name or kind, version="1.0"),
        ),
        return_selected_profile=True,
    )


def _issue_packet(
    store: FileSystemCAS,
    owner: InstitutionalTestSigner,
    assignment: LocalDecisionCustodyAssignment,
    *,
    basis_label: str,
    claim_evidence: dict[str, list[ArtifactRef]] | None = None,
) -> tuple[ArtifactRef, ArtifactRef]:
    previous_ref = assignment.predecessor_packet_ref
    claim_text = {
        _AFFECTED[0]: f"Permit timeline based on {basis_label}.",
        _AFFECTED[1]: f"Permit eligibility based on {basis_label}.",
        _INDEPENDENT: "The independently measured distribution of recipients remains unchanged.",
    }
    ledger = AppendOnlyClaimLedger(
        run_id=assignment.run_id,
        current_claims=[
            ClaimRecord(
                claim_id=claim_id,
                run_id=assignment.run_id,
                claim_type=ClaimType.FACTUAL,
                text=text,
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.INTERNAL_ONLY,
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                evidence_refs=(claim_evidence or {}).get(claim_id, []),
            )
            for claim_id, text in claim_text.items()
        ],
    )
    ledger_ref = _exact(store, _persist_append_only_claim_ledger(store, ledger))
    assignment_ref = owner.sign(
        store,
        _write(
            store,
            assignment.model_dump(mode="json"),
            LOCAL_DECISION_CUSTODY_ASSIGNMENT_KIND,
            schema_name=LOCAL_DECISION_CUSTODY_ASSIGNMENT_SCHEMA,
        ),
    )
    envelope = DecisionValidityEnvelope(
        decision_lineage_key=assignment.lineage_key(),
        policy_fingerprint="selected-permit-policy-v1",
        custody_assignment_ref=assignment_ref,
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
    )
    packet_ref = _write(
        store,
        {
            "schema_version": "3.4",
            "run_id": assignment.run_id,
            "claim_ledger_v2_ref": ledger_ref.model_dump(mode="json"),
            "decision_validity_envelope": envelope.model_dump(mode="json"),
            "decision_validity_baseline": baseline.model_dump(mode="json"),
        },
        "scientist.decision_packet",
    )
    DecisionValidityService(store).register_decision_packet(
        packet_ref=str(packet_ref.artifact_id),
        envelope=envelope,
        baseline=baseline,
        selected_packet_ref=packet_ref,
        expected_head_packet_ref=previous_ref,
    )
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    run = RunContext.start(
        store=store,
        registry_bundle=registry.bundle_ref,
        run_dir=store.root / "runs" / assignment.run_id,
        run_id=assignment.run_id,
        tenant_id=assignment.tenant_id,
        cell_id=assignment.cell_id,
    )
    run.add_output(packet_ref)
    _runtime_http._finalize_fixture_run(
        run, tenant_id=assignment.tenant_id, cell_id=assignment.cell_id, status="completed"
    )
    return packet_ref, ledger_ref


def _read_validity(client: TestClient, headers: dict[str, str], ref: ArtifactRef) -> dict[str, Any]:
    url = (
        f"/api/v1/control/decision-packets/{quote(str(ref.artifact_id), safe='')}/decision-validity"
    )
    response = client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _submit(client: TestClient, headers: dict[str, str], ref: ArtifactRef) -> dict[str, Any]:
    response = client.post(
        "/api/v1/control/decision-validity/events",
        headers=headers,
        json={"monitor_event_ref": ref.model_dump(mode="json")},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _send_with_lost_ack(database_path: Path, notice_id: str, payload: dict[str, Any]) -> None:
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE received (notice_id TEXT PRIMARY KEY, body TEXT)")
        connection.execute("INSERT INTO received VALUES (?, ?)", (notice_id, json.dumps(payload)))
    raise TimeoutError("recipient committed before the response was lost")


def test_institutional_query_change_reissues_only_affected_claims(
    runtime_api_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay an empty query, review two readers, and resolve intake and delivery retries."""
    client, cell, provider = _build_secure_client(
        runtime_api_env, opa_client=_AllowOPA(), claims_by_token={}
    )
    tenant = runtime_api_env["tenant_a"]
    bearer = _fixture_bearer("l09-institutional-reissue")
    claims = _claims(
        tenant_id=tenant,
        cell_id=cell.cell_id,
        jti="jwt-l09-institutional-reissue",
        roles=frozenset({PolicyOSRole.ADMIN}),
    )
    provider.put_claim(bearer, claims)
    headers = {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": tenant}
    owner = InstitutionalTestSigner("local-permit-decision-owner")
    profile = tmp_path / "local-decision-profile.json"
    profile.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_profile": "dev",
                "assigning_system": owner.identity,
                "trusted_public_key_pem": owner.pem,
                "allowed_scopes": [[tenant, cell.cell_id]],
                "rule_version": _INITIAL_RULE,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(LOCAL_DECISION_CUSTODY_PROFILE_ENV, str(profile))
    root = runtime_api_env["cas_root"]
    store = FileSystemCAS(root, tenant_id=tenant, cell_id=cell.cell_id)
    initial = LocalDecisionCustodyAssignment(
        assigning_system=owner.identity,
        local_subject_id="permit-programme",
        tenant_id=tenant,
        cell_id=cell.cell_id,
        run_id="R_permit_basis_initial",
        rule_version=_INITIAL_RULE,
        revision=1,
        issued_at=_START,
        effective_at=_START,
        reason="initial",
    )
    with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
        packet, ledger_ref = _issue_packet(store, owner, initial, basis_label="no applicable norm")
        original_bytes = store.get_bytes(packet)
        policy_ref = _write(
            store, _policy_bundle().policy_spec.model_dump(mode="json"), "ir.policy_spec"
        )
        scope = InstitutionalEventScope(
            tenant_id=tenant,
            cell_id=cell.cell_id,
            case_id=initial.local_subject_id,
            policy_ref=policy_ref,
            action_id="issue-permit",
            jurisdiction="local-profile",
            territory="fixture-region",
            population="eligible-applicants",
            purpose="decision-basis",
            recipient="local-permit-team",
        )
        fixture = InstitutionalIntakeFixture(store, scope)
        source = fixture.add_source("permit-register")
        baseline_time = _START + timedelta(days=1)
        source.seal(baseline_time)
        baseline_ref, baseline_event_trust = fixture.publish(baseline_time)
        selector = DecisionBasisSelector(
            kind="query", source_id=source.source_id, provision_id="permit.stage"
        )
        named_set = DecisionBasisSelector(
            kind="set",
            source_id=source.source_id,
            provision_id="permit.stage",
            norm_ids=("norm-17", "norm-18"),
        )
        record = DecisionBasisSelector(
            kind="record",
            source_id=source.source_id,
            provision_id="permit.stage",
            norm_ids=("norm-17",),
        )
        registration_ref = owner.sign(
            store,
            persist_decision_basis_registration(
                store,
                DecisionBasisRegistration(
                    scope=scope,
                    baseline_intake_ref=baseline_ref,
                    original_packet_ref=packet,
                    original_claim_ledger_ref=ledger_ref,
                    claims=(
                        DecisionBasisClaim(claim_id=_AFFECTED[0], selectors=(selector, record)),
                        DecisionBasisClaim(claim_id=_AFFECTED[1], selectors=(selector, named_set)),
                        DecisionBasisClaim(claim_id=_INDEPENDENT),
                    ),
                ),
            ),
        )
        request = DecisionBasisReissueRequest(
            registration_ref=registration_ref,
            original_packet_ref=packet,
            previous_intake_ref=baseline_ref,
            current_intake_ref=baseline_ref,
        )
        trust = DecisionBasisReissueTrust(
            event_trust=baseline_event_trust,
            owner_id=owner.identity,
            owner_public_key_pem=owner.pem,
        )
        baseline_receipt = execute_decision_basis_reissue(store, request, trust=trust)
        before = read_decision_basis_reissue(store, baseline_receipt, trust=trust)
        assert before.status == "unchanged"
        assert before.monitor_event_ref is None
        assert len(before.unchanged_claim_ids) == 3
        assert len(before.selectors) == 3
        assert all(
            load_core_json_artifact(store, slot.before_ref)["member_refs"] == []
            for slot in before.selectors
        )
        issued_at = _START + timedelta(days=2)
        added_ref = source.record(
            source.act(issued_at, norm_id="norm-17", provision_id="permit.stage"),
            received_at=issued_at,
        )
        source.seal(issued_at + timedelta(hours=1))
        intake_ref, first_event_trust = fixture.publish(issued_at + timedelta(hours=1))
        trust = trust.model_copy(update={"event_trust": first_event_trust})
        request = request.model_copy(update={"current_intake_ref": intake_ref})
        with pytest.raises(ValueError, match="registration_subject_mismatch"):
            execute_decision_basis_reissue(
                store, request.model_copy(update={"previous_intake_ref": intake_ref}), trust=trust
            )
        pending_receipt = execute_decision_basis_reissue(store, request, trust=trust)
        pending = read_decision_basis_reissue(store, pending_receipt, trust=trust)
        assert pending.status == "review_required"
        assert pending.affected_claim_ids == _AFFECTED
        assert pending.unchanged_claim_ids == (_INDEPENDENT,)
        assert pending.monitor_event_ref is not None and pending.native_reissue_ref is not None
        assert len(pending.dependency_graph.edges) == 5
        for snapshot, changed in zip(before.selectors, pending.selectors, strict=True):
            assert snapshot.before_ref == changed.before_ref
            assert changed.delta_ref is not None
            delta = load_core_json_artifact(store, changed.delta_ref)
            assert tuple(ArtifactRef.model_validate(ref) for ref in delta["added_member_refs"]) == (
                added_ref,
            )
        assert execute_decision_basis_reissue(store, request, trust=trust) == pending_receipt
        assert load_reissue_packet(store, pending.native_reissue_ref).scope_to_revise == list(
            _AFFECTED
        )

    with client:
        step_up = _install_bound_test_step_up(client)
        evaluated_packets: list[str] = []
        apply_native_event = DecisionValidityService._apply_event_to_packet

        def count_native_evaluation(
            service: DecisionValidityService,
            *,
            packet_ref: str,
            event: DecisionDependencyEvent,
            bind_hte_evaluation: bool = False,
        ) -> DecisionValidityEvaluation:
            evaluated_packets.append(packet_ref)
            return apply_native_event(
                service,
                packet_ref=packet_ref,
                event=event,
                bind_hte_evaluation=bind_hte_evaluation,
            )

        monkeypatch.setattr(
            DecisionValidityService, "_apply_event_to_packet", count_native_evaluation
        )
        assert _read_validity(client, headers, packet)["status"] == "active"
        first = _submit(
            client, {**headers, "X-PolicyOS-Step-Up": f"{step_up}-first"}, pending.monitor_event_ref
        )
        after_first = _read_validity(client, headers, packet)
        duplicate = _submit(
            client,
            {**headers, "X-PolicyOS-Step-Up": f"{step_up}-duplicate"},
            pending.monitor_event_ref,
        )
        assert duplicate["dedupe_key"] == first["dedupe_key"]
        assert duplicate["lifecycle_bridge_result_ref"] == first["lifecycle_bridge_result_ref"]
        after_duplicate = _read_validity(client, headers, packet)
        assert after_duplicate["status"] == "review_required"
        assert after_duplicate["evaluation_ref"] == after_first["evaluation_ref"]
        assert after_duplicate["lifecycle"]["events"] == after_first["lifecycle"]["events"]
        assert evaluated_packets == [str(packet.artifact_id)]
        bridge_ref = ArtifactRef.model_validate(first["lifecycle_bridge_result_ref"])
        with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
            result = load_lifecycle_bridge_result(store, bridge_ref)
        assert {row.claim_id: row.transition for row in result.transition_records} == dict.fromkeys(
            _AFFECTED, "review_required"
        )
        control_store = client.app.state._control_service._control_store
        notices = [
            row
            for row in control_store.list_outbox_events(state=None)
            if row.topic == "control.decision_validity.monitor_event_published"
        ]
        assert len(notices) == 1
        notice = notices[0]
        recipient = tmp_path / "local-recipient.sqlite3"
        with pytest.raises(TimeoutError, match="committed"):
            _send_with_lost_ack(recipient, notice.event_id, notice.payload)
        control_store.record_outbox_delivery_failure(
            event_id=notice.event_id, reason_code="recipient_ack_uncertain"
        )
        assert control_store.get_outbox_event(notice.event_id).state == "pending"

    restarted, _, _ = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={bearer: claims},
        cell_spec=cell,
    )
    with restarted:
        fresh_control_store = restarted.app.state._control_service._control_store
        queued = fresh_control_store.get_outbox_event(notice.event_id)
        assert queued is not None and queued.attempt == 1
        with sqlite3.connect(recipient) as connection:
            rows = connection.execute(
                "SELECT body FROM received WHERE notice_id = ?", (queued.event_id,)
            ).fetchall()
        assert len(rows) == 1 and json.loads(rows[0][0]) == queued.payload
        fresh_control_store.mark_outbox_published(event_id=queued.event_id)
        assert fresh_control_store.get_outbox_event(queued.event_id).state == "published"
        assert _read_validity(restarted, headers, packet)["status"] == "review_required"

        with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
            fresh_store = FileSystemCAS(root, tenant_id=tenant, cell_id=cell.cell_id)
            corrected_at = issued_at + timedelta(days=2)
            correction = InstitutionalCorrection(
                target_event_ref=added_ref,
                replacement=source.act(
                    issued_at, norm_id="norm-17", provision_id="permit.stage", version="v2"
                ),
                reason="The staged text omitted the lead time.",
            )
            correction_ref = source.record(
                correction, received_at=corrected_at, effective_at=issued_at
            )
            correction_edge = corrected_at + timedelta(hours=1)
            source.seal(correction_edge)
            corrected_intake, corrected_trust = fixture.publish(correction_edge)
            trust = trust.model_copy(update={"event_trust": corrected_trust})
            assert read_decision_basis_reissue(fresh_store, pending_receipt, trust=trust) == pending
            corrected_request = request.model_copy(update={"current_intake_ref": corrected_intake})
            corrected_ref = execute_decision_basis_reissue(
                fresh_store, corrected_request, trust=trust
            )
            corrected = read_decision_basis_reissue(fresh_store, corrected_ref, trust=trust)
            assert (
                corrected.affected_claim_ids == _AFFECTED and corrected.status == "review_required"
            )
            assert corrected.monitor_event_ref is not None
            for slot in corrected.selectors:
                assert slot.delta_ref is not None
                delta = load_core_json_artifact(fresh_store, slot.delta_ref)
                assert ArtifactRef.model_validate(delta["added_member_refs"][0]) == correction_ref

        step_up = _install_bound_test_step_up(restarted)
        _submit(
            restarted,
            {**headers, "X-PolicyOS-Step-Up": f"{step_up}-late-correction"},
            corrected.monitor_event_ref,
        )
        assert evaluated_packets == [str(packet.artifact_id)] * 2
        with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
            updated = initial.model_copy(
                update={
                    "run_id": "R_permit_basis_revised",
                    "revision": 2,
                    "predecessor_packet_ref": packet,
                    "issued_at": correction_edge,
                    "effective_at": correction_edge,
                    "reason": "re-evaluated against exact local institutional correction",
                }
            )
            by_ref = {
                artifact_ref_identity_key(row.target_ref): row
                for row in corrected.dispositions.rows
            }
            claim_evidence = {
                claim.claim_id: [
                    corrected_intake,
                    *by_ref[artifact_ref_identity_key(claim.target_ref)].advisory_event_refs,
                ]
                for claim in corrected.claims
                if claim.claim_id in corrected.affected_claim_ids
            }
            successor, successor_ledger = _issue_packet(
                fresh_store,
                owner,
                updated,
                basis_label="corrected norm-17 lead time",
                claim_evidence=claim_evidence,
            )
            review = owner.sign(
                fresh_store,
                persist_decision_basis_revalidation(
                    fresh_store,
                    DecisionBasisRevalidation(
                        registration_ref=registration_ref,
                        current_intake_ref=corrected_intake,
                        successor_packet_ref=successor,
                        affected_claim_ids=_AFFECTED,
                    ),
                ),
            )
            issued_request = corrected_request.model_copy(
                update={"successor_packet_ref": successor, "revalidation_ref": review}
            )
            issued_ref = execute_decision_basis_reissue(fresh_store, issued_request, trust=trust)
            issued = read_decision_basis_reissue(fresh_store, issued_ref, trust=trust)
            assert issued.status == "reissued"
            assert issued.native_reissue_ref is not None
            native = load_reissue_packet(fresh_store, issued.native_reissue_ref)
            assert native.original_decision_packet_ref == packet
            assert native.new_decision_packet_ref == successor
            assert native.new_claim_ledger_ref == successor_ledger
            assert issued.monitor_event_ref == corrected.monitor_event_ref
            assert (
                execute_decision_basis_reissue(fresh_store, issued_request, trust=trust)
                == issued_ref
            )
            assert fresh_store.get_bytes(packet) == original_bytes
            old = read_decision_basis_reissue(fresh_store, baseline_receipt, trust=trust)
            assert old.status == "unchanged" and old.affected_claim_ids == ()

            # Retain the accepted event and exact result bytes, then remove a consumer input.
            manifest = fresh_store.get_manifest(issued_ref)
            weakened = fresh_store.put_json(
                load_core_json_artifact(fresh_store, issued_ref),
                PutOptions(
                    kind=manifest.kind,
                    media_type=manifest.media_type,
                    schema=manifest.artifact_schema,
                    producer=manifest.producer,
                    inputs=[edge for edge in manifest.inputs if edge.role != "claim[1]"],
                ),
                return_selected_profile=True,
            )
            assert weakened.artifact_id == issued_ref.artifact_id and weakened != issued_ref
            assert issued.monitor_event_ref is not None
            event = resolve_governance_monitor_event(fresh_store, issued.monitor_event_ref).event
            assert event.affected_claim_ids == list(_AFFECTED)
            with pytest.raises(ValueError, match="manifest_lineage_mismatch"):
                read_decision_basis_reissue(fresh_store, weakened, trust=trust)
        previous = _read_validity(restarted, headers, packet)
        current = _read_validity(restarted, headers, successor)
        assert previous["status"] == "superseded"
        assert ArtifactRef.model_validate(previous["superseded_by_ref"]) == successor
        assert current["status"] == "active"
        assert ArtifactRef.model_validate(current["supersedes_decision_ref"]) == packet
        dashboard_run = restarted.get(f"/api/v1/runs/{initial.run_id}", headers=headers)
        assert dashboard_run.status_code == 200, dashboard_run.text
        dashboard_payload = dashboard_run.json()["run"]
        assert dashboard_payload["decision_validity_status"] == previous["status"]
        assert (
            ArtifactRef.model_validate(dashboard_payload["decision_superseded_by_ref"]) == successor
        )
        assert read_decision_basis_reissue(FileSystemCAS(root), issued_ref, trust=trust) == issued
        (tmp_path / "revision-read-ref.json").write_text(
            issued_ref.model_dump_json(), encoding="utf-8"
        )
        (tmp_path / "revision-trust.json").write_text(trust.model_dump_json(), encoding="utf-8")
        (tmp_path / "revision-evidence.json").write_text(
            json.dumps(
                {
                    "dependency_graph": issued.dependency_graph.model_dump(mode="json"),
                    "historical_basis": old.model_dump(mode="json"),
                    "initial_review": pending.model_dump(mode="json"),
                    "late_correction_review": corrected.model_dump(mode="json"),
                    "issued": issued.model_dump(mode="json"),
                    "api_historical_packet_current_status": previous,
                    "api_issued_packet_current_status": current,
                    "dashboard_successor": dashboard_payload["decision_superseded_by_ref"],
                    "idempotency": {
                        "exact_repeat_posts": 2,
                        "native_claim_updates": len(result.transition_records),
                        "independent_claim_updates": 0,
                        "native_packet_evaluations_across_initial_duplicate_and_correction": (
                            len(evaluated_packets)
                        ),
                        "outbox_records": len(notices),
                        "committed_recipient_rows": len(rows),
                        "outbox_state_after_reconciliation": "published",
                    },
                    "missing_consumer_refusal": "decision_basis_manifest_lineage_mismatch",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
