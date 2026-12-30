"""Real HTTP Claim supersession with explicit test authority and default refusals."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactWriteOptions,
    SignatureVerificationStatus,
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.signing import Ed25519Signer, Ed25519Verifier
from polisyos.core.contracts.decision_validity import (
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.core.security.identity import PolicyOSRole
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.http.dependencies import build_runtime_api_context
from polisyos.runtime.quality.epoch_validity_cascade import resolve_advisory_perturbation_event
from polisyos.scientist.evidence.claims.audit import _load_append_only_claim_ledger
from polisyos.scientist.evidence.claims.export import ClaimExportAudience, ClaimLedgerExport
from polisyos.scientist.evidence.claims.head_index import UnappointedClaimLedgerOwner
from polisyos.scientist.evidence.claims.lifecycle import ClaimLifecycleAction
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.evidence.decision_readiness import DecisionReadiness
from polisyos.scientist.governance.continuous.invalidation import (
    EvidenceValidityEvent,
    governance_event_from_evidence_validity,
    persist_evidence_validity_event,
)
from polisyos.scientist.governance.continuous.lifecycle_bridge import load_lifecycle_bridge_result
from polisyos.scientist.governance.continuous.monitors import persist_governance_monitor_event
from tests._helpers.runtime_http import _record_fixture_owner
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
    _install_bound_test_step_up,
)
from tests.unit.scientist.evidence.claims.test_head_index import _initialize_owner_from_ledger
from tests.unit.scientist.governance.continuous.test_owner_event_producer import (
    _build_owner_event_case,
    _requested_case,
    _signed_authority,
)


@pytest.fixture
def http_owner_case(tmp_path):
    """Keep fixture root trust explicit and use the real guarded runtime CAS."""
    context = build_runtime_api_context(
        cas_root=tmp_path / "cas", core_runs_root=tmp_path / "cas" / "runs"
    )
    return context, _requested_case(_build_owner_event_case(tmp_path, store=context.store))


def _http_client(http_owner_case, *, owner=None):
    context, case = http_owner_case
    store, _, prepared, _, monitor, successor_ref = case
    packet_ref = monitor.event.decision_packet_ref
    packet_view_ref = artifact_ref_for_manifest(store.get_manifest(packet_ref))
    assert packet_view_ref.artifact_id == packet_ref.artifact_id
    assert packet_view_ref.manifest_profile_sha256 is not None
    base_ledger_ref = _load_append_only_claim_ledger(
        store, prepared.initial_ledger_ref
    ).base_ledger_ref
    tenant = "d7cb6a1c-5a36-4d3d-8da7-4ba22149b967"
    bearer = _fixture_bearer("claim-owner-http")
    client, cell, provider = _build_secure_client(
        {
            "cas_root": context.cas_root,
            "tenant_a": tenant,
            "tenant_b": "5edfdb61-bf9e-4f99-bd06-90504c30eae9",
        },
        opa_client=_AllowOPA(),
        claims_by_token={},
        container_overrides=RuntimeContainerOverrides(
            runtime_api_context=context, claim_ledger_owner=owner
        ),
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=tenant,
            cell_id=cell.cell_id,
            jti="claim-owner-http",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    # These are test-owned prerequisite artifacts, never a production appointment.
    for artifact_id in store.iter_artifact_ids():
        store.record_artifact_owner(
            artifact_id,
            tenant_id=tenant,
            cell_id=cell.cell_id,
            writer="tests.integration.claim_owner_http",
        )
    _record_fixture_owner(
        store,
        packet_view_ref,
        prepared.initial_ledger_ref,
        base_ledger_ref,
        successor_ref,
        monitor.event_ref,
        tenant_id=tenant,
        cell_id=cell.cell_id,
    )
    envelope = DecisionValidityEnvelope(
        decision_lineage_key="claim-owner-http-lineage", policy_fingerprint="claim-owner-http-v1"
    )
    with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
        client.app.state.runtime_container.decision_validity_service.register_decision_packet(
            packet_ref=str(packet_ref.artifact_id),
            envelope=envelope,
            baseline=DecisionValidityEvaluation(
                decision_lineage_key=envelope.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
            ),
        )
    return client, bearer, tenant, cell.cell_id


def _post_monitor(client, bearer, tenant, monitor_ref):
    return client.post(
        "/api/v1/control/decision-validity/events",
        headers={
            "Authorization": f"Bearer {bearer}",
            "X-Tenant-ID": tenant,
            "X-PolicyOS-Step-Up": _install_bound_test_step_up(client),
        },
        json={"monitor_event_ref": monitor_ref.model_dump(mode="json")},
    )


def _read_http_bridge(store, response, *, tenant_id, cell_id):
    assert response.status_code == 200, response.text
    ref = ArtifactRef.model_validate(response.json()["lifecycle_bridge_result_ref"])
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        return load_lifecycle_bridge_result(store, ref)


def test_monitor_event_persists_claim_supersession_without_in_place_edit(http_owner_case) -> None:
    """The real dev HTTP composition consumes signed test evidence and preserves history."""
    context, case = http_owner_case
    store, _, prepared, initial, monitor, _ = case
    owner, signer = _signed_authority(case)
    old_bytes = store.get_bytes(prepared.initial_ledger_ref.artifact_id)
    client, bearer, tenant, cell_id = _http_client(http_owner_case, owner=owner)
    with client:
        container = client.app.state.runtime_container
        assert container.runtime_api_context is context
        assert container.claim_ledger_owner is owner
        assert container.epoch_claim_lifecycle_bridge.claim_owner is owner
        first = _read_http_bridge(
            store,
            _post_monitor(client, bearer, tenant, monitor.event_ref),
            tenant_id=tenant,
            cell_id=cell_id,
        )
        assert first.owner_event_outcome.code == "claim_owner_event_rejected"
        event_ref = ArtifactRef.model_validate(first.metadata["owner_event_ref"])
        with tenant_scope(None, tenant_id=tenant, cell_id=cell_id):
            store.sign_artifact(
                event_ref.artifact_id, signer, signer_identity="fixture-supersession-owner"
            )
        bridged = _read_http_bridge(
            store,
            _post_monitor(client, bearer, tenant, monitor.event_ref),
            tenant_id=tenant,
            cell_id=cell_id,
        )
        assert bridged.owner_event_outcome.result_kind == "advanced"
        assert bridged.monitor_projection_authority == "advisory"
        assert bridged.updated_ledger.events[-1].action is ClaimLifecycleAction.REVIEW_REQUIRED
        with tenant_scope(None, tenant_id=tenant, cell_id=cell_id):
            for audience in (ClaimExportAudience.EXPERT, ClaimExportAudience.PUBLIC):
                export = owner.export_current(owner_key=prepared.owner_key, audience=audience)
                assert isinstance(export, ClaimLedgerExport)
                assert export.superseded_claim_ids == ["predecessor"]
                assert "actual-successor" not in {claim.claim_id for claim in export.claims}
            current = owner.resolve_current(owner_key=prepared.owner_key)
        assert current.statement.generation == initial.new_head.statement.generation + 1
        again = _read_http_bridge(
            store,
            _post_monitor(client, bearer, tenant, monitor.event_ref),
            tenant_id=tenant,
            cell_id=cell_id,
        )
        assert again.owner_event_outcome.new_head == current
        with tenant_scope(None, tenant_id=tenant, cell_id=cell_id):
            assert store.get_bytes(prepared.initial_ledger_ref.artifact_id) == old_bytes


def test_scholarly_retraction_targets_only_the_bound_claim_and_preserves_history(
    http_owner_case,
) -> None:
    """Use a publisher-signed local retraction on the ordinary Epoch monitor path."""
    context, case = http_owner_case
    store, owner, _, _, old_monitor, successor_ref = case
    journal_id = "local-scholarly-publisher"
    article = store.put_bytes(
        b"Local article 2025-01. Shared-cohort estimate for group A.",
        ArtifactWriteOptions(kind="scholar.article_snapshot", media_type="text/plain"),
        return_selected_profile=True,
    )
    independent = store.put_bytes(
        b"Local article 2025-02. Independent dataset for group B.",
        ArtifactWriteOptions(kind="scholar.article_snapshot", media_type="text/plain"),
        return_selected_profile=True,
    )

    def claim(claim_id, ref):
        return ClaimRecord(
            claim_id=claim_id,
            run_id="scholarly-retraction-probe",
            claim_type=ClaimType.CAUSAL,
            text=f"Scoped estimate from {claim_id}.",
            support_status=ClaimSupportStatus.SUPPORTED,
            publishability=ClaimPublishability.PUBLISHABLE,
            readiness_level=DecisionReadiness.ANALYST_ADVISORY,
            evidence_refs=[ref],
        )

    independent_claim = claim("independent-estimate", independent)
    prepared, packet_ref, initial = _initialize_owner_from_ledger(
        owner=owner,
        store=store,
        ledger=ClaimLedger(
            run_id="scholarly-retraction-probe",
            claims=[claim("retracted-estimate", article), independent_claim],
            source_artifact_refs=[article, independent],
        ),
    )
    original = store.get_bytes(prepared.initial_ledger_ref)
    published_at = datetime.now(UTC)
    confirmation = store.put_json(
        {
            "publisher": journal_id,
            "event": "retraction",
            "published_at": published_at.isoformat(),
            "article_ref": article.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scholar.publisher_retraction",
            media_type="application/json",
            inputs=[input_ref_from_artifact_ref(article, role="retracted_article")],
        ),
        return_selected_profile=True,
    )
    key = Ed25519PrivateKey.generate()
    publisher = Ed25519Signer(key)
    verifier = Ed25519Verifier()
    verifier.add_trusted_key(key.public_key(), identity=journal_id)
    store.sign_artifact(confirmation, publisher, signer_identity=journal_id)
    assert (
        store.verify_signature(confirmation, verifier, strict_identity=True).status
        is SignatureVerificationStatus.VALID
    )
    retraction = persist_evidence_validity_event(
        store,
        EvidenceValidityEvent(
            event_id="publisher-retraction-2025-01",
            event_class="retraction",
            source_event_ref=confirmation,
            evidence_line_ref=article,
            claim_ref=prepared.initial_ledger_ref,
            claim_id="retracted-estimate",
            publication_ref=packet_ref,
            reason="The publisher retracted the estimate after an invalid sample was confirmed.",
            logic_relation="changed",
            occurred_at=published_at,
        ),
    )
    monitor = persist_governance_monitor_event(
        store,
        governance_event_from_evidence_validity(persisted=retraction).model_copy(
            update={"observed_epoch_ref": old_monitor.event.observed_epoch_ref}
        ),
    )
    fixture = (context, (store, owner, prepared, initial, monitor, successor_ref))
    client, bearer, tenant, cell_id = _http_client(fixture, owner=owner)
    with tenant_scope(None, tenant_id=tenant, cell_id=cell_id):
        registry = store.put_json(
            {"purpose": "bounded retraction test"},
            ArtifactWriteOptions(kind="fixture.registry_bundle", media_type="application/json"),
            return_selected_profile=True,
        )
        run = RunContext.start(
            store=store,
            registry_bundle=registry,
            run_id="R_scholarly_retraction_probe",
            tenant_id=tenant,
            cell_id=cell_id,
        )
        run.add_output(artifact_ref_for_manifest(store.get_manifest(packet_ref)))
        run.finalize()
    context.run_index.refresh(force=True)
    packet_path = f"/api/v1/control/decision-packets/{packet_ref.artifact_id}/decision-validity"
    headers = {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": tenant}
    with client:
        prior = client.get(packet_path, headers=headers)
        assert prior.status_code == 200, prior.text
        assert prior.json()["status"] == "active"
        posted = _post_monitor(client, bearer, tenant, monitor.event_ref)
        bridged = _read_http_bridge(store, posted, tenant_id=tenant, cell_id=cell_id)
        assert [row.claim_id for row in bridged.transition_records] == ["retracted-estimate"]
        assert bridged.public_revision_state.unaffected_claim_ids == ["independent-estimate"]
        assert bridged.updated_ledger.events[-1].action is ClaimLifecycleAction.REVIEW_REQUIRED
        assert (
            next(
                item
                for item in bridged.updated_ledger.current_claims
                if item.claim_id == independent_claim.claim_id
            )
            == independent_claim
        )
        current = client.get(packet_path, headers=headers)
        assert current.status_code == 200, current.text
        assert current.json()["status"] == "review_required"
        assert (
            current.headers["x-policyos-export-projection-hash"]
            != prior.headers["x-policyos-export-projection-hash"]
        )
        with tenant_scope(None, tenant_id=tenant, cell_id=cell_id):
            advisory = resolve_advisory_perturbation_event(
                store=store, ref=ArtifactRef.model_validate(posted.json()["advisory_event_ref"])
            )
            assert advisory.source_class == "retraction"
            assert advisory.event_kind == "withdraw"
            assert store.get_bytes(prepared.initial_ledger_ref) == original
            before = _load_append_only_claim_ledger(store, prepared.initial_ledger_ref)
            assert bridged.updated_ledger.events[:-1] == before.events


def test_default_http_supersession_request_preserves_unappointed_owner_limit(
    http_owner_case,
) -> None:
    """A typed proposal and invented metadata cannot appoint the default Claim owner."""
    _, case = http_owner_case
    store, _, prepared, _, monitor, _ = case
    old_bytes = store.get_bytes(prepared.initial_ledger_ref.artifact_id)
    client, bearer, tenant, cell_id = _http_client(http_owner_case)
    with client:
        owner = client.app.state.runtime_container.claim_ledger_owner
        assert isinstance(owner, UnappointedClaimLedgerOwner)
        result = _read_http_bridge(
            store,
            _post_monitor(client, bearer, tenant, monitor.event_ref),
            tenant_id=tenant,
            cell_id=cell_id,
        )
        assert result.metadata["owner_event_production_result"]["code"] == "claim_head_absent"
        assert result.owner_event_outcome is None
        assert result.updated_ledger.events[-1].action is ClaimLifecycleAction.REVIEW_REQUIRED
        with tenant_scope(None, tenant_id=tenant, cell_id=cell_id):
            assert owner.resolve_current(owner_key=prepared.owner_key).code == "claim_head_absent"
            assert store.get_bytes(prepared.initial_ledger_ref.artifact_id) == old_bytes
        assert "owner_event_ref" not in result.metadata


@pytest.mark.parametrize("failure", ["absent", "wrong_vocabulary"])
def test_http_supersession_rejects_unresolved_monitor_before_owner_effect(
    http_owner_case, failure
) -> None:
    """Fake inputs fail exact HTTP monitor resolution, before the honest owner limitation."""
    _, case = http_owner_case
    store, _, prepared, _, monitor, _ = case
    old_bytes = store.get_bytes(prepared.initial_ledger_ref.artifact_id)
    if failure == "absent":
        bad_ref = ArtifactRef(
            artifact_id="sha256:" + "f" * 64,
            kind=monitor.event_ref.kind,
            media_type=monitor.event_ref.media_type,
        )
    else:
        bad_ref = store.put_bytes(
            store.get_bytes(monitor.event_ref.artifact_id) + b" ",
            ArtifactWriteOptions(
                kind="fixture.wrong-monitor-vocabulary", media_type="application/json"
            ),
        )
    client, bearer, tenant, cell_id = _http_client(http_owner_case)
    with client:
        response = _post_monitor(client, bearer, tenant, bad_ref)
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "monitor_event_unresolvable"
        assert "lifecycle_bridge_result_ref" not in response.json()
        with tenant_scope(None, tenant_id=tenant, cell_id=cell_id):
            assert store.get_bytes(prepared.initial_ledger_ref.artifact_id) == old_bytes
