"""Exercise a bounded public objection against a verified released edition."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import localcontext
from fractions import Fraction
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import pytest
from _helpers.public_counterexample_competence import (
    DISTRICT_ADDRESS,
    PUBLIC_LEGAL_COHORT,
    PUBLIC_LEGAL_MEASURE,
    REGIONAL_ADDRESS,
    build_counterexample_competence_fixture,
    retain_counterexample_policy,
)

from polisyos.core.artifacts import Ed25519Signer, FileSystemCAS, KeyPair, load_core_json_artifact
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.quality.legal_action_applicability import resolve_current_legal_action
from polisyos.runtime.quality.public_counterexample import (
    PublicCounterexampleInput,
    PublicCounterexampleOwner,
    PublicCounterexampleScope,
    PublicCounterexampleUnavailableError,
    _assess,
    _Submission,
    retain_public_counterexample_scope,
)
from polisyos.scientist.governance.continuous import (
    load_lifecycle_bridge_result,
    resolve_governance_monitor_event,
)
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests.unit.runtime.http.test_public_export import (
    _TENANT,
    _build_publication_case,
    _issue_and_read,
    _prepare_and_authorize,
)
from tests.unit.scientist.evidence.claims import test_head_index

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.scientist.evidence.claims.models import ClaimLedger
    from polisyos.scientist.governance.continuous import GovernedPublicRecordOwner

_PUBLIC_GET = "/api/v1/public-decisions/verification"
_PUBLIC_INDEX = "/api/v1/public-decisions/index"
_PUBLIC_MEDIA = "application/vnd.polisyos.public-decision+json"
_VALIDITY_GET = "/api/v1/control/runs/packet-snapshot/decision-validity"
_SCOPE_ISSUER = "test-counterexample-custodian"
_REVIEWER = "test-independent-counterexample-reviewer"
_COVERAGE_CLAIM_ID = "snapshot-claim"
_OPEN_CLAIM = (
    "This trial's published coverage condition can be checked against its declared thresholds."
)


def test_public_counterexample_replays_exact_edition_with_independent_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_initialize = test_head_index._initialize_owner_from_ledger

    def initialize_coverage_ledger(
        *, ledger: ClaimLedger, owner, store, selected_packet: bool = False
    ):
        claim = ledger.claims[0].model_copy(update={"text": _OPEN_CLAIM})
        independent = claim.model_copy(
            update={
                "claim_id": "independent-claim",
                "text": "The program's other finding is outside the coverage objection.",
            }
        )
        exact_ledger = ledger.model_copy(update={"claims": [claim, independent]})
        return original_initialize(
            ledger=exact_ledger,
            owner=owner,
            store=store,
            selected_packet=selected_packet,
        )

    monkeypatch.setattr(
        test_head_index, "_initialize_owner_from_ledger", initialize_coverage_ledger
    )
    catalog_source = build_isolated_candidate_catalog(tmp_path)
    case = _build_publication_case(tmp_path / "publication", monkeypatch, catalog_source)
    _prepare_and_authorize(case)
    custodian, reviewer = KeyPair.generate(), KeyPair.generate()
    events = FileSystemCAS(tmp_path / "counterexample-cas")

    with case.client() as author:
        record_id, issued = _issue_and_read(case, author)
        headers = {"Authorization": f"Bearer {case.bearer}"}
        before = author.get(_VALIDITY_GET, headers=headers)
        assert before.status_code == 200 and before.json()["status"] == "active", before.text
        assert issued["public_document"]["ledger"]["current_claims"][0]["text"] == _OPEN_CLAIM
        publication = cast(
            "GovernedPublicRecordOwner",
            author.app.state.runtime_container.public_decision_verification_service.governed_owner,
        )
        binding = publication.resolve_selected_custody_binding(record_id)
        start = binding.published_at + timedelta(seconds=1)
        current = start
        scope = PublicCounterexampleScope(
            binding=binding,
            claim_id=_COVERAGE_CLAIM_ID,
            public_document_digest=issued["public_document_digest"],
            publication_issuer_id=issued["issuer_id"],
            scope_issuer_id=_SCOPE_ISSUER,
            reviewer_id=_REVIEWER,
            reviewer_public_key_pem=reviewer.public_pem().decode(),
            territory="north",
            cohort="open_trial",
            measure="service_coverage",
            covered=(True, True, False),
            baseline_minimum_percent=40,
            permitted_minimum_percents=(40, 67),
            submission_limit=3,
            valid_from=start,
            valid_until=start + timedelta(minutes=5),
        )
        scope_ref = retain_public_counterexample_scope(events, scope)
        owner = PublicCounterexampleOwner(
            publication=publication,
            store=events,
            journal_path=tmp_path / "history.sqlite3",
            scope_ref=scope_ref,
            scope_issuer_id=_SCOPE_ISSUER,
            scope_issuer_public_key_pem=custodian.public_pem().decode(),
            clock=lambda: current,
        )
        with pytest.raises(PublicCounterexampleUnavailableError, match="scope_unavailable"):
            owner.view(record_id)
        events.sign_artifact(
            scope_ref,
            Ed25519Signer(custodian.private_key),
            signer_identity=_SCOPE_ISSUER,
        )

        anonymous = author.get(_PUBLIC_GET, params={"record_id": record_id})
        assert anonymous.json()["public_document_digest"] == scope.public_document_digest
        view = owner.view(record_id)
        assert view.permitted_minimum_percents == (40, 67)
        observed = Fraction(view.covered_count, view.population)
        assert Fraction(view.baseline_minimum_percent, 100) <= observed < Fraction(67, 100)
        planned = PublicCounterexampleInput(
            territory=view.territory,
            cohort=view.cohort,
            minimum_percent=67,
            reproduced_count=view.covered_count,
            reproduced_population=view.population,
        )
        assessment = _Submission(
            scope_ref=scope_ref,
            record_id=record_id,
            receipt_digest="sha256:" + hashlib.sha256(b"coverage-assessment").hexdigest(),
            input=planned,
            submitted_at=current,
        )
        with localcontext() as decimal_context:
            decimal_context.prec = 1
            assert _assess(scope, assessment) == (
                "accepted",
                "signed_measurement_below_selected_bound",
            )
            assert _assess(
                scope,
                assessment.model_copy(
                    update={"input": planned.model_copy(update={"minimum_percent": 40})}
                ),
            ) == ("rejected", "selected_bound_satisfied")
        for replacement in ({"cohort": "closed"}, {"territory": "east"}, {"minimum_percent": 71}):
            with pytest.raises(PublicCounterexampleUnavailableError, match="input_unavailable"):
                owner.submit(record_id, planned.model_copy(update=replacement))
        with pytest.raises(PublicCounterexampleUnavailableError, match="scope_unavailable"):
            owner.submit("gpr_" + "x" * 32, planned)

        receipt = owner.submit(record_id, planned)
        comparison = owner.submit(record_id, planned.model_copy(update={"minimum_percent": 40}))
        assert receipt.status == comparison.status == "submitted"
        with pytest.raises(
            PublicCounterexampleUnavailableError, match="accepted_review_unavailable"
        ):
            owner.prepare_signature_review(record_id, receipt.receipt, directed_at=current)
        assert receipt.reason is None and receipt.reviewed_at is None
        assert owner.read(record_id, receipt.receipt) == receipt
        with pytest.raises(PublicCounterexampleUnavailableError, match="receipt_unavailable"):
            owner.read(record_id, "a" * 48)

        current += timedelta(seconds=2)
        unauthorized = owner.prepare_review(record_id, receipt.receipt)
        events.sign_artifact(
            unauthorized,
            Ed25519Signer(custodian.private_key),
            signer_identity=_REVIEWER,
        )
        with pytest.raises(PublicCounterexampleUnavailableError, match="signature_unavailable"):
            owner.retain_review(record_id, receipt.receipt, unauthorized)
        assert owner.read(record_id, receipt.receipt) == receipt
        current += timedelta(seconds=1)
        accepted = owner.prepare_review(record_id, receipt.receipt)
        control = owner.prepare_review(record_id, comparison.receipt)
        assert load_core_json_artifact(events, accepted)["verdict"] == "accepted"
        assert load_core_json_artifact(events, control)["verdict"] == "rejected"
        for selected in (accepted, control):
            events.sign_artifact(
                selected,
                Ed25519Signer(reviewer.private_key),
                signer_identity=_REVIEWER,
            )
        with pytest.raises(PublicCounterexampleUnavailableError, match="review_unavailable"):
            owner.retain_review(record_id, receipt.receipt, control)

        completed = owner.retain_review(record_id, receipt.receipt, accepted)
        assert owner.retain_review(record_id, receipt.receipt, accepted) == completed
        assert completed.status == "accepted" and completed.reviewed_at == current
        assert completed.submitted_at == receipt.submitted_at
        assert owner.retain_review(record_id, comparison.receipt, control).status == "rejected"
        with pytest.raises(
            PublicCounterexampleUnavailableError, match="accepted_review_unavailable"
        ):
            owner.prepare_signature_review(record_id, comparison.receipt, directed_at=current)

        service = author.app.state.runtime_container.control_service
        assert author.get(_VALIDITY_GET, headers=headers).json()["status"] == "active"
        current += timedelta(milliseconds=500)
        for invalid_time in (start, current + timedelta(seconds=1), current.replace(tzinfo=None)):
            with pytest.raises(
                PublicCounterexampleUnavailableError, match="signature_review_time_unavailable"
            ):
                owner.prepare_signature_review(record_id, receipt.receipt, directed_at=invalid_time)
        order_ref = owner.prepare_signature_review(record_id, receipt.receipt, directed_at=current)
        assert (
            owner.prepare_signature_review(record_id, receipt.receipt, directed_at=current)
            == order_ref
        )
        publisher_key = case.publisher.public_pem().decode()
        other_order_ref = owner.prepare_signature_review(
            record_id, receipt.receipt, directed_at=current - timedelta(milliseconds=250)
        )
        events.sign_artifact(
            other_order_ref,
            Ed25519Signer(reviewer.private_key),
            signer_identity=scope.publication_issuer_id,
        )
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            with pytest.raises(
                PublicCounterexampleUnavailableError, match="publication_signer_unavailable"
            ):
                owner.publish_signature_review(
                    record_id,
                    receipt.receipt,
                    other_order_ref,
                    publisher_public_key_pem=reviewer.public_pem().decode(),
                    lifecycle_publisher=service.publish_published_signature_custody_event,
                )
            with pytest.raises(PublicCounterexampleUnavailableError, match="signature_unavailable"):
                owner.publish_signature_review(
                    record_id,
                    receipt.receipt,
                    order_ref,
                    publisher_public_key_pem=publisher_key,
                    lifecycle_publisher=service.publish_published_signature_custody_event,
                )
            events.sign_artifact(
                order_ref,
                Ed25519Signer(case.publisher.private_key),
                signer_identity=scope.publication_issuer_id,
            )
            with pytest.raises(PublicCounterexampleUnavailableError, match="signature_unavailable"):
                owner.publish_signature_review(
                    record_id,
                    receipt.receipt,
                    order_ref,
                    publisher_public_key_pem=reviewer.public_pem().decode(),
                    lifecycle_publisher=service.publish_published_signature_custody_event,
                )

            def publish():
                return owner.publish_signature_review(
                    record_id,
                    receipt.receipt,
                    order_ref,
                    publisher_public_key_pem=publisher_key,
                    lifecycle_publisher=service.publish_published_signature_custody_event,
                )

            signer_review = publish()
            assert publish() == signer_review
            published = resolve_governance_monitor_event(
                case.context.store,
                signer_review.monitor_event_ref,
            ).event
            lifecycle = load_lifecycle_bridge_result(
                case.context.store,
                signer_review.lifecycle_bridge_result_ref,
            )
            outbox = service.list_control_outbox(limit=30)
            [dispatch] = [
                row
                for row in outbox.events
                if row.topic == "control.decision_validity.published_signature_custody"
            ]
        assert completed.reviewed_at < published.occurred_at == current
        assert published.occurred_at < binding.published_at + timedelta(
            seconds=binding.staleness_after_seconds,
        )
        assert published.metadata["accepted_scientific_review_ref"] == accepted.model_dump(
            mode="json"
        )
        assert published.metadata["signature_review_order_ref"] == order_ref.model_dump(mode="json")
        assert published.metadata["scientific_reviewed_at"] == completed.reviewed_at.isoformat()
        assert dispatch.payload["monitor_event_ref"] == signer_review.monitor_event_ref.model_dump(
            mode="json"
        )
        assert published.affected_claim_ids == [scope.claim_id]
        assert lifecycle.public_revision_state.affected_claim_ids == [scope.claim_id]
        assert lifecycle.public_revision_state.unaffected_claim_ids == ["independent-claim"]
        assert lifecycle.reissue_packet is None and lifecycle.owner_event_outcome is None
        insufficient = owner.submit(
            record_id,
            planned.model_copy(update={"reproduced_count": None, "reproduced_population": None}),
        )
        selection = owner.prepare_review(record_id, insufficient.receipt)
        events.sign_artifact(
            selection,
            Ed25519Signer(reviewer.private_key),
            signer_identity=_REVIEWER,
        )
        assert (
            owner.retain_review(record_id, insufficient.receipt, selection).status == "insufficient"
        )
        with pytest.raises(PublicCounterexampleUnavailableError, match="scope_full"):
            owner.submit(record_id, planned)

    with case.client() as fresh:
        new_publication = cast(
            "GovernedPublicRecordOwner",
            fresh.app.state.runtime_container.public_decision_verification_service.governed_owner,
        )
        reopened = replace(owner, publication=new_publication)
        assert reopened.read(record_id, receipt.receipt) == completed
        current_validity = fresh.get(_VALIDITY_GET, headers=headers)
        assert current_validity.status_code == 200
        assert current_validity.json()["status"] == "review_required"
        assert current_validity.json()["superseded_by_ref"] is None
        edition = fresh.get(_PUBLIC_GET, params={"record_id": record_id}).json()
        assert edition["public_document_digest"] == issued["public_document_digest"]
        assert edition["dimensions"]["current_authority"] == "not_established"
        assert new_publication._revoke_public_read_closure_for_test(record_id) is True
        with pytest.raises(PublicCounterexampleUnavailableError, match="scope_unavailable"):
            reopened.publish_signature_review(
                record_id,
                receipt.receipt,
                order_ref,
                publisher_public_key_pem=publisher_key,
                lifecycle_publisher=fresh.app.state.runtime_container.control_service.publish_published_signature_custody_event,
            )
        with pytest.raises(PublicCounterexampleUnavailableError, match="scope_unavailable"):
            reopened.read(record_id, receipt.receipt)
        with pytest.raises(PublicCounterexampleUnavailableError, match="scope_unavailable"):
            reopened.submit(record_id, planned)

    result = {
        "record_id": record_id,
        "original_public_document_digest": issued["public_document_digest"],
        "local_observation": {"covered": view.covered_count, "population": view.population},
        "baseline_percent": view.baseline_minimum_percent,
        "variant_percent": planned.minimum_percent,
        "pending": receipt.status,
        "reviewed": completed.status,
        "signer_review": {
            "before": before.json()["status"],
            "after": current_validity.json()["status"],
            "affected_claim_ids": lifecycle.public_revision_state.affected_claim_ids,
            "unaffected_claim_ids": lifecycle.public_revision_state.unaffected_claim_ids,
            "monitor_event_ref": signer_review.monitor_event_ref.model_dump(mode="json"),
            "lifecycle_bridge_result_ref": signer_review.lifecycle_bridge_result_ref.model_dump(
                mode="json"
            ),
            "signed_order_ref": signer_review.order_ref.model_dump(mode="json"),
            "scientific_reviewed_at": completed.reviewed_at.isoformat(),
            "publisher_directed_at": published.occurred_at.isoformat(),
            "lifecycle_outbox_records": 1,
            "historical_digest": edition["public_document_digest"],
        },
        "rejected_wrong_review_or_scope": True,
        "fresh_read": True,
        "revoked_read_and_submit": "refused",
    }
    (tmp_path / "counterexample-evidence.json").write_text(json.dumps(result, indent=2))


class _LocalCounterexampleRules:
    """Evaluate the repository's exact Rego in the ordinary middleware."""

    async def check(self, authz_input):
        import asyncio
        import subprocess
        from pathlib import Path

        from polisyos.core.security.authz import AuthzDecision, AuthzResult

        policy = Path(__file__).resolve().parents[3] / "ops/policy/policies"
        result = await asyncio.to_thread(
            subprocess.run,
            [
                "opa",
                "eval",
                "--format=raw",
                "--stdin-input",
                "--data",
                str(policy),
                "data.polisyos.authz.decision.allow",
            ],
            input=json.dumps(authz_input.to_opa_input()),
            text=True,
            capture_output=True,
            check=True,
        )
        return AuthzResult(
            decision=AuthzDecision.ALLOW if result.stdout.strip() == "true" else AuthzDecision.DENY,
            policy="polisyos/authz/decision",
        )


