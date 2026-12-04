"""Native local public delivery of one measured data-only edition."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from polisyos.core.security.identity import PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.services.public_decision_verification_configuration import (
    build_public_decision_verification_service,
)
from polisyos.runtime.quality.local_data_only_test import (
    produce_local_data_only_test_eligibility,
    resolve_local_data_only_test_eligibility,
)
from polisyos.scientist.evidence.claims.head_index import (
    ClaimLedgerHeadResolutionNonReceipt,
    PacketBoundClaimLedgerSnapshot,
)
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
    DecisionReadiness,
)
from polisyos.scientist.governance.continuous import LocalDataOnlyPublication
from polisyos.scientist.governance.continuous import governed_public_record as publication
from polisyos.scientist.policy_design import CurrentPolicyTrust, PolicySlice, compare_current_policy
from tests._helpers.current_policy import persist_district_access_fixture
from tests._helpers.policy_bundle_views import issue_policy_edition
from tests.unit.runtime.http.test_public_export import (
    _PUBLIC_DOCUMENT_REQUEST,
    _TENANT,
    _build_publication_case,
    _issue_and_read,
    _prepare_and_authorize,
)
from tests.unit.runtime.http.test_runtime_api_authz import _claims, _fixture_bearer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
    from tests.unit.runtime.http.test_public_export import _PublicationCase


_RUN = "local-data-only-district-access"
_CLAIM = "local-observed-completion"
_SOURCE_TEXT = (
    "Local test observation for district-access (north/resident/counter) through 2026-01-25. "
    "180 of 250 cases completed. 220 cases registered."
)
_PROTECTED = "DS12-PROTECTED-PRIVATE-CANARY"
_ALIAS = "local-district-observations"
_VERIFICATION = "/api/v1/public-decisions/verification"
_INDEX = "/api/v1/public-decisions/index"


def prepare_local_data_only_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    evidence_factory: Callable[[FileSystemCAS], ArtifactRef] | None = None,
) -> tuple[_PublicationCase, LocalDataOnlyPublication, ArtifactRef]:
    """Persist the exact native local observation, packet, ledger and test enrollment."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "5")
    case = _build_publication_case(tmp_path, monkeypatch)
    case.context.cas_root.chmod(0o700)
    with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
        scoped = case.context.store.for_tenant(_TENANT, case.cell_id)
        source = persist_district_access_fixture(scoped)
        trust = source.rules.trust
        comparison = compare_current_policy(scoped, source.request, trust=trust)
        evidence = [comparison]
        if evidence_factory is not None:
            evidence.append(evidence_factory(scoped))
        case.run_id = _RUN
        edition = issue_policy_edition(
            case.context.store,
            tenant_id=_TENANT,
            cell_id=case.cell_id,
            run_id=case.run_id,
            limited=True,
            claim_owner_factory=lambda _store: case.claim_owner,
            audit_refs=(comparison,),
            observation_ledger=ClaimLedger(
                run_id=case.run_id,
                claims=[
                    ClaimRecord(
                        claim_id=_CLAIM,
                        run_id=case.run_id,
                        claim_type=ClaimType.FACTUAL,
                        text=_SOURCE_TEXT,
                        support_status=ClaimSupportStatus.SUPPORTED,
                        publishability=ClaimPublishability.PUBLISHABLE,
                        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                        evidence_refs=evidence,
                        metadata={"protected": {"must_omit": _PROTECTED}},
                    ),
                    ClaimRecord(
                        claim_id="protected-neighbor",
                        run_id=case.run_id,
                        claim_type=ClaimType.FACTUAL,
                        text=_PROTECTED,
                        support_status=ClaimSupportStatus.SUPPORTED,
                        publishability=ClaimPublishability.INTERNAL_ONLY,
                        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                        evidence_refs=[comparison],
                    ),
                ],
            ),
        )
        scope = PolicySlice(district="north", group="resident", channel="counter")
        receipt = produce_local_data_only_test_eligibility(
            case.context.store,
            bundle_ref=edition.bundle,
            comparison_ref=comparison,
            tenant_id=_TENANT,
            cell_id=case.cell_id,
            run_id=case.run_id,
            scope=scope,
            trust=trust,
        )
        result = resolve_local_data_only_test_eligibility(
            case.context.store,
            receipt,
            bundle_ref=edition.bundle,
            tenant_id=_TENANT,
            cell_id=case.cell_id,
            run_id=case.run_id,
            trust=trust,
        )
        assert result.data_claim == _SOURCE_TEXT
    case.packet_ref = edition.packet
    selected = LocalDataOnlyPublication(
        decision_packet_ref=edition.packet,
        bundle_ref=edition.bundle,
        eligibility_ref=receipt,
        run_id=case.run_id,
        tenant_id=_TENANT,
        cell_id=case.cell_id,
        claim_id=_CLAIM,
        valid_until=datetime.now(UTC) + timedelta(days=1),
    )
    case.config["local_data_only"] = {
        "views": [selected.model_dump(mode="json")],
        "current_policy_trust": trust.model_dump(mode="json"),
    }
    case.config_path.write_text(json.dumps(case.config))
    return case, selected, comparison


