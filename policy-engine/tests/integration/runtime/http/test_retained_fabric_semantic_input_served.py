"""The ordinary workflow launch uses one exact retained Fabric input binding."""

from __future__ import annotations

import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts.control import WorkflowRunRequest
from polisyos.core.contracts.foundry import CompileRequest, FoundryInputBindingRule
from polisyos.core.contracts.model_input_requirements import load_model_input_obligation
from polisyos.core.contracts.semantic_input_binding import (
    ResolvedInputBindingManifest,
    ResolvedMeasurementInput,
    RetainedFabricInputScopeProjection,
    persist_resolved_input_binding_manifest,
)
from polisyos.core.security import tenant_scope
from polisyos.data_forge.read_api import catalog
from polisyos.fabric.connectors.sources import FileTabularConnector
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.data_plane.bindings import build_input_bindings
from polisyos.foundry.execute import load_state_snapshot
from polisyos.foundry.execute.api import admit_execution_source
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.deployment_security import (
    DeploymentSecurityConfig,
    build_deployment_security,
)
from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection
from polisyos.scientist.adapters.foundry_bridge import DefaultFoundryPort
from polisyos.scientist.orchestration.engine.finalization import FINALIZATION_KIND
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
)
from tests._helpers.acquisition_served_history import CELL, TENANT, _ExternalTrust
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.program_graph_tax_subsidy_input import (
    derive_selected_program_graph_input_interface,
    preflight_selected_program_graph_inputs,
    prepare_program_graph_tax_subsidy_input_case,
    selected_program_graph_input_context,
)
from tests.integration.core_runtime import test_fabric_semantic_model_input as fabric_fixture
from tests.integration.core_runtime.test_registered_sql_semantic_bindings import _withheld
from tests.unit.runtime.quality.test_catalog_source_identity import _selected_fixture


@pytest.fixture
def fabric_workflow_api(tmp_path, monkeypatch):
    """Exercise the normal signed actor and active lease in a dev deployment."""
    code_root, owner_root, selected = _selected_fixture(tmp_path / "source-catalog")
    source = CatalogServingSourceSelection(
        snapshot_root=selected.snapshot_root,
        source_owner_root=owner_root,
        database_relative_path=selected.database_relative_path,
        catalog_run_profile="prod_full",
    )
    monkeypatch.delenv("POLISYOS_CELL_ID", raising=False)
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "embedded")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    trust = _ExternalTrust(tmp_path)
    try:
        deployment = build_deployment_security(DeploymentSecurityConfig.from_mapping(trust.raw))
        app = create_runtime_api_app(
            cas_root=tmp_path / "cas",
            deployment_security=deployment,
            enable_security_middlewares=True,
            repo_root=code_root,
            catalog_source_selection=source,
        )
        with TestClient(app, raise_server_exceptions=False) as client:
            yield trust, deployment, client
    finally:
        trust.close()


