"""Served N4 alternative evaluation after a selected candidate input refusal."""

from __future__ import annotations

import uuid
from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest


@pytest.fixture
def controlled_candidate_gateway(monkeypatch: pytest.MonkeyPatch):
    """Serve the real compiler and recording replay from the local fixture gateway."""
    from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
    with ControlledCandidateGateway() as gateway:
        for key, value in gateway.environment().items():
            monkeypatch.setenv(key, value)
        yield gateway


@pytest.mark.integration
@pytest.mark.asyncio
async def test_served_n4_alternative_runs_after_selected_candidate_input_refusal(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
) -> None:
    """Persist the first candidate's refusal while actually simulating its eligible sibling."""
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.common import async_tools
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )
    from polisyos.runtime.quality import credal_reference
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.generation_cycle import (
        CandidateGroundingObservation,
        GenerationCycleController,
        JointSimulationPort,
        PolicyGroundingPort,
        SimulationPortObservation,
        _candidate_content_hash,
        _candidate_id,
        _grounding_unavailable,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationN5InputV1,
    )
    from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
    from tests._helpers.generic_n4_served_replay import (
        _assert_original_second_capture_generation_result,
        prepare_generic_n4_served_replay,
    )
    from tests._helpers.local_nl_fixture import install_local_nl_fixture
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )

    claims = build_fixture_identity_claims()
    tenant_id, cell_id = claims.tenant_id, claims.cell_id
    assert cell_id is not None
    # Keep the complete L1–L6 inputs of this controlled case independent of
    # unrelated catalogues that happen to be installed on the host.
    prepared = await prepare_generic_n4_served_replay(
        tmp_path=tmp_path,
        controlled_candidate_gateway=controlled_candidate_gateway,
        monkeypatch=monkeypatch,
        tenant_id=tenant_id,
        cell_id=cell_id,
        child_count=2,
        recording_mode="synthetic_n5_explicit_scope_capture",
        synthetic_settled_provider=True,
        preapprove_compiler_scope_before_request=True,
        materialize_source_parameters=True,
    )
    assert prepared.source_root.is_relative_to(tmp_path.resolve())
    observed_roots = prepared.source_root_witness["actual_kref_build_repo_roots"]
    assert set(observed_roots) == {str(prepared.source_root)}
    assert prepared.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
    prepared = replace(
        prepared,
        request_json={
            **prepared.request_json,
            "max_iterations": 1,
            "run_budget_usd": 10.0,
        },
    )
    # The property under test is the root candidate fallback, not recursion.
    prepared.app_kwargs["generic_cycle_simulation_profiles"] = (prepared.root_profile,)

    # A single expensive cycle must still honor the selected pipeline bound.
    monkeypatch.setenv("POLISYOS_NL_PIPELINE_TIMEOUT_SECONDS", "1900")
    compiler_timeouts: list[float | None] = []
    original_sync = async_tools.run_coro_sync

    def observe_timeout(coro: Any, *, timeout_seconds: float | None = None) -> Any:
        if getattr(coro, "__name__", None) == "compile_and_run_recursive_generation_cycle":
            compiler_timeouts.append(timeout_seconds)
        return original_sync(coro, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(async_tools, "run_coro_sync", observe_timeout)
    initial_selections: list[dict[str, Any]] = []
    served_root_krefs: list[Any] = []
    served_root_contexts: list[Any] = []
    controlled_refusals: list[str] = []
    post_ground_selections: list[str] = []
    root_runs: list[Any] = []
    root_n5_calls: list[tuple[GenericCycleSimulationN5InputV1, SimulationPortObservation]] = []

    def is_prepared_root(controller: GenerationCycleController) -> bool:
        handoff = controller._generic_cycle_simulation_handoff
        return bool(
            handoff is not None
            and handoff.profile.profile_id == prepared.root_profile.profile_id
            and handoff.profile.profile_selection_kind == "problem"
        )

    original_build = generation_cycle_service.build_design_problem_from_nl_request

    async def build_with_controlled_spans(**kwargs: Any) -> Any:
        kwargs.setdefault("span_support_client", _DeterministicSpanSupportClient())
        return await original_build(**kwargs)

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        build_with_controlled_spans,
    )

    original_generate = GenerationCycleController._generate_node

    async def observe_actual_n4_selection(
        controller: GenerationCycleController,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        generated = await original_generate(controller, state)
        if is_prepared_root(controller) and int(state["cycle_index"]) == 0:
            candidates = tuple(generated["candidates"])
            # The served problem adds tenant/cell/job/run identity. Its certificates
            # and candidate IDs must be joined within that issuance. Compare the
            # actual interventions and complete proposal dispositions across runs.
            issued = generated["generation_result"]
            served_organ = controller._source_organs[-1]
            assert served_organ.result is issued
            served_kref = served_organ.credal_reference
            assert served_kref is not None
            served_root_krefs.append(served_kref)
            served_context = served_organ.cycle_substrate_context
            assert served_context is not None
            served_root_contexts.append(served_context)
            semantics = _assert_original_second_capture_generation_result(
                issued,
                design_problem_ref=cycle_job_design_problem_ref(state["problem"]),
                recording_id=prepared.source_recording_id,
                recording_content_hash=prepared.source_recording_content_hash,
            )

            def interventions(result: Any) -> dict[str, Any]:
                return {
                    row.atom.intervention_id: (
                        row.atom.operator_kind,
                        tuple(row.atom.target_world_slots),
                        row.atom.direct_effect_bundle.params,
                    )
                    for row in result.candidates
                }

            served_interventions = interventions(issued)
            assert len(served_interventions) == 2
            assert served_interventions == interventions(prepared.organ_run.result)
            assert set(semantics) <= {_candidate_id(candidate) for candidate in candidates}
            rankings = generated["rankings"]
            selected = generated["selected_candidate"]

            def score_for(candidate: object) -> float:
                return rankings.get(_candidate_id(candidate), (0.0, 0.0))[0]

            max_score = max(score_for(candidate) for candidate in candidates)
            assert score_for(selected) == max_score
            initial_selections.append(
                {
                    "candidate_ids": tuple(_candidate_id(candidate) for candidate in candidates),
                    "rankings": dict(rankings),
                    "issued": semantics,
                    "interventions": served_interventions,
                    "candidate_provenance_hashes": {
                        _candidate_id(candidate): candidate.provenance.content_hash
                        for candidate in issued.candidates
                    },
                    "candidate_parameters": {
                        _candidate_id(candidate): dict(candidate.atom.direct_effect_bundle.params)
                        for candidate in issued.candidates
                    },
                    "selected_candidate_id": _candidate_id(selected),
                }
            )
        return generated

    monkeypatch.setattr(
        GenerationCycleController,
        "_generate_node",
        observe_actual_n4_selection,
    )

    original_ground = GenerationCycleController._ground_node

    def ground_with_one_typed_missing_input(
        controller: GenerationCycleController,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        if not (
            is_prepared_root(controller) and int(state["cycle_index"]) == 0 and initial_selections
        ):
            return original_ground(controller, state)

        initially_selected_id = initial_selections[-1]["selected_candidate_id"]
        real_grounding_port = controller._grounding_port
        assert isinstance(real_grounding_port, PolicyGroundingPort)

        def selected_candidate_lacks_controlled_input(
            *,
            candidate: object,
            problem: object,
            cycle_index: int,
            generation_result: object,
        ) -> CandidateGroundingObservation:
            candidate_id = _candidate_id(candidate)
            if candidate_id != initially_selected_id:
                return real_grounding_port(
                    candidate=candidate,
                    problem=problem,
                    cycle_index=cycle_index,
                    generation_result=generation_result,
                )
            from polisyos.runtime.quality.design_problem import DesignProblem

            assert isinstance(problem, DesignProblem)
            controlled_refusals.append(candidate_id)
            return _grounding_unavailable(
                candidate_id,
                issue_codes=("b10_controlled_required_input_unavailable",),
                candidate_content_hash=_candidate_content_hash(candidate),
                design_problem_ref=cycle_job_design_problem_ref(problem),
                authority_level=problem.authority_profile.requested_authority_level,
            )

        controller._grounding_port = selected_candidate_lacks_controlled_input
        try:
            grounded = original_ground(controller, state)
        finally:
            controller._grounding_port = real_grounding_port
        post_ground_selections.append(_candidate_id(grounded["selected_candidate"]))
        return grounded

    monkeypatch.setattr(
        GenerationCycleController, "_ground_node", ground_with_one_typed_missing_input
    )

    original_run = GenerationCycleController.run

    async def observe_persistable_run(
        controller: GenerationCycleController,
        problem: object,
        **kwargs: Any,
    ) -> Any:
        run = await original_run(controller, problem, **kwargs)
        if is_prepared_root(controller):
            root_runs.append(run)
        return run

    monkeypatch.setattr(GenerationCycleController, "run", observe_persistable_run)

    original_simulation_call = JointSimulationPort.__call__

    def observe_actual_generic_n5(
        simulation_port: JointSimulationPort,
        **kwargs: Any,
    ) -> SimulationPortObservation:
        result = original_simulation_call(simulation_port, **kwargs)
        n5_input = kwargs.get("generic_cycle_simulation_input")
        if (
            type(n5_input) is GenericCycleSimulationN5InputV1
            and n5_input.profile.profile_id == prepared.root_profile.profile_id
        ):
            root_n5_calls.append((n5_input, result))
        return result

    monkeypatch.setattr(JointSimulationPort, "__call__", observe_actual_generic_n5)

    app = create_runtime_api_app(**prepared.app_kwargs)
    with TestClient(app) as client:
        service = app.state._control_service
        stop_embedded_control_worker(service)
        profile_id = install_local_nl_fixture(
            service,
            controlled_candidate_gateway,
            tmp_path,
            model_id=prepared.model_id,
            questions=(prepared.request_json["request"],),
        )
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json={**prepared.request_json, "llm_profile_ids": [profile_id]},
        )
        assert response.status_code == 200, response.text
        accepted = response.json()
        assert accepted.get("status") == "accepted"
        dispatched = dispatch_one_control_job(
            store=service._control_store,
            handler=service._process_control_job,
            expected_job_id=accepted["job_id"],
        )
        assert dispatched == accepted["job_id"]
        job = service._control_store.get_job(accepted["job_id"])
        assert job is not None
        assert job.state == "completed", job.error_message
        assert compiler_timeouts and set(compiler_timeouts) == {1900.0}
        run_id = str(job.progress["core_run_id"])
        get_response = client.get(f"/api/v1/runs/{run_id}")
        assert get_response.status_code == 200, get_response.text
        projected_run = get_response.json()["run"]
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            compiled_payload = service._load_payload_ref(
                job.progress["compiled_recursive_generation_cycle_ref"],
                kind="runtime.compiled_recursive_generation_cycle",
            )

    compiled = generation_cycle_service.CompiledRecursiveGenerationCycleRun.model_validate(
        compiled_payload
    )
    assert set(observed_roots) == {str(prepared.source_root)}
    assert len(served_root_krefs) == 1
    assert len(served_root_contexts) == 1
    assert len(initial_selections) == 1
    assert len(controlled_refusals) == 1
    assert len(post_ground_selections) == 1
    assert len(root_runs) == 1
    assert len(root_n5_calls) == 1

    initial = initial_selections[0]
    initially_selected_id = initial["selected_candidate_id"]
    selected_after_grounding = post_ground_selections[0]
    source_candidate_ids = tuple(initial["issued"])
    assert len(source_candidate_ids) == 2
    assert initially_selected_id in source_candidate_ids
    assert initially_selected_id != selected_after_grounding
    assert selected_after_grounding in source_candidate_ids
    assert controlled_refusals == [initially_selected_id]

    root_node = next(
        node
        for node in compiled.recursive_run.nodes
        if node.node_ref == compiled.recursive_run.root_node_ref
    )
    assert root_node.cycle_run is not None
    root_run = root_node.cycle_run
    assert root_run.cycles
    cycle = root_run.cycles[0]
    assert set(cycle.candidate_ids) == set(initial["candidate_ids"])
    assert cycle.selected_candidate_ref == selected_after_grounding
    assert cycle.grounding.candidate_id == selected_after_grounding
    assert cycle.grounding.status == "grounded_shadow"
    assert cycle.simulation.status == "joint_simulated", (
        cycle.simulation.authority_blockers,
        cycle.simulation.diagnostics,
        root_n5_calls[0][1].diagnostics,
    )
    assert cycle.simulation.generic_n4_source_ref is not None
    assert cycle.simulation.generic_n5_input_ref is not None
    assert cycle.simulation.generic_n5_execution_ref is not None
    assert cycle.simulation.simulation_result_ref is not None

    summaries = {row.candidate_id: row for row in root_run.candidate_summaries}
    for candidate_id, (atom_ref, _, _) in initial["issued"].items():
        assert summaries[candidate_id].content_hash == atom_ref
    unavailable = summaries[initially_selected_id]
    assert unavailable.grounding_status == "grounding_unavailable"
    assert "b10_controlled_required_input_unavailable" in unavailable.grounding_issue_codes
    assert unavailable.grounding_report_ref
    eligible = summaries[selected_after_grounding]
    assert eligible.grounding_status == "grounded_shadow"
    assert eligible.grounding_source == "cgf_firewall"
    assert eligible.grounding_report_ref

    n5_input, n5_result = root_n5_calls[0]
    assert n5_input.candidate_id == selected_after_grounding
    assert n5_input.job_id == job.job_id
    assert n5_input.run_id == job.run_id
    assert n5_input.source_run_id == root_run.run_id
    assert n5_input.tenant_id == tenant_id
    assert n5_input.cell_id == cell_id
    served_kref = served_root_krefs[0]
    served_context = served_root_contexts[0]
    prepared_kref_witness = prepared.source_root_witness["actual_kref"]
    served_catalog_profile = credal_reference.credal_reference_data_forge_catalog_source_profile(
        served_kref
    )
    prepared_catalog_profile = credal_reference.credal_reference_data_forge_catalog_source_profile(
        prepared.selected_reference
    )
    assert served_catalog_profile is not None
    assert prepared_catalog_profile is not None
    assert served_catalog_profile.model_dump(
        mode="json", exclude={"source_read_prepared_at_utc"}
    ) == prepared_catalog_profile.model_dump(mode="json", exclude={"source_read_prepared_at_utc"})
    assert served_catalog_profile.source_repo_root == str(prepared.source_root)
    assert (
        served_catalog_profile.content_hash
        == prepared_kref_witness["l1_catalog"]["profile_content_hash"]
    )
    served_l2_profile = credal_reference.credal_reference_l2_source_profile(served_kref)
    prepared_l2_profile = credal_reference.credal_reference_l2_source_profile(
        prepared.selected_reference
    )
    assert served_l2_profile is not None
    assert prepared_l2_profile is not None
    assert served_l2_profile.skg_causal_prior_ref == prepared.selected_source_ref
    assert (
        served_l2_profile.skg_causal_prior_ref
        == n5_input.profile.context_inputs.world_model_record.skg_causal_prior_ref
    )
    assert served_l2_profile.model_dump(
        mode="json",
        exclude={
            "content_hash",
            "source_read_prepared_at_utc",
            "world_model_record_content_hash",
        },
    ) == prepared_l2_profile.model_dump(
        mode="json",
        exclude={
            "content_hash",
            "source_read_prepared_at_utc",
            "world_model_record_content_hash",
        },
    )
    assert served_l2_profile.world_model_record_content_hash == (
        served_context.world_model_record.content_hash
    )
    assert served_l2_profile.world_model_record_content_hash == (
        n5_input.profile.context_inputs.world_model_record.content_hash
    )
    assert (
        served_kref.component_versions["WMR"] == served_l2_profile.world_model_record_content_hash
    )
    assert served_kref.component_versions["L2_SOURCE_PROFILE"] == served_l2_profile.content_hash
    assert (
        served_kref.component_versions["DATA_FORGE_CATALOG_SOURCE_PROFILE"]
        == served_catalog_profile.content_hash
    )
    assert (
        served_kref.component_versions.get("L3")
        == prepared_kref_witness["l3_lex"]["kref_component_version"]
    )
    serving_l6_bundle = served_context.intervention_substrate
    selected_l6_bundle = n5_input.profile.context_inputs.intervention_substrate
    assert serving_l6_bundle is not None
    assert selected_l6_bundle is not None
    assert serving_l6_bundle.content_hash == selected_l6_bundle.content_hash
    assert (
        serving_l6_bundle.content_hash
        == prepared_kref_witness["l6_intervention"]["profile_bundle_content_hash"]
    )
    served_l6_edges = tuple(
        edge for edge in served_kref.essential_edges.values() if edge.modality.startswith("L6_")
    )
    assert served_l6_edges
    assert all(
        edge.provenance.get("owner") == "L6"
        and edge.provenance.get("version") == serving_l6_bundle.content_hash
        and edge.provenance.get("source") in serving_l6_bundle.source_refs
        for edge in served_l6_edges
    )
    assert served_kref.component_versions.get("L6") is not None
    selected_atom_hash, _, _ = initial["issued"][selected_after_grounding]
    assert n5_input.candidate_atom_hash == selected_atom_hash
    (materialized,) = n5_input.component_materializations
    assert materialized.candidate_id == selected_after_grounding
    assert (
        materialized.original_candidate_hash
        == initial["candidate_provenance_hashes"][selected_after_grounding]
    )
    assert materialized.original_atom_hash == n5_input.candidate_atom_hash
    assert n5_input.profile.content_hash == prepared.root_profile.content_hash
    component_rules = n5_input.profile.n5.component_rules
    _, selected_operator_kind, selected_target_slots = initial["issued"][selected_after_grounding]
    assert len(selected_target_slots) == 1
    matching_rules = tuple(
        component_rule
        for component_rule in component_rules
        if component_rule.operator_kind == selected_operator_kind
        and component_rule.target_world_slot == selected_target_slots[0]
    )
    assert len(matching_rules) == 1
    (rule,) = matching_rules
    assert materialized.operator_kind == rule.operator_kind
    assert materialized.parameter_id == rule.parameter_id
    assert materialized.target_world_slot == rule.target_world_slot
    assert materialized.operator_kind == selected_operator_kind
    assert materialized.target_world_slot == selected_target_slots[0]
    assert materialized.unit_id == rule.unit_id
    source_parameters = initial["candidate_parameters"][selected_after_grounding]
    expected_source_value = source_parameters[rule.parameter_id]
    assert Decimal(str(materialized.value)) == Decimal(str(expected_source_value))
    (assignment,) = materialized.derived_n5_atom.causal_do_expr.assignments
    assert assignment.variable == materialized.target_world_slot == rule.target_world_slot
    assert assignment.value_expr is None
    assert assignment.value is not None
    assert Decimal(str(assignment.value)) == Decimal(str(expected_source_value))
    assert n5_input.profile.profile_selection_ref == prepared.root_profile.profile_selection_ref
    assert n5_input.n4_source_ref == cycle.simulation.generic_n4_source_ref
    assert n5_result.candidate_id == selected_after_grounding
    assert n5_result.status == "joint_simulated"
    root_projection_row = next(
        row
        for row in projected_run["generic_cycle_simulation"]["n5_observations"]
        if row["profile_selection_ref"] == prepared.root_profile.profile_selection_ref
    )
    assert root_projection_row["status"] == "joint_simulated"
    assert root_projection_row["candidate_id"] == selected_after_grounding
    assert root_projection_row["n5_input_ref"] == cycle.simulation.generic_n5_input_ref.model_dump(
        mode="json"
    )
    assert root_projection_row["simulation_result_ref"] == (
        cycle.simulation.simulation_result_ref.model_dump(mode="json")
    )
