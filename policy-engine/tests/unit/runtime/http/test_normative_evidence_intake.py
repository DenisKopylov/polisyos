"""Post-source evidence intake through the owned production HTTP route."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from polisyos.core import artifacts, canon
from polisyos.core.security.cell import CellSpec, CellTier, TenantSpec
from polisyos.core.security.registry import CellRegistry
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.http.dependencies import build_runtime_api_context
from polisyos.runtime.http.services.control import generation_cycle as bridge
from polisyos.runtime.http.services.debug import DebugService
from tests.unit.runtime.http.test_control_service_di import (
    _build_control_service,
    _fixture_claims,
    _run_controlled_simulate_only_job_fixture,
    _signed_generation_evidence,
)
from tests.unit.runtime.http.test_runtime_api_authz import _CaptureOPA, _IdentityProvider


@pytest.fixture(scope="module")
def simulate_only_worker(tmp_path_factory):
    """Run the real scoped N4→N5 producer without granting publication authority."""
    tmp_path = tmp_path_factory.mktemp("pa1-temporal-worker")
    with pytest.MonkeyPatch.context() as patches:
        fixture = asyncio.run(_run_controlled_simulate_only_job_fixture(patches, tmp_path))
    service = fixture.service
    record = service._control_store.get_job(fixture.job.job_id)
    assert record is not None and record.state == "completed"
    compiled_artifact_ref = artifacts.ArtifactRef.model_validate(
        record.progress["compiled_recursive_generation_cycle_artifact_ref"]
    )
    assert str(compiled_artifact_ref.artifact_id) == fixture.compiled_ref
    assert service._artifact_store.get_bytes(compiled_artifact_ref) == fixture.compiled_payload
    compiled = bridge.CompiledRecursiveGenerationCycleRun.model_validate(
        canon.from_canonical_bytes(fixture.compiled_payload)
    )
    try:
        yield service, record, compiled, tmp_path
    finally:
        service.close()


def _secure_client(service):
    from fastapi.testclient import TestClient

    registry = CellRegistry()
    # The existing worker fixture uses stable non-UUID scope identifiers. Provision
    # that explicit test registry; the real route still resolves exact run ownership.
    cell = CellSpec(tier=CellTier.SHARED, region="test").model_copy(
        update={"cell_id": "cell-fixture"}
    )
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(name="fixture", region="test").model_copy(
            update={"tenant_id": "tenant-fixture"}
        ),
        cell.cell_id,
    )
    registry.register_tenant(
        TenantSpec(name="other", region="test").model_copy(update={"tenant_id": "tenant-other"}),
        cell.cell_id,
    )
    opa = _CaptureOPA()
    context = build_runtime_api_context(
        cas_root=service._cas_root, core_runs_root=service._core_runs_root
    )
    context.store.close()
    context = replace(
        context,
        store=service._artifact_store,
        debug=DebugService(store=service._artifact_store, timeline_service=context.timeline),
        signature_verifier=service._promotion_runtime.signature_verifier,
    )
    context.run_index.refresh(force=True)
    app = create_runtime_api_app(
        cas_root=service._cas_root,
        core_runs_root=service._core_runs_root,
        enable_security_middlewares=True,
        identity_provider=_IdentityProvider(
            {
                "fixture-token": _fixture_claims(),
                "permissionless-token": _fixture_claims().model_copy(update={"roles": frozenset()}),
                "foreign-token": _fixture_claims().model_copy(update={"tenant_id": "tenant-other"}),
            }
        ),
        cell_registry=registry,
        opa_client=opa,
        authz_enforce=True,
        normative_authority_trust=service._normative_authority_trust,
        container_overrides=RuntimeContainerOverrides(
            control_service=service,
            runtime_api_context=context,
            decision_validity_service=service._decision_validity_service,
            epoch_claim_lifecycle_bridge=service._epoch_claim_lifecycle_bridge,
            llm_producer_settlement_store=service.llm_producer_settlement_store,
        ),
    )
    return TestClient(app), opa


def _assert_simulation_reader_stays_blocked(current, compiled_ref):
    disposition = current.progress["normative_disposition"]
    assert disposition["authorization_status"] == "blocked"
    assert disposition["ranked_recommendations"] == []
    assert current.progress["compiled_recursive_generation_cycle_ref"] == compiled_ref
    assert (
        current.progress["normative_head_limitation"]
        == "normative_evidence_owned_run_source_mismatch"
    )
    assert "normative_head_ref" not in current.progress
    assert current.progress["execution_intent_band"] == "simulate_only_attempt"
    assert current.progress["publication_status"] == "not_run"


def test_post_signed_evidence_refuses_unowned_simulation_and_both_readers_stay_blocked(
    simulate_only_worker, monkeypatch
):
    service, source_record, compiled, _tmp_path = simulate_only_worker
    before = service.get_job_status(source_record.job_id)
    compiled_ref = str(
        artifacts.ArtifactRef.model_validate(
            source_record.progress["compiled_recursive_generation_cycle_artifact_ref"]
        ).artifact_id
    )
    _assert_simulation_reader_stays_blocked(before, compiled_ref)
    original_progress = service._control_store.get_job(before.job_id).progress
    evidence = _signed_generation_evidence(service, compiled, fault="authorized")
    served_service = _build_control_service(_tmp_path, artifact_store=service._artifact_store)
    served_service.bind_llm_producer_settlement_store(service.llm_producer_settlement_store)
    client, opa = _secure_client(served_service)
    with client:
        response = client.post(
            f"/api/v1/control/runs/{before.run_id}/normative-evidence",
            headers={"Authorization": "Bearer fixture-token", "X-Cell-Id": "cell-fixture"},
            json={"job_id": before.job_id, "expected_prior_head_ref": None, "evidence": evidence},
        )
        assert response.status_code == 400, response.text
        assert "normative_evidence_binding_invalid" in response.text
        assert "normative_evidence_owned_run_source_mismatch" in response.text
        currents = (
            served_service.get_job_status(before.job_id),
            served_service.get_latest_job_for_run(before.run_id),
        )
        for current in currents:
            _assert_simulation_reader_stays_blocked(current, compiled_ref)
        assert any("normative_evidence" in item.resource_kind for item in opa.inputs)
        assert served_service._control_store.get_normative_evidence_head(before.job_id) is None
        assert served_service._control_store.get_job(before.job_id).progress == original_progress

        body = {"job_id": before.job_id, "expected_prior_head_ref": None, "evidence": evidence}
        headers = {"Authorization": "Bearer fixture-token", "X-Cell-Id": "cell-fixture"}
        path = f"/api/v1/control/runs/{before.run_id}/normative-evidence"

        for token in ("permissionless-token", "foreign-token"):
            denied = client.post(
                path, headers={**headers, "Authorization": f"Bearer {token}"}, json=body
            )
            assert denied.status_code == 403, denied.text
            expected_code = (
                "action_permission_denied"
                if token.startswith("permissionless")
                else "authorization_binding_run_unresolved"
            )
            assert denied.json()["code"] == expected_code
        wrong_run = client.post(
            f"/api/v1/control/runs/{before.run_id}-wrong/normative-evidence",
            headers=headers,
            json=body,
        )
        assert wrong_run.status_code == 403
        assert wrong_run.json()["code"] == "authorization_binding_run_unresolved"
        wrong_job = client.post(path, headers=headers, json={**body, "job_id": "other-job"})
        assert wrong_job.status_code == 403
        assert wrong_job.json()["code"] == "authorization_binding_run_unresolved"
        for extra in ({"compiled_run_ref": compiled_ref}, {"trust": {}}):
            malformed = client.post(path, headers=headers, json={**body, **extra})
            assert malformed.status_code == 422
        malformed = client.post(
            path, headers=headers, json={**body, "expected_prior_head_ref": "not-a-ref"}
        )
        assert malformed.status_code == 422
        assert served_service._control_store.get_normative_evidence_head(before.job_id) is None
        assert served_service._control_store.get_job(before.job_id).progress == original_progress


def test_current_readers_discard_unowned_authority_progress(simulate_only_worker):
    service, before, _compiled, _tmp_path = simulate_only_worker
    compiled_ref = before.progress["compiled_recursive_generation_cycle_ref"]
    forged_ref = "sha256:" + "f" * 64
    service._control_store.upsert_progress(
        job_id=before.job_id,
        progress={
            **before.progress,
            "normative_disposition_ref": forged_ref,
            "normative_head_ref": forged_ref,
            "normative_head_limitation": "caller_claimed_admission",
            "normative_disposition": {
                "authorization_status": "authorized",
                "ranked_recommendations": ["unowned-candidate"],
            },
        },
    )

    stored = service._control_store.get_job(before.job_id)
    assert stored is not None
    assert stored.progress["normative_disposition"]["authorization_status"] == "authorized"
    for current in (
        service.get_job_status(before.job_id),
        service.get_latest_job_for_run(str(before.run_id)),
    ):
        _assert_simulation_reader_stays_blocked(current, compiled_ref)
    assert service._control_store.get_normative_evidence_head(before.job_id) is None


def test_copied_progress_cannot_transfer_normative_source_ownership(
    simulate_only_worker, monkeypatch
):
    service, before, _compiled, _tmp_path = simulate_only_worker
    clone = replace(before, job_id="progress-copy")
    original_get_job = service._control_store.get_job
    original_get_latest = service._control_store.get_latest_job_by_run
    monkeypatch.setattr(
        service._control_store,
        "get_job",
        lambda job_id: clone if job_id == clone.job_id else original_get_job(job_id),
    )
    monkeypatch.setattr(
        service._control_store,
        "get_latest_job_by_run",
        lambda run_id: clone if run_id == clone.run_id else original_get_latest(run_id),
    )
    for current in (
        service.get_job_status(clone.job_id),
        service.get_latest_job_for_run(str(clone.run_id)),
    ):
        assert current.progress["normative_disposition"]["authorization_status"] == "blocked"
        assert current.progress["normative_disposition"]["ranked_recommendations"] == []
        assert (
            current.progress["normative_head_limitation"]
            == "control_job_core_run_attempt_pointer_mismatch"
        )
        assert "normative_head_ref" not in current.progress
        assert current.progress["execution_intent_band"] == "simulate_only_attempt"
        assert current.progress["publication_status"] == "not_run"


def test_simulate_only_candidate_cannot_become_normative_owned_output(simulate_only_worker):
    service, before, _compiled, _tmp_path = simulate_only_worker
    job = service._control_store.get_job(before.job_id)
    with pytest.raises(ValueError, match="normative_evidence_owned_run_source_mismatch"):
        service._normative_owned_job_source(job)
    current_readers = (
        service.get_job_status(job.job_id),
        service.get_latest_job_for_run(str(job.run_id)),
    )
    for current in current_readers:
        assert current.progress["normative_disposition"]["authorization_status"] == "blocked"
        assert current.progress["normative_disposition"]["ranked_recommendations"] == []
        assert (
            current.progress["normative_head_limitation"]
            == "normative_evidence_owned_run_source_mismatch"
        )
        assert current.progress["execution_intent_band"] == "simulate_only_attempt"
        assert current.progress["publication_status"] == "not_run"


def test_simulation_candidate_ref_survives_reopen_for_both_current_readers(simulate_only_worker):
    service, record, compiled, tmp_path = simulate_only_worker
    service.close()
    reopened = _build_control_service(tmp_path, artifact_store=service._artifact_store)
    try:
        stored = reopened._control_store.get_job(record.job_id)
        assert stored is not None and stored.state == "completed"
        compiled_ref = artifacts.ArtifactRef.model_validate(
            stored.progress["compiled_recursive_generation_cycle_artifact_ref"]
        )
        opened = bridge.CompiledRecursiveGenerationCycleRun.model_validate(
            canon.from_canonical_bytes(reopened._artifact_store.get_bytes(compiled_ref))
        )
        assert opened == compiled
        assert (
            str(compiled_ref.artifact_id)
            == stored.progress["compiled_recursive_generation_cycle_ref"]
        )
        for current in (
            reopened.get_job_status(record.job_id),
            reopened.get_latest_job_for_run(str(record.run_id)),
        ):
            assert current.progress["compiled_recursive_generation_cycle_ref"] == str(
                compiled_ref.artifact_id
            )
            assert current.progress["normative_disposition"]["authorization_status"] == "blocked"
            assert (
                current.progress["normative_head_limitation"]
                == "normative_evidence_owned_run_source_mismatch"
            )
            assert current.progress["execution_intent_band"] == "simulate_only_attempt"
            assert current.progress["publication_status"] == "not_run"
    finally:
        reopened.close()