def test_exact_non_author_appointment_can_submit_and_read_local_counterexample(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shutil import which

    from polisyos.core.security.identity import PolicyOSRole
    from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
    from polisyos.runtime.http.permissions import RuntimePermission, permissions_for_roles
    from polisyos.runtime.quality.public_counterexample import (
        CounterexampleParticipant,
        PublicCounterexampleCommand,
    )
    from tests.unit.runtime.http.test_runtime_api_authz import _claims, _fixture_bearer

    if which("opa") is None:
        pytest.skip("The local profile requires the OPA executable")

    route = "/api/v1/public-decisions/counterexamples"
    receipt_name = "X-PolicyOS-Counterexample-Receipt"
    permission = RuntimePermission.PUBLIC_COUNTEREXAMPLES_PARTICIPATE
    assert permission not in permissions_for_roles(frozenset(PolicyOSRole))
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    events = FileSystemCAS(tmp_path / "participation")
    policy_ref = retain_counterexample_policy(events)
    initialize = test_head_index._initialize_owner_from_ledger

    def bind_policy_to_real_claim(
        *, ledger: ClaimLedger, owner, store, selected_packet: bool = False
    ):
        assert retain_counterexample_policy(store) == policy_ref
        selected = ledger.claims[0]
        claim = selected.model_copy(
            update={"text": _OPEN_CLAIM, "evidence_refs": [*selected.evidence_refs, policy_ref]}
        )
        neighbor = selected.model_copy(
            update={
                "claim_id": "independent-claim",
                "text": "The program's other finding is outside the coverage objection.",
            }
        )
        return initialize(
            ledger=ledger.model_copy(update={"claims": [claim, neighbor]}),
            owner=owner,
            store=store,
            selected_packet=selected_packet,
        )

    monkeypatch.setattr(test_head_index, "_initialize_owner_from_ledger", bind_policy_to_real_claim)
    catalog_source = build_isolated_candidate_catalog(tmp_path)
    case = _build_publication_case(tmp_path / "run", monkeypatch, catalog_source)
    alias = "appointed-coverage-trial-v1"
    _prepare_and_authorize(case, discoverable_alias=alias)
    participant_claims = _claims(
        tenant_id=_TENANT,
        cell_id=case.cell_id,
        jti="local-participant",
        roles=frozenset({PolicyOSRole.VIEWER}),
    ).model_copy(update={"sub": "independent-participant"})
    wrong_claims = participant_claims.model_copy(
        update={"sub": "another-participant", "jti": "other"}
    )
    other_bearer = _fixture_bearer("another-participant")
    participant_bearer = _fixture_bearer("independent-participant")
    case.provider.put_claim(participant_bearer, participant_claims)
    case.provider.put_claim(other_bearer, wrong_claims)
    user = {"Authorization": f"Bearer {participant_bearer}"}
    other = {"Authorization": f"Bearer {other_bearer}"}
    author = {"Authorization": f"Bearer {case.bearer}"}

    def identity(claims):
        return CounterexampleParticipant(
            issuer=claims.iss,
            audience=claims.aud,
            subject=claims.sub,
            tenant_id=claims.tenant_id,
            cell_id=case.cell_id,
        )

    custodian, reviewer = KeyPair.generate(), KeyPair.generate()
    with case.client() as normal:
        assert route not in normal.app.openapi()["paths"]
        record_id, issued = _issue_and_read(case, normal)
        publication = (
            normal.app.state.runtime_container.public_decision_verification_service.governed_owner
        )
        binding = publication.resolve_selected_custody_binding(record_id)
        clock = binding.published_at + timedelta(seconds=1)
        initially_observed = clock
        legal = build_counterexample_competence_fixture(
            events, tmp_path / "lex", policy_ref, observed_at=clock
        )
        legal_trust = legal.initial_trust
        scope = PublicCounterexampleScope(
            binding=binding,
            claim_id=_COVERAGE_CLAIM_ID,
            public_document_digest=issued["public_document_digest"],
            publication_issuer_id=issued["issuer_id"],
            scope_issuer_id=_SCOPE_ISSUER,
            reviewer_id=_REVIEWER,
            reviewer_public_key_pem=reviewer.public_pem().decode(),
            participant=identity(participant_claims),
            measure=PUBLIC_LEGAL_MEASURE,
            territory="north",
            cohort=PUBLIC_LEGAL_COHORT,
            covered=(True, False, True, False),
            baseline_minimum_percent=40,
            permitted_minimum_percents=(40, 70),
            disclose_signature_review=True,
            competence=legal.selection,
            valid_from=clock,
            valid_until=legal.expiry_observed_at + timedelta(hours=1),
        )
        scope_ref = retain_public_counterexample_scope(events, scope)
        events.sign_artifact(
            scope_ref, Ed25519Signer(custodian.private_key), signer_identity=_SCOPE_ISSUER
        )
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            source_bytes = case.context.store.get_bytes(binding.decision_packet_ref)
        assert str(binding.decision_packet_ref.artifact_id) == (
            "sha256:" + hashlib.sha256(source_bytes).hexdigest()
        )
        (tmp_path / "selected-source.json").write_bytes(source_bytes)
        attachment = normal.get(
            _PUBLIC_GET, headers={"Accept": _PUBLIC_MEDIA}, params={"record_id": record_id}
        )
        assert attachment.status_code == 200
        assert "sha256:" + hashlib.sha256(attachment.content).hexdigest() == (
            scope.public_document_digest
        )
        (tmp_path / "verified-public-document.json").write_bytes(attachment.content)

    journal_path = tmp_path / "http-receipts.sqlite3"

    def configure(live):
        live._synthetic_public_read_root_custody_for_tests = True
        return PublicCounterexampleOwner(
            publication=live,
            store=events,
            journal_path=journal_path,
            scope_ref=scope_ref,
            scope_issuer_id=_SCOPE_ISSUER,
            scope_issuer_public_key_pem=custodian.public_pem().decode(),
            clock=lambda: clock,
            competence_trust=legal_trust,
        )

    def appointments(client):
        client.app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
            [
                (
                    (claims.iss, claims.aud, claims.sub, claims.tenant_id, case.cell_id),
                    (permission,),
                )
                for claims in (participant_claims, wrong_claims)
            ]
        )

    params = {"record_id": record_id}
    with case.client(
        counterexample_factory=configure, opa_client=_LocalCounterexampleRules()
    ) as app:
        appointments(app)
        schema = app.app.openapi()["paths"][route]
        assert schema["post"]["x-polisyos-action-permission"] == permission.value
        assert (
            app.get(_PUBLIC_GET, params=params).json()["public_document_digest"]
            == scope.public_document_digest
        )
        view = app.get(route, headers=user, params=params)
        assert view.status_code == 200, view.text
        known = view.json()
        assert known["covered_count"] == 2 and known["population"] == 4
        command = PublicCounterexampleCommand(
            record_id=record_id,
            public_document_digest=scope.public_document_digest,
            candidate=PublicCounterexampleInput(
                territory=known["territory"],
                cohort=known["cohort"],
                minimum_percent=70,
                reproduced_count=known["covered_count"],
                reproduced_population=known["population"],
            ),
        ).model_dump(mode="json")
        assert app.post(route, json=command).status_code == 401
        assert app.post(route, headers=author, json=command).status_code == 403
        assert app.post(route, headers=other, json=command).status_code == 404
        assert (
            app.post(
                "/api/v1/runs/packet-snapshot/scenarios",
                headers=user,
                json={},
            ).status_code
            == 403
        )
        for changed in (
            {**command, "public_document_digest": "sha256:" + "0" * 64},
            {**command, "record_id": "gpr_" + "0" * 32},
            {**command, "candidate": {**command["candidate"], "cohort": "closed"}},
        ):
            refused = app.post(route, headers=user, json=changed)
            assert refused.status_code == 404
            assert refused.json()["code"] == "public_counterexample_unavailable"
            assert receipt_name not in refused.headers

        accepted_query = app.post(route, headers=user, json=command)
        assert accepted_query.status_code == 201, accepted_query.text
        assert accepted_query.headers["cache-control"] == "no-store"
        assert (
            accepted_query.json()["status"] == "submitted"
            and "receipt" not in accepted_query.json()
        )
        receipt = accepted_query.headers[receipt_name]
        assert len(receipt) == 48
        assert (
            app.get(route, headers={**other, receipt_name: receipt}, params=params).status_code
            == 404
        )
        owner = app.app.state.runtime_container.public_counterexample_owner
        clock += timedelta(seconds=1)
        selection = owner.prepare_review(record_id, receipt)
        events.sign_artifact(
            selection, Ed25519Signer(reviewer.private_key), signer_identity=_REVIEWER
        )
        scientific_review = owner.retain_review(record_id, receipt, selection)
        assert scientific_review.status == "accepted"
        pre_signature = app.get(route, headers={**user, receipt_name: receipt}, params=params)
        assert pre_signature.status_code == 200, pre_signature.text
        assert "signature_review" not in pre_signature.json()
        previous_route = pre_signature.json()["competence"]
        assert previous_route["status"] == "available", previous_route
        assert previous_route["reason"] == "verified_local_recipient"
        assert previous_route["recipient"]["address"] == DISTRICT_ADDRESS
        assert Fraction(command["candidate"]["reproduced_count"], known["population"]) < Fraction(
            command["candidate"]["minimum_percent"], 100
        )
        assert app.get(_VALIDITY_GET, headers=author).json()["status"] == "active"
        clock += timedelta(seconds=1)
        order_ref = owner.prepare_signature_review(record_id, receipt, directed_at=clock)
        events.sign_artifact(
            order_ref,
            Ed25519Signer(case.publisher.private_key),
            signer_identity=scope.publication_issuer_id,
        )
        service = app.app.state.runtime_container.control_service
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            custody = owner.publish_signature_review(
                record_id,
                receipt,
                order_ref,
                publisher_public_key_pem=case.publisher.public_pem().decode(),
                lifecycle_publisher=service.publish_published_signature_custody_event,
            )
            bridge = load_lifecycle_bridge_result(
                case.context.store, custody.lifecycle_bridge_result_ref
            )
        assert bridge.public_revision_state.affected_claim_ids == [scope.claim_id]

    with case.client(
        counterexample_factory=configure, opa_client=_LocalCounterexampleRules()
    ) as fresh:
        appointments(fresh)
        discovered = fresh.get(_PUBLIC_INDEX, params={"alias": alias})
        assert discovered.status_code == 200, discovered.text
        assert discovered.json()["record_id"] == record_id
        assert (
            discovered.json()["promoted_record"]["public_document_digest"]
            == scope.public_document_digest
        )
        assert fresh.get(_VALIDITY_GET).status_code == 401
        checked = fresh.get(route, headers={**user, receipt_name: receipt}, params=params)
        assert checked.status_code == 200, checked.text
        assert checked.json()["status"] == "accepted"
        assert checked.json()["authority_purpose"] == "scientific_review_only"
        assert "receipt" not in checked.json()
        assert checked.json()["competence"]["recipient"]["address"] == DISTRICT_ADDRESS
        claim_handle = next(
            claim["claim_id"]
            for claim in issued["public_document"]["ledger"]["current_claims"]
            if claim["text"] == _OPEN_CLAIM
        )
        projected = checked.json()["signature_review"]
        assert projected == {
            "claim_handle": claim_handle,
            "disposition": "review_required",
            "directed_at": clock.isoformat().replace("+00:00", "Z"),
        }
        assert scope.claim_id not in checked.text and "sha256:" not in checked.text
        validity = fresh.get(_VALIDITY_GET, headers=author)
        assert validity.status_code == 200 and validity.json()["status"] == "review_required"
        assert validity.json()["superseded_by_ref"] is None
        with closing(sqlite3.connect(journal_path)) as connection, connection:
            (original,) = connection.execute(
                "SELECT exact_result FROM counterexample_signature_reviews"
            ).fetchone()
            changed = json.loads(original)
            changed["result"]["monitor_event_ref"] = changed["result"][
                "lifecycle_bridge_result_ref"
            ]
            connection.execute(
                "UPDATE counterexample_signature_reviews SET exact_result=?",
                (json.dumps(changed),),
            )
        corrupt = fresh.get(route, headers={**user, receipt_name: receipt}, params=params)
        assert corrupt.status_code == 404 and "signature_review" not in corrupt.json()
        with closing(sqlite3.connect(journal_path)) as connection, connection:
            connection.execute(
                "UPDATE counterexample_signature_reviews SET exact_result=?",
                (original,),
            )
    clock = legal.successor_known_at
    legal_trust = legal.successor_trust
    with case.client(
        counterexample_factory=configure, opa_client=_LocalCounterexampleRules()
    ) as moved:
        appointments(moved)
        successor = moved.get(route, headers={**user, receipt_name: receipt}, params=params)
        assert successor.status_code == 200, successor.text
        successor_route = successor.json()["competence"]
        assert successor_route["status"] == "available", successor_route
        assert successor_route["recipient"]["address"] == REGIONAL_ADDRESS
        assert successor_route["as_of"] > previous_route["as_of"]
        assert successor.json()["reviewed_at"] == checked.json()["reviewed_at"]
        assert successor.json()["signature_review"] == checked.json()["signature_review"]
        assert (
            moved.get(_PUBLIC_GET, headers={"Accept": _PUBLIC_MEDIA}, params=params).content
            == attachment.content
        )

    withheld_checks = {}
    for label, legal_clock, trust in (
        ("contested", legal.conflict_known_at, legal.conflict_trust),
        ("unavailable", legal.expiry_observed_at, legal.successor_trust),
    ):
        clock = legal_clock
        legal_trust = trust
        with case.client(
            counterexample_factory=configure, opa_client=_LocalCounterexampleRules()
        ) as denied:
            appointments(denied)
            response = denied.get(route, headers={**user, receipt_name: receipt}, params=params)
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["status"] == "accepted"
            assert payload["reviewed_at"] == checked.json()["reviewed_at"]
            assert payload["competence"]["status"] == label, payload
            expected = (
                "legal_acts_conflict" if label == "contested" else "legal_issuer_delegation_expired"
            )
            assert payload["competence"]["reason"] == expected
            assert "recipient" not in payload["competence"]
            assert "signature_review" not in payload
            with pytest.raises(
                PublicCounterexampleUnavailableError, match="competence_unavailable"
            ):
                denied.app.state.runtime_container.public_counterexample_owner.prepare_signature_review(
                    record_id, receipt, directed_at=clock
                )
            assert (
                denied.get(_PUBLIC_GET, headers={"Accept": _PUBLIC_MEDIA}, params=params).content
                == attachment.content
            )
            withheld_checks[label] = payload
            if label == "unavailable":
                assert payload["competence"]["as_of"] > clock.date().isoformat()

    historical_scope_ref = scope_ref
    wrong_policy = retain_counterexample_policy(events, profile="1.1")
    assert wrong_policy.artifact_id == policy_ref.artifact_id
    assert wrong_policy.manifest_profile_sha256 != policy_ref.manifest_profile_sha256
    wrong_legal = build_counterexample_competence_fixture(
        events, tmp_path / "foreign-edition-lex", wrong_policy, observed_at=initially_observed
    )
    clock = initially_observed + timedelta(seconds=2)
    same_calendar = resolve_current_legal_action(
        events,
        corpus_ref=wrong_legal.selection.corpus_ref,
        target=wrong_legal.selection.target,
        known_at=clock,
        as_of=clock.astimezone(ZoneInfo(legal.selection.time_zone)).date(),
        trust=wrong_legal.initial_trust,
    )
    assert same_calendar.competence_status == "verified"
    for label, selected_competence in (
        ("foreign_policy_profile", wrong_legal.selection),
        ("withheld", legal.selection.model_copy(update={"disclose_route": False})),
    ):
        selected_scope = scope.model_copy(update={"competence": selected_competence})
        scope_ref = retain_public_counterexample_scope(events, selected_scope)
        events.sign_artifact(
            scope_ref, Ed25519Signer(custodian.private_key), signer_identity=_SCOPE_ISSUER
        )
        legal_trust = (
            wrong_legal.initial_trust if label == "foreign_policy_profile" else legal.initial_trust
        )
        with case.client(
            counterexample_factory=configure, opa_client=_LocalCounterexampleRules()
        ) as limited:
            appointments(limited)
            received = limited.post(route, headers=user, json=command)
            assert received.status_code == 201, received.text
            allowed_receipt = received.headers[receipt_name]
            response = limited.get(
                route, headers={**user, receipt_name: allowed_receipt}, params=params
            )
            assert response.status_code == 200, response.text
            restriction = response.json()["competence"]
            assert restriction["status"] == (
                "unavailable" if label == "foreign_policy_profile" else label
            )
            expected = (
                "competence_evidence_unavailable"
                if label == "foreign_policy_profile"
                else "route_disclosure_not_approved"
            )
            assert restriction["reason"] == expected
            assert "recipient" not in restriction and "signature_review" not in response.json()
            withheld_checks[label] = response.json()

    scope_ref = historical_scope_ref
    legal_trust = legal.successor_trust
    clock = scope.valid_until
    with case.client(
        counterexample_factory=configure, opa_client=_LocalCounterexampleRules()
    ) as fresh:
        appointments(fresh)
        assert (
            fresh.get(route, headers={**user, receipt_name: receipt}, params=params).status_code
            == 404
        )
        assert fresh.post(route, headers=user, json=command).status_code == 404
        still_public = fresh.get(_PUBLIC_GET, params=params)
        assert still_public.json()["public_document_digest"] == scope.public_document_digest
        assert still_public.json()["dimensions"]["current_authority"] == "not_established"
        historical_file = fresh.get(_PUBLIC_GET, headers={"Accept": _PUBLIC_MEDIA}, params=params)
        assert historical_file.content == attachment.content

    (tmp_path / "appointed-signature-review-evidence.json").write_text(
        json.dumps(
            {
                "record_id": record_id,
                "profile": "v33-isolated-appointed-coverage-publication",
                "case": "packet-snapshot",
                "exact_source_ref": binding.decision_packet_ref.model_dump(mode="json"),
                "public_lookup": discovered.json(),
                "native_author_validity": {"before": "active", "after": validity.json()["status"]},
                "anonymous_protected_validity": 401,
                "foreign_appointment_with_valid_receipt": 404,
                "publication_digest": scope.public_document_digest,
                "measure": scope.measure,
                "territory": scope.territory,
                "cohort": scope.cohort,
                "scope_ref": scope_ref.model_dump(mode="json"),
                "scientific_review_ref": selection.model_dump(mode="json"),
                "signature_review": custody.model_dump(mode="json"),
                "affected_claim_ids": bridge.public_revision_state.affected_claim_ids,
                "fresh_appointed_receipt": checked.json(),
                "fresh_protected_validity": validity.json()["status"],
                "fresh_public_authority": still_public.json()["dimensions"]["current_authority"],
                "competent_before": previous_route,
                "competent_after": successor_route,
                "competence_refusals": withheld_checks,
            },
            indent=2,
        )
    )