def _compiled_fabric_binding(tmp_path, store, monkeypatch, fetches):
    """Use the exact same real Fabric root and compile its own model context."""
    with monkeypatch.context() as capture_fixture:
        capture_fixture.setattr(fabric_fixture, "TENANT", TENANT)
        capture_fixture.setattr(fabric_fixture, "CELL", CELL)
        snapshot, registry = fabric_fixture._new_snapshot(tmp_path, store, capture_fixture, fetches)
        observe_fetch = FileTabularConnector.fetch
    monkeypatch.setattr(FileTabularConnector, "fetch", observe_fetch)

    case = prepare_program_graph_tax_subsidy_input_case(
        tmp_path / "program-graph",
        opening_balance_usd=None,
        model_input_port_declaration_builder=fabric_fixture._port_declaration,
        store=store,
    )
    declaration_ref = case.model_input_port_declaration_ref
    assert declaration_ref is not None
    previous = validate_core_model_json_artifact(TrinityBundle, store, case.trinity_ref)
    trinity = previous.model_copy(
        update={
            "model_spec": previous.model_spec.model_copy(
                update={"data_snapshot_ref": str(snapshot.artifact_id)}
            )
        }
    )
    candidate = validate_core_model_json_artifact(
        PolicyCandidateSchema, store, case.policy_candidate_ref
    ).model_copy(update={"trinity_bundle": trinity})
    candidate_ref = persist_policy_candidate_schema(
        store,
        candidate,
        inputs=[
            input_ref_from_artifact_ref(snapshot, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(case.registry_bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_ref = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(store),
            trinity,
            inputs=[
                input_ref_from_artifact_ref(candidate_ref, role="policy_candidate"),
                input_ref_from_artifact_ref(declaration_ref, role="model_input_port_declaration"),
            ],
        ).model_dump()
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=trinity_ref,
            registry_bundle_ref=case.registry_bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
    (graph_ref,) = (item.ref for item in compiled.derived_refs if item.role == "program_graph")
    predecessor = build_input_bindings(
        store,
        data_snapshot_ref=snapshot,
        registry_bundle_ref=case.registry_bundle_ref,
        rules=[
            FoundryInputBindingRule(
                binding_id="fabric-baseline", source_path="baseline", target_slot_id="agents.income"
            )
        ],
        return_selected_profile=True,
    )
    case = replace(
        case,
        trinity_ref=trinity_ref,
        policy_candidate_ref=candidate_ref,
        data_snapshot_ref=snapshot,
        program_graph_ref=graph_ref,
        exec_plan_ref=compiled.exec_plan_ref,
        compile_report_ref=compiled.compile_report_ref,
        input_bindings_ref=predecessor.input_bindings_ref,
        bound_state_snapshot_ref=predecessor.bound_state_snapshot_ref,
    )
    interface = derive_selected_program_graph_input_interface(case)
    preflight = preflight_selected_program_graph_inputs(
        case, interface, selected_program_graph_input_context(case), steps=(0,)
    )
    (obligation_ref,) = preflight.obligation_refs
    port = load_model_input_obligation(store, obligation_ref).port
    occurrence_ref = catalog.materialize_fabric_measurement_occurrence(
        store,
        data_snapshot_ref=snapshot,
        row_index=0,
        source_definition_ref=port.semantic_definition_ref,
        source_representation_ref=port.representation_ref,
        source_scope=port.scope,
        registry=registry,
    )
    correspondence = catalog.assess_selected_measurement_to_model_candidate(
        store,
        occurrence_ref=occurrence_ref,
        source_definition_ref=port.semantic_definition_ref,
        source_representation_ref=port.representation_ref,
        model_interface_ref=fabric_fixture._selected(interface),
        port_id=port.port_id,
    )
    assert correspondence.status == "candidate" and correspondence.correspondence_basis_ref
    manifest_ref = persist_resolved_input_binding_manifest(
        store,
        ResolvedInputBindingManifest(
            data_snapshot_ref=fabric_fixture._selected(snapshot),
            model_input_obligation_set_ref=fabric_fixture._selected(preflight.obligation_set_ref),
            measurements=(
                ResolvedMeasurementInput(
                    binding_id="fabric-opening-stock",
                    model_input_obligation_ref=fabric_fixture._selected(obligation_ref),
                    selected_occurrence_ref=occurrence_ref,
                    correspondence_ref=correspondence.correspondence_basis_ref,
                    source_path="value.0",
                ),
            ),
            retained_binding_ids=("fabric-baseline",),
        ),
    )
    binding = build_input_bindings(
        store,
        data_snapshot_ref=snapshot,
        registry_bundle_ref=case.registry_bundle_ref,
        resolved_binding_manifest_ref=manifest_ref,
        return_selected_profile=True,
    )
    return case, binding.input_bindings_ref


def test_retained_fabric_binding_runs_and_reopens_through_stock_workflow_api(
    fabric_workflow_api,
    tmp_path,
    monkeypatch,
):
    external, deployment, client = fabric_workflow_api
    container = client.app.state.runtime_container
    service = client.app.state._control_service
    store = container.runtime_api_context.store
    stop_embedded_control_worker(service)
    fetches = []
    with tenant_scope(None, tenant_id=TENANT, cell_id=CELL):
        case, binding_ref = _compiled_fabric_binding(tmp_path, store, monkeypatch, fetches)
    assert fetches
    fetch_count = len(fetches)

    attempts = []
    executions = []
    execute = DefaultFoundryPort.execute

    def observe_execute(owner, store, request, **kwargs):
        attempts.append(request)
        result = execute(owner, store, request, **kwargs)
        executions.append((request, result))
        return result

    monkeypatch.setattr(DefaultFoundryPort, "execute", observe_execute)
    request = WorkflowRunRequest(
        data_source={"input_bindings_ref": binding_ref},
        trinity_bundle_ref=case.trinity_ref,
        registry_bundle_ref=case.registry_bundle_ref,
        execution_profile="dev",
        params={"control_plane_transition": "legacy_shadow"},
    )

    def headers():
        return {
            "Authorization": external.authorization_header("acquisition-operator"),
            "X-Tenant-ID": TENANT,
        }

    def launch_once():
        launch = client.post(
            "/api/v1/control/runs",
            headers=headers(),
            json=request.model_dump(mode="json", exclude_none=True),
        )
        assert launch.status_code == 200, launch.text
        launched = launch.json()
        assert launched["effective_execution_profile"] == "dev"
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=launched["job_id"],
            )
            == launched["job_id"]
        )
        job = service._control_store.get_job(launched["job_id"])
        assert job is not None and job.state == "completed", job
        assert job.progress["authority_result"] == "candidate_only"
        return launched["run_id"]

    def node(run_id, alias):
        response = client.get(f"/api/v1/debug/runs/{run_id}/nodes/{alias}", headers=headers())
        assert response.status_code == 200, response.text
        return response.json()["debug"]["record"]

    snapshot = case.data_snapshot_ref
    assert snapshot.manifest_profile_sha256 is not None
    snapshot_manifest = store._manifest_path_for_ref(
        snapshot.artifact_id, snapshot.manifest_profile_sha256
    )
    with _withheld(snapshot_manifest, tmp_path / "withheld-original-snapshot-profile"):
        refused_run = launch_once()
        refused = node(refused_run, "build_data_snapshot")
        assert refused["status"] == "fail" and refused["error_code"] == "node.invalid_state"
        assert refused["error_details"] == {"input": "input_bindings_ref"}
        assert node(refused_run, "run_simulation")["skip_reason"] == "upstream_failed"
        assert not attempts and len(fetches) == fetch_count

    run_id = launch_once()
    build = node(run_id, "build_data_snapshot")
    assert build["status"] == "ok", build
    assert len(attempts) == len(executions) == 1, node(run_id, "run_simulation")
    actual, result = executions[0]
    assert actual.input_bindings_ref == binding_ref
    assert actual.return_selected_profile is True
    assert result.ok and result.simulation_result_ref is not None, result.notes
    assert result.simulation_result_ref.manifest_profile_sha256 is not None

    runtime_config = container.config
    reader_app = create_runtime_api_app(
        cas_root=runtime_config.cas_root,
        core_runs_root=runtime_config.core_runs_root,
        deployment_security=deployment,
        enable_security_middlewares=True,
        repo_root=runtime_config.repo_root,
        catalog_source_selection=runtime_config.catalog_source_selection,
    )
    assert reader_app.state._control_service is not service
    with TestClient(reader_app, raise_server_exceptions=False) as reader:
        stop_embedded_control_worker(reader.app.state._control_service)
        response = reader.get(
            f"/api/v1/debug/runs/{run_id}/nodes/run_simulation/simulation-result", headers=headers()
        )
        details = reader.get(f"/api/v1/runs/{run_id}", headers=headers())
        assert details.status_code == 200, details.text
        assert "retained_fabric_input_scope" not in details.json()["run"]
        (projected_ref,) = (
            ref
            for ref in details.json()["run"]["root_artifacts"]
            if ref["kind"] == RetainedFabricInputScopeProjection.ARTIFACT_KIND
        )
        refused_details = reader.get(f"/api/v1/runs/{refused_run}", headers=headers())
        assert refused_details.status_code == 200, refused_details.text
        assert all(
            ref["kind"] != RetainedFabricInputScopeProjection.ARTIFACT_KIND
            for ref in refused_details.json()["run"]["root_artifacts"]
        )
        artifact_url = f"/api/v1/artifacts/{projected_ref['artifact_id']}/content"
        profile = {"manifest_profile_sha256": projected_ref["manifest_profile_sha256"]}
        closeout_view = reader.get(artifact_url, headers=headers(), params=profile)
        assert closeout_view.status_code == 409, closeout_view.text
        closeout_problem = closeout_view.json()
        assert closeout_problem["code"] == "authority_surface_admission_blocked"
        decision = closeout_problem["extensions"]["authority_surface_decision"]
        assert (decision["purpose"], decision["reason"], decision["integrity_status"]) == (
            "runtime_closeout_authority",
            "authority_surface_signal_missing",
            "verified",
        )
        absent = reader.get(
            artifact_url,
            headers=headers(),
            params={"manifest_profile_sha256": f"sha256:{'0' * 64}"},
        )
        assert absent.status_code == 404, absent.text
        scope_requested = {"include_retained_fabric_input_scope": "true"}
        scoped = reader.get(f"/api/v1/runs/{run_id}", headers=headers(), params=scope_requested)
        assert scoped.status_code == 200, scoped.text
        assert scoped.headers["cache-control"] == "no-store"
        served_scope = scoped.json()["run"]["retained_fabric_input_scope"]
        assert served_scope["projection_ref"] == projected_ref

        viewer_claims = external._identity_payload(
            "retained-scope-viewer", issued_at=int(time.time()), jti="retained-fabric-viewer"
        ) | {"realm_access": {"roles": ["polisyos_viewer"]}}
        viewer = reader.get(
            f"/api/v1/runs/{run_id}",
            headers={
                "Authorization": f"Bearer {external.encode(viewer_claims)}",
                "X-Tenant-ID": TENANT,
            },
            params=scope_requested,
        )
        assert viewer.status_code == 200, viewer.text
        assert viewer.headers["cache-control"] == "no-store"
        assert "retained_fabric_input_scope" not in viewer.json()["run"]

        projection_ref = ArtifactRef.model_validate(projected_ref)
        assert projection_ref.manifest_profile_sha256 is not None
        projection_manifest_path = store._manifest_path_for_ref(
            projection_ref.artifact_id, projection_ref.manifest_profile_sha256
        )
        with _withheld(projection_manifest_path, tmp_path / "withheld-scope-profile"):
            unselected = reader.get(
                f"/api/v1/runs/{run_id}", headers=headers(), params=scope_requested
            )
            assert unselected.status_code == 200, unselected.text
            assert "retained_fabric_input_scope" not in unselected.json()["run"]

        (finalizer,) = (
            ArtifactRef.model_validate(ref)
            for ref in details.json()["run"]["root_artifacts"]
            if ref["kind"] == FINALIZATION_KIND
        )
        assert finalizer.manifest_profile_sha256 is not None
        selected_finalizer_path = store._manifest_path_for_ref(
            finalizer.artifact_id, finalizer.manifest_profile_sha256
        )
        with _withheld(selected_finalizer_path, tmp_path / "withheld-workflow-finalizer"):
            unfinalized_scope = reader.get(
                f"/api/v1/runs/{run_id}", headers=headers(), params=scope_requested
            )
            assert unfinalized_scope.status_code == 200, unfinalized_scope.text
            assert unfinalized_scope.headers["cache-control"] == "no-store"
            assert "retained_fabric_input_scope" not in unfinalized_scope.json()["run"]

        other_cell_claims = external._identity_payload(
            "acquisition-operator", issued_at=int(time.time()), jti="retained-fabric-other-cell"
        ) | {"cell_id": "018f47a0-0000-7000-8000-000000000002"}
        other_cell_headers = {
            "Authorization": f"Bearer {external.encode(other_cell_claims)}",
            "X-Tenant-ID": TENANT,
        }
        other_cell = reader.get(
            f"/api/v1/runs/{run_id}", headers=other_cell_headers, params=scope_requested
        )
        assert other_cell.status_code == 403, other_cell.text
        assert other_cell.json()["code"] == "cell_binding_mismatch"
    assert response.status_code == 200, response.text
    debug = response.json()["debug"]
    assert debug["artifact_ref"] == result.simulation_result_ref.model_dump(mode="json")
    assert "candidate_reference_only" in debug["notes"]
    with tenant_scope(None, tenant_id=TENANT, cell_id=CELL):
        cold = FileSystemCAS.open_existing_read_only(store.root)
        projection = validate_core_model_json_artifact(
            RetainedFabricInputScopeProjection, cold, projection_ref
        )
        assert served_scope["projection"] == projection.model_dump(mode="json")
        assert cold.get_manifest(projection_ref).inputs == projection.lineage_inputs()
        assert projection.run_id == run_id
        assert artifact_ref_identity_key(
            projection.simulation_result_ref
        ) == artifact_ref_identity_key(result.simulation_result_ref)
        assert artifact_ref_identity_key(
            projection.input_bindings_ref
        ) == artifact_ref_identity_key(binding_ref)
        assert projection.source_currentness_status == "not_established"
        assert projection.authoritative_for == ()
        assert projection.model_dump(mode="json")["observations"] == [
            {
                "binding_id": "fabric-opening-stock",
                "scope": {
                    "population_ref": "population:treasury",
                    "geography_ref": "UA",
                    "jurisdiction_ref": "UA",
                    "period_start": "2022-01-01",
                    "period_end": "2022-12-31",
                    "time_role": "observation_time",
                    "period_basis": "calendar_year",
                },
                "unit_id": "usd",
            }
        ]
        admitted = admit_execution_source(cold, result.simulation_result_ref)
        assert admitted.basis.input_bindings_ref == binding_ref
        assert admitted.basis.data_snapshot_ref is not None
        assert admitted.basis.candidate_ref is not None
        assert artifact_ref_identity_key(admitted.basis.data_snapshot_ref) == (
            artifact_ref_identity_key(case.data_snapshot_ref)
        )
        assert artifact_ref_identity_key(admitted.basis.candidate_ref) == (
            artifact_ref_identity_key(case.policy_candidate_ref)
        )
        assert admitted.simulation_result.state_snapshot_ref is not None
        assert debug["simulation_result"]["state_snapshot_ref"] == (
            admitted.simulation_result.state_snapshot_ref.model_dump(mode="json")
        )
        after = load_state_snapshot(
            cold, snapshot_ref=admitted.simulation_result.state_snapshot_ref
        )
        assert float(after.government_balance) == 562.5
        assert "source_currentness_not_established" in admitted.semantic_input_limitation_codes
    assert len(attempts) == len(executions) == 1
    assert len(fetches) == fetch_count
