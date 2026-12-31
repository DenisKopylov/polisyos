from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from polisyos.pdc import gy_content_hash
from tests._helpers.controlled_candidate_profile import (
    ControlledCandidateGateway,
    _configured_procurement_profile,
    _current_compiler_problem,
    _seed_controlled_candidate_l6_source,
    _seed_controlled_selected_skg_source,
    synthetic_controlled_candidate_provider_profile,
)
from tests._helpers.generic_n4_served_replay import (
    _RECORDING_ID,
    REPO_ROOT,
    _generic_profile_for_selection,
)
from tools.quality.validation import (
    check_layer3_gy_design_generation_contract as n4_contract,
)


def test_contract_testing_source_attempt_setting_is_dev_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment profile cannot turn on the candidate-only test lane."""
    pytest.importorskip("fastapi")
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.execution_policy import RuntimeBootstrapError

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "research")
    with pytest.raises(
        RuntimeBootstrapError,
        match="Contract-testing Credal source attempts are restricted to the dev profile",
    ):
        create_runtime_api_app(enable_contract_testing_credal_source_attempts=True)


@pytest.fixture
def candidate_gateway(monkeypatch: pytest.MonkeyPatch):
    """Use a controlled compiler and preserve the actual terminal N4 source."""
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_MAX_RETRIES", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
    with ControlledCandidateGateway() as gateway:
        environment = gateway.environment()
        monkeypatch.setenv(
            "POLISYOS_LLM_GATEWAY_BASE_URL",
            environment["POLISYOS_LLM_GATEWAY_BASE_URL"],
        )
        monkeypatch.setenv(
            "POLISYOS_LLM_GATEWAY_API_KEY",
            environment["POLISYOS_LLM_GATEWAY_API_KEY"],
        )
        yield gateway


@pytest.mark.integration
def test_terminal_n4_attempt_stays_candidate_only_through_fresh_get(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidate_gateway: ControlledCandidateGateway,
) -> None:
    """An actual terminal N4 source is retained without a K_ref or authority claim."""
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.core.artifacts.ids import ArtifactID
    from polisyos.core.canon import from_canonical_bytes
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.http.security import build_fixture_identity_claims
    from polisyos.runtime.http.services.control import generation_cycle as generation_cycle_service
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContextOwnerError,
        VerifiedNLJobScope,
        cycle_job_profile_selection_ref,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.substrate_registry import persist_substrate_registry
    from tests._helpers.control_worker import (
        dispatch_one_control_job,
        stop_embedded_control_worker,
    )
    from tests._helpers.local_nl_fixture import install_local_nl_fixture
    from tests.unit.runtime.http.test_control_job_execution_intent import (
        _valid_intake_for_mode,
    )
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", (tmp_path / "control.sqlite3").as_posix())
    monkeypatch.setenv("POLISYOS_CACHE_HOME", (tmp_path / "runtime-cache").as_posix())
    monkeypatch.setenv("JAX_PLATFORMS", "cpu")
    monkeypatch.setenv("OMP_NUM_THREADS", "1")

    recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == _RECORDING_ID
    )
    problem = _current_compiler_problem(recording, literal_constraint=True)
    controlled_recording = copy.deepcopy(recording)
    synthetic_recording_id = (
        "synthetic_terminal_root_stages_"
        + str(recording["recording_content_hash"]).removeprefix("sha256:")[:20]
    )
    controlled_recording.update(
        {
            "recording_id": synthetic_recording_id,
            "recording_source": "synthetic_stage_functions_from_recorded_capture",
            "derived_from_recording_id": recording["recording_id"],
            "derived_from_content_hash": recording["recording_content_hash"],
        }
    )
    controlled_recording["recording_content_hash"] = gy_content_hash(
        {
            key: value
            for key, value in controlled_recording.items()
            if key != "recording_content_hash"
        }
    )
    provider_profile = synthetic_controlled_candidate_provider_profile(
        recording,
        controlled_recording,
        problem=problem,
        evidence_root=tmp_path / "synthetic-stage-exchanges",
    )
    assert provider_profile.source_recording_id == recording["recording_id"]
    assert (
        provider_profile.controlled_recording_content_hash
        == controlled_recording["recording_content_hash"]
    )
    assert provider_profile.profile_selection_ref == cycle_job_profile_selection_ref(problem)
    assert provider_profile.bound_subject_ref is None
    assert provider_profile.expected_compiled_profile_selection_ref is None
    source_error_hashes = {
        row["raw_response_hash"]
        for row in recording["responses"]
        if row.get("status") == "error" and isinstance(row.get("raw_response_hash"), str)
    }
    selected_parent_hashes = {
        json.loads(encoded)["parent_response_hash"] for _, encoded in provider_profile.response_rows
    }
    assert source_error_hashes
    assert source_error_hashes.isdisjoint(selected_parent_hashes)
    candidate_gateway.set_fixture(
        recording,
        problem=problem,
        provider_profile=provider_profile,
    )
    model_id = str(recording["model_id"])
    fixture_claims = build_fixture_identity_claims()
    tenant_id = fixture_claims.tenant_id
    cell_id = fixture_claims.cell_id
    assert tenant_id and cell_id
    cas_root = tmp_path / ".polisyos"
    runtime_api_context = build_runtime_api_context(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
    )
    source_root = tmp_path / "credal-candidate-source"
    l6_source_root = _seed_controlled_candidate_l6_source(tmp_path / "candidate-l6-input")
    selected_skg_source = _seed_controlled_selected_skg_source(
        tmp_path,
        source_root=source_root,
        recorded_problem=problem,
    )
    base_profile, base_declaration = _configured_procurement_profile(
        recorded_problem=problem,
        tmp_path=tmp_path,
        source_root=source_root,
        selected_skg_source=selected_skg_source,
        artifact_store=runtime_api_context.store,
        tenant_id=tenant_id,
        cell_id=cell_id,
        l6_source_owner_root=l6_source_root,
    )
    base_inputs = base_profile.context_inputs
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        substrate_registry_ref = persist_substrate_registry(
            runtime_api_context.store,
            base_inputs.substrate_registry,
        )
    # Both profile builders materialize the same fixed world snapshot ID.
    # Keep the second build's output root distinct while reusing the admitted
    # selected source so the two real profile paths remain comparable.
    root_profile = _generic_profile_for_selection(
        tmp_path=tmp_path / "generic-profile-materialization",
        source_root=source_root,
        selected_skg_source=selected_skg_source,
        base_profile=base_profile,
        base_declaration=base_declaration,
        profile_id="v6-credal-root",
        profile_selection_ref=cycle_job_profile_selection_ref(problem),
        profile_selection_kind="problem",
        target_world_slot=base_profile.rule.target_world_slot,
        operator_kind=base_profile.rule.operator_kind,
        store=runtime_api_context.store,
        substrate_registry_ref=substrate_registry_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )

    original_compiler = generation_cycle_service.build_design_problem_from_nl_request

    async def deterministic_compiler(**kwargs: Any):
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        compiled_problem = await original_compiler(**kwargs)
        candidate_gateway.admit_compiled_problem(compiled_problem)
        return compiled_problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        deterministic_compiler,
    )
    app = create_runtime_api_app(
        cas_root=cas_root,
        container_overrides=RuntimeContainerOverrides(runtime_api_context=runtime_api_context),
        allow_fixture_identity=True,
        generic_cycle_simulation_profiles=(root_profile,),
        generic_cycle_simulation_root_profile_id=root_profile.profile_id,
        enable_contract_testing_credal_source_attempts=True,
    )
    with TestClient(app) as client:
        service = app.state._control_service
        stop_embedded_control_worker(service)
        profile_id = install_local_nl_fixture(
            service,
            candidate_gateway,
            tmp_path,
            model_id=model_id,
            questions=(problem.nl_provenance.raw_request,),
        )
        assert profile_id == "nl_local_fixture"
        selected_provider_profile = service._registry_providers.model_profiles.get(profile_id)
        assert selected_provider_profile is not None
        assert selected_provider_profile.model_id == model_id
        assert selected_provider_profile.base_url == candidate_gateway.base_url
        issuer = service._local_nl_fixture
        assert issuer is not None
        assert issuer.simulation_profile_hashes is None
        assert issuer.simulation_candidate_intent is None
        request_json = {
            "request": problem.nl_provenance.raw_request,
            "llm_model": model_id,
            "llm_profile_ids": [profile_id],
            "context": {
                "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                    mode="json"
                )
            },
        }
        accepted_response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-18b79c44c24f4676a2ec907bc7954430"},
            json=request_json,
        )
        assert accepted_response.status_code == 200, accepted_response.text
        accepted = accepted_response.json()
        queued_job = service._control_store.get_job(accepted["job_id"])
        assert queued_job is not None and queued_job.payload_ref is not None
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            queued_payload = service._load_payload_ref(
                str(queued_job.payload_ref),
                kind="runtime.control_job_payload.natural_language_run",
            )
            created_event = service._control_store.get_job_created_event_payload(accepted["job_id"])
        selected_job_profile = queued_payload["selected_llm_profile"]
        assert selected_job_profile["profile_id"] == profile_id
        assert selected_job_profile["model_id"] == model_id
        assert selected_job_profile["base_url"] == candidate_gateway.base_url
        assert (
            created_event["nl_queue_profile_fingerprint"]
            == selected_job_profile["profile_fingerprint"]
        )
        compiler_route_observations: list[dict[str, Any]] = []
        original_compile_route = service.compile_and_run_recursive_generation_cycle

        async def observe_compile_route(**kwargs: Any) -> Any:
            compiler_route_observations.append(
                {
                    "n4_proposal_only": kwargs["n4_proposal_only"],
                    "generic_cycle_simulation_handoff_resolver": kwargs[
                        "generic_cycle_simulation_handoff_resolver"
                    ],
                    "verified_nl_job_scope": kwargs["verified_nl_job_scope"],
                }
            )
            return await original_compile_route(**kwargs)

        monkeypatch.setattr(
            service,
            "compile_and_run_recursive_generation_cycle",
            observe_compile_route,
        )
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=accepted["job_id"],
            )
            == accepted["job_id"]
        )
        job = service._control_store.get_job(accepted["job_id"])
        assert job is not None and job.state == "completed", getattr(job, "error_message", None)
        assert len(compiler_route_observations) == 1
        route = compiler_route_observations[0]
        assert route["n4_proposal_only"] is False
        assert callable(route["generic_cycle_simulation_handoff_resolver"])
        verified_scope = route["verified_nl_job_scope"]
        assert type(verified_scope) is VerifiedNLJobScope
        assert verified_scope._was_issued_by_verified_nl_execution_owner
        assert verified_scope.tenant_id == tenant_id
        assert verified_scope.cell_id == cell_id

        admission_owner = service._generic_cycle_simulation_admission_owner
        assert admission_owner is not None
        with pytest.raises(
            CycleSubstrateContextOwnerError,
            match="generic_cycle_simulation_verified_worker_scope_not_established",
        ):
            admission_owner.admit_context(
                generic_simulation_profile_id=root_profile.profile_id,
                problem=problem,
                job_id=accepted["job_id"],
                run_id=str(job.run_id),
                tenant_id=tenant_id,
                cell_id="cell-v6-credal-attempt",
                verified_nl_job_scope=verified_scope,
            )

        run_id = job.progress["core_run_id"]

        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                from_canonical_bytes(
                    service._artifact_store.get_bytes(
                        job.progress["compiled_recursive_generation_cycle_ref"]
                    )
                )
            )
        handoff = compiled.generic_cycle_simulation_handoff
        source_ref = compiled.n4_recursive_source_ref
        assert handoff is not None
        assert source_ref is not None
        assert handoff.n4_child_profile_family_ref is None
        assert compiled.n4_recursive_source_result_status == "generation_unavailable"
        assert compiled.n4_credal_source_attempt_ref is not None
        assert compiled.n4_credal_source_attempt_ref.manifest_profile_sha256 is not None
        source_repository = GenerationSourceRepository(runtime_api_context.store)
        assert compiled.n4_recursive_source_run_id is not None
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            source = source_repository.load(
                source_ref,
                run_id=compiled.n4_recursive_source_run_id,
                expected_run_id=handoff.run_id,
                expected_job_id=handoff.job_id,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
                context_job_ref=handoff.context_job_ref,
                profile_ref=handoff.profile_ref,
                n4_child_profile_family_ref=handoff.n4_child_profile_family_ref,
            )
        assert source.problem == compiled.design_problem
        assert source.cycle_substrate_context == handoff.context
        assert source.generation_result.status == "generation_unavailable"
        assert source.generation_result.preflight.status == "supported"
        assert source.generation_result.lever_space_prompt_slice.status == "unavailable"
        assert source.generation_result.lever_space_prompt_slice.entries == ()
        assert source.generation_result.lever_space_prompt_slice.owner_refs == ()
        assert (
            source.generation_result.lever_space_prompt_slice.failure_reason
            == "context_bound_owner_slice_unresolved"
        )
        context = source.cycle_substrate_context
        assert context.intervention_substrate is not None
        assert context.intervention_substrate.knob_dictionary == {}
        assert context.intervention_substrate.lex_intervention_map == {}
        assert context.intervention_substrate.observation_manifest == {}
        assert context.candidate_levers == ()
        assert source.generation_result.candidates == ()
        assert source.generation_result.grounding_dispositions == ()
        assert source.candidate_sources == ()
        assert source.credal_reference_payload is None
        assert source.reference() is None
        with (
            tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id),
            pytest.raises(
                ValueError,
                match="generation_source_generic_child_family_input_ref_invalid",
            ),
        ):
            source_repository.load(
                source_ref,
                run_id=compiled.n4_recursive_source_run_id,
                expected_run_id=handoff.run_id,
                expected_job_id=handoff.job_id,
                expected_tenant_id=tenant_id,
                expected_cell_id=cell_id,
                context_job_ref=handoff.context_job_ref,
                profile_ref=handoff.profile_ref,
                n4_child_profile_family_ref=source_ref,
            )

        details = client.get(f"/api/v1/runs/{run_id}")
        assert details.status_code == 200, details.text
        projection = details.json()["run"]["generic_cycle_simulation"]
        assert projection["artifact_status"] == "resolved"
        assert projection["authority_purpose"] == "cycle_input_candidate_only"
        assert projection["publication_authority"] is False
        assert projection["currentness_status"] == "not_established"
        assert projection["n4_source_status"] == "resolved"
        assert projection["child_profile_status"] == "not_established"
        assert projection.get("child_profile_family_ref") is None
        assert projection["child_profile_limitation_code"] == (
            "generic_n4_source_generation_not_complete"
        )
        assert projection["credal_source_status"] == "not_established"
        assert projection["credal_source_limitation_code"] == (
            "candidate_source_authority_not_established"
        )
        assert projection["credal_source_attempt_ref"]["kind"] == (
            "runtime.quality.candidate_credal_source_attempt"
        )
        assert projection["credal_source_attempt_ref"]["artifact_id"] == str(
            compiled.n4_credal_source_attempt_ref.artifact_id
        )
        assert projection["credal_source_attempt_ref"]["manifest_profile_sha256"] == (
            compiled.n4_credal_source_attempt_ref.manifest_profile_sha256
        )
        assert projection["n5_observations"] == []
        assert "credal_reference_ref" not in projection
        checkpoint = projection["recursive_cycle_checkpoint"]

        attempt_ref = projection["credal_source_attempt_ref"]
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            blob_path, _manifest_path = service._artifact_store._paths(
                ArtifactID.model_validate(attempt_ref["artifact_id"])
            )
            blob_path.write_bytes(b"corrupt-candidate-source-attempt")

        tampered = client.get(f"/api/v1/runs/{run_id}")
        assert tampered.status_code == 200, tampered.text
        tampered_projection = tampered.json()["run"]["generic_cycle_simulation"]
        assert tampered_projection["credal_source_status"] == "not_established"
        assert tampered_projection["credal_source_limitation_code"] == (
            "candidate_source_attempt_replay_not_established"
        )
        assert tampered_projection["n5_observations"] == []
        assert tampered_projection["recursive_cycle_checkpoint"] == checkpoint
