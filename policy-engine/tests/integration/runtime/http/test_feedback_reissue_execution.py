from __future__ import annotations

from typing import Any

import pytest

from polisyos.core.security import PolicyOSRole, tenant_scope
from polisyos.runtime.http.services.feedback import FeedbackService
from polisyos.runtime.http.services.run_index import RunIndexService
from polisyos.scientist.feedback.core import DecisionMonitoringContract
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.program_graph_tax_subsidy_input import (
    prepare_program_graph_tax_subsidy_input_case,
)
from tests.unit.runtime.http.services.test_feedback import _put_source_read_event
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
    _install_bound_test_step_up,
)
from tests.unit.runtime.http.test_runtime_api_authz import (
    _runtime_api_authz_catalog_selection as _runtime_api_authz_catalog_selection,
)
from tests.unit.runtime.http.test_runtime_api_authz import (
    runtime_api_env as runtime_api_env,
)


@pytest.fixture
def _reissue_control_store(
    runtime_api_env: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """Keep the governed worker and its queue in a disposable PostgreSQL schema."""
    import os

    from tests._helpers.runtime_http import isolated_postgres_schema_dsn

    dsn = os.environ.get("POLISYOS_TEST_C57_DISPOSABLE_PG_DSN")
    if not dsn:
        pytest.skip("A disposable PostgreSQL control-plane schema is required")
    with isolated_postgres_schema_dsn(dsn, schema_prefix="feedback_reissue") as (_, scoped):
        monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
        monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "postgres")
        monkeypatch.setenv("POLISYOS_CONTROL_POSTGRES_DSN", scoped)
        yield


