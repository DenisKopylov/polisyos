from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests._helpers.n7_fiscal_snapshot import PublishedFiscalObservationFile


def test_candidate_snapshot_world_carrier_is_read_only_and_legacy_registry_stays_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Candidate reads keep the N5 world while legacy registry admission stays strict."""

    from dataclasses import replace
    from types import SimpleNamespace

    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerBindingError,
        RecordedAcquisitionOwnerGateway,
        _require_candidate_selected_snapshot_gateway,
    )
    from polisyos.runtime.quality.generation_cycle import (
        _N7_CANDIDATE_SELECTED_SNAPSHOT_READ_KEY,
        GenerationCycleController,
        GenerationCycleError,
        _n7_substrate_registry,
    )
    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
        complete_candidate_cycle_catalog_source,
    )

    inputs = build_candidate_cycle_substrate_route_inputs(tmp_path / "source")
    with pytest.raises(AcquisitionPlannerBindingError) as wrong_gateway:
        _require_candidate_selected_snapshot_gateway(
            owner_gateway=RecordedAcquisitionOwnerGateway(artifacts_by_requirement={}),
            design_problem=inputs.problem,
            verified_nl_job_scope=None,
            selected_requirement_ref="data-requirement:untrusted",
            artifact_store=None,
        )
    assert str(wrong_gateway.value) == "n7_candidate_selected_snapshot_gateway_not_established"
    with complete_candidate_cycle_catalog_source(inputs.root, monkeypatch) as prepared:
        _selection, catalog_source, _catalog_registry = prepared
        controller = GenerationCycleController(
            repo_root=inputs.root,
            cycle_substrate_context=inputs.seed_context,
            catalog_serving_source=catalog_source,
        )
        with catalog_serving_source_scope(catalog_source):
            snapshot = controller._n7_world_snapshot(
                inputs.problem,
                cycle=SimpleNamespace(
                    simulation=SimpleNamespace(
                        k_world_ref_before=inputs.seed_context.world_model_record_content_hash,
                        k_world_ref_after=inputs.seed_context.world_model_record_content_hash,
                    )
                ),
                acquisition_request={_N7_CANDIDATE_SELECTED_SNAPSHOT_READ_KEY: True},
                specs=(),
            )
            assert snapshot.substrate_registry is None
            assert snapshot.known_slots == ()
            assert snapshot.dependency_index == {}
            assert snapshot.design_revalidation_stages == {}
            assert snapshot.world_ref == inputs.seed_context.world_model_record_content_hash
            assert snapshot.world_model_record_ref == snapshot.world_ref

            with pytest.raises(GenerationCycleError) as world_mismatch:
                controller._n7_world_snapshot(
                    inputs.problem,
                    cycle=SimpleNamespace(
                        simulation=SimpleNamespace(
                            k_world_ref_before=snapshot.world_ref,
                            k_world_ref_after="sha256:" + "0" * 64,
                        )
                    ),
                    acquisition_request={_N7_CANDIDATE_SELECTED_SNAPSHOT_READ_KEY: True},
                    specs=(),
                )
            assert world_mismatch.value.code == "n7_candidate_selected_snapshot_world_mismatch"

            with pytest.raises(GenerationCycleError) as refusal:
                _n7_substrate_registry(
                    inputs.problem,
                    families=(),
                    repo_root=inputs.root,
                    cycle_substrate_context=inputs.seed_context,
                    catalog_serving_source=catalog_source,
                )
            assert refusal.value.code == "n7_catalog_source_refused"
            assert (
                refusal.value.source_refusal_code == "catalog_source_registry_readmission_required"
            )

        original_catalog_source = controller._catalog_serving_source
        controller._catalog_serving_source = replace(catalog_source)
        try:
            with pytest.raises(GenerationCycleError) as wrong_catalog:
                controller._n7_world_snapshot(
                    inputs.problem,
                    cycle=SimpleNamespace(
                        simulation=SimpleNamespace(
                            k_world_ref_before=inputs.seed_context.world_model_record_content_hash,
                            k_world_ref_after=inputs.seed_context.world_model_record_content_hash,
                        )
                    ),
                    acquisition_request={_N7_CANDIDATE_SELECTED_SNAPSHOT_READ_KEY: True},
                    specs=(),
                )
        finally:
            controller._catalog_serving_source = original_catalog_source
        assert wrong_catalog.value.code == "n7_catalog_source_refused"
        assert wrong_catalog.value.source_refusal_code == "catalog_source_context_mismatch"


@pytest.fixture
def served_n7_fiscal_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, PublishedFiscalObservationFile]]:
    """Publish the bounded observation file before entering the async served test."""
    from tests._helpers.n7_fiscal_snapshot import publish_fiscal_observation_file

    owner_root = tmp_path / "fiscal-owner"
    with publish_fiscal_observation_file(owner_root=owner_root, monkeypatch=monkeypatch) as owner:
        yield owner_root, owner


@pytest.mark.integration
@pytest.mark.asyncio
async def test_served_n7_reopens_selected_fiscal_capture_without_refetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_n7_fiscal_owner: tuple[Path, PublishedFiscalObservationFile],
) -> None:
    """Consume a captured fiscal observation through the admitted child and fresh readers."""
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import ArtifactRef, load_core_json_artifact
    from polisyos.core.contracts.fabric import DataSnapshot, MeasurementRootDataSnapshotLineage
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.data_forge.read_api.catalog import DatasetCatalogGraph
    from polisyos.fabric.retrieval.custody import read_captured_fetch
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import generation_cycle
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.acquisition_planner import AcquisitionReceipt
    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY,
    )
    from polisyos.runtime.quality.generation_cycle import GenerationCycleController
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourceSelection,
        resolve_catalog_serving_source,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )
    from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway
    from tests._helpers.generic_n4_served_replay import (
        _RECORDING_ID,
        REPO_ROOT,
        _declared_generic_component_knobs,
        _n7_project_source_action_recording,
        prepare_generic_n4_served_replay,
    )
    from tests._helpers.local_nl_fixture import (
        assert_local_nl_fixture_run,
        install_local_nl_fixture,
    )
    from tests._helpers.n7_fiscal_snapshot import (
        capture_fiscal_selected_snapshot,
        compile_fiscal_candidate_requirement,
    )
    from tests.integration.runtime_quality.test_n7_fiscal_candidate_selected_snapshot_served import (
        _fiscal_candidate_reply,
    )
    from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

    owner_root, owner = served_n7_fiscal_owner
    source_root = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "n7-selected-source",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs("served_tax_global_scalar"),
    ).root
    selection = CatalogServingSourceSelection(
        snapshot_root=owner.published.snapshot_root,
        source_owner_root=owner_root,
        catalog_run_profile="prod_full",
    )
    source = resolve_catalog_serving_source(
        source_root, selection=selection, requested_profile="prod_full"
    )
    recording = next(
        row
        for row in n4_contract._load_recordings(REPO_ROOT)
        if row["design_problem_id"] == _RECORDING_ID
    )
    raw_request, envelope, _problem, recorded_compiler_reply = _fiscal_candidate_reply(recording)

    def compiler_reply(request_body: Mapping[str, object]) -> Mapping[str, object]:
        reply = dict(recorded_compiler_reply(request_body))
        constraints = reply.get("constraints")
        assert isinstance(constraints, list)
        exact_constraints = []
        for constraint in constraints:
            assert isinstance(constraint, Mapping)
            assert constraint["admissibility_basis"] == "request_text"
            text = constraint["source_text"]
            assert isinstance(text, str) and text in raw_request
            exact_constraints.append({**constraint, "description": text})
        reply["constraints"] = exact_constraints
        return reply

    (intent,) = envelope.intents
    identity = build_fixture_identity_claims()
    tenant_id, cell_id = identity.tenant_id, identity.cell_id
    assert tenant_id and cell_id
    observed_routes: list[tuple[Any, Any, AcquisitionReceipt]] = []
    from dataclasses import replace

    observed_profile_pairs: list[tuple[str, str]] = []
    resolve_pair = generation_cycle._local_fixture_simulation_pair

    def observe_pair(**kwargs: Any) -> tuple[str, str] | None:
        pair = resolve_pair(**kwargs)
        assert pair is not None
        job = kwargs["fixture"]
        for alternative, reason in (
            (None, "nl_fixture_simulation_handoff_not_established"),
            ((pair[1], pair[0]), "nl_fixture_simulation_handoff_not_established"),
            ((pair[0], "sha256:" + "f" * 64), "nl_fixture_simulation_family_mismatch"),
        ):
            issuer = replace(job.issuer, simulation_profile_hashes=alternative)
            with pytest.raises(generation_cycle.DesignProblemAuthorityError, match=reason):
                resolve_pair(**{**kwargs, "fixture": replace(job, issuer=issuer)})
        observed_profile_pairs.append(pair)
        return pair

    monkeypatch.setattr(generation_cycle, "_local_fixture_simulation_pair", observe_pair)
    run_n7 = GenerationCycleController._run_n7_acquisition_if_requested

    def observe_n7(
        controller: GenerationCycleController, problem: Any, **kwargs: Any
    ) -> AcquisitionReceipt | None:
        receipt = run_n7(controller, problem, **kwargs)
        if receipt is not None:
            observed_routes.append(
                (controller._measurement_root_execution_binding, kwargs["planned_route"], receipt)
            )
        return receipt

    monkeypatch.setattr(GenerationCycleController, "_run_n7_acquisition_if_requested", observe_n7)
    with ControlledCandidateGateway() as candidate_gateway:
        for key, value in candidate_gateway.environment().items():
            monkeypatch.setenv(key, value)
        prepared = await prepare_generic_n4_served_replay(
            tmp_path=tmp_path / "served-replay",
            controlled_candidate_gateway=candidate_gateway,
            monkeypatch=monkeypatch,
            tenant_id=tenant_id,
            cell_id=cell_id,
            child_count=1,
            recording_mode="served_tax_global_scalar",
            materialize_source_parameters=True,
            synthetic_settled_provider=True,
            runtime_hints_overlay={
                DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY: envelope.model_dump(mode="json"),
            },
            compiler_reply_factory=compiler_reply,
            source_root=source_root,
            catalog_serving_source=source,
            catalog_source_selection=selection,
            raw_request_override=raw_request,
            fiscal_prior_balance_candidate_input=True,
            source_action_projection="declared_tax_rate_action",
        )
        diversity = prepared.organ_run.result.diversity_report
        assert diversity.min_required == 3
        assert diversity.diverse_enough and diversity.unique_diversity_key_count == 3
        assert prepared.recorded_problem.domain == "fiscal"
        assert prepared.recorded_problem.outcome_of_interest.target_variable == "government.balance"
        assert prepared.app_kwargs["catalog_source_selection"] == selection
        (selected_lever,) = prepared.recorded_problem.candidate_lever_space.candidate_levers
        (child,) = prepared.children
        (profile,) = prepared.generic_child_profiles
        (child_lever,) = child.problem.candidate_lever_space.candidate_levers
        for lever in (selected_lever, child_lever):
            assert lever.operator_kind == "tax_relief_rate"
            assert lever.target_slot == "global.tax_rate"
        assert prepared.base_profile.rule.operator_kind == "tax_relief_rate"
        assert prepared.base_profile.rule.target_world_slot == "global.tax_rate"
        assert profile.profile_selection_kind == "n4_candidate_child"
        assert profile.profile_selection_ref == prepared.child_keys[0]
        assert child_lever.target_slot in {
            item.slot_id for item in profile.context_inputs.world_model_record.policy_slot_map
        }
        assert prepared.recording["recording_id"] == prepared.source_recording_id
        assert (
            prepared.recording["recording_content_hash"] == prepared.source_recording_content_hash
        )
        projection = _n7_project_source_action_recording(
            prepared.recording,
            problem=prepared.recorded_problem,
            operator_kind="tax_relief_rate",
            target_world_slot="global.tax_rate",
            include_declared_bounds=True,
            bind_review_at_request=True,
        )
        assert projection["derived_from_content_hash"] == prepared.source_recording_content_hash
        consumed = {
            call.raw_llm_response
            for call in prepared.organ_run.result.llm_calls
            if call.role_hint == "formalizer" and call.status == "success"
        }
        replayed = {
            row["raw_response"]
            for row in projection["responses"]
            if row.get("role") == "formalizer" and row.get("status") == "success"
        }
        changed = {
            row["raw_response"]
            for row in projection["responses"]
            if row.get("derived_from_response_hash")
        }
        assert consumed <= replayed and consumed & changed
        assert changed.isdisjoint(
            row.get("raw_response") for row in prepared.recording["responses"]
        )

        report = compile_fiscal_candidate_requirement(
            problem=prepared.recorded_problem, intent=intent
        )
        (spec,) = report.specs
        graph = DatasetCatalogGraph(
            source.database_path, source.index_dir, overlay_path=source.overlay_path
        )
        try:
            selected = capture_fiscal_selected_snapshot(
                approved_root=owner_root,
                binding_workspace=tmp_path / "measurement-root",
                expected_csv_path=owner.csv_path,
                source=source,
                graph=graph,
                providers=owner.providers,
                store=prepared.runtime_api_context.store,
                problem=prepared.recorded_problem,
                spec=spec,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
        finally:
            graph.close()
        assert selected.plan.metric_id == "economic.fiscal_balance"
        assert selected.plan.profile_id == owner.profile_id
        assert selected.plan.connector_id == "files.tabular"
        assert [request.page_size for request in owner.fetch_requests] == [
            max(10, min(selected.plan.max_preview_rows, 50)),
            None,
            None,
        ]

        app = create_runtime_api_app(**prepared.app_kwargs)
        with TestClient(app) as client:
            control_service = app.state._control_service
            stop_embedded_control_worker(control_service)
            profile_id = install_local_nl_fixture(
                control_service,
                candidate_gateway,
                tmp_path,
                model_id=prepared.model_id,
                questions=(raw_request,),
                include_consolidation=False,
                simulation_profiles=prepared.app_kwargs["generic_cycle_simulation_profiles"],
            )
            accepted_response = client.post(
                "/api/v1/control/runs/nl",
                headers={"Idempotency-Key": "served-n7-fiscal-capture-20261020"},
                json={
                    **prepared.request_json,
                    "llm_profile_ids": [profile_id],
                    "max_iterations": 1,
                    "data_source": {
                        "data_snapshot_ref": selected.data_snapshot_ref.model_dump(mode="json")
                    },
                },
            )
            assert accepted_response.status_code == 200, accepted_response.text
            accepted = accepted_response.json()
            queued = control_service._control_store.get_job(accepted["job_id"])
            assert queued is not None
            assert queued.kind == "natural_language_run" and queued.state == "pending"
            assert queued.run_id == accepted["run_id"]
            assert queued.attempt == 0 and queued.lease_owner is None
            assert queued.payload_ref and queued.started_at is None
            assert (
                await asyncio.to_thread(
                    dispatch_one_control_job,
                    store=control_service._control_store,
                    handler=control_service._process_control_job,
                    expected_job_id=accepted["job_id"],
                )
                == accepted["job_id"]
            )
            job = control_service._control_store.get_job(accepted["job_id"])
            assert job is not None
            assert candidate_gateway.compiler_request_bodies()
            assert job.state == "completed", (job.state, getattr(job, "error_message", None))
            assert observed_profile_pairs == [
                (prepared.root_profile.content_hash, profile.content_hash)
            ]
            assert_local_nl_fixture_run(
                tmp_path,
                str(job.run_id),
                accepted["job_id"],
                include_consolidation=False,
                include_child=True,
            )
            assert len(owner.fetch_requests) == 3

            fresh_job = client.get(f"/api/v1/control/jobs/{accepted['job_id']}")
            assert fresh_job.status_code == 200
            assert fresh_job.json()["state"] == "completed"
            run_id = job.progress.get("core_run_id")
            assert isinstance(run_id, str) and run_id
            assert client.get(f"/api/v1/runs/{run_id}").status_code == 200
            ((binding, route, observed_receipt),) = observed_routes
            assert binding is not None and binding.authority_eligible
            assert binding.selected_data_snapshot_ref == selected.data_snapshot_ref
            assert route is not None and route.candidate_only_retained_read
            assert route.basis.unbound_input_fields == ()
            (selected_gap,) = route.basis.routed_compiler_gaps
            assert "requirement_gap" not in route.acquisition_request
            assert selected_gap.compiled_requirement_ref is not None

            fresh_store = build_runtime_api_context(
                cas_root=prepared.cas_root, core_runs_root=prepared.cas_root / "runs"
            ).store
            compiled_ref = ArtifactRef.model_validate(
                job.progress["compiled_recursive_generation_cycle_artifact_ref"]
            )
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                    load_core_json_artifact(fresh_store, compiled_ref)
                )
                run = compiled.recursive_run
                root_node = next(node for node in run.nodes if node.node_ref == run.root_node_ref)
                assert root_node.cycle_run is None
                (leaf,) = run.leaf_nodes
                assert leaf.parent_ref == root_node.node_ref
                assert root_node.child_refs == (leaf.node_ref,)
                assert leaf.cycle_run is not None
                assert leaf.cycle_run.terminal_status == "blocked"
                assert leaf.cycle_run.blocked_reason == "generic_cycle_simulation_candidate_only"
                (observed_cycle,) = tuple(
                    cycle
                    for cycle in leaf.cycle_run.cycles
                    if cycle.acquisition_receipt is not None
                )
                receipt = AcquisitionReceipt.model_validate(observed_cycle.acquisition_receipt)
                assert receipt == observed_receipt
                (compiled_requirement,) = receipt.compiled_requirement_specs
                assert (
                    compiled_requirement["requirement_id"] == selected_gap.compiled_requirement_ref
                )
                assert compiled_requirement["required_data_families"] == ["economic.fiscal_balance"]
                (artifact,) = receipt.owner_artifacts
                assert artifact.owner_component == "fabric.retrieval"
                response = artifact.payload["owner_response"]
                assert (
                    response["owner_response_kind"] == "fabric_selected_measurement_root_snapshot"
                )
                assert response["candidate_only"] is True
                assert response["source_agreement_status"] == "not_replayed_at_n7_consumption"
                assert response["selected_data_snapshot_ref"]["artifact_id"] == str(
                    selected.data_snapshot_ref.artifact_id
                )
                assert response["consumer_binding"]["job_id"] == accepted["job_id"]
                assert response["consumer_binding"]["run_id"] == job.run_id
                assert artifact.payload["acquired_substrate_registrations"] == []
                assert artifact.payload["candidate_bindings"] == []

                snapshot = DataSnapshot.model_validate(
                    load_core_json_artifact(fresh_store, selected.data_snapshot_ref)
                )
                assert type(snapshot.source_lineage) is MeasurementRootDataSnapshotLineage
                assert snapshot.source_lineage.fetch_receipt_ref == selected.fetch_receipt_ref
                assert snapshot.source_lineage.catalog_binding_ref == selected.catalog_binding_ref
                captured = read_captured_fetch(
                    store=fresh_store,
                    fetch_receipt_ref=selected.fetch_receipt_ref,
                    catalog=None,
                    max_payload_bytes=16_384,
                    max_rows=1,
                )
                assert captured.payload_ref == selected.payload_ref
                assert captured.catalog_binding.binding is not None
                assert captured.catalog_binding.binding.source == owner.source_id
                assert captured.catalog_binding.binding.metric_id == selected.plan.metric_id
                assert (
                    captured.catalog_binding.binding.request_dataset_id == selected.plan.dataset_id
                )
                assert captured.result.data["value"].tolist() == [17.5]
                assert receipt.grown_world_before_ref == receipt.grown_world_after_ref
                assert receipt.grown_world_added_slots == ()
                assert receipt.network_call_count == 0
                assert (
                    receipt.cost_summary_usd
                    == sum(item.cost_usd for item in receipt.owner_artifacts)
                    == 0.0
                )
                (selected_record,) = receipt.planner_report.acquisition_records
                selected_strategy = next(
                    record
                    for record in selected_record.strategy_records
                    if record.strategy == selected_record.recommended_strategy
                )
                # This route consumes the existing capture. No measurement VOI
                # report was selected, so even a zero actual cost is not a quote.
                # The direct persisted-payload fetch and positive cost from a
                # selected measurement report are checked at their distinct owners
                # in test_acquisition_planner{,_measurement_voi}.py.
                assert selected_strategy.strategy == "public_registry"
                assert selected_strategy.eligible
                assert selected_record.voi_ranking_ref is None
                assert all(
                    strategy.voi_decision_ref is None
                    and strategy.voi_rank is None
                    and strategy.voi_expected_cost is None
                    and strategy.voi_expected_value is None
                    for strategy in selected_record.strategy_records
                )
            assert len(owner.fetch_requests) == 3
