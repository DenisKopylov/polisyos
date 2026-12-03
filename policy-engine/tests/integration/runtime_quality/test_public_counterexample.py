"""Exercise a bounded public objection against a verified released edition."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from typing import TYPE_CHECKING, cast

import pytest

from polisyos.core.artifacts import Ed25519Signer, FileSystemCAS, KeyPair, load_core_json_artifact
from polisyos.runtime.quality.public_counterexample import (
    PublicCounterexampleInput,
    PublicCounterexampleOwner,
    PublicCounterexampleScope,
    PublicCounterexampleUnavailableError,
    retain_public_counterexample_scope,
)
from tests.unit.runtime.http.test_public_export import (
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
_SCOPE_ISSUER = "test-counterexample-custodian"
_REVIEWER = "test-independent-counterexample-reviewer"
_OPEN_CLAIM = (
    "This trial's published coverage condition can be checked against its declared thresholds."
)


def test_public_counterexample_replays_exact_edition_with_independent_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_initialize = test_head_index._initialize_owner_from_ledger

    def initialize_coverage_ledger(*, ledger: ClaimLedger, owner, store):
        claim = ledger.claims[0].model_copy(update={"text": _OPEN_CLAIM})
        exact_ledger = ledger.model_copy(update={"claims": [claim]})
        return original_initialize(ledger=exact_ledger, owner=owner, store=store)

    monkeypatch.setattr(
        test_head_index, "_initialize_owner_from_ledger", initialize_coverage_ledger
    )
    case = _build_publication_case(tmp_path / "publication", monkeypatch)
    _prepare_and_authorize(case)
    custodian, reviewer = KeyPair.generate(), KeyPair.generate()
    events = FileSystemCAS(tmp_path / "counterexample-cas")

    with case.client() as author:
        record_id, issued = _issue_and_read(case, author)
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
            claim_id=binding.affected_claim_ids[0],
            public_document_digest=issued["public_document_digest"],
            publication_issuer_id=issued["issuer_id"],
            scope_issuer_id=_SCOPE_ISSUER,
            reviewer_id=_REVIEWER,
            reviewer_public_key_pem=reviewer.public_pem().decode(),
            territory="north",
            cohort="open_trial",
            measure="service_coverage",
            covered=(True, False, True, False),
            baseline_minimum_percent=40,
            permitted_minimum_percents=(40, 70),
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
        assert view.permitted_minimum_percents == (40, 70)
        observed = Fraction(view.covered_count, view.population)
        assert Fraction(view.baseline_minimum_percent, 100) <= observed < Fraction(70, 100)
        planned = PublicCounterexampleInput(
            territory=view.territory,
            cohort=view.cohort,
            minimum_percent=70,
            reproduced_count=view.covered_count,
            reproduced_population=view.population,
        )
        for replacement in ({"cohort": "closed"}, {"territory": "east"}, {"minimum_percent": 71}):
            with pytest.raises(PublicCounterexampleUnavailableError, match="input_unavailable"):
                owner.submit(record_id, planned.model_copy(update=replacement))
        with pytest.raises(PublicCounterexampleUnavailableError, match="scope_unavailable"):
            owner.submit("gpr_" + "x" * 32, planned)

        receipt = owner.submit(record_id, planned)
        comparison = owner.submit(record_id, planned.model_copy(update={"minimum_percent": 40}))
        assert receipt.status == comparison.status == "submitted"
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
        edition = fresh.get(_PUBLIC_GET, params={"record_id": record_id}).json()
        assert edition["public_document_digest"] == issued["public_document_digest"]
        assert edition["dimensions"]["current_authority"] == "not_established"
        assert new_publication._revoke_public_read_closure_for_test(record_id) is True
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
    from tests.unit.runtime.http.test_public_export import _TENANT
    from tests.unit.runtime.http.test_runtime_api_authz import _claims, _fixture_bearer

    if which("opa") is None:
        pytest.skip("The local profile requires the OPA executable")

    route = "/api/v1/public-decisions/counterexamples"
    receipt_name = "X-PolicyOS-Counterexample-Receipt"
    permission = RuntimePermission.PUBLIC_COUNTEREXAMPLES_PARTICIPATE
    assert permission not in permissions_for_roles(frozenset(PolicyOSRole))
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    case = _build_publication_case(tmp_path / "run", monkeypatch)
    _prepare_and_authorize(case)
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

    def identity(claims):
        return CounterexampleParticipant(
            issuer=claims.iss,
            audience=claims.aud,
            subject=claims.sub,
            tenant_id=claims.tenant_id,
            cell_id=case.cell_id,
        )

    events = FileSystemCAS(tmp_path / "participation")
    custodian, reviewer = KeyPair.generate(), KeyPair.generate()
    with case.client() as normal:
        assert route not in normal.app.openapi()["paths"]
        record_id, issued = _issue_and_read(case, normal)
        publication = (
            normal.app.state.runtime_container.public_decision_verification_service.governed_owner
        )
        binding = publication.resolve_selected_custody_binding(record_id)
        clock = binding.published_at + timedelta(seconds=1)
        scope = PublicCounterexampleScope(
            binding=binding,
            claim_id=binding.affected_claim_ids[0],
            public_document_digest=issued["public_document_digest"],
            publication_issuer_id=issued["issuer_id"],
            scope_issuer_id=_SCOPE_ISSUER,
            reviewer_id=_REVIEWER,
            reviewer_public_key_pem=reviewer.public_pem().decode(),
            participant=identity(participant_claims),
            measure="coverage",
            territory="north",
            cohort="open",
            covered=(True, False, True, False),
            baseline_minimum_percent=40,
            permitted_minimum_percents=(40, 70),
            valid_from=clock,
            valid_until=clock + timedelta(minutes=2),
        )
        scope_ref = retain_public_counterexample_scope(events, scope)
        events.sign_artifact(
            scope_ref, Ed25519Signer(custodian.private_key), signer_identity=_SCOPE_ISSUER
        )

    def configure(live):
        live._synthetic_public_read_root_custody_for_tests = True
        return PublicCounterexampleOwner(
            publication=live,
            store=events,
            journal_path=tmp_path / "http-receipts.sqlite3",
            scope_ref=scope_ref,
            scope_issuer_id=_SCOPE_ISSUER,
            scope_issuer_public_key_pem=custodian.public_pem().decode(),
            clock=lambda: clock,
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
        assert (
            app.post(
                route, headers={"Authorization": f"Bearer {case.bearer}"}, json=command
            ).status_code
            == 403
        )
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
        assert owner.retain_review(record_id, receipt, selection).status == "accepted"

    with case.client(
        counterexample_factory=configure, opa_client=_LocalCounterexampleRules()
    ) as fresh:
        appointments(fresh)
        checked = fresh.get(route, headers={**user, receipt_name: receipt}, params=params)
        assert checked.status_code == 200 and checked.json()["status"] == "accepted"
        assert "receipt" not in checked.json()
        clock = scope.valid_until
        assert (
            fresh.get(route, headers={**user, receipt_name: receipt}, params=params).status_code
            == 404
        )
        assert fresh.post(route, headers=user, json=command).status_code == 404
        still_public = fresh.get(_PUBLIC_GET, params=params)
        assert still_public.json()["public_document_digest"] == scope.public_document_digest
