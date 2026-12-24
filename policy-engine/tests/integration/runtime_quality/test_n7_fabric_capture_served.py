from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest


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


class _ServedAcquisitionGrounding:
    """Issue one controlled acquisition gap from the actual selected candidate."""

    def __call__(
        self,
        *,
        candidate: Any,
        problem: Any,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> Any:
        del problem, cycle_index, generation_result
        from polisyos.runtime.quality.generation_cycle import (
            CandidateGroundingObservation,
        )

        return CandidateGroundingObservation(
            candidate_id=str(candidate.candidate_id),
            status="grounding_gap",
            grounding_score=0.1,
            issue_codes=("acquire_data:controlled_test_fixture_missing",),
            current_valid=False,
        )


@pytest.fixture
def served_n7_recorded_file_owner(tmp_path: Path) -> Any:
    """Build the synchronous published-catalog fixture before pytest starts the async loop."""

    from tests.unit.fabric.test_retrieval_fetch_custody import (
        build_recorded_file_fetch_owner,
    )

    with build_recorded_file_fetch_owner(
        tmp_path / "fabric-owner",
        canonicalize_catalog_source=True,
        catalog_connector_params={},
        publish_current_catalog=True,
    ) as owner:
        yield owner


@pytest.mark.integration
@pytest.mark.asyncio
async def test_served_n7_acquisition_captures_selected_local_fabric_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_n7_recorded_file_owner: Any,
) -> None:
    """An admitted simulate-only NL POST reaches typed N7 and concrete Fabric capture."""

    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.core import canon
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.data_forge.read_api import catalog as catalog_read_api
    from polisyos.data_requirement import (
        DataQualityMinimums,
        DataRequirementScope,
        DataRequirementSpec,
    )
    from polisyos.fabric.connectors.base import ConnectionConfig
    from polisyos.fabric.retrieval.service import RetrievalService
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionReceipt,
        RealAcquisitionOwnerGateway,
    )
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleController,
        PendingN8ValuePort,
    )
    from polisyos.runtime.quality.substrate_registry import (
        resolve_catalog_serving_source,
    )
    from tests._helpers.control_worker import dispatch_one_control_job
    from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway
    from tests._helpers.generic_n4_served_replay import (
        REPO_ROOT,
        _n7_project_source_action_recording,
        prepare_generic_n4_served_replay,
    )
    from tests._helpers.local_nl_fixture import install_local_nl_fixture

    requirement = DataRequirementSpec(
        requirement_id="data-requirement:served-n7-metric-test",
        claim_id="claim-served-n7-metric-test",
        required_data_families=("metric.test",),
        scope=DataRequirementScope(
            population="msmes",
            geography="state_or_region",
            time="annual",
            time_role="observation_time",
        ),
        recency_horizon="P90D",
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(min_quality_score=0.8, min_completeness=0.95),
        missingness_tolerance=0.02,
        transformation_tolerance="none",
        admissibility_predicates=("source_family_matches_compiled_requirement",),
        mandatory_facets=("source_contract_ref", "lineage_refs"),
        concept_spine_refs=("concept:msme",),
        authority_profile_refs=("authority_profile.production",),
        metadata={
            "fabric_capture_mode": "persisted_payload",
            "scope_profile": {
                "profile_id": "fixture:catalog-capture:ua-2026",
                "jurisdiction": None,
                "time_window": {"start": None, "end": None},
                "time_role": "observation_time",
                "granularity": "annual",
                "required_constructs": [],
                "candidate_construct_proposals": [],
            },
        },
    )
    source_context = resolve_catalog_serving_source(
        REPO_ROOT,
        selection=None,
        requested_profile="prod_full",
    )
    identity = build_fixture_identity_claims()
    tenant_id, cell_id = identity.tenant_id, identity.cell_id
    assert tenant_id and cell_id

    n7_route_observations: list[dict[str, Any]] = []
    gateways: list[RealAcquisitionOwnerGateway] = []
    resolve_observations: list[tuple[Any, Any, Any]] = []
    capture_plan_counts: list[int] = []
    services: list[RetrievalService] = []

    owner = served_n7_recorded_file_owner
    with ControlledCandidateGateway() as candidate_gateway:
        # Exercise the loopback compiler that owns this exact input. The
        # generic simulation client has its own unrelated problem fixture.
        for key, value in candidate_gateway.environment().items():
            monkeypatch.setenv(key, value)
        owner.providers.registry.set_default_config(
            "files.tabular",
            ConnectionConfig(url="https://remote.invalid/unused-default.csv"),
        )
        selected_bindings = owner.graph.resolve_metric_bindings("metric.test", top_k=1)
        assert len(selected_bindings) == 1
        selected_binding = selected_bindings[0]
        assert selected_binding.source == "recorded_file"
        assert selected_binding.connector_id == "files.tabular"

        prepared = await prepare_generic_n4_served_replay(
            tmp_path=tmp_path / "served-replay",
            controlled_candidate_gateway=candidate_gateway,
            monkeypatch=monkeypatch,
            tenant_id=tenant_id,
            cell_id=cell_id,
            catalog_serving_source=source_context,
            child_count=1,
            recording_mode="served_tax_global_scalar",
            synthetic_settled_provider=True,
            source_action_projection="declared_tax_rate_action",
            runtime_hints_overlay={"n7_data_requirement_specs": (requirement,)},
        )
        diversity = prepared.organ_run.result.diversity_report
        assert diversity.min_required == 3
        assert diversity.diverse_enough and diversity.unique_diversity_key_count == 3
        assert len(prepared.children) == len(prepared.generic_child_profiles) == 1
        assert (
            prepared.selected_skg_db_path.resolve()
            == (prepared.tmp_path / "controlled-candidate-source" / "academic-skg.duckdb").resolve()
        )
        assert all(
            constraint.description == constraint.source_text
            and constraint.description in prepared.recorded_problem.nl_provenance.raw_request
            for constraint in prepared.recorded_problem.constraints
        )
        assert prepared.recorded_problem.domain == "fiscal"
        assert prepared.recorded_problem.outcome_of_interest.target_variable == "government.balance"
        selected_levers = prepared.recorded_problem.candidate_lever_space.candidate_levers
        assert len(selected_levers) == 1
        assert selected_levers[0].operator_kind == "tax_relief_rate"
        assert selected_levers[0].target_slot == "global.tax_rate"
        assert prepared.base_profile.rule.operator_kind == "tax_relief_rate"
        assert prepared.base_profile.rule.target_world_slot == "global.tax_rate"
        (child,) = prepared.children
        (profile,) = prepared.generic_child_profiles
        (child_lever,) = child.problem.candidate_lever_space.candidate_levers
        assert child_lever.operator_kind == "tax_relief_rate"
        assert child_lever.target_slot == "global.tax_rate"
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

        class _ObservedRetrievalService(RetrievalService):
            def resolve(self, request: Any, *, run_profile: Any = None) -> Any:
                response = super().resolve(request, run_profile=run_profile)
                resolve_observations.append((request, run_profile, response))
                return response

            def execute_persisted_fetch_capture(
                self,
                plans: Sequence[Any],
                *,
                preflight: Any,
                postflight: Any,
            ) -> Any:
                capture_plan_counts.append(len(plans))
                return super().execute_persisted_fetch_capture(
                    plans,
                    preflight=preflight,
                    postflight=postflight,
                )

        def _retrieval_service_factory(
            curated_dir: Path,
            artifact_store: Any,
            dataset_catalog: Any,
        ) -> RetrievalService:
            assert artifact_store is prepared.runtime_api_context.store
            assert dataset_catalog is owner.graph
            service = _ObservedRetrievalService(
                curated_dir=curated_dir,
                artifact_store=artifact_store,
                dataset_catalog=dataset_catalog,
                providers=owner.providers,
            )
            services.append(service)
            return service

        original_init = GenerationCycleController.__init__

        def _init_served_gap_ports(self: Any, *args: Any, **kwargs: Any) -> None:
            original_init(self, *args, **kwargs)
            self._grounding_port = _ServedAcquisitionGrounding()
            self._value_port = PendingN8ValuePort()

        monkeypatch.setattr(GenerationCycleController, "__init__", _init_served_gap_ports)

        def _real_fixture_owner_gateway(self: Any, problem: Any) -> RealAcquisitionOwnerGateway:
            del problem
            binding = self._measurement_root_execution_binding
            assert binding is not None and binding.authority_eligible
            gateway = RealAcquisitionOwnerGateway(
                repo_root=REPO_ROOT,
                artifact_store=self._artifact_store,
                dataset_catalog_factory=lambda _db_path, _index_dir: owner.graph,
                retrieval_service_factory=_retrieval_service_factory,
                catalog_run_profile=self._catalog_run_profile,
                catalog_serving_source=self._catalog_serving_source,
            )
            gateways.append(gateway)
            return gateway

        monkeypatch.setattr(
            GenerationCycleController,
            "_n7_owner_gateway",
            _real_fixture_owner_gateway,
        )

        original_run_n7 = GenerationCycleController._run_n7_acquisition_if_requested

        def _observe_actual_n7_route(
            self: Any,
            problem: Any,
            *,
            cycle: Any,
        ) -> Any:
            if cycle.terminal_kind == "acquisition_required":
                binding = self._measurement_root_execution_binding
                request = cycle.revision_request.strategy_payload.get("acquisition_request")
                assert binding is not None and binding.authority_eligible
                assert isinstance(request, Mapping)
                specs, _ = self._n7_data_requirement_basis(
                    problem,
                    acquisition_request=request,
                )
                n7_route_observations.append(
                    {
                        "measurement_binding": binding,
                        "acquisition_request": dict(request),
                        "data_requirement_specs": specs,
                    }
                )
            return original_run_n7(self, problem, cycle=cycle)

        monkeypatch.setattr(
            GenerationCycleController,
            "_run_n7_acquisition_if_requested",
            _observe_actual_n7_route,
        )

        app = create_runtime_api_app(
            **{**prepared.app_kwargs, "catalog_run_profile": "prod_full"},
            enable_contract_testing_credal_source_attempts=True,
        )
        with TestClient(app) as client:
            control_service = app.state._control_service
            profile_id = install_local_nl_fixture(
                control_service,
                candidate_gateway,
                tmp_path,
                model_id=prepared.model_id,
                questions=(prepared.recorded_problem.nl_provenance.raw_request,),
                include_consolidation=True,
            )
            accepted_response = client.post(
                "/api/v1/control/runs/nl",
                headers={"Idempotency-Key": "served-n7-fabric-capture-20261020"},
                json={**prepared.request_json, "llm_profile_ids": [profile_id]},
            )
            assert accepted_response.status_code == 200, accepted_response.text
            accepted = accepted_response.json()
            assert (
                dispatch_one_control_job(
                    store=control_service._control_store,
                    handler=control_service._process_control_job,
                    expected_job_id=accepted["job_id"],
                )
                == accepted["job_id"]
            )
            job = control_service._control_store.get_job(accepted["job_id"])
            assert job is not None
            assert candidate_gateway.compiler_request_bodies(), (
                job.state,
                getattr(job, "error_message", None),
            )
            assert job.state == "completed", (job.state, getattr(job, "error_message", None))

            fresh_job = client.get(f"/api/v1/control/jobs/{accepted['job_id']}")
            assert fresh_job.status_code == 200, fresh_job.text
            run_id = job.progress.get("core_run_id")
            assert isinstance(run_id, str) and run_id
            fresh_run = client.get(f"/api/v1/runs/{run_id}")
            assert fresh_run.status_code == 200, fresh_run.text

            assert n7_route_observations
            observed_route = n7_route_observations[0]
            assert observed_route["measurement_binding"].authority_eligible
            request = observed_route["acquisition_request"]
            assert str(request.get("driver", "")).startswith("acquire_data:")
            assert "requirement_gap" not in request
            assert len(observed_route["data_requirement_specs"]) == 1
            assert gateways and services
            assert len(resolve_observations) == 1
            assert capture_plan_counts == [1]
            assert len(owner.requests) == 1

            request_sent, run_profile, response = resolve_observations[0]
            assert run_profile == "prod_full"
            assert tuple(need.metric for need in request_sent.data_needs) == ("metric.test",)
            assert len(response.fetch_plans) == 1
            selected_plan = response.fetch_plans[0]
            assert selected_plan.metric_id == "metric.test"
            assert selected_plan.connector_id == "files.tabular"
            assert selected_plan.dataset_id == str(owner.csv_path)
            assert selected_plan.profile_id == "recorded_file_local"

            compiled_ref = job.progress.get("compiled_recursive_generation_cycle_ref")
            assert compiled_ref is not None
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                raw_compiled = control_service._artifact_store.get_bytes(compiled_ref)
                from polisyos.runtime.http.services.control.generation_cycle import (
                    CompiledRecursiveGenerationCycleRun,
                )

                compiled_run = CompiledRecursiveGenerationCycleRun.model_validate(
                    canon.from_canonical_bytes(raw_compiled)
                )
                root_node = next(
                    node
                    for node in compiled_run.recursive_run.leaf_nodes
                    if node.node_ref == compiled_run.recursive_run.root_node_ref
                )
                assert root_node.cycle_run is not None
                n7_cycles = tuple(
                    cycle
                    for cycle in root_node.cycle_run.cycles
                    if cycle.acquisition_receipt is not None
                )
                assert n7_cycles
                receipt = AcquisitionReceipt.model_validate(n7_cycles[0].acquisition_receipt)

                assert receipt.compiled_spec_count == 1
                assert receipt.compiled_requirement_specs[0]["requirement_id"] == (
                    requirement.requirement_id
                )
                assert receipt.acquisition_request == request
                assert len(receipt.owner_artifacts) == 1
                artifact = receipt.owner_artifacts[0]
                assert artifact.owner_component == "fabric.retrieval"
                owner_response = artifact.payload["owner_response"]
                assert owner_response["owner_response_kind"] == "fabric_fetch_capture"
                assert owner_response["candidate_only"] is True
                assert owner_response["captured_fetch_count"] == 1
                assert artifact.payload["acquired_substrate_registrations"] == []
                assert artifact.payload["candidate_bindings"] == []
                captured = owner_response["captured_fetches"][0]
                binding_ref = ArtifactRef.model_validate(captured["catalog_binding_ref"])
                assert control_service._artifact_store.has(binding_ref)
                binding = catalog_read_api.CatalogFetchBinding.model_validate(
                    canon.from_canonical_bytes(
                        control_service._artifact_store.get_bytes(binding_ref)
                    )
                )
                assert binding.binding is not None
                assert binding.binding.source == selected_binding.source
                assert binding.binding.metric_id == "metric.test"
                assert binding.binding.connector_id == "files.tabular"
                assert binding.binding.request_dataset_id == selected_plan.dataset_id
                assert receipt.grown_world_added_slots == ()
                assert receipt.cost_summary_usd == sum(
                    item.cost_usd for item in receipt.owner_artifacts
                )
                assert receipt.cost_summary_usd == 0.0
                selected_record = receipt.planner_report.acquisition_records[0]
                selected_strategy = next(
                    record
                    for record in selected_record.strategy_records
                    if record.strategy == selected_record.recommended_strategy
                )
                assert selected_strategy.voi_expected_cost is not None
                assert selected_strategy.voi_expected_cost > receipt.cost_summary_usd