def read_local_data_only_roles(
    case: _PublicationCase,
    selected: LocalDataOnlyPublication,
    client: TestClient,
) -> dict[str, dict[str, object]]:
    """Observe two private roles on the same exact native edition."""
    reader_bearer = _fixture_bearer("local-data-only-reader")
    case.provider.put_claim(
        reader_bearer,
        _claims(
            tenant_id=_TENANT,
            cell_id=case.cell_id,
            jti=reader_bearer,
            roles=frozenset({PolicyOSRole.VIEWER}),
        ).model_copy(update={"sub": "test-ordinary-reader"}),
    )
    role_views = {}
    role_path = f"/api/v1/artifacts/{selected.decision_packet_ref.artifact_id}/policy-view"
    profile = {"manifest_profile_sha256": selected.decision_packet_ref.manifest_profile_sha256}
    for role, bearer in (("expert", case.bearer), ("reader", reader_bearer)):
        response = client.get(
            role_path, params=profile, headers={"Authorization": f"Bearer {bearer}"}
        )
        assert response.status_code == 200, response.text
        role_views[role] = response.json()
        assert role_views[role]["audience"] == role
        assert role_views[role]["selected_packet"] == selected.decision_packet_ref.model_dump(
            mode="json"
        )
        assert role_views[role]["selected_bundle"] == selected.bundle_ref.model_dump(mode="json")
    assert role_views["expert"]["assumptions"] and "assumptions" not in role_views["reader"]
    assert client.get(role_path, params=profile).status_code == 401
    foreign = client.get(
        role_path,
        params=profile,
        headers={"Authorization": f"Bearer {case.foreign_bearer}"},
    )
    assert foreign.status_code in {403, 404}
    assert str(selected.bundle_ref.artifact_id) not in foreign.text
    return role_views


