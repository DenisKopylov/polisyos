"""Exercise the counterexample consumer on the exact native local data-only release."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from shutil import which
from typing import TYPE_CHECKING

import pytest
from _helpers.public_counterexample_competence import (
    DISTRICT_ADDRESS,
    PUBLIC_LEGAL_MEASURE,
    REGIONAL_ADDRESS,
    build_counterexample_competence_fixture,
    retain_counterexample_policy,
)

from polisyos.core.artifacts import (
    Ed25519Signer,
    Ed25519Verifier,
    FileSystemCAS,
    KeyPair,
    PutOptions,
    load_core_json_artifact,
    read_core_json_artifact_bytes,
)
from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
from polisyos.core.security.identity import PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.quality.local_data_only_test import LocalDataOnlyTestEligibility
from polisyos.runtime.quality.public_counterexample import (
    CounterexampleParticipant,
    PublicCounterexampleCommand,
    PublicCounterexampleInput,
    PublicCounterexampleOwner,
    PublicCounterexampleScope,
    PublicCounterexampleUnavailableError,
    retain_public_counterexample_scope,
)
from polisyos.scientist.governance.continuous import load_lifecycle_bridge_result
from polisyos.scientist.policy_design.current_policy_inputs import (
    PolicyDeliveryJournal,
    PolicyPopulation,
    load_policy_input,
)
from tests.unit.runtime.http.test_local_data_only_publication import (
    prepare_local_data_only_case,
    read_local_data_only_roles,
)
from tests.unit.runtime.http.test_public_export import (
    _PUBLIC_DOCUMENT_REQUEST,
    _TENANT,
    _issue_and_read,
    _prepare_and_authorize,
)
from tests.unit.runtime.http.test_runtime_api_authz import _claims, _fixture_bearer
from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.scientist.governance.continuous import (
        GovernedPublicRecordOwner,
        LocalDataOnlyPublication,
    )
    from tests.unit.runtime.http.test_public_export import _PublicationCase

_ALIAS = "local-district-coverage-objection"
_PUBLIC_INDEX = "/api/v1/public-decisions/index"
_PUBLIC_GET = "/api/v1/public-decisions/verification"
_COUNTEREXAMPLES = "/api/v1/public-decisions/counterexamples"
_RECEIPT = "X-PolicyOS-Counterexample-Receipt"


def test_appointed_counterexample_consumes_same_native_data_only_edition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_same_edition_local_data_only_counterexample(tmp_path, monkeypatch)


def run_same_edition_local_data_only_counterexample(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before_intake: Callable[[_PublicationCase, LocalDataOnlyPublication, str], None] | None = None,
) -> None:
    """Observe same-edition receipt, independent review and lawful recipient succession."""
    if which("opa") is None:
        pytest.skip("The local counterexample appointment requires the OPA executable")
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    opa = _LocalPolicy()
    case, selected, comparison = prepare_local_data_only_case(
        tmp_path / "release", monkeypatch, evidence_factory=retain_counterexample_policy
    )
    selected = selected.model_copy(update={"valid_until": datetime.now(UTC) + timedelta(days=4)})
    enrollment = case.config["local_data_only"]
    assert isinstance(enrollment, dict)
    enrollment["views"] = [selected.model_dump(mode="json")]
    case.config_path.write_text(json.dumps(case.config))
    draft = _prepare_and_authorize(
        case, discoverable_alias=_ALIAS, local_view=selected, opa_client=opa
    )

    events = FileSystemCAS(tmp_path / "receipt-cas")
    policy_ref = retain_counterexample_policy(events)
    custodian, reviewer = KeyPair.generate(), KeyPair.generate()
    scope_issuer, reviewer_id = "local-coverage-custodian", "independent-coverage-reviewer"
    participant_bearer = _fixture_bearer("data-only-participant")
    other_bearer = _fixture_bearer("data-only-neighbor")
    principal = _claims(
        tenant_id=_TENANT,
        cell_id=case.cell_id,
        jti=participant_bearer,
        roles=frozenset({PolicyOSRole.VIEWER}),
    ).model_copy(update={"sub": "data-only-participant"})
    other = principal.model_copy(update={"sub": "data-only-neighbor", "jti": other_bearer})
    case.provider.put_claim(participant_bearer, principal)
    case.provider.put_claim(other_bearer, other)
    user_headers = {"Authorization": f"Bearer {participant_bearer}"}
    permission = RuntimePermission.PUBLIC_COUNTEREXAMPLES_PARTICIPATE
    participant = CounterexampleParticipant(
        issuer=principal.iss,
        audience=principal.aud,
        subject=principal.sub,
        tenant_id=_TENANT,
        cell_id=case.cell_id,
    )

    def appoint(client: TestClient) -> None:
        client.app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
            [
                ((claims.iss, claims.aud, claims.sub, _TENANT, case.cell_id), (permission,))
                for claims in (principal, other)
            ]
        )

    with case.client(synthetic_root_custody=False, opa_client=opa) as issuing:
        role_views = read_local_data_only_roles(case, selected, issuing)
        policy_view = f"/api/v1/artifacts/{selected.decision_packet_ref.artifact_id}/policy-view"
        exact_profile = {
            "manifest_profile_sha256": selected.decision_packet_ref.manifest_profile_sha256
        }
        role_claim = principal.model_copy(
            update={"sub": "data-only-policy-inspector", "roles": frozenset({PolicyOSRole.ANALYST})}
        )
        role_bearer = _fixture_bearer("data-only-policy-inspector")
        role_headers = {"Authorization": f"Bearer {role_bearer}"}

        def read_current_role(role: PolicyOSRole) -> dict[str, object]:
            case.provider.put_claim(
                role_bearer,
                role_claim.model_copy(update={"roles": frozenset({role}), "jti": role_bearer}),
            )
            response = issuing.get(policy_view, params=exact_profile, headers=role_headers)
            assert response.status_code == 200, response.text
            return response.json()

        reviewer_view = read_current_role(PolicyOSRole.ANALYST)
        original_expert_view = read_current_role(PolicyOSRole.ADMIN)
        downgraded_view = read_current_role(PolicyOSRole.VIEWER)
        assert original_expert_view == role_views["expert"]
        assert downgraded_view == role_views["reader"]
        assert reviewer_view["audience"] == "reviewer"
        assert "constraint_notes" in reviewer_view
        assert set(reviewer_view) - set(downgraded_view) == {"constraint_notes"}
        assert set(original_expert_view) - set(reviewer_view) == {"assumptions", "selected_brief"}
        assert reviewer_view["selected_packet"] == original_expert_view["selected_packet"]
        assert reviewer_view["selected_bundle"] == original_expert_view["selected_bundle"]
        role_views["reviewer"] = reviewer_view
        role_views["expert_to_reader_replay"] = downgraded_view
        record_id, issued = _issue_and_read(case, issuing)
        params = {"record_id": record_id}
        lookup = issuing.get(_PUBLIC_INDEX, params={"alias": _ALIAS})
        assert lookup.status_code == 200 and lookup.json()["record_id"] == record_id
        attachment = issuing.get(_PUBLIC_GET, params=params, headers=_PUBLIC_DOCUMENT_REQUEST)
        assert attachment.status_code == 200
        assert attachment.json() == issued["public_document"] == draft["public_document"]
        public_digest = "sha256:" + hashlib.sha256(attachment.content).hexdigest()
        assert public_digest == issued["public_document_digest"]
        document = attachment.json()
        assert document["local_data_only"]["authority"] == {
            "status": "empty",
            "authoritative_for": [],
        }
        publication = (
            issuing.app.state.runtime_container.public_decision_verification_service.governed_owner
        )
        assert publication is not None
        binding = publication.resolve_selected_custody_binding(record_id)
        assert binding.decision_packet_ref == selected.decision_packet_ref
        assert binding.affected_claim_ids == (selected.claim_id,)
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            retained = case.context.store
            exact_packet = read_core_json_artifact_bytes(retained, binding.decision_packet_ref)
            eligibility = LocalDataOnlyTestEligibility.model_validate_json(
                read_core_json_artifact_bytes(retained, selected.eligibility_ref)
            )
            assert eligibility.comparison_ref == comparison
            observation = eligibility.observation
            population = load_policy_input(retained, PolicyPopulation, observation.population_ref)
            journal = load_policy_input(retained, PolicyDeliveryJournal, observation.journal_ref)
        cohort = {
            row.case_id
            for row in population.cases
            if row.scope == observation.scope and row.arrived_on <= observation.observed_through
        }
        deliveries = {row.case_id: row for row in journal.records if row.case_id in cohort}
        assert cohort == deliveries.keys()
        covered = tuple(
            (completed := deliveries[case_id].completed_on) is not None
            and completed <= observation.observed_through
            for case_id in sorted(cohort)
        )
        assert (sum(covered), len(covered)) == (180, 250)
        assert document["local_data_only"]["source"]["coordinates"] == {
            "district": observation.scope.district,
            "group": observation.scope.group,
            "channel": observation.scope.channel,
        }

    if before_intake is not None:
        before_intake(case, selected, record_id)

    initial_clock = binding.published_at + timedelta(seconds=1)
    clock = initial_clock
    legal = build_counterexample_competence_fixture(
        events, tmp_path / "lex", policy_ref, observed_at=clock, cohort=observation.scope.group
    )
    legal_trust = legal.initial_trust
    assert legal.successor_known_at < selected.valid_until
    scope = PublicCounterexampleScope(
        binding=binding,
        claim_id=selected.claim_id,
        public_document_digest=public_digest,
        publication_issuer_id=issued["issuer_id"],
        scope_issuer_id=scope_issuer,
        reviewer_id=reviewer_id,
        reviewer_public_key_pem=reviewer.public_pem().decode(),
        participant=participant,
        measure=PUBLIC_LEGAL_MEASURE,
        territory=observation.scope.district,
        cohort=observation.scope.group,
        channel=observation.scope.channel,
        covered=covered,
        baseline_minimum_percent=70,
        permitted_minimum_percents=(70, 75),
        competence=legal.selection,
        disclose_signature_review=True,
        valid_from=clock,
        valid_until=selected.valid_until,
    )

    def sign_scope(value: PublicCounterexampleScope) -> ArtifactRef:
        ref = retain_public_counterexample_scope(events, value)
        events.sign_artifact(
            ref, Ed25519Signer(custodian.private_key), signer_identity=scope_issuer
        )
        return ref

    scope_ref = sign_scope(scope)
    original_scope_ref = scope_ref
    journal_path = tmp_path / "http-receipts.sqlite3"

    def owner_factory(publication: GovernedPublicRecordOwner) -> PublicCounterexampleOwner:
        return PublicCounterexampleOwner(
            publication=publication,
            store=events,
            journal_path=journal_path,
            scope_ref=scope_ref,
            scope_issuer_id=scope_issuer,
            scope_issuer_public_key_pem=custodian.public_pem().decode(),
            clock=lambda: clock,
            competence_trust=legal_trust,
        )

    what_if = PublicCounterexampleCommand(
        record_id=record_id,
        public_document_digest=public_digest,
        candidate=PublicCounterexampleInput(
            territory=observation.scope.district,
            cohort=observation.scope.group,
            minimum_percent=75,
            reproduced_count=sum(covered),
            reproduced_population=len(covered),
        ),
    ).model_dump(mode="json")
    with case.client(
        synthetic_root_custody=False,
        counterexample_factory=owner_factory,
        opa_client=opa,
    ) as submitted:
        no_appointment = submitted.post(_COUNTEREXAMPLES, headers=user_headers, json=what_if)
        assert no_appointment.status_code == 403 and _RECEIPT not in no_appointment.headers
        appoint(submitted)
        assert submitted.get(_COUNTEREXAMPLES, params=params).status_code == 401
        assert (
            submitted.post(
                _COUNTEREXAMPLES, headers={"Authorization": f"Bearer {case.bearer}"}, json=what_if
            ).status_code
            == 403
        )
        view = submitted.get(_COUNTEREXAMPLES, headers=user_headers, params=params)
        assert view.status_code == 200, view.text
        assert view.json()["channel"] == observation.scope.channel
        assert (view.json()["covered_count"], view.json()["population"]) == (180, 250)
        response = submitted.post(_COUNTEREXAMPLES, headers=user_headers, json=what_if)
        assert response.status_code == 201, response.text
        assert response.json()["status"] == "submitted" and "receipt" not in response.json()
        token = response.headers[_RECEIPT]
        owner = submitted.app.state.runtime_container.public_counterexample_owner
        clock += timedelta(seconds=1)
        review_ref = owner.prepare_review(record_id, token)
        manifest = events.get_manifest(review_ref)
        unbound_review = events.put_json(
            load_core_json_artifact(events, review_ref),
            PutOptions(
                kind=manifest.kind,
                media_type=manifest.media_type,
                schema=manifest.artifact_schema,
                producer=manifest.producer,
                inputs=[
                    manifest.inputs[0],
                    input_ref_from_artifact_ref(policy_ref, role="participant_submission"),
                ],
            ),
            return_selected_profile=True,
        )
        assert unbound_review.artifact_id == review_ref.artifact_id
        assert unbound_review.manifest_profile_sha256 != review_ref.manifest_profile_sha256
        events.sign_artifact(
            unbound_review, Ed25519Signer(reviewer.private_key), signer_identity=reviewer_id
        )
        verifier = Ed25519Verifier(strict_identity=True)
        verifier.load_trusted_key_pem(reviewer.public_pem(), identity=reviewer_id)
        assert events.verify_signature(unbound_review, verifier).ok
        with pytest.raises(PublicCounterexampleUnavailableError, match="review_unavailable"):
            owner.retain_review(record_id, token, unbound_review)
        assert owner.read(record_id, token).status == "submitted"
        events.sign_artifact(
            review_ref, Ed25519Signer(reviewer.private_key), signer_identity=reviewer_id
        )
        assert owner.retain_review(record_id, token, review_ref).status == "accepted"
        assert Fraction(sum(covered), len(covered)) < Fraction(75, 100)
        before = submitted.get(
            _COUNTEREXAMPLES, headers={**user_headers, _RECEIPT: token}, params=params
        )
        assert before.status_code == 200, before.text
        assert before.json()["competence"]["recipient"]["address"] == DISTRICT_ADDRESS
        assert "signature_review" not in before.json()

        clock += timedelta(seconds=1)
        order = owner.prepare_signature_review(record_id, token, directed_at=clock)
        events.sign_artifact(
            order,
            Ed25519Signer(case.publisher.private_key),
            signer_identity=scope.publication_issuer_id,
        )
        runtime = submitted.app.state.runtime_container.control_service
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            custody = owner.publish_signature_review(
                record_id,
                token,
                order,
                publisher_public_key_pem=case.publisher.public_pem().decode(),
                lifecycle_publisher=runtime.publish_published_signature_custody_event,
            )
            bridge = load_lifecycle_bridge_result(
                case.context.store, custody.lifecycle_bridge_result_ref
            )
        assert bridge.public_revision_state.affected_claim_ids == [selected.claim_id]

    clock = legal.successor_known_at
    legal_trust = legal.successor_trust
    with case.client(
        synthetic_root_custody=False,
        counterexample_factory=owner_factory,
        opa_client=opa,
    ) as fresh:
        appoint(fresh)
        latest_doc = fresh.get(_PUBLIC_GET, params=params, headers=_PUBLIC_DOCUMENT_REQUEST)
        assert latest_doc.status_code == 200 and latest_doc.content == attachment.content
        status = fresh.get(
            _COUNTEREXAMPLES, headers={**user_headers, _RECEIPT: token}, params=params
        )
        assert status.status_code == 200, status.text
        after = status.json()
        assert after["status"] == "accepted"
        assert after["reviewed_at"] == before.json()["reviewed_at"]
        assert after["competence"]["recipient"]["address"] == REGIONAL_ADDRESS
        assert after["signature_review"]["disposition"] == "review_required"
        assert "sha256:" not in status.text and selected.claim_id not in status.text
        assert (
            fresh.get(
                _COUNTEREXAMPLES,
                headers={"Authorization": f"Bearer {other_bearer}", _RECEIPT: token},
                params=params,
            ).status_code
            == 404
        )
        assert (
            fresh.get(_PUBLIC_GET, params=params).json()["dimensions"]["current_authority"]
            == "not_established"
        )

    competence_refusals = {}
    for label, refused_at, trust, reason in (
        ("contested", legal.conflict_known_at, legal.conflict_trust, "legal_acts_conflict"),
        (
            "unavailable",
            legal.expiry_observed_at,
            legal.successor_trust,
            "legal_issuer_delegation_expired",
        ),
    ):
        clock, legal_trust = refused_at, trust
        with case.client(
            synthetic_root_custody=False, counterexample_factory=owner_factory, opa_client=opa
        ) as restricted:
            appoint(restricted)
            denied_route = restricted.get(
                _COUNTEREXAMPLES, headers={**user_headers, _RECEIPT: token}, params=params
            )
            assert denied_route.status_code == 200, denied_route.text
            denied_outcome = denied_route.json()
            assert denied_outcome["status"] == "accepted"
            assert denied_outcome["reviewed_at"] == after["reviewed_at"]
            assert denied_outcome["competence"]["status"] == label
            assert denied_outcome["competence"]["reason"] == reason
            assert "recipient" not in denied_outcome["competence"]
            assert "signature_review" not in denied_outcome
            with pytest.raises(
                PublicCounterexampleUnavailableError, match="competence_unavailable"
            ):
                restricted.app.state.runtime_container.public_counterexample_owner.prepare_signature_review(
                    record_id, token, directed_at=clock
                )
            assert (
                restricted.get(_PUBLIC_GET, params=params, headers=_PUBLIC_DOCUMENT_REQUEST).content
                == attachment.content
            )
            competence_refusals[label] = denied_outcome

    clock = initial_clock
    legal_trust = legal.initial_trust
    disputes = {}
    for name, change in (
        ("mismatched_observed_counts", {"covered": (False,) * len(covered)}),
        ("mismatched_delivery_channel", {"channel": "online"}),
        ("competence_selection_absent", {"competence": None}),
    ):
        scope_ref = sign_scope(scope.model_copy(update=change))
        with case.client(
            synthetic_root_custody=False,
            counterexample_factory=owner_factory,
            opa_client=opa,
        ) as rejected:
            appoint(rejected)
            denied = rejected.post(_COUNTEREXAMPLES, headers=user_headers, json=what_if)
            assert denied.status_code == 404, denied.text
            assert _RECEIPT not in denied.headers
            assert (
                rejected.get(_PUBLIC_GET, params=params, headers=_PUBLIC_DOCUMENT_REQUEST).content
                == attachment.content
            )
            disputes[name] = denied.json()["code"]

    configured = legal.selection.model_copy(update={"disclose_route": False})
    scope_ref = sign_scope(scope.model_copy(update={"competence": configured}))
    journal_path = tmp_path / "undisclosed-route.sqlite3"
    with case.client(
        synthetic_root_custody=False, counterexample_factory=owner_factory, opa_client=opa
    ) as undisclosed:
        appoint(undisclosed)
        submitted_without_right = undisclosed.post(
            _COUNTEREXAMPLES, headers=user_headers, json=what_if
        )
        assert submitted_without_right.status_code == 201, submitted_without_right.text
        undisclosed_token = submitted_without_right.headers[_RECEIPT]
        clock += timedelta(seconds=1)
        owner = undisclosed.app.state.runtime_container.public_counterexample_owner
        independently_reviewed = owner.prepare_review(record_id, undisclosed_token)
        events.sign_artifact(
            independently_reviewed, Ed25519Signer(reviewer.private_key), signer_identity=reviewer_id
        )
        assert (
            owner.retain_review(record_id, undisclosed_token, independently_reviewed).status
            == "accepted"
        )
        route = undisclosed.get(
            _COUNTEREXAMPLES, headers={**user_headers, _RECEIPT: undisclosed_token}, params=params
        )
        assert route.status_code == 200, route.text
        decision = route.json()
        assert decision["status"] == "accepted"
        assert decision["competence"]["status"] == "withheld"
        assert decision["competence"]["reason"] == "route_disclosure_not_approved"
        assert "recipient" not in decision["competence"] and "signature_review" not in decision
        with pytest.raises(PublicCounterexampleUnavailableError, match="competence_unavailable"):
            owner.prepare_signature_review(record_id, undisclosed_token, directed_at=clock)
        assert (
            undisclosed.get(_PUBLIC_GET, params=params, headers=_PUBLIC_DOCUMENT_REQUEST).content
            == attachment.content
        )
        competence_refusals["withheld"] = decision

    (tmp_path / "selected-source.json").write_bytes(exact_packet)
    (tmp_path / "verified-public-document.json").write_bytes(attachment.content)
    (tmp_path / "local-data-only-counterexample-evidence.json").write_text(
        json.dumps(
            {
                "profile": "v33-local-data-only-district-access",
                "case": eligibility.observation.case_id,
                "exact_source_ref": binding.decision_packet_ref.model_dump(mode="json"),
                "public_lookup": lookup.json(),
                "record_id": record_id,
                "publication_digest": public_digest,
                "test_eligibility_ref": selected.eligibility_ref.model_dump(mode="json"),
                "comparison_ref": comparison.model_dump(mode="json"),
                "role_views": role_views,
                "scope_ref": original_scope_ref.model_dump(mode="json"),
                "scientific_review_ref": review_ref.model_dump(mode="json"),
                "signed_wrong_provenance_refused": unbound_review.model_dump(mode="json"),
                "unappointed_participant_status": no_appointment.status_code,
                "signature_review": custody.model_dump(mode="json"),
                "affected_claim_ids": bridge.public_revision_state.affected_claim_ids,
                "competent_before": before.json()["competence"],
                "competent_after": after["competence"],
                "competence_refusals": competence_refusals,
                "fresh_appointed_receipt": after,
                "scope_refusals": disputes,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