@pytest.mark.integration
@pytest.mark.usefixtures("_reissue_control_store")
def test_selected_monitoring_event_reissue_executes_and_preserves_packet_history(
    runtime_api_env: dict[str, Any],  # noqa: F811
    tmp_path,
) -> None:
    """Queue and execute a selected-event reissue while retaining the issued packet."""
    bearer = _fixture_bearer("feedback-reissue-execution")
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
    )
    tenant_id = runtime_api_env["tenant_a"]
    claims = _claims(
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
        jti="jwt-feedback-reissue-execution",
        roles=frozenset({PolicyOSRole.ADMIN}),
    )
    provider.put_claim(bearer, claims)

    with client:
        control = client.app.state._control_service
        assert control._control_store.backend == "postgres"
        stop_embedded_control_worker(control)
        store = control._artifact_store
        run_index = RunIndexService(
            store=store,
            core_runs_root=control._core_runs_root,
        )

        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id):
            # A WorkspaceLoop search receipt alone does not issue a DecisionPacket.
            # Start with the actual persisted packet indexed by the HTTP fixture.
            source_run = run_index.get_run(runtime_api_env["core_run_id"])
            assert source_run is not None and source_run.decision_packet_ref is not None
            packet_ref = source_run.decision_packet_ref

            feedback = FeedbackService(store=store, run_index=run_index)
            original_packet_bytes = store.get_bytes(packet_ref)
            initial_view, _, _, _ = feedback.evaluate_run_feedback(source_run)
            assert initial_view.monitoring_contract_ref is not None
            assert initial_view.monitoring_report is not None
            contract_ref = str(initial_view.monitoring_contract_ref.artifact_id)
            contract = feedback._feedback._load_model(
                contract_ref,
                DecisionMonitoringContract,
            )
            source_read_ref, source_actuals = _put_source_read_event(
                feedback,
                source_run,
                packet_ref=str(packet_ref.artifact_id),
                contract_ref=contract_ref,
                contract=contract,
                observed_metrics=initial_view.monitoring_report.metrics,
                event_key=f"{source_run.run_id}:selected-monitoring-event",
            )
            packet_payload = feedback._load_json(packet_ref)
            selected_report, selected_refs = feedback._feedback.evaluate_packet(
                run_id=source_run.run_id,
                packet_ref=str(packet_ref.artifact_id),
                packet_payload=packet_payload,
                source_actuals_payload=source_actuals,
                source_read_ref=source_read_ref,
            )
            assert selected_refs.reissue_plan_ref is not None
            selected_view = feedback.get_run_feedback(source_run)
            assert selected_view.monitoring_report == selected_report
            assert selected_view.reissue_plan_ref is not None
            assert str(selected_view.reissue_plan_ref.artifact_id) == selected_refs.reissue_plan_ref

        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id):
            revised_case = prepare_program_graph_tax_subsidy_input_case(
                tmp_path / "revised",
                opening_balance_usd=10_500,
                store=store,
            )

            from dataclasses import replace

            from polisyos.core.artifacts import validate_core_model_json_artifact
            from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo
            from polisyos.core.contracts.fabric import DataSnapshot, DataSnapshotRef
            from polisyos.fabric.data_plane.orchestrator import _ingestion_snapshot_write_options

            # The ingest profile is not an owner-scoped reissue basis. Preserve its
            # exact content and selected lineage under a separate scoped profile.
            raw_ref = DataSnapshotRef.model_validate(
                revised_case.data_snapshot_ref.model_dump(mode="python")
            )
            with pytest.raises(ValueError, match="reissue_basis_owner_scope_mismatch"):
                feedback._validate_reissue_data_snapshot(source_run, raw_ref)
            snapshot = validate_core_model_json_artifact(DataSnapshot, store, raw_ref)
            basis = store.put_json(
                snapshot,
                replace(
                    _ingestion_snapshot_write_options(snapshot),
                    tenant_context=ArtifactTenantContextInfo(
                        tenant_id=tenant_id, cell_id=cell.cell_id
                    ),
                ),
                return_selected_profile=True,
            )
            assert basis.artifact_id == raw_ref.artifact_id
            assert basis.manifest_profile_sha256 != raw_ref.manifest_profile_sha256

        response = client.post(
            f"/api/v1/control/runs/{source_run.run_id}/reissue",
            headers={
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": tenant_id,
                "X-PolicyOS-Step-Up": _install_bound_test_step_up(client),
            },
            json={"data_snapshot_ref": basis.model_dump(mode="json")},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "accepted"
        assert payload["reissue_plan_ref"]["artifact_id"] == selected_refs.reissue_plan_ref
        reissued_run_id = payload["reissued_run_id"]
        assert reissued_run_id and reissued_run_id != source_run.run_id
        reissue_job = control._control_store.get_latest_job_by_run(reissued_run_id)
        assert reissue_job is not None and reissue_job.state == "pending", reissue_job
        reissue_job_id = reissue_job.job_id
        assert (
            dispatch_one_control_job(
                store=control._control_store,
                handler=control._process_control_job,
                expected_job_id=reissue_job_id,
            )
            == reissue_job_id
        )
        reissue_job = control._control_store.get_job(reissue_job_id)
        assert reissue_job is not None and reissue_job.state == "completed", (
            None if reissue_job is None else reissue_job.error_message
        )

        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell.cell_id):
            run_index.refresh(force=True)
            preserved_source = run_index.get_run(source_run.run_id)
            assert preserved_source is not None and preserved_source.decision_packet_ref is not None
            assert preserved_source.decision_packet_ref == packet_ref
            assert store.get_bytes(preserved_source.decision_packet_ref) == original_packet_bytes
            assert feedback._load_json(packet_ref)["run_id"] == source_run.run_id

            from polisyos.runtime.quality.authority import ProductionLoopRunProof

            # Inspect the worker's actual selected basis and persisted terminal
            # output. A completed workspace search has no packet-issuer role.
            assert reissue_job.payload_ref is not None
            request = feedback._load_json(reissue_job.payload_ref)
            assert request["run_id"] == reissued_run_id
            new_state = request["state_payload"]
            assert new_state["run_id"] == reissued_run_id
            assert new_state["inputs"]["data_snapshot_ref"] == basis.model_dump(mode="json")
            assert new_state["params"]["reissue_basis_update_ref"] == basis.model_dump(mode="json")
            assert new_state["params"]["reissued_from_run_id"] == source_run.run_id
            assert new_state["params"]["reissue_plan_ref"] == selected_refs.reissue_plan_ref
            progress = reissue_job.progress
            assert progress["authority_path"] == "workspace_loop"
            proof_payload = feedback._load_json(progress["production_loop_run_proof_ref"])
            assert proof_payload == progress["production_loop_run_proof"]
            proof = ProductionLoopRunProof.model_validate(proof_payload)
            assert proof.run_id == reissued_run_id and proof.job_id == reissue_job_id
            assert list(proof.control_store_state_transitions) == [
                "pending",
                "running",
                "completed",
            ]
            assert str(basis.artifact_id) in proof.input_artifacts
            assert progress["search_ledger_ref"] in proof.output_cas_refs
            assert proof.output_search_exit_contract_ref == progress["search_exit_contract_ref"]
            assert proof.output_replay_proof_ref is not None
            assert (
                feedback._load_json(proof.output_search_exit_contract_ref)
                == progress["search_exit_contract"]
            )
            assert (
                feedback._load_json(proof.output_replay_proof_ref)
                == progress["outcome_replay_proof"]
            )
            assert any(
                row.get("observed_job_state") == "completed"
                and row.get("matched_search_exit_contract_ref") is True
                for row in proof.surface_readbacks
            )
            assert not progress.get("decision_packet_ref")
            with pytest.raises(KeyError, match=reissued_run_id):
                run_index.get_run(reissued_run_id)