def test_local_data_only_publication_native_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sign one local exact view, read it on native surfaces, and revoke it."""
    case, selected, comparison = prepare_local_data_only_case(tmp_path, monkeypatch)
    with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
        snapshot = case.claim_owner.resolve_current_for_packet(
            decision_packet_ref=selected.decision_packet_ref
        )
        assert isinstance(snapshot, PacketBoundClaimLedgerSnapshot)
        assert (
            case.claim_owner.verify_historical_packet_snapshot(
                snapshot=snapshot, selected_public_claim_ids=(_CLAIM,)
            )
            == snapshot.ledger
        )
        for forbidden in (None, ("protected-neighbor",), ("unknown",), (_CLAIM, _CLAIM)):
            refused = case.claim_owner.verify_historical_packet_snapshot(
                snapshot=snapshot, selected_public_claim_ids=forbidden
            )
            assert isinstance(refused, ClaimLedgerHeadResolutionNonReceipt)
    with pytest.raises(ValueError, match="local_data_only_publication_requires_dev"):
        build_public_decision_verification_service(
            cas_root=case.context.cas_root,
            store=case.context.store,
            claim_owner=case.claim_owner,
        )
    draft = _prepare_and_authorize(case, discoverable_alias=_ALIAS, local_view=selected)
    history_path = f"/api/v1/runs/{case.run_id}/public-verification-record"
    operator_headers = {"Authorization": f"Bearer {case.bearer}"}
    with case.client(synthetic_root_custody=False) as client:
        role_views = read_local_data_only_roles(case, selected, client)
        refusals = client.get(history_path, headers=operator_headers)
        assert refusals.status_code == 200
        assert refusals.json()[0]["reason_code"] == "publication_mandate_not_configured"
        record_id, issued = _issue_and_read(case, client)

    with case.client(synthetic_root_custody=False) as fresh:
        lookup = fresh.get(_INDEX, params={"alias": _ALIAS})
        assert lookup.status_code == 200, lookup.text
        assert lookup.json()["record_id"] == record_id
        params = {"record_id": record_id}
        machine = fresh.get(_VERIFICATION, params=params)
        attachment = fresh.get(_VERIFICATION, params=params, headers=_PUBLIC_DOCUMENT_REQUEST)
        assert machine.status_code == attachment.status_code == 200
        assert attachment.headers["content-disposition"] == (
            'attachment; filename="public-decision.json"'
        )
        assert attachment.headers["x-content-type-options"] == "nosniff"
        document = machine.json()["public_document"]
        assert document == attachment.json() == draft["public_document"]
        assert machine.json()["promoted_record"] == issued["promoted_record"]
        assert (
            "sha256:" + hashlib.sha256(attachment.content).hexdigest()
            == (issued["public_document_digest"])
        )
        local = document["local_data_only"]
        assert local["authority"] == {"status": "empty", "authoritative_for": []}
        assert local["source"] == {
            "status": "observed",
            "completed_cases": 180,
            "population_cases": 250,
            "registered_cases": 220,
            "observed_through": "2026-01-25",
            "coordinates": {"district": "north", "group": "resident", "channel": "counter"},
        }
        assert [row["text"] for row in document["ledger"]["current_claims"]] == [_SOURCE_TEXT]
        assert len(document["ledger"]["current_claims"][0]["evidence_refs"]) == 0
        for body in (machine.text, attachment.text):
            for token in (_PROTECTED, str(comparison.artifact_id), _TENANT):
                assert token not in body
        owner = (
            fresh.app.state.runtime_container.public_decision_verification_service.governed_owner
        )
        assert owner is not None
        binding = owner.resolve_selected_custody_binding(record_id)
        assert binding.affected_claim_ids == (_CLAIM,)
        assert binding.decision_packet_ref == selected.decision_packet_ref
        initial_closure = owner.store._ownership_index._get_public_read_closure(record_id)
        assert initial_closure["status"] == "active"
        trace = {
            "cas_root": str(case.context.cas_root),
            "comparison": comparison.model_dump(mode="json"),
            "selection": selected.model_dump(mode="json"),
            "record_id": record_id,
            "digest": issued["public_document_digest"],
            "role_views": role_views,
            "public_document": document,
        }
        (tmp_path / "publication-native-locators.json").write_text(
            json.dumps(trace, ensure_ascii=False, indent=2)
        )
        (tmp_path / "publication-machine.json").write_bytes(machine.content)
        (tmp_path / "publication-attachment.json").write_bytes(attachment.content)

    with case.client(synthetic_root_custody=False) as colliding:
        duplicate, duplicate_record = _issue_and_read(case, colliding)
        assert duplicate != record_id
        assert colliding.get(_INDEX, params={"alias": _ALIAS}).status_code == 404
        owner = colliding.app.state.runtime_container.public_decision_verification_service.governed_owner
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            assert owner.withdraw_local_data_only_publication(
                duplicate, public_document_digest=duplicate_record["public_document_digest"]
            )
        assert colliding.get(_INDEX, params={"alias": _ALIAS}).json()["record_id"] == record_id

    enrolled = case.config["local_data_only"]
    assert isinstance(enrolled, dict)
    trust = CurrentPolicyTrust.model_validate(enrolled["current_policy_trust"])
    foreign_run = "adjacent-local-district-access"
    neighboring = issue_policy_edition(
        case.context.store,
        tenant_id=_TENANT,
        cell_id=case.cell_id,
        run_id=foreign_run,
        limited=True,
        audit_refs=(comparison,),
    )
    with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
        neighboring_receipt = produce_local_data_only_test_eligibility(
            case.context.store,
            bundle_ref=neighboring.bundle,
            comparison_ref=comparison,
            tenant_id=_TENANT,
            cell_id=case.cell_id,
            run_id=foreign_run,
            scope=PolicySlice(district="north", group="resident", channel="counter"),
            trust=trust,
        )
    swapped = selected.model_copy(update={"eligibility_ref": neighboring_receipt})
    case.config["local_data_only"] = {**enrolled, "views": [swapped.model_dump(mode="json")]}
    case.config_path.write_text(json.dumps(case.config))
    try:
        with case.client(synthetic_root_custody=False) as wrong_scope:
            refusal = case.post(wrong_scope, "governed_public_record")
            assert refusal.status_code == 409, refusal.text
            assert refusal.json()["detail"] == "local_data_only_eligibility_not_established"
            assert wrong_scope.get(_INDEX, params={"alias": _ALIAS}).status_code == 404
            assert (
                wrong_scope.get(
                    _VERIFICATION, params=params, headers=_PUBLIC_DOCUMENT_REQUEST
                ).status_code
                == 409
            )
    finally:
        case.config["local_data_only"] = enrolled
        case.config_path.write_text(json.dumps(case.config))

    with case.client(client_host="192.0.2.34") as remote:
        assert remote.get(_INDEX, params={"alias": _ALIAS}).status_code == 404
        assert remote.get(_VERIFICATION, params=params).status_code == 404
        assert (
            remote.get(_VERIFICATION, params=params, headers=_PUBLIC_DOCUMENT_REQUEST).status_code
            == 404
        )

    with case.client(synthetic_root_custody=False) as root_check:
        case.context.cas_root.chmod(0o755)
        try:
            assert root_check.get(_INDEX, params={"alias": _ALIAS}).status_code == 404
            assert (
                root_check.get(
                    _VERIFICATION, params=params, headers=_PUBLIC_DOCUMENT_REQUEST
                ).status_code
                == 409
            )
        finally:
            case.context.cas_root.chmod(0o700)
        assert root_check.get(_INDEX, params={"alias": _ALIAS}).status_code == 200

    class Expired(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    with case.client() as expired, monkeypatch.context() as advance:
        advance.setattr(publication, "datetime", Expired)
        assert expired.get(_INDEX, params={"alias": _ALIAS}).status_code == 404
        assert expired.get(_VERIFICATION, params=params).json()["reason_codes"] == [
            "local_data_only_publication_not_current"
        ]
        assert (
            expired.get(_VERIFICATION, params=params, headers=_PUBLIC_DOCUMENT_REQUEST).status_code
            == 409
        )

    with case.client() as withdrawing:
        owner = withdrawing.app.state.runtime_container.public_decision_verification_service.governed_owner
        with pytest.raises(
            publication.GovernedPublicRecordError, match="local_data_only_publication_not_current"
        ):
            owner.withdraw_local_data_only_publication(
                record_id, public_document_digest=issued["public_document_digest"]
            )
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            with pytest.raises(
                publication.GovernedPublicRecordError,
                match="local_data_only_publication_not_current",
            ):
                owner.withdraw_local_data_only_publication(
                    record_id, public_document_digest="sha256:" + "0" * 64
                )
            assert owner.withdraw_local_data_only_publication(
                record_id, public_document_digest=issued["public_document_digest"]
            )
    with case.client() as revoked:
        assert revoked.get(_INDEX, params={"alias": _ALIAS}).status_code == 404
        response = revoked.get(_VERIFICATION, params=params)
        assert response.json()["reason_codes"] == ["public_read_closure_not_established"]
        assert response.json()["public_document"] is None
        assert (
            revoked.get(_VERIFICATION, params=params, headers=_PUBLIC_DOCUMENT_REQUEST).status_code
            == 409
        )
        native_owner = (
            revoked.app.state.runtime_container.public_decision_verification_service.governed_owner
        )
        withdrawn_closure = native_owner.store._ownership_index._get_public_read_closure(record_id)
        assert withdrawn_closure["status"] == "revoked"
        assert withdrawn_closure["epoch"] == initial_closure["epoch"] + 1
        assert withdrawn_closure["issued_at"] == initial_closure["issued_at"]
        signed_issue_at = issued["promoted_record"]["issued_at"]
        assert datetime.fromisoformat(signed_issue_at) <= datetime.fromisoformat(
            withdrawn_closure["revoked_at"]
        )
        assert revoked.get(history_path).status_code == 401
        foreign = revoked.get(
            history_path, headers={"Authorization": f"Bearer {case.foreign_bearer}"}
        )
        assert foreign.status_code in {403, 404}
        retained = revoked.get(history_path, headers=operator_headers)
        assert retained.status_code == 200
        assert {row["reason_code"] for row in retained.json()} == {
            "publication_mandate_not_configured",
            "local_data_only_eligibility_not_established",
        }
        timeline = {
            "refused": retained.json(),
            "issued": {"record_id": record_id, "at": signed_issue_at},
            "withdrawn": {
                "record_id": record_id,
                "at": withdrawn_closure["revoked_at"],
                "epoch": withdrawn_closure["epoch"],
            },
            "verification_after_withdrawal": response.json(),
        }
        (tmp_path / "publication-native-chronology.json").write_text(
            json.dumps(timeline, ensure_ascii=False, indent=2)
        )
