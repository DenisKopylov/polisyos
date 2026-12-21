from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from _helpers.runtime_http import build_runtime_api_env, close_runtime_api_env

from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.http.dependencies import build_runtime_api_context
from polisyos.runtime.quality.design_generation import N4CandidateProposalSource
from polisyos.runtime.quality.generation_source import (
    GenerationSourceRepository,
    N4CandidateProposalLocator,
    N4CandidateProposalRecordV3,
)
from polisyos.scientist.orchestration.llm import factory as llm_factory
from tests._helpers.controlled_candidate_profile import (
    _build_configured_procurement_profile,
    _configured_procurement_profile,
    _controlled_procurement_recording,
    _current_compiler_problem,
    _seed_controlled_selected_skg_source,
    _validate_controlled_skg_source,
    synthetic_controlled_candidate_provider_profile,
)
from tools.quality.validation import (
    check_layer3_gy_design_generation_contract as n4_contract,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
_RECORDING_ID = "gy_n4_cgf_decisive_capture_1_20260704_092222_049411"


@pytest.fixture
def controlled_candidate_gateway(monkeypatch: pytest.MonkeyPatch):
    """Route the normal traced gateway factory through a local protocol fixture."""
    from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway

    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
    with ControlledCandidateGateway() as gateway:
        for key, value in gateway.environment().items():
            monkeypatch.setenv(key, value)
        yield gateway


def test_controlled_recording_overlay_has_new_fixture_identity() -> None:
    """Edited replay bytes must not retain the captured recording's identity."""
    recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == _RECORDING_ID
    )
    original = copy.deepcopy(recording)
    problem = _current_compiler_problem(recording)

    controlled = _controlled_procurement_recording(
        recording,
        outcome_variable=problem.outcome_of_interest.target_variable,
    )

    assert recording == original
    assert controlled["recording_id"] != original["recording_id"]
    assert controlled["fixture_id"] != original.get("fixture_id")
    assert controlled["design_problem_id"] == original["design_problem_id"]
    assert controlled["recording_content_hash"] != original["recording_content_hash"]
    n4_contract._validate_recording_fixture(controlled)

    malformed = copy.deepcopy(controlled)
    malformed_response = malformed["responses"][4]
    assert isinstance(malformed_response, dict)
    malformed_response["raw_response"] = "{}"
    with pytest.raises(
        RuntimeError,
        match="gy_n4_recording_raw_response_hash_mismatch",
    ):
        n4_contract._validate_recording_fixture(malformed)


def _read_private_artifact_in_job_scope(
    *,
    service: Any,
    operation: Callable[[str, str], Any],
    job_id: str,
    run_id: str,
) -> Any:
    """Read private CAS data in the job-created scope admitted by the worker."""
    from polisyos.runtime.http.services.control_plane_store import (
        _control_job_execution_scope_from_event,
    )

    event = service._control_store.get_job_created_event_payload(job_id)
    outbox = service._control_store.get_job_created_outbox_event(job_id)
    assert outbox is not None
    assert event.get("job_id") == job_id
    assert event.get("run_id") == run_id
    assert outbox.job_id == job_id and outbox.run_id == run_id
    scope = _control_job_execution_scope_from_event(event)
    outbox_scope = _control_job_execution_scope_from_event(outbox.payload)
    assert outbox_scope == scope
    assert scope.status == "established"
    assert scope.tenant_id and scope.cell_id
    with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
        return operation(scope.tenant_id, scope.cell_id)


def test_profile_selection_ref_ignores_only_server_execution_ids() -> None:
    """Static selection is stable across job IDs and changes with semantic basis."""

    from polisyos.runtime.quality.cycle_substrate import (
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
    )

    recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == _RECORDING_ID
    )
    problem = n4_contract._design_problem(recording)
    execution_ids = {
        "tenant_id": "tenant-a",
        "cell_id": "cell-a",
        "job_id": "job-a",
        "run_id": "run-a",
    }
    alternate_ids = {
        "tenant_id": "tenant-b",
        "cell_id": "cell-b",
        "job_id": "job-b",
        "run_id": "run-b",
    }

    def with_source_context(values: dict[str, object]):
        provenance = problem.nl_provenance.model_copy(update={"source_context": values})
        return problem.model_copy(update={"nl_provenance": provenance})

    first = with_source_context(execution_ids)
    second = with_source_context(alternate_ids)
    assert cycle_job_profile_selection_ref(first) == (cycle_job_profile_selection_ref(second))
    assert cycle_job_design_problem_ref(first) != cycle_job_design_problem_ref(second)

    cycle_one = first.model_copy(
        update={
            "runtime_hints": {
                **first.runtime_hints,
                "generation_cycle_grammar": ("seed",),
                "generation_cycle_revision": {"revision_strategy": "initial"},
            }
        }
    )
    cycle_two = cycle_one.model_copy(
        update={
            "runtime_hints": {
                **cycle_one.runtime_hints,
                "generation_cycle_grammar": ("seed", "counterexample_driven"),
                "generation_cycle_revision": {
                    "revision_strategy": "counterexample_driven",
                    "source_counterexample_ref": "sha256:" + "a" * 64,
                },
            }
        }
    )
    assert cycle_job_profile_selection_ref(cycle_one) == cycle_job_profile_selection_ref(cycle_two)
    assert cycle_job_design_problem_ref(cycle_one) != cycle_job_design_problem_ref(cycle_two)
    retained_hint_change = cycle_two.model_copy(
        update={
            "runtime_hints": {
                **cycle_two.runtime_hints,
                "joint_simulation_budget_ref": "budget://different",
            }
        }
    )
    assert cycle_job_profile_selection_ref(retained_hint_change) != (
        cycle_job_profile_selection_ref(cycle_two)
    )

    for retained in (
        {"operator_note": "retained"},
        {"runtime_identity": {"tenant_id": "untrusted"}},
        {"candidate_context": {"population": "different"}},
    ):
        altered = with_source_context({**execution_ids, **retained})
        assert cycle_job_profile_selection_ref(altered) != (cycle_job_profile_selection_ref(first))
    changed_time = problem.jurisdiction_time.model_copy(update={"as_of": "2026-06-30"})
    assert cycle_job_profile_selection_ref(
        problem.model_copy(update={"jurisdiction_time": changed_time})
    ) != cycle_job_profile_selection_ref(problem)
    changed_request = problem.nl_provenance.model_copy(
        update={"raw_request": problem.nl_provenance.raw_request + " revised"}
    )
    assert cycle_job_profile_selection_ref(
        problem.model_copy(update={"nl_provenance": changed_request})
    ) != cycle_job_profile_selection_ref(problem)


def test_served_unknown_candidate_profile_keeps_persisted_n4_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
) -> None:
    """An unconfigured scenario leaves the real N4 candidate front door available."""

    from polisyos.core.llm.traced_client import TracedLLMClient
    from polisyos.runtime.http.services.control import nl_pipeline as nl_pipeline_service
    from polisyos.scientist.orchestration.llm import factory as llm_factory
    from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
    from tests._helpers.control_worker import dispatch_one_control_job
    from tests.unit.runtime.http.test_control_job_execution_intent import (
        _valid_intake_for_mode,
    )
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", (tmp_path / "control.sqlite3").as_posix())
    monkeypatch.setenv("POLISYOS_CACHE_HOME", (tmp_path / "runtime-cache").as_posix())

    recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == _RECORDING_ID
    )
    original_problem = _current_compiler_problem(recording)
    controlled_recording = _controlled_procurement_recording(
        recording,
        outcome_variable=original_problem.outcome_of_interest.target_variable,
    )
    recorded_problem = _current_compiler_problem(controlled_recording)
    controlled_candidate_gateway.set_fixture(controlled_recording, problem=recorded_problem)
    raw_request = recorded_problem.nl_provenance.raw_request
    model_id = str(recording["model_id"])

    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )

    original_compiler = generation_cycle_service.build_design_problem_from_nl_request
    compiled_problems = []
    actual_factory_clients: list[object] = []
    original_gateway_factory = llm_factory.create_traced_gateway_client

    def observe_gateway_factory(**kwargs):
        client = original_gateway_factory(**kwargs)
        actual_factory_clients.append(client)
        return client

    async def run_real_compiler(**kwargs):
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        problem = await original_compiler(**kwargs)
        provider_profile = synthetic_controlled_candidate_provider_profile(
            recording,
            controlled_recording,
            problem=problem,
            evidence_root=tmp_path / "synthetic-provider-exchanges",
        )
        controlled_candidate_gateway.set_fixture(
            controlled_recording,
            problem=problem,
            provider_profile=provider_profile,
        )
        controlled_candidate_gateway.admit_compiled_problem(problem)
        compiled_problems.append(problem)
        return problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        run_real_compiler,
    )
    monkeypatch.setattr(llm_factory, "create_traced_gateway_client", observe_gateway_factory)
    monkeypatch.setattr(
        nl_pipeline_service,
        "create_traced_gateway_client",
        observe_gateway_factory,
    )

    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "candidate_simulation_profiles": (),
            "catalog_source_selection": build_isolated_candidate_catalog(tmp_path),
        },
    )
    try:
        client = env["client"]
        if client is None:
            pytest.skip("fastapi is not installed")
        app = env["app"]
        with client:
            response = client.post(
                "/api/v1/control/runs/nl",
                headers={"Idempotency-Key": "test-r216-387d7233b4d3452484f7a7d90baad73c"},
                json={
                    "request": raw_request,
                    "llm_model": model_id,
                    "context": {
                        "evaluation_safety_attempt": _valid_intake_for_mode(
                            "simulate_only"
                        ).model_dump(mode="json")
                    },
                },
            )
            assert response.status_code == 200, response.text
            accepted = response.json()
            assert accepted["status"] == "accepted"
            job_id = accepted["job_id"]
            service = app.state._control_service
            assert service._cycle_substrate_context_admission_owner is None
            assert (
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=job_id,
                )
                == job_id
            )

            job = service._control_store.get_job(job_id)
            assert job is not None and job.state == "completed"
            assert len(compiled_problems) == 1
            compiled_problem = compiled_problems[0]
            progress = job.progress
            assert progress["execution_intent_band"] == "simulate_only_attempt"
            assert progress["candidate_computation_status"] == "completed"
            assert progress["stage"] == "n4_proposal_only"
            assert progress["target_world_scope_profile_status"] == "profile_not_requested"
            assert progress.get("target_world_scope_profile_limitation_code") is None
            assert progress["candidate_proposal_ref"]
            assert progress["n5_status"] == "not_run"
            assert progress["n8_status"] == "not_run"
            assert progress["n9_status"] == "not_run"
            assert progress["s8_status"] == "not_run"

            locator = N4CandidateProposalLocator.model_validate(progress["candidate_proposal_ref"])
            proposal = _read_private_artifact_in_job_scope(
                service=service,
                operation=lambda tenant_id, cell_id: GenerationSourceRepository(
                    service._artifact_store
                ).load_candidate_proposal_for_served_job(
                    locator,
                    job_id=job.job_id,
                    run_id=str(job.run_id),
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    raw_request=raw_request,
                ),
                job_id=job.job_id,
                run_id=str(job.run_id),
            )
            assert type(proposal) is N4CandidateProposalRecordV3
            assert proposal.problem == compiled_problem
            assert proposal.proposal.status == "candidate_limited"
            assert type(proposal.proposal) is N4CandidateProposalSource
            assert proposal.proposal.drafter_path == "model_generated"
            assert proposal.proposal.formalizer_path == "model_generated"
            assert proposal.proposal.critic_path == "model_generated"
            assert len(proposal.proposal.llm_calls) >= 3
            assert proposal.simulation_disposition.status == "simulation_unavailable"
            assert (
                proposal.simulation_disposition.reason_code
                == "cycle_substrate_context_not_established"
            )
            assert proposal.n5_status == proposal.n8_status == "not_run"
            assert proposal.n9_status == proposal.s8_status == "not_run"
            assert proposal.proposal.trinity_bundle.policy_spec.interventions
            assert type(proposal).__name__ == "N4CandidateProposalRecordV3"
            assert proposal.producer_cost_events
            assert actual_factory_clients
            assert all(type(client) is TracedLLMClient for client in actual_factory_clients)
            core_run_id = progress["core_run_id"]
            assert proposal.core_run_id == core_run_id
            assert proposal.control_job_attempt == job.attempt
            agents_response = client.get(f"/api/v1/runs/{core_run_id}/agents")
            assert agents_response.status_code == 200, agents_response.text
            pipeline = agents_response.json()["pipeline"]
            served_events = {
                event["event_id"]: event
                for attempt in pipeline["attempts"]
                for step in attempt["steps"]
                for event in step.get("cost_events", [])
            }
            expected_events = {}
            for event in proposal.producer_cost_events:
                event_payload = event.model_dump(mode="json")
                # The persisted N4 event is captured before owner reconciliation;
                # the fresh reader binds that same ledger event to the proposal's
                # control-job attempt.
                event_payload["control_job_attempt"] = proposal.control_job_attempt
                expected_events[event.event_id] = event_payload
            assert pipeline["source"] == ("n4_candidate_proposal+llm_producer_settlement_ledger")
            assert served_events == expected_events, pipeline.get("notes")
            assert not pipeline["notes"]
            runtime_context = app.state.runtime_api_ctx
            indexed_run = runtime_context.run_index.get_run(core_run_id)
            assert indexed_run is not None
            from polisyos.core.security import AccessScope
            from polisyos.core.security.tenant_context import (
                reset_current_access_scope,
                set_current_access_scope,
            )

            access_scope_token = set_current_access_scope(
                AccessScope.for_service(
                    tenant_id=proposal.tenant_id,
                    cell_id=proposal.cell_id,
                    spiffe_id="spiffe://test/n4-proposal-reader",
                )
            )
            try:
                with tenant_scope(
                    None,
                    tenant_id=proposal.tenant_id,
                    cell_id=proposal.cell_id,
                ):
                    proposal_steps, proposal_note = (
                        runtime_context.debug._agent_steps_from_n4_candidate_proposal(
                            indexed_run,
                            sensitive_keys=(),
                        )
                    )
                    assert proposal_steps and proposal_note is None

                    # Keep the v3 schema and owner profile while corrupting one retained
                    # event without recomputing the content hash. The ordinary reader
                    # must refuse the complete event projection.
                    from polisyos.core import canon
                    from polisyos.runtime.quality.generation_source import (
                        _SOURCE_CANON,
                        _n4_candidate_proposal_v3_write_options,
                    )

                    corrupted_payload = proposal.model_dump(mode="json")
                    corrupted_event = corrupted_payload["n4_generation_cost_events"][0]
                    corrupted_event["amount"] = "987.65"
                    corrupted_event["cost_usd"] = 987.65
                    corrupted_ref = runtime_context.store.put_bytes(
                        canon.to_canonical_bytes(corrupted_payload, _SOURCE_CANON),
                        _n4_candidate_proposal_v3_write_options(proposal),
                    )
                    corrupted_run = replace(
                        indexed_run,
                        details=indexed_run.details.model_copy(
                            update={"root_artifacts": [corrupted_ref]}
                        ),
                    )
                    refused_steps, refused_note = (
                        runtime_context.debug._agent_steps_from_n4_candidate_proposal(
                            corrupted_run,
                            sensitive_keys=(),
                        )
                    )
                    assert refused_steps == []
                    assert refused_note == "n4_candidate_proposal_cost_events_not_established"
            finally:
                reset_current_access_scope(access_scope_token)
            assert proposal.problem.design_problem_id == recorded_problem.design_problem_id
    finally:
        close_runtime_api_env(env)


def test_served_unrefreshable_profile_evidence_keeps_n4_and_blocks_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A selected profile with stale context evidence remains N4-only with a typed reason."""

    from polisyos.pdc import gy_content_hash, world_model_record_content_hash_from_fields
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationScenarioProfile,
        CandidateSimulationSyntheticModelDeclarationV1,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CandidateLeverEvidence,
        cycle_job_design_problem_ref,
        cycle_substrate_context_binding_hash,
    )
    from polisyos.runtime.quality.generation_cycle import JointSimulationPort
    from tests._helpers.control_worker import dispatch_one_control_job
    from tests.unit.runtime.http.test_control_job_execution_intent import (
        _valid_intake_for_mode,
    )
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
        _FakeDesignProblemGateway,
    )

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", (tmp_path / "control.sqlite3").as_posix())
    monkeypatch.setenv("POLISYOS_CACHE_HOME", (tmp_path / "runtime-cache").as_posix())

    recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == _RECORDING_ID
    )
    recorded_problem = _current_compiler_problem(recording)
    raw_request = recorded_problem.nl_provenance.raw_request
    model_id = str(recording["model_id"])
    compiler_gateway = _FakeDesignProblemGateway(
        models=[model_id],
        arguments=recorded_problem.model_dump(mode="json"),
    )
    recorded_n4_client = n4_contract.RecordedGenerationReplayClient(recording)

    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )

    original_compiler = generation_cycle_service.build_design_problem_from_nl_request
    compiled_problems = []

    async def run_real_compiler(**kwargs):
        kwargs["gateway_client"] = compiler_gateway
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        problem = await original_compiler(**kwargs)
        compiled_problems.append(problem)
        return problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        run_real_compiler,
    )
    monkeypatch.setattr(
        llm_factory,
        "create_traced_gateway_client",
        lambda **_kwargs: recorded_n4_client,
    )

    cas_root = tmp_path / ".polisyos"
    runtime_api_context = build_runtime_api_context(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
    )
    from polisyos.runtime.quality import credal_reference, design_generation
    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope
    from tests._helpers.candidate_cycle_source_profile import (
        bind_candidate_cycle_kref_builder_root,
        build_candidate_cycle_catalog_serving_source,
        build_candidate_cycle_substrate_route_inputs,
        install_candidate_cycle_l6_source_root_reader,
    )
    from tests._helpers.generic_n4_served_replay import _declared_generic_component_knobs

    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "unrefreshable-profile-source",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs("controlled_overlay"),
    )
    source_root = source_inputs.root
    assert source_root.is_relative_to(tmp_path.resolve())
    assert source_root != REPO_ROOT.resolve()
    _catalog_selection, catalog_source = build_candidate_cycle_catalog_serving_source(source_root)
    l6_reads, bind_l6_source, assert_l6_reader = install_candidate_cycle_l6_source_root_reader(
        monkeypatch,
        code_root=REPO_ROOT,
        source_owner_root=source_root,
    )
    actual_kref_roots: list[str] = []
    source_bound_builder = bind_candidate_cycle_kref_builder_root(
        credal_reference.build_credal_reference,
        expected_repo_root=source_root,
        observed_repo_roots=actual_kref_roots,
        mismatch_code="unrefreshable_profile_kref_source_root_mismatch",
    )
    monkeypatch.setattr(credal_reference, "build_credal_reference", source_bound_builder)
    monkeypatch.setattr(design_generation, "build_credal_reference", source_bound_builder)
    selected_skg_source = _seed_controlled_selected_skg_source(
        tmp_path,
        recorded_problem=recorded_problem,
        source_root=source_root,
    )
    with catalog_serving_source_scope(catalog_source):
        profile, declaration, world_build = _build_configured_procurement_profile(
            recorded_problem=recorded_problem,
            tmp_path=tmp_path,
            artifact_store=runtime_api_context.store,
            tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            cell_id="cell-a",
            selected_skg_source=selected_skg_source,
            source_root=source_root,
            repo_root=REPO_ROOT,
            basis_repo_root=source_root,
            l6_source_owner_root=source_root,
        )
    l6_witness = bind_l6_source(profile.context_inputs.intervention_substrate)
    assert_l6_reader()
    assert l6_reads
    assert l6_witness["source_owner_root"] == str(source_root.resolve())
    assert all(read["bundle"] == l6_witness for read in l6_reads)
    assert selected_skg_source.db_path.resolve(strict=True) == (
        source_root / "academic-skg.duckdb"
    ).resolve(strict=True)
    assert _validate_controlled_skg_source(selected_skg_source) == selected_skg_source
    # This route reuses the selected SKG snapshot; the compact-source route below
    # separately proves the resolved catalog can build a fresh K_ref from its root.
    assert actual_kref_roots == []
    from polisyos.core.registry import load_registry_bundle_content
    from polisyos.runtime.quality.cycle_substrate import (
        ConfiguredCandidateSimulationContextAdmissionOwner,
        CycleSubstrateContextOwnerError,
    )
    from polisyos.runtime.quality.world_model_record import (
        load_world_model_record,
        world_model_artifact_views,
    )

    with tenant_scope(None, tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", cell_id="cell-a"):
        persisted_wmr = load_world_model_record(runtime_api_context.store, world_build.record_ref)
        registry_content = load_registry_bundle_content(
            runtime_api_context.store,
            world_model_artifact_views(persisted_wmr).registry_bundle_ref,
        )
    assert persisted_wmr == world_build.record == profile.context_inputs.world_model_record
    assert persisted_wmr.skg_causal_prior_ref.skg_snapshot_ref == selected_skg_source.snapshot_ref
    assert persisted_wmr.skg_causal_prior_ref.skg_version_id == str(selected_skg_source.version_id)
    expected_slots = {
        lever.target_slot for lever in recorded_problem.candidate_lever_space.candidate_levers
    } | {
        "global.tax_rate",
        "cells.distress_score",
        recorded_problem.outcome_of_interest.target_variable,
    }
    assert expected_slots.issubset({binding.slot_id for binding in persisted_wmr.policy_slot_map})
    assert persisted_wmr.authority_status == "limited"
    assert {
        "source_time_not_established",
        "source_to_target_measurement_contract_not_established",
        "causal_coupling_not_established",
    }.issubset(persisted_wmr.limitations.admissibility_blockers)
    registry_slots = registry_content.slot_registry.slots
    for binding in persisted_wmr.policy_slot_map:
        slot = registry_slots[binding.slot_id]
        assert binding.state_path == slot.state_path
        assert binding.unit == (slot.unit.unit_id if slot.unit is not None else None)
        assert binding.entity_scope == slot.scope.value

    projected_payload = persisted_wmr.model_dump(mode="json", exclude={"content_hash"})
    simulation_model_payload = projected_payload["simulation_model_ref"]
    assert isinstance(simulation_model_payload, dict)
    assumptions = simulation_model_payload.get("assumptions")
    assert isinstance(assumptions, list)
    simulation_model_payload["assumptions"] = [
        *assumptions,
        {"fixture_only": "unpersisted semantic WMR projection"},
    ]
    projected_payload["producer_ref"] = "unpersisted_controlled_fixture_projection"
    projected_payload["content_hash"] = world_model_record_content_hash_from_fields(
        projected_payload
    )
    projected_wmr = type(persisted_wmr).model_validate(projected_payload)
    assert projected_wmr.policy_slot_map == persisted_wmr.policy_slot_map
    assert projected_wmr.content_hash != persisted_wmr.content_hash
    with tenant_scope(None, tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", cell_id="cell-a"):
        readback_wmr = load_world_model_record(runtime_api_context.store, world_build.record_ref)
    assert readback_wmr == persisted_wmr
    assert readback_wmr != projected_wmr

    admission_owner = ConfiguredCandidateSimulationContextAdmissionOwner(
        profiles=(profile,),
        model_declarations=(declaration,),
        store=runtime_api_context.store,
    )
    with (
        tenant_scope(None, tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", cell_id="cell-a"),
        pytest.raises(CycleSubstrateContextOwnerError) as admission_error,
    ):
        admission_owner.admit_context_for_acquired_world(
            problem=recorded_problem,
            profile_selection_ref=profile.profile_selection_ref,
            world_model_record=persisted_wmr,
            job_id="controlled-owner-readback-job",
            run_id="controlled-owner-readback-run",
            tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            cell_id="cell-a",
        )
    assert admission_error.value.code == ("candidate_simulation_acquisition_baseline_not_scalar")
    inputs = profile.context_inputs
    context_binding = cycle_substrate_context_binding_hash(
        design_problem_ref=cycle_job_design_problem_ref(recorded_problem),
        domain=recorded_problem.domain,
        substrate_input_content_hash=inputs.substrate_input_content_hash,
        substrate_registry_content_hash=inputs.substrate_registry.content_hash,
        world_model_record_id=inputs.world_model_record.world_model_record_id,
        world_model_record_content_hash=inputs.world_model_record.content_hash,
        world_model_record_authority_status=inputs.world_model_record.authority_status,
        selected_registry_entry_hashes=inputs.selected_registry_entry_hashes,
    )
    stale_evidence = CandidateLeverEvidence(
        lever_id="procurement_shock_intensity",
        instrument="procurement_shock_intensity",
        target_concept="cells.distress_score",
        entry_content_hash=gy_content_hash({"fixture": "R6 lever row"}),
        substrate_input_content_hash=inputs.substrate_input_content_hash,
        selected_registry_entry_hash=inputs.selected_registry_entry_hashes[0],
        context_binding_hash=context_binding,
        source_refs=("fixture://R6/unrefreshable-profile-evidence",),
    )
    profile_payload = profile.model_dump(mode="json", exclude={"content_hash"})
    profile_payload["context_inputs"]["candidate_levers"] = [stale_evidence.model_dump(mode="json")]
    profile_payload["content_hash"] = gy_content_hash(profile_payload)
    profile = CandidateSimulationScenarioProfile.model_validate(profile_payload)

    declaration_payload = declaration.model_dump(mode="json", exclude={"content_hash"})
    declaration_payload.update(
        {
            "profile_config_ref": candidate_simulation_profile_ref(profile),
            "profile_content_hash": profile.content_hash,
        }
    )
    declaration_payload["content_hash"] = gy_content_hash(declaration_payload)
    declaration = CandidateSimulationSyntheticModelDeclarationV1.model_validate(declaration_payload)

    n5_calls = []

    def reject_n5_call(_port, *args, **kwargs):
        n5_calls.append((args, kwargs))
        raise AssertionError("unrefreshable candidate evidence must stop before N5")

    monkeypatch.setattr(JointSimulationPort, "__call__", reject_n5_call)
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "container_overrides": RuntimeContainerOverrides(
                runtime_api_context=runtime_api_context
            ),
            "candidate_simulation_profiles": (profile,),
            "candidate_simulation_model_declarations": (declaration,),
        },
    )
    try:
        client = env["client"]
        if client is None:
            pytest.skip("fastapi is not installed")
        app = env["app"]
        with client:
            response = client.post(
                "/api/v1/control/runs/nl",
                headers={"Idempotency-Key": "test-r216-3522d584f8ed410fa29d0f9bf70ae0e6"},
                json={
                    "request": raw_request,
                    "llm_model": model_id,
                    "context": {
                        "evaluation_safety_attempt": _valid_intake_for_mode(
                            "simulate_only"
                        ).model_dump(mode="json")
                    },
                },
            )
            assert response.status_code == 200, response.text
            accepted = response.json()
            assert accepted["status"] == "accepted"
            service = app.state._control_service
            assert service._cycle_substrate_context_admission_owner is not None
            assert (
                service._cycle_substrate_context_admission_owner.store is runtime_api_context.store
            )
            job_id = accepted["job_id"]
            assert (
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=job_id,
                )
                == job_id
            )

            job = service._control_store.get_job(job_id)
            assert job is not None and job.state == "completed"
            assert len(compiled_problems) == 1
            progress = job.progress
            assert progress["execution_intent_band"] == "simulate_only_attempt"
            assert progress["candidate_computation_status"] == "completed"
            assert progress["stage"] == "n4_proposal_only"
            assert progress["candidate_proposal_ref"]
            locator = N4CandidateProposalLocator.model_validate(progress["candidate_proposal_ref"])
            proposal = _read_private_artifact_in_job_scope(
                service=service,
                operation=lambda tenant_id, cell_id: GenerationSourceRepository(
                    service._artifact_store
                ).load_candidate_proposal_for_served_job(
                    locator,
                    job_id=job.job_id,
                    run_id=str(job.run_id),
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    raw_request=raw_request,
                ),
                job_id=job.job_id,
                run_id=str(job.run_id),
            )
            assert type(proposal) is N4CandidateProposalRecordV3
            assert proposal.problem == compiled_problems[0]
            assert proposal.proposal.status == "candidate_limited"
            assert proposal.simulation_disposition.reason_code == (
                "cycle_substrate_context_not_established"
            )
            assert proposal.n5_status == proposal.n8_status == "not_run"
            assert proposal.n9_status == proposal.s8_status == "not_run"
            assert progress["target_world_scope_profile_status"] == ("profile_refresh_unavailable")
            assert progress["target_world_scope_profile_status"] != ("profile_not_requested")
            assert progress["target_world_scope_profile_limitation_code"] == (
                "candidate_simulation_context_evidence_refresh_not_established"
            )
            assert progress["n5_status"] == "not_run"
            assert progress["n8_status"] == "not_run"
            assert progress["n9_status"] == "not_run"
            assert progress["s8_status"] == "not_run"
            assert not progress.get("cycle_substrate_context_job_ref")
            assert n5_calls == []
    finally:
        close_runtime_api_env(env)


def _compact_configured_procurement_fixture(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded_problem: Any,
    artifact_store: Any,
    tenant_id: str,
    cell_id: str,
) -> SimpleNamespace:
    """Bind the ordinary numeric scenario to real, fixture-owned source owners.

    The source root changes this software fixture's inputs, not the declared
    model or its numerical oracle. Its empty legal graph supplies no law, and
    the selected synthetic academic rows confer no empirical authority.
    """
    from polisyos.runtime.quality import credal_reference, design_generation
    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope
    from tests._helpers.candidate_cycle_source_profile import (
        bind_candidate_cycle_kref_builder_root,
        build_candidate_cycle_catalog_serving_source,
        build_candidate_cycle_substrate_route_inputs,
        install_candidate_cycle_l6_source_root_reader,
    )
    from tests._helpers.generic_n4_served_replay import _declared_generic_component_knobs

    source_inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "configured-procurement-source",
        include_owner_slot_manifest=True,
        owner_knob_dictionary=_declared_generic_component_knobs("controlled_overlay"),
    )
    source_root = source_inputs.root
    assert source_root.is_relative_to(tmp_path.resolve())
    assert source_root != REPO_ROOT.resolve()
    catalog_selection, catalog_source = build_candidate_cycle_catalog_serving_source(source_root)
    l6_reads, bind_l6_source, assert_l6_reader = install_candidate_cycle_l6_source_root_reader(
        monkeypatch,
        code_root=REPO_ROOT,
        source_owner_root=source_root,
    )
    with catalog_serving_source_scope(catalog_source):
        profile, declaration = _configured_procurement_profile(
            recorded_problem=recorded_problem,
            tmp_path=tmp_path,
            artifact_store=artifact_store,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_root=source_root,
            repo_root=source_root,
            basis_repo_root=source_root,
        )
    l6_witness = bind_l6_source(profile.context_inputs.intervention_substrate)
    actual_kref_roots: list[str] = []
    source_bound_builder = bind_candidate_cycle_kref_builder_root(
        credal_reference.build_credal_reference,
        expected_repo_root=source_root,
        observed_repo_roots=actual_kref_roots,
        mismatch_code="configured_procurement_kref_source_root_mismatch",
    )
    monkeypatch.setattr(credal_reference, "build_credal_reference", source_bound_builder)
    monkeypatch.setattr(design_generation, "build_credal_reference", source_bound_builder)
    assert_l6_reader()
    return SimpleNamespace(
        source_root=source_root,
        catalog_selection=catalog_selection,
        catalog_source=catalog_source,
        profile=profile,
        declaration=declaration,
        actual_kref_roots=actual_kref_roots,
        l6_reads=l6_reads,
        l6_witness=l6_witness,
        assert_l6_reader=assert_l6_reader,
    )


def test_configured_procurement_profile_uses_owned_compact_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run real source owners without fetching the production legal denominator."""
    import duckdb

    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.quality import credal_reference
    from polisyos.runtime.quality.substrate_registry import (
        DEFAULT_L3_LEX_KG_PATH,
        catalog_serving_source_scope,
    )

    recording = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == _RECORDING_ID
    )
    original_problem = _current_compiler_problem(recording)
    controlled = _controlled_procurement_recording(
        recording,
        outcome_variable=original_problem.outcome_of_interest.target_variable,
    )
    problem = _current_compiler_problem(controlled)
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "runtime-cache"))
    runtime_context = build_runtime_api_context(
        cas_root=tmp_path / "cas", core_runs_root=tmp_path / "cas" / "runs"
    )
    fixture = _compact_configured_procurement_fixture(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        recorded_problem=problem,
        artifact_store=runtime_context.store,
        tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        cell_id="cell-a",
    )
    assert fixture.declaration.outcome_per_target_unit == 0.5
    assert fixture.declaration.target_baseline == fixture.declaration.outcome_baseline == 0.0
    assert fixture.catalog_source.repo_root == fixture.source_root
    assert fixture.catalog_source.selection_basis == "explicit_path_candidate_only"
    lex_path = (fixture.source_root / DEFAULT_L3_LEX_KG_PATH).resolve(strict=True)
    assert lex_path.is_relative_to(fixture.source_root)
    # The declared legal fixture has no input documents or references. Check
    # its complete three-relation denominator, not a sample or arbitrary cap.
    with duckdb.connect(str(lex_path), read_only=True) as connection:
        counts = connection.execute(
            """
            SELECT (SELECT COUNT(*) FROM lex_rule_thresholds),
                   (SELECT COUNT(*) FROM lex_amendments),
                   (SELECT COUNT(*) FROM lex_reference_edges)
            """
        ).fetchone()
        assert counts == (0, 0, 0)
    with catalog_serving_source_scope(fixture.catalog_source):
        reference = credal_reference.build_credal_reference(
            fixture.source_root,
            world_model_record=fixture.profile.context_inputs.world_model_record,
        )
    assert reference.essential_edges
    assert fixture.actual_kref_roots == [str(fixture.source_root)]
    assert not any(edge.modality.startswith("L3_") for edge in reference.essential_edges.values())
    assert fixture.l6_reads
    assert all(read["bundle"] == fixture.l6_witness for read in fixture.l6_reads)
    fixture.assert_l6_reader()
    with pytest.raises(AssertionError, match="configured_procurement_kref_source_root_mismatch"):
        credal_reference.build_credal_reference(
            REPO_ROOT,
            world_model_record=fixture.profile.context_inputs.world_model_record,
        )
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        container_overrides=RuntimeContainerOverrides(runtime_api_context=runtime_context),
        allow_fixture_identity=True,
        candidate_simulation_profiles=(fixture.profile,),
        candidate_simulation_model_declarations=(fixture.declaration,),
        repo_root=fixture.source_root,
        catalog_source_selection=fixture.catalog_selection,
        catalog_run_profile=fixture.catalog_selection.catalog_run_profile,
    )
    with TestClient(app):
        service = app.state._control_service
        assert service._repo_root == fixture.source_root
        assert service.catalog_serving_source == fixture.catalog_source


def _assert_legacy_configured_consumer_chain(
    *,
    fixture: SimpleNamespace,
    service: Any,
    completed: Any,
    input_record: Any,
    observation: Any,
    persisted_simulation: Any,
    input_ref: Any,
    cas_root: Path,
    original_context: Any,
    scoped_read: Callable[..., Any],
) -> None:
    """Read actual V1/V4 producer output without downgrading declared-model artifacts."""
    from fastapi.testclient import TestClient

    from polisyos.core.artifacts.manifest import ArtifactRef, artifact_ref_identity_key
    from polisyos.core.contracts.runtime import RunDetailsResponse
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationExecutionV4,
        CandidateSimulationN5InputV4,
    )
    from polisyos.runtime.quality.generation_cycle import load_joint_simulation_result
    from polisyos.runtime.quality.generation_source import N4CandidateScenarioSourceRecordV1

    repository = GenerationSourceRepository(service._artifact_store)

    def read(operation: Callable[[], Any]) -> Any:
        return scoped_read(operation, job_id=completed.job_id, run_id=str(completed.run_id))

    source = read(
        lambda: repository.load_candidate_scenario_source_v1(
            input_record.n4_source_ref,
            expected_job_id=completed.job_id,
            expected_run_id=str(completed.run_id),
            expected_tenant_id=input_record.tenant_id,
            expected_cell_id=input_record.cell_id,
        )
    )
    assert type(source) is N4CandidateScenarioSourceRecordV1
    assert source.profile == fixture.profile
    assert (
        source.world_model_record_hash
        == source.profile.context_inputs.world_model_record.content_hash
    )
    assert source.k_ref_limitation_code == "full_credal_reference_not_consumed"
    assert source.credal_reference_payload is None
    assert source.l2_confidence_vintage is None
    assert source.l2_confidence_forwarded is False
    assert source.authority_purpose == "candidate_scenario_n5_only"
    assert (source.n5_status, source.n8_status, source.n9_status, source.s8_status) == (
        "not_run",
        "not_run",
        "not_admitted",
        "blocked",
    )
    replayed_input = read(
        lambda: repository.resolve_candidate_simulation_v4(
            ref=input_ref,
            expected_job_id=completed.job_id,
            expected_run_id=str(completed.run_id),
            expected_tenant_id=input_record.tenant_id,
            expected_cell_id=input_record.cell_id,
        )
    )
    assert type(replayed_input) is CandidateSimulationN5InputV4
    assert replayed_input == input_record
    execution_ref = ArtifactRef.model_validate(
        persisted_simulation.diagnostics["candidate_simulation_execution_selected_ref"]
    )
    assert artifact_ref_identity_key(persisted_simulation.simulation_result_ref) == (
        artifact_ref_identity_key(observation.simulation_result_ref)
    )
    execution = read(
        lambda: repository.resolve_candidate_simulation_v4(
            ref=execution_ref,
            expected_job_id=completed.job_id,
            expected_run_id=str(completed.run_id),
            expected_tenant_id=input_record.tenant_id,
            expected_cell_id=input_record.cell_id,
        )
    )
    assert type(execution) is CandidateSimulationExecutionV4
    assert artifact_ref_identity_key(execution.n5_result_ref) == artifact_ref_identity_key(
        persisted_simulation.simulation_result_ref
    )
    assert artifact_ref_identity_key(execution.n5_input_ref) == artifact_ref_identity_key(input_ref)
    assert (
        execution.k_world_ref_before
        == execution.k_world_ref_after
        == source.world_model_record_hash
    )
    result = read(
        lambda: load_joint_simulation_result(
            observation.simulation_result_ref,
            store=service._artifact_store,
            expected_world_model_record_content_hash=source.world_model_record_hash,
            expected_selected_outcomes=(input_record.outcome_variable,),
        )
    )
    expected_effect = fixture.declaration.outcome_per_target_unit * (
        input_record.materialization.value - fixture.declaration.target_baseline
    )
    assert expected_effect == pytest.approx(0.5, abs=1e-12)
    effects = [
        point.effect[input_record.outcome_variable]
        for trajectory in result.trajectories
        for point in trajectory.points
        if input_record.outcome_variable in point.effect
    ]
    assert len(effects) == fixture.profile.n5.replications
    assert effects == pytest.approx([expected_effect] * len(effects), abs=0.02)
    assert result.uncertainty_kind == "K_sim"
    assert result.world_credal_state_before == result.world_credal_state_after
    with pytest.raises(ValueError, match="candidate_simulation_v4_identity_mismatch"):
        read(
            lambda: repository.resolve_candidate_simulation_v4(
                ref=execution_ref,
                expected_job_id=completed.job_id,
                expected_run_id=str(completed.run_id),
                expected_tenant_id="foreign-legacy-reader",
                expected_cell_id=input_record.cell_id,
            )
        )

    fresh_context = build_runtime_api_context(cas_root=cas_root, core_runs_root=cas_root / "runs")
    assert fresh_context is not original_context
    fresh_app = create_runtime_api_app(
        cas_root=cas_root,
        container_overrides=RuntimeContainerOverrides(runtime_api_context=fresh_context),
        allow_fixture_identity=True,
        candidate_simulation_profiles=(fixture.profile,),
        candidate_simulation_model_declarations=(),
        repo_root=fixture.source_root,
        catalog_source_selection=fixture.catalog_selection,
        catalog_run_profile=fixture.catalog_selection.catalog_run_profile,
    )
    with TestClient(fresh_app) as fresh_client:
        response = fresh_client.get(f"/api/v1/runs/{completed.progress['core_run_id']}")
        assert response.status_code == 200, response.text
        projection = RunDetailsResponse.model_validate_json(
            response.content
        ).run.candidate_simulation
        assert projection is not None and projection.artifact_status == "resolved"
        assert projection.publication_authority is False
        assert projection.authority_purpose == "candidate_observation_only"
        served = next(
            item
            for item in projection.n5_observations
            if item.candidate_id == input_record.original_candidate_id
        )
        assert served.status == "joint_simulated"
        assert served.lineage_status == "resolved"
        assert served.currentness_status == "not_established"
        assert artifact_ref_identity_key(served.n5_input_ref) == artifact_ref_identity_key(
            input_ref
        )
        assert artifact_ref_identity_key(served.simulation_result_ref) == artifact_ref_identity_key(
            observation.simulation_result_ref
        )


@pytest.mark.parametrize(
    "declared_model_binding", [True, False], ids=("declared-v2-v3-v5", "legacy-v1-v4")
)
def test_served_configured_profile_runs_real_n4_through_candidate_n5_and_rejects_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_candidate_gateway: Any,
    declared_model_binding: bool,
) -> None:
    """The verified worker joins one configured scenario without weakening N4 custody."""

    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from polisyos.core import canon
    from polisyos.core.artifacts import artifact_manifest_profile_sha256
    from polisyos.core.artifacts.canonical_profile import read_core_json_artifact
    from polisyos.core.artifacts.manifest import (
        ArtifactRef,
        artifact_ref_identity_key,
        input_ref_from_artifact_ref,
    )
    from polisyos.core.contracts.runtime import RunDetailsResponse
    from polisyos.core.llm.traced_client import TracedLLMClient
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.services.control import (
        generation_cycle as generation_cycle_service,
    )
    from polisyos.runtime.http.services.control import (
        nl_pipeline as nl_pipeline_service,
    )
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        _control_job_execution_scope_from_event,
    )
    from polisyos.runtime.quality import design_generation as design_generation_module
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateScenarioMaterializationV3,
        CandidateSimulationN5InputV4,
        CandidateSimulationN5InputV5,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContextArtifactOwner,
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
    )
    from polisyos.runtime.quality.generation_cycle import (
        FoundryValuePort,
        GenerationCycleController,
        JointSimulationPort,
        _DefaultSimulationBoundFoundryValuePort,
        load_joint_simulation_result,
    )
    from polisyos.runtime.quality.generation_source import (
        _SOURCE_CANON,
        GenerationSourceRepository,
        N4CandidateProposalLocator,
        N4CandidateProposalRecordV3,
        N4CandidateScenarioSourceLocator,
        N4CandidateScenarioSourceRecordV1,
        N4CandidateScenarioSourceRecordV2,
        N4CandidateScenarioSourceRecordV3,
        _candidate_simulation_write_options,
        _generation_source_read_result,
    )
    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )
    from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort
    from polisyos.scientist.methods.search.voi_scheduler import SchedulingDecision
    from polisyos.scientist.orchestration.llm import factory as llm_factory
    from tests._helpers.control_worker import dispatch_one_control_job
    from tests._helpers.controlled_candidate_profile import (
        synthetic_controlled_candidate_provider_profile,
    )
    from tests.unit.runtime.http.test_control_job_execution_intent import (
        _valid_intake_for_mode,
    )
    from tests.unit.runtime.http.test_nl_pipeline_materialization import (
        _DeterministicSpanSupportClient,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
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
    original_problem = _current_compiler_problem(recording)
    controlled_recording = _controlled_procurement_recording(
        recording,
        outcome_variable=original_problem.outcome_of_interest.target_variable,
    )
    recorded_problem = _current_compiler_problem(controlled_recording)

    root_compiler_arguments = recorded_problem.model_dump(mode="json")
    root_source_context = root_compiler_arguments["nl_provenance"]["source_context"]
    for owner_field in ("job_id", "run_id", "tenant_id", "cell_id"):
        root_source_context.pop(owner_field, None)

    def stable_root_compiler_reply(request_body: Mapping[str, object]) -> Mapping[str, object]:
        # N4 response variants are not new user intent. Keep this external
        # compiler candidate independent of their synthetic recording identity;
        # the real compiler still binds each worker's current owner scope.
        messages = request_body.get("messages")
        assert isinstance(messages, list)
        contents = [
            message.get("content")
            for message in messages
            if isinstance(message, Mapping) and message.get("role") == "user"
        ]
        assert len(contents) == 1 and isinstance(contents[0], str)
        payload = json.loads(contents[0])
        assert isinstance(payload, dict)
        # Do not project this root fixture onto a derived child or another
        # request. Those subjects need their own external compiler response.
        assert payload.get("raw_request") == recorded_problem.nl_provenance.raw_request
        return copy.deepcopy(root_compiler_arguments)

    def bind_synthetic_stage_provider(problem):
        # Declare new software-fixture usage for the actual compiler subject;
        # retained capture counters remain unattested historical quantities.
        provider = synthetic_controlled_candidate_provider_profile(
            recording,
            controlled_recording,
            problem=problem,
            evidence_root=tmp_path / "synthetic-provider-exchanges",
        )
        controlled_candidate_gateway.set_fixture(
            controlled_recording, problem=problem, provider_profile=provider
        )
        controlled_candidate_gateway.configure_compiler_reply(stable_root_compiler_reply)
        controlled_candidate_gateway.admit_compiled_problem(problem)

    bind_synthetic_stage_provider(recorded_problem)
    outcome_variable = recorded_problem.outcome_of_interest.target_variable
    raw_request = recorded_problem.nl_provenance.raw_request
    model_id = str(recording["model_id"])
    cas_root = tmp_path / ".polisyos"
    runtime_api_context = build_runtime_api_context(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
    )
    compact_source = _compact_configured_procurement_fixture(
        recorded_problem=recorded_problem,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        artifact_store=runtime_api_context.store,
        tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        cell_id="cell-a",
    )
    profile = compact_source.profile
    model_declaration = compact_source.declaration
    assert profile.profile_selection_ref == cycle_job_profile_selection_ref(recorded_problem)

    original_compiler = generation_cycle_service.build_design_problem_from_nl_request
    compiled_problems = []
    alter_next_compilation = [False]
    actual_factory_clients: list[object] = []

    original_gateway_factory = llm_factory.create_traced_gateway_client

    def observe_gateway_factory(**kwargs):
        client = original_gateway_factory(**kwargs)
        actual_factory_clients.append(client)
        return client

    async def run_real_compiler(**kwargs):
        kwargs["span_support_client"] = _DeterministicSpanSupportClient()
        problem = await original_compiler(**kwargs)
        if alter_next_compilation[0]:
            altered_time = problem.jurisdiction_time.model_copy(update={"as_of": "2026-06-30"})
            problem = problem.model_copy(update={"jurisdiction_time": altered_time})
        bind_synthetic_stage_provider(problem)
        compiled_problems.append(problem)
        return problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        run_real_compiler,
    )
    monkeypatch.setattr(
        llm_factory,
        "create_traced_gateway_client",
        observe_gateway_factory,
    )
    monkeypatch.setattr(
        nl_pipeline_service,
        "create_traced_gateway_client",
        observe_gateway_factory,
    )

    n5_calls = []
    n8_owner_calls: list[str] = []
    n9_owner_calls: list[str] = []
    candidate_leaf_controllers: list[GenerationCycleController] = []

    original_controller_init = GenerationCycleController.__init__

    def observe_leaf_controller(controller, *args, **kwargs):
        original_controller_init(controller, *args, **kwargs)
        if kwargs.get("candidate_simulation_handoff") is not None:
            candidate_leaf_controllers.append(controller)

    def reject_n8_owner_call(port, *args, **kwargs):
        del args, kwargs
        n8_owner_calls.append(type(port).__qualname__)
        raise AssertionError("candidate_scenario_n5_only_must_not_call_n8")

    def reject_n9_owner_call(port, *args, **kwargs):
        del args, kwargs
        n9_owner_calls.append(type(port).__qualname__)
        raise AssertionError("candidate_scenario_n5_only_must_not_call_n9")

    # Observe the concrete owners built by the served recursive controller. The
    # sentinels retain the real classes and fail if the candidate-only branch
    # ever crosses into N8 or N9, even while purpose/progress markers remain.
    monkeypatch.setattr(GenerationCycleController, "__init__", observe_leaf_controller)
    monkeypatch.setattr(FoundryValuePort, "__call__", reject_n8_owner_call)
    monkeypatch.setattr(_DefaultSimulationBoundFoundryValuePort, "__call__", reject_n8_owner_call)
    monkeypatch.setattr(CanonicalN9PromotionPort, "__call__", reject_n9_owner_call)

    def read_private_artifact_in_job_scope(
        operation: Callable[[], Any], *, job_id: str, run_id: str
    ) -> Any:
        """Read one artifact under the persisted, admitted job-created scope."""
        return _read_private_artifact_in_job_scope(
            service=service,
            operation=lambda _tenant_id, _cell_id: operation(),
            job_id=job_id,
            run_id=run_id,
        )

    original_n5_port = JointSimulationPort.__call__

    def observe_n5_port(port, *args, **kwargs):
        input_record = kwargs.get("candidate_simulation_input")
        if input_record is not None and not declared_model_binding:
            # The legacy producer must retain the profile's original world,
            # before any declared-model enrichment, before physical N5 work.
            assert type(input_record) is CandidateSimulationN5InputV4
            assert len(candidate_leaf_controllers) == 1
            handoff = candidate_leaf_controllers[0]._candidate_simulation_handoff
            assert handoff is not None
            assert (handoff.model_declaration, handoff.model_declaration_ref, handoff.ncm_ref) == (
                None,
                None,
                None,
            )
            assert handoff.context.world_model_record == profile.context_inputs.world_model_record
            legacy_source = GenerationSourceRepository(
                service._artifact_store
            ).load_candidate_scenario_source_v1(
                input_record.n4_source_ref,
                expected_run_id=input_record.run_id,
                expected_job_id=input_record.job_id,
                expected_tenant_id=input_record.tenant_id,
                expected_cell_id=input_record.cell_id,
            )
            assert (
                legacy_source.world_model_record_hash
                == handoff.context.world_model_record.content_hash
            )
        observation = original_n5_port(port, *args, **kwargs)
        if input_record is not None:
            n5_calls.append(
                (input_record, observation, kwargs.get("candidate_simulation_input_ref"))
            )
        return observation

    monkeypatch.setattr(JointSimulationPort, "__call__", observe_n5_port)

    app = create_runtime_api_app(
        cas_root=cas_root,
        container_overrides=RuntimeContainerOverrides(runtime_api_context=runtime_api_context),
        allow_fixture_identity=True,
        candidate_simulation_profiles=(profile,),
        candidate_simulation_model_declarations=(model_declaration,)
        if declared_model_binding
        else (),
        repo_root=compact_source.source_root,
        catalog_source_selection=compact_source.catalog_selection,
        catalog_run_profile=compact_source.catalog_selection.catalog_run_profile,
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-7c23e38b50bb4fc5b6e2ec4f2dfbef9e"},
            json={
                "request": raw_request,
                "llm_model": model_id,
                "context": {
                    "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                        mode="json"
                    )
                },
            },
        )
        assert response.status_code == 200, response.text
        accepted = response.json()
        assert accepted["status"] == "accepted"
        service = app.state._control_service
        assert service._cycle_substrate_context_admission_owner is not None
        assert service._cycle_substrate_context_admission_owner.store is runtime_api_context.store
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=accepted["job_id"],
            )
            == accepted["job_id"]
        )

        completed = service._control_store.get_job(accepted["job_id"])
        assert completed is not None
        assert completed.state == "completed", completed.error_message
        assert compact_source.actual_kref_roots
        assert set(compact_source.actual_kref_roots) == {str(compact_source.source_root)}
        compact_source.assert_l6_reader()
        assert len(compiled_problems) == 1
        compiled_problem = compiled_problems[0]
        progress = completed.progress
        assert progress["status"] == "simulation_only"
        assert progress["execution_intent_band"] == "simulate_only_attempt"
        assert progress["normative_disposition_status"] == "not_run"
        assert progress["s8_status"] == progress["publication_status"] == "not_run"
        context_job_ref = progress["cycle_substrate_context_job_ref"]
        context_job_selected_ref = ArtifactRef.model_validate(
            progress["cycle_substrate_context_job_selected_ref"]
        )
        assert str(context_job_selected_ref.artifact_id) == context_job_ref
        admitted_event = service._control_store.get_job_created_event_payload(completed.job_id)
        admitted_scope = _control_job_execution_scope_from_event(admitted_event)
        context_job = read_private_artifact_in_job_scope(
            lambda: CycleSubstrateContextArtifactOwner(
                store=service._artifact_store
            ).resolve_historical_job_artifact(
                context_job_selected_ref,
                problem=compiled_problem,
                expected_job_id=completed.job_id,
                expected_run_id=str(completed.run_id),
                expected_tenant_id=admitted_scope.tenant_id,
                expected_cell_id=admitted_scope.cell_id,
            ),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert context_job_selected_ref.manifest_profile_sha256 is not None
        assert context_job.problem == compiled_problem
        assert context_job.design_problem_ref == cycle_job_design_problem_ref(compiled_problem)
        assert context_job.design_problem_ref != profile.profile_selection_ref
        assert context_job.job_id == completed.job_id
        assert context_job.run_id == str(completed.run_id)
        assert context_job.tenant_id == admitted_scope.tenant_id
        assert context_job.cell_id == admitted_scope.cell_id
        assert context_job.problem.nl_provenance.source_context["job_id"] == completed.job_id
        assert context_job.problem.nl_provenance.source_context["run_id"] == str(completed.run_id)
        assert context_job.profile_admission_status == "not_established"
        assert context_job.s8_status == "blocked"
        assert context_job.context.world_model_record.authority_status == "limited"
        assert context_job.context.world_model_record.simulation_model_ref.calibrated is False

        compiled_selected_ref = ArtifactRef.model_validate(
            progress["compiled_recursive_generation_cycle_artifact_ref"]
        )
        assert (
            str(compiled_selected_ref.artifact_id)
            == progress["compiled_recursive_generation_cycle_ref"]
        )
        compiled_payload = read_private_artifact_in_job_scope(
            lambda: read_core_json_artifact(service._artifact_store, compiled_selected_ref).value,
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        compiled_record = CompiledRecursiveGenerationCycleRun.model_validate(compiled_payload)
        assert actual_factory_clients
        assert all(type(client) is TracedLLMClient for client in actual_factory_clients)
        assert compiled_record.nl_preflight_cost_events
        assert compiled_record.n4_generation_cost_events
        served_agents_response = client.get(f"/api/v1/runs/{progress['core_run_id']}/agents")
        assert served_agents_response.status_code == 200, served_agents_response.text
        served_pipeline = served_agents_response.json()["pipeline"]
        assert admitted_scope.status == "established"
        assert admitted_event["job_id"] == completed.job_id
        assert admitted_event["run_id"] == str(completed.run_id)
        assert (
            admitted_event["effective_execution_profile"] == completed.effective_execution_profile
        )
        assert admitted_scope.actor_subject == completed.submitted_by
        assert progress["core_run_attempt"] == completed.attempt
        assert served_pipeline["run_id"] == progress["core_run_id"]
        assert served_pipeline["owner_control_job_attempt"] == completed.attempt
        assert served_pipeline["unattributed_cost_events"] == []
        served_event_rows = tuple(
            event
            for attempt in served_pipeline["attempts"]
            for step in attempt["steps"]
            for event in step.get("cost_events", [])
        )
        compiled_event_rows = (
            *compiled_record.nl_preflight_cost_events,
            *compiled_record.n4_generation_cost_events,
        )
        served_cost_events = {event["event_id"]: event for event in served_event_rows}
        assert len(served_cost_events) == len(served_event_rows) == len(compiled_event_rows)

        def expected_owned_cost_event(event: Any) -> dict[str, Any]:
            # The immutable compiled event is reconciled to the persisted job's
            # lease attempt by the fresh ledger reader. Only that independently
            # established attribution is added; all cost/provider bytes stay exact.
            assert event.durability == "ledger"
            assert event.control_job_attempt in (None, completed.attempt)
            assert event.pre_admission_attempt_id is None
            return (
                type(event)
                .model_validate(
                    {
                        **event.model_dump(mode="python"),
                        "control_job_attempt": completed.attempt,
                        "pre_admission_attempt_id": None,
                    }
                )
                .model_dump(mode="json")
            )

        expected_cost_events = {
            event.event_id: expected_owned_cost_event(event) for event in compiled_event_rows
        }
        assert len(expected_cost_events) == len(compiled_event_rows)
        assert served_cost_events == expected_cost_events
        leaf_nodes = compiled_record.recursive_run.leaf_nodes
        assert len(leaf_nodes) == 1
        leaf_run = leaf_nodes[0].cycle_run
        assert leaf_run is not None
        voi_decision = leaf_run.cycles[-1].voi_decision
        scheduler_actions = set(
            get_args(SchedulingDecision.model_fields["recommended_action"].annotation)
        )
        assert voi_decision.scheduler_action in scheduler_actions
        assert voi_decision.scheduler_action == "reject"
        assert voi_decision.scheduler_reason == "roi_below_threshold"
        assert voi_decision.next_action == "escalate"
        assert voi_decision.reason == "terminal_requires_escalation:acquisition_required"
        selected_cycle = leaf_run.cycles[-1]
        assert selected_cycle.terminal_kind == "acquisition_required"
        assert selected_cycle.revision_request.source_terminal_kind == "acquisition_required"

        assert n5_calls, "configured candidate profile did not reach the N5 port"
        input_record, observation, port_input_ref = next(
            (item, result, selected_ref)
            for item, result, selected_ref in n5_calls
            if result.candidate_id == item.original_candidate_id
        )
        assert type(input_record) is (
            CandidateSimulationN5InputV5 if declared_model_binding else CandidateSimulationN5InputV4
        )

        # The real selected Catalog has no observations for this fixture's
        # outcome. That producer-bound requirement must survive candidate-only
        # N5 and the separate ROI rejection; it grants neither acquisition nor
        # value/publication authority.
        routing = selected_cycle.value_port.candidate_n5_l1_routing
        assert routing is not None
        assert routing.authority_purpose == "candidate_routing_only"
        assert routing.catalog_currentness == "not_established"
        assert routing.historical_catalog_absence == "not_established"
        gap = routing.requirement_gap
        assert gap.metadata["source"] == "l1_dcat_variable_availability"
        assert gap.metadata["authority_purpose"] == "routing_only"
        assert gap.metadata["satisfaction_status"] == "unsatisfied"
        assert gap.missing_requirement_fields == (
            f"canonical_variable_observations:{outcome_variable}",
        )
        availability = gap.metadata["availability"]
        assert availability["variable_id"] == outcome_variable
        assert availability["status"] == "unavailable"
        assert (
            availability["dataset_count"],
            availability["metric_binding_count"],
            availability["observation_count"],
        ) == (0, 0, 0)
        assert availability["coverage_ref"] == (
            f"catalog_source://{compact_source.catalog_source.database_path.as_posix()}"
            f"#variable/{outcome_variable}"
        )
        assert gap.metadata["candidate_binding"] == {
            "candidate_id": input_record.original_candidate_id,
            "candidate_content_hash": input_record.original_candidate_hash,
            "design_problem_ref": compiled_record.design_problem_ref,
        }
        acquisition_request = selected_cycle.revision_request.strategy_payload[
            "acquisition_request"
        ]
        assert acquisition_request["driver"] == "acquire_data:value_panel_data_missing"
        assert acquisition_request["n7_source_join_rule"] == (
            "policyos.runtime.n7_candidate_n5_l1_obligations.v1"
        )
        assert acquisition_request["requirement_gap"] == gap.model_dump(mode="json")
        grounding_gap = selected_cycle.grounding.acquisition_requirement
        assert grounding_gap is not None
        assert selected_cycle.grounding.issue_codes == ("cgf_disposition_missing",)
        assert acquisition_request["accompanying_requirement_gaps"] == [
            grounding_gap.model_dump(mode="json")
        ]
        assert leaf_run.acquisition_receipts == ()

        # Exercise the public details consumer after the POST has persisted the
        # compiled run and N5 artifacts. This checks the typed projection from
        # a fresh reader, including explicit candidate-only/currentness limits.
        run_details_response = client.get(f"/api/v1/runs/{progress['core_run_id']}")
        assert run_details_response.status_code == 200, run_details_response.text
        run_details = RunDetailsResponse.model_validate_json(run_details_response.content)
        candidate_projection = run_details.run.candidate_simulation
        assert candidate_projection is not None
        assert candidate_projection.artifact_status == "resolved"
        assert candidate_projection.authority_purpose == "candidate_observation_only"
        assert candidate_projection.publication_authority is False
        assert candidate_projection.source_ref is not None
        assert (
            str(candidate_projection.source_ref.artifact_id)
            == progress["compiled_recursive_generation_cycle_ref"]
        )
        assert candidate_projection.n4_recursive_source_status == "resolved"
        assert candidate_projection.n4_recursive_source_currentness_status == ("not_established")
        served_observation = next(
            row
            for row in candidate_projection.n5_observations
            if row.candidate_id == input_record.original_candidate_id
        )
        assert served_observation.status == "joint_simulated"
        assert served_observation.lineage_status == "resolved"
        assert served_observation.lineage_limitation_code is None
        assert served_observation.currentness_status == "not_established"
        assert artifact_ref_identity_key(served_observation.n4_source_ref) == (
            artifact_ref_identity_key(input_record.n4_source_ref)
        )
        assert artifact_ref_identity_key(served_observation.context_job_ref) == (
            artifact_ref_identity_key(input_record.context_job_ref)
        )
        assert artifact_ref_identity_key(served_observation.n5_input_ref) == (
            artifact_ref_identity_key(port_input_ref)
        )
        assert artifact_ref_identity_key(served_observation.simulation_result_ref) == (
            artifact_ref_identity_key(observation.simulation_result_ref)
        )
        assert "simulation_only_k_sim_not_world_evidence" in (served_observation.authority_blockers)
        assert "simulation_effect_basis_not_established" in (served_observation.authority_blockers)

        assert input_record.authority_purpose == "candidate_scenario_n5_only"
        assert isinstance(input_record.n4_source_ref, ArtifactRef)
        assert isinstance(input_record.context_job_ref, ArtifactRef)
        assert isinstance(port_input_ref, ArtifactRef)
        assert input_record.n4_source_ref.manifest_profile_sha256 is not None
        assert len(candidate_leaf_controllers) == 1
        admitted_handoff = candidate_leaf_controllers[0]._candidate_simulation_handoff
        assert admitted_handoff is not None
        assert artifact_ref_identity_key(input_record.context_job_ref) == (
            artifact_ref_identity_key(admitted_handoff.context_job_ref)
        )
        if not declared_model_binding:
            _assert_legacy_configured_consumer_chain(
                fixture=compact_source,
                service=service,
                completed=completed,
                input_record=input_record,
                observation=observation,
                persisted_simulation=selected_cycle.simulation,
                input_ref=port_input_ref,
                cas_root=cas_root,
                original_context=runtime_api_context,
                scoped_read=read_private_artifact_in_job_scope,
            )
            assert leaf_run.value_port.status == "value_pending_n8"
            assert leaf_run.value_port.authority_blockers == ("candidate_scenario_n5_only",)
            assert leaf_run.promotion_port.status == "not_promoted"
            assert leaf_run.promotion_port.certified_candidate_ids == ()
            assert leaf_run.fronts.decision.candidate_ids == ()
            assert n8_owner_calls == n9_owner_calls == []
            return
        assert isinstance(input_record.model_declaration_ref, ArtifactRef)
        assert isinstance(input_record.ncm_ref, ArtifactRef)
        assert artifact_ref_identity_key(input_record.model_declaration_ref) == (
            artifact_ref_identity_key(admitted_handoff.model_declaration_ref)
        )
        assert artifact_ref_identity_key(input_record.ncm_ref) == (
            artifact_ref_identity_key(admitted_handoff.ncm_ref)
        )
        for selected_owner_ref in (
            context_job_selected_ref,
            input_record.model_declaration_ref,
            input_record.ncm_ref,
        ):
            owner_manifest = read_private_artifact_in_job_scope(
                lambda selected_owner_ref=selected_owner_ref: service._artifact_store.get_manifest(
                    selected_owner_ref
                ),
                job_id=completed.job_id,
                run_id=str(completed.run_id),
            )
            assert selected_owner_ref.manifest_profile_sha256 is not None
            assert selected_owner_ref.manifest_profile_sha256 == (
                artifact_manifest_profile_sha256(owner_manifest)
            )
        assert port_input_ref.manifest_profile_sha256 is not None
        assert str(input_record.ncm_ref.artifact_id) in (
            context_job.context.world_model_record.simulation_model_ref.ncm_refs
        )
        assert any(
            item.get("declaration_content_hash") == model_declaration.content_hash
            and item.get("status") == "candidate_only_not_empirically_grounded"
            for item in context_job.context.world_model_record.simulation_model_ref.assumptions
        )
        assert artifact_ref_identity_key(input_record.context_job_ref) == (
            artifact_ref_identity_key(context_job_selected_ref)
        )
        assert artifact_ref_identity_key(input_record.materialization.context_job_ref) == (
            artifact_ref_identity_key(context_job_selected_ref)
        )
        assert artifact_ref_identity_key(input_record.materialization.n4_source_ref) == (
            artifact_ref_identity_key(input_record.n4_source_ref)
        )

        # This source kind is distinct from full CGF generation custody: it
        # retains the selected profile/context joins and explicitly withholds
        # full K_ref authority from this candidate-only proposal.
        selected_source = read_private_artifact_in_job_scope(
            lambda: GenerationSourceRepository(
                service._artifact_store
            ).load_candidate_scenario_source_for_n5(
                input_record.n4_source_ref,
                expected_run_id=str(completed.run_id),
                expected_job_id=completed.job_id,
                expected_tenant_id=admitted_scope.tenant_id,
                expected_cell_id=admitted_scope.cell_id,
            ),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert type(selected_source) is N4CandidateScenarioSourceRecordV3
        assert selected_source.origin_source_ref is None
        selected_source_read = _generation_source_read_result(selected_source)
        assert selected_source_read is not None
        assert selected_source_read.provenance.selected_manifest_profile_sha256 == (
            input_record.n4_source_ref.manifest_profile_sha256
        )
        selected_source_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(input_record.n4_source_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert input_record.n4_source_ref.manifest_profile_sha256 == (
            artifact_manifest_profile_sha256(selected_source_manifest)
        )
        assert (
            input_ref_from_artifact_ref(
                selected_source.source_ref,
                role="n4_source_v2",
            )
            in selected_source_manifest.inputs
        )
        assert selected_source.candidate_occurrence_hash == (
            selected_source.candidate.atom.content_hash
        )
        assert selected_source.candidate.candidate_id == (
            "candidate_" + selected_source.semantic_identity_hash.removeprefix("sha256:")[:16]
        )
        selected_v2_source = selected_source.source_record
        selected_v1_source = selected_v2_source.source_record
        source_repository = GenerationSourceRepository(service._artifact_store)
        selected_v2_ref = selected_source.source_ref
        assert selected_v2_ref.manifest_profile_sha256 is not None
        selected_v2_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(selected_v2_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert selected_v2_ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(
            selected_v2_manifest
        )
        selected_v2_replay = read_private_artifact_in_job_scope(
            lambda: source_repository.load_candidate_scenario_source_v2(
                selected_v2_ref,
                expected_run_id=str(completed.run_id),
                expected_job_id=completed.job_id,
                expected_tenant_id=admitted_scope.tenant_id,
                expected_cell_id=admitted_scope.cell_id,
            ),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        selected_v2_read = _generation_source_read_result(selected_v2_replay)
        assert selected_v2_read is not None
        assert selected_v2_read.provenance.selected_manifest_profile_sha256 == (
            selected_v2_ref.manifest_profile_sha256
        )
        selected_v1_ref = read_private_artifact_in_job_scope(
            lambda: source_repository.persist_candidate_scenario_source_v1(
                source_record=selected_v1_source
            ),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert selected_v1_ref.manifest_profile_sha256 is not None
        selected_v1_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(selected_v1_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert selected_v1_ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(
            selected_v1_manifest
        )
        # The nested record belongs to a declared-model V2 source: its context
        # world was enriched after the immutable profile was selected. Persisting
        # valid V1-shaped bytes cannot make it a compatible historical V1 source.
        with pytest.raises(
            ValueError, match="n4_candidate_scenario_source_context_binding_mismatch"
        ):
            read_private_artifact_in_job_scope(
                lambda: source_repository.load_candidate_scenario_source_v1(
                    selected_v1_ref,
                    expected_run_id=str(completed.run_id),
                    expected_job_id=completed.job_id,
                    expected_tenant_id=admitted_scope.tenant_id,
                    expected_cell_id=admitted_scope.cell_id,
                ),
                job_id=completed.job_id,
                run_id=str(completed.run_id),
            )

        assert type(input_record) is CandidateSimulationN5InputV5
        v5_input_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(port_input_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert port_input_ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(
            v5_input_manifest
        )
        assert v5_input_manifest.artifact_schema is not None
        assert v5_input_manifest.artifact_schema.version == "5.0"
        v5_input_replay = read_private_artifact_in_job_scope(
            lambda: source_repository._load_candidate_simulation_input_v5(port_input_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        v5_input_read = _generation_source_read_result(v5_input_replay)
        assert v5_input_read is not None
        assert v5_input_read.provenance.selected_manifest_profile_sha256 == (
            port_input_ref.manifest_profile_sha256
        )
        assert v5_input_read.provenance.source_materialization == "reader_materialized"
        assert v5_input_read.provenance.producer_attestation_status == "not_established"

        v4_source_ref = selected_v1_ref
        v5_materialization = input_record.materialization
        v4_materialization_payload = {
            "profile_hash": v5_materialization.profile_hash,
            "problem_ref": v5_materialization.problem_ref,
            "context_hash": v5_materialization.context_hash,
            "context_job_ref": input_record.context_job_ref,
            "world_model_record_hash": v5_materialization.world_model_record_hash,
            "n4_source_ref": v4_source_ref,
            "candidate_id": v5_materialization.candidate_id,
            "original_candidate_hash": v5_materialization.original_candidate_hash,
            "original_atom_hash": v5_materialization.original_atom_hash,
            "operator_kind": v5_materialization.operator_kind,
            "parameter_id": v5_materialization.parameter_id,
            "value": v5_materialization.value,
            "target_world_slot": v5_materialization.target_world_slot,
            "unit_id": v5_materialization.unit_id,
            "derived_n5_atom": v5_materialization.derived_n5_atom,
        }
        v4_materialization_draft = CandidateScenarioMaterializationV3.model_construct(
            **v4_materialization_payload,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="json", exclude={"content_hash"})
        v4_materialization = CandidateScenarioMaterializationV3.model_validate(
            {
                **v4_materialization_payload,
                "content_hash": gy_content_hash(v4_materialization_draft),
            }
        )
        v4_input_payload = {
            "schema_version": "policyos.runtime.candidate_simulation.n5_input.v4",
            "authority_purpose": "candidate_scenario_n5_only",
            "source_role": "runtime-config:candidate-simulation",
            "profile": input_record.profile,
            "profile_config_ref": input_record.profile_config_ref,
            "n4_source_ref": v4_source_ref,
            "context_job_ref": input_record.context_job_ref,
            "job_id": input_record.job_id,
            "run_id": input_record.run_id,
            "tenant_id": input_record.tenant_id,
            "cell_id": input_record.cell_id,
            "original_candidate_id": input_record.original_candidate_id,
            "original_candidate_hash": input_record.original_candidate_hash,
            "original_n4_atom_hash": input_record.original_n4_atom_hash,
            "outcome_variable": input_record.outcome_variable,
            "materialization": v4_materialization,
            "n5": input_record.n5,
        }
        v4_input_draft = CandidateSimulationN5InputV4.model_construct(
            **v4_input_payload,
            content_hash="sha256:" + "0" * 64,
        ).model_dump(mode="json", exclude={"content_hash"})
        v4_input_record = CandidateSimulationN5InputV4.model_validate(
            {
                **v4_input_payload,
                "content_hash": gy_content_hash(v4_input_draft),
            }
        )
        v4_input_ref = read_private_artifact_in_job_scope(
            lambda: source_repository.persist_candidate_simulation_input_v4(
                input_record=v4_input_record
            ),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert v4_input_ref.manifest_profile_sha256 is not None
        v4_input_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(v4_input_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert v4_input_ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(
            v4_input_manifest
        )
        # The input loader also follows the real source owner; shape-valid
        # V4 bytes cannot erase the enriched-world/V1 profile disagreement.
        with pytest.raises(
            ValueError, match="n4_candidate_scenario_source_context_binding_mismatch"
        ):
            read_private_artifact_in_job_scope(
                lambda: source_repository._load_candidate_simulation_input_v4(v4_input_ref),
                job_id=completed.job_id,
                run_id=str(completed.run_id),
            )
        with pytest.raises(
            ValueError, match="n4_candidate_scenario_source_context_binding_mismatch"
        ):
            read_private_artifact_in_job_scope(
                lambda: source_repository.resolve_candidate_simulation_v4(
                    ref=v4_input_ref,
                    expected_run_id=str(completed.run_id),
                    expected_job_id=completed.job_id,
                    expected_tenant_id=admitted_scope.tenant_id,
                    expected_cell_id=admitted_scope.cell_id,
                ),
                job_id=completed.job_id,
                run_id=str(completed.run_id),
            )

        candidate_control_facets = {
            "authority_purpose": "candidate_scenario_n5_only",
            "n5_status": "not_run",
            "n8_status": "not_run",
            "n9_status": "not_admitted",
            "s8_status": "blocked",
        }
        for field_name, expected_value in candidate_control_facets.items():
            assert getattr(selected_v1_source, field_name) == expected_value
            assert getattr(selected_v2_source, field_name) == expected_value
            assert getattr(selected_source, field_name) == expected_value

        # Facade properties must leave both exact, already-persisted payloads unchanged.
        selected_v2_bytes = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_bytes(selected_source.source_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert selected_v2_bytes == canon.to_canonical_bytes(
            selected_v2_source,
            _SOURCE_CANON,
        )
        selected_v3_bytes = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_bytes(input_record.n4_source_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert selected_v3_bytes == canon.to_canonical_bytes(
            selected_source,
            _SOURCE_CANON,
        )

        assert selected_v2_source.model_declaration == model_declaration
        assert selected_v2_source.model_declaration_ref == input_record.model_declaration_ref
        assert selected_v2_source.ncm_ref == input_record.ncm_ref
        assert selected_v2_source.world_model_record_id == (
            context_job.context.world_model_record.world_model_record_id
        )
        ncm_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(input_record.ncm_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert len(ncm_manifest.inputs) == 1
        assert (
            ncm_manifest.inputs[0].role,
            str(ncm_manifest.inputs[0].artifact_id),
            ncm_manifest.inputs[0].manifest_profile_sha256,
        ) == (
            "candidate_model_declaration",
            str(input_record.model_declaration_ref.artifact_id),
            input_record.model_declaration_ref.manifest_profile_sha256,
        )
        wrong_closure_job_id = "candidate-ncm-wrong-closure-job"
        wrong_closure_run_id = "candidate-ncm-wrong-closure-run"
        ncm_body = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_bytes(input_record.ncm_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        wrong_closure_options = _candidate_simulation_write_options(
            kind="ir.ncm_spec",
            schema_name="ir.ncm_spec",
            schema_version="1.0",
            job_id=wrong_closure_job_id,
            run_id=wrong_closure_run_id,
            tenant_id=admitted_scope.tenant_id,
            cell_id=admitted_scope.cell_id,
            source_ref=model_declaration.profile_content_hash,
            input_refs=(
                input_ref_from_artifact_ref(
                    input_record.model_declaration_ref,
                    role="candidate_model_declaration",
                ),
            ),
        )
        wrong_closure_ncm_ref = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.put_bytes(
                ncm_body,
                wrong_closure_options,
            ),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        wrong_closure_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(wrong_closure_ncm_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert wrong_closure_ncm_ref.artifact_id == input_record.ncm_ref.artifact_id
        assert (
            read_private_artifact_in_job_scope(
                lambda: service._artifact_store.get_bytes(wrong_closure_ncm_ref),
                job_id=completed.job_id,
                run_id=str(completed.run_id),
            )
            == ncm_body
        )
        assert wrong_closure_manifest.tenant_context == ncm_manifest.tenant_context
        assert wrong_closure_manifest.inputs == ncm_manifest.inputs
        assert wrong_closure_manifest.same_input_closure.run_id == wrong_closure_run_id
        assert wrong_closure_manifest.same_input_closure.job_id == wrong_closure_job_id
        wrong_closure_source = GenerationSourceRepository(
            service._artifact_store
        ).create_candidate_scenario_source_v2(
            source_record=selected_v2_source.source_record,
            model_declaration=selected_v2_source.model_declaration,
            model_declaration_ref=selected_v2_source.model_declaration_ref,
            ncm_ref=wrong_closure_ncm_ref,
            world_model_record_id=selected_v2_source.world_model_record_id,
        )
        wrong_closure_source_ref = read_private_artifact_in_job_scope(
            lambda: GenerationSourceRepository(
                service._artifact_store
            ).persist_candidate_scenario_source_v2(source_record=wrong_closure_source),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        with pytest.raises(
            ValueError,
            match="n4_candidate_scenario_source_v2_ncm_owner_profile_mismatch",
        ):
            read_private_artifact_in_job_scope(
                lambda: GenerationSourceRepository(
                    service._artifact_store
                ).load_candidate_scenario_source_v2(
                    wrong_closure_source_ref,
                    expected_run_id=str(completed.run_id),
                    expected_job_id=completed.job_id,
                    expected_tenant_id=admitted_scope.tenant_id,
                    expected_cell_id=admitted_scope.cell_id,
                ),
                job_id=completed.job_id,
                run_id=str(completed.run_id),
            )
        n4_source = selected_v2_source.source_record
        assert type(n4_source) is N4CandidateScenarioSourceRecordV1
        assert n4_source.authority_purpose == "candidate_scenario_n5_only"
        assert n4_source.profile.content_hash == profile.content_hash
        assert artifact_ref_identity_key(n4_source.context_job_ref) == (
            artifact_ref_identity_key(context_job_selected_ref)
        )
        assert n4_source.context_hash == context_job.context.content_hash
        assert n4_source.world_model_record_hash == (
            context_job.context.world_model_record.content_hash
        )
        assert n4_source.k_ref_limitation_code == "full_credal_reference_not_consumed"
        assert n4_source.l2_confidence_vintage is None
        assert n4_source.l2_confidence_forwarded is False
        assert n4_source.credal_reference_payload is None
        assert n4_source.candidate is not None
        full_interventions = n4_source.proposal.trinity_bundle.policy_spec.interventions
        assert {intervention.kind for intervention in full_interventions} == {
            "procurement_shock_intensity",
            "tax_relief_rate",
            "credit_guarantee",
        }
        selected_interventions = tuple(
            intervention
            for intervention in full_interventions
            if intervention.intervention_id == n4_source.candidate.intervention_id
        )
        assert len(selected_interventions) == 1
        selected_intervention = selected_interventions[0]
        assert selected_intervention.kind == profile.rule.operator_kind
        assert selected_intervention.params == {profile.rule.parameter_id: 1}
        selected_policy_spec = n4_source.proposal.trinity_bundle.policy_spec.model_copy(
            update={"interventions": [selected_intervention]}
        )
        selected_policy_spec_ref = gy_content_hash(selected_policy_spec.model_dump(mode="json"))
        full_bundle_ref = gy_content_hash(n4_source.proposal.trinity_bundle.model_dump(mode="json"))
        proposal_ref = gy_content_hash(n4_source.proposal.model_dump(mode="json"))
        assert n4_source.candidate.atom.policy_spec_ref == selected_policy_spec_ref
        assert n4_source.candidate.atom.intervention_id == selected_intervention.intervention_id
        assert n4_source.candidate.atom.direct_effect_bundle.params == (
            selected_intervention.params
        )
        assert n4_source.candidate.atom.target_world_slots == (profile.rule.target_world_slot,)
        assert full_bundle_ref in n4_source.candidate.atom.provenance_refs
        assert proposal_ref in n4_source.candidate.atom.provenance_refs
        assert input_record.original_n4_atom_hash == n4_source.candidate.atom.content_hash
        assert input_record.materialization.operator_kind == selected_intervention.kind
        assert input_record.materialization.parameter_id == profile.rule.parameter_id
        assert input_record.materialization.value == 1
        assert input_record.materialization.target_world_slot == profile.rule.target_world_slot
        assert input_record.materialization.unit_id == profile.rule.unit_id

        assert type(observation).__name__ == "SimulationPortObservation"
        assert observation.status == "joint_simulated"
        assert observation.uncertainty_kind == "K_sim"
        assert observation.k_world_ref_before == observation.k_world_ref_after
        assert observation.k_world_ref_before == context_job.context.world_model_record.content_hash
        assert observation.simulation_result_ref is not None
        assert isinstance(observation.simulation_result_ref, ArtifactRef)
        result_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(observation.simulation_result_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert observation.simulation_result_ref.manifest_profile_sha256 is not None
        assert observation.simulation_result_ref.manifest_profile_sha256 == (
            artifact_manifest_profile_sha256(result_manifest)
        )
        n5_result = read_private_artifact_in_job_scope(
            lambda: load_joint_simulation_result(
                observation.simulation_result_ref,
                store=service._artifact_store,
                expected_world_model_record_content_hash=context_job.context.world_model_record.content_hash,
                expected_selected_outcomes=(outcome_variable,),
            ),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert n5_result.uncertainty_kind == "K_sim"
        assert n5_result.diagnostics["effect_basis_status"] == "not_established"
        assert n5_result.diagnostics["effect_basis"] == ("outcome_minus_request_baseline_state")
        assert n5_result.diagnostics["comparator_refs_status"] == "not_established"
        assert (
            "simulation_effect_basis_not_established"
            in (n5_result.promotion_ready_value_packet["authority_blockers"])
        )
        assert n5_result.world_credal_state_before == n5_result.world_credal_state_after
        effects = [
            point.effect[outcome_variable]
            for trajectory in n5_result.trajectories
            for point in trajectory.points
            if outcome_variable in point.effect
        ]
        profile_target_baseline = profile.n5.baseline_state[model_declaration.target_world_slot]
        assert profile_target_baseline == model_declaration.target_baseline
        assert (
            profile.n5.baseline_state[model_declaration.outcome_variable]
            == model_declaration.outcome_baseline
        )
        expected_effect = model_declaration.outcome_per_target_unit * (
            input_record.materialization.value - profile_target_baseline
        )
        assert expected_effect == pytest.approx(0.5, abs=1e-12)
        assert len(effects) == profile.n5.replications
        assert effects == pytest.approx(
            [expected_effect] * profile.n5.replications,
            abs=0.02,
        )

        assert leaf_run.terminal_status == "completed"
        assert leaf_run.blocked_reason is None
        assert leaf_run.value_port.status == "value_pending_n8"
        assert leaf_run.value_port.authority_blockers == ("candidate_scenario_n5_only",)
        assert leaf_run.promotion_port.status == "not_promoted"
        assert leaf_run.deployment_identity_status == "not_established"
        assert leaf_run.deployment_identity is None
        assert leaf_run.promotion_port.reason == (
            "generation_cycle_n6_census_not_established:loaded_deployment_identity_not_established"
        )
        assert leaf_run.promotion_port.certified_candidate_ids == ()
        assert leaf_run.fronts.decision.candidate_ids == ()
        assert all(not summary.certified_by_n9 for summary in leaf_run.candidate_summaries)
        assert all(summary.front != "decision" for summary in leaf_run.candidate_summaries)
        assert len(candidate_leaf_controllers) == 1
        actual_leaf_controller = candidate_leaf_controllers[0]
        assert type(actual_leaf_controller._value_port) in {
            FoundryValuePort,
            _DefaultSimulationBoundFoundryValuePort,
        }
        assert type(actual_leaf_controller._promotion_port) is CanonicalN9PromotionPort
        assert n8_owner_calls == []
        assert n9_owner_calls == []

        # A content-valid atom that names neither the exact selected projection
        # nor the complete historical source PolicySpec must stop at N5. The
        # N4 source and candidate-only status markers remain persisted.
        original_candidate_builder = (
            design_generation_module.build_candidate_scenario_proposal_candidate
        )
        foreign_policy_spec_ref = "sha256:" + "f" * 64

        def issue_candidate_with_foreign_policy_ref(*args, **kwargs):
            candidate = original_candidate_builder(*args, **kwargs)
            if candidate is None:
                return None
            foreign_atom_draft = candidate.atom.model_copy(
                update={"policy_spec_ref": foreign_policy_spec_ref}
            )
            foreign_atom_hash = intervention_atom_content_hash(foreign_atom_draft)
            foreign_atom_payload = foreign_atom_draft.model_dump(mode="python")
            foreign_atom_payload.update(
                {
                    "atom_id": f"atom_{foreign_atom_hash.removeprefix('sha256:')[:16]}",
                    "content_hash": foreign_atom_hash,
                }
            )
            foreign_atom = InterventionAtomBinding.model_validate(foreign_atom_payload)
            return candidate.model_copy(update={"atom": foreign_atom})

        monkeypatch.setattr(
            design_generation_module,
            "build_candidate_scenario_proposal_candidate",
            issue_candidate_with_foreign_policy_ref,
        )
        n5_calls_before_foreign_ref = len(n5_calls)
        foreign_ref_response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-7920db2261c44c8dbecc2c81b7f69dcc"},
            json={
                "request": raw_request,
                "llm_model": model_id,
                "context": {
                    "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                        mode="json"
                    )
                },
            },
        )
        assert foreign_ref_response.status_code == 200, foreign_ref_response.text
        foreign_ref_job_id = foreign_ref_response.json()["job_id"]
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=foreign_ref_job_id,
            )
            == foreign_ref_job_id
        )
        foreign_ref_job = service._control_store.get_job(foreign_ref_job_id)
        assert foreign_ref_job is not None and foreign_ref_job.state == "completed"
        assert len(n5_calls) == n5_calls_before_foreign_ref
        assert n8_owner_calls == []
        assert n9_owner_calls == []
        foreign_ref_compiled_ref = foreign_ref_job.progress.get(
            "compiled_recursive_generation_cycle_ref"
        )
        assert foreign_ref_compiled_ref is not None
        foreign_ref_compiled_selected_ref = ArtifactRef.model_validate(
            foreign_ref_job.progress["compiled_recursive_generation_cycle_artifact_ref"]
        )
        assert str(foreign_ref_compiled_selected_ref.artifact_id) == foreign_ref_compiled_ref
        foreign_ref_compiled_payload = read_private_artifact_in_job_scope(
            lambda: read_core_json_artifact(
                service._artifact_store, foreign_ref_compiled_selected_ref
            ).value,
            job_id=foreign_ref_job.job_id,
            run_id=str(foreign_ref_job.run_id),
        )
        foreign_ref_compiled_record = CompiledRecursiveGenerationCycleRun.model_validate(
            foreign_ref_compiled_payload
        )
        foreign_ref_cycles = tuple(
            cycle
            for node in foreign_ref_compiled_record.recursive_run.leaf_nodes
            if node.cycle_run is not None
            for cycle in node.cycle_run.cycles
        )
        foreign_ref_cycle = next(
            cycle
            for cycle in foreign_ref_cycles
            if cycle.simulation.diagnostics.get("candidate_simulation_n4_source_selected_ref")
            is not None
        )
        assert foreign_ref_cycle.simulation.status == "simulation_blocked"
        foreign_ref_source_ref = ArtifactRef.model_validate(
            foreign_ref_cycle.simulation.diagnostics["candidate_simulation_n4_source_selected_ref"]
        )
        foreign_ref_locator = N4CandidateScenarioSourceLocator(artifact_ref=foreign_ref_source_ref)
        foreign_ref_event = service._control_store.get_job_created_event_payload(
            foreign_ref_job.job_id
        )
        foreign_ref_scope = _control_job_execution_scope_from_event(foreign_ref_event)
        foreign_ref_source = read_private_artifact_in_job_scope(
            lambda: GenerationSourceRepository(
                service._artifact_store
            ).load_candidate_proposal_projection_for_served_job(
                foreign_ref_locator,
                job_id=foreign_ref_job.job_id,
                run_id=str(foreign_ref_job.run_id),
                tenant_id=foreign_ref_scope.tenant_id,
                cell_id=foreign_ref_scope.cell_id,
                raw_request=raw_request,
                expected_design_problem=compiled_problems[1],
            ),
            job_id=foreign_ref_job.job_id,
            run_id=str(foreign_ref_job.run_id),
        )
        assert type(foreign_ref_source) is N4CandidateScenarioSourceRecordV3
        foreign_ref_source = foreign_ref_source.source_record.source_record
        assert foreign_ref_source.candidate is not None
        assert foreign_ref_source.candidate.atom.policy_spec_ref == foreign_policy_spec_ref
        assert foreign_ref_source.authority_purpose == "candidate_scenario_n5_only"
        assert foreign_ref_source.n5_status == foreign_ref_source.n8_status == "not_run"
        assert foreign_ref_source.n9_status == "not_admitted"
        assert foreign_ref_source.s8_status == "blocked"
        monkeypatch.setattr(
            design_generation_module,
            "build_candidate_scenario_proposal_candidate",
            original_candidate_builder,
        )

        currentness_guard = actual_leaf_controller._candidate_simulation_currentness_resolver
        assert callable(currentness_guard)
        # The context remains persisted, but cannot authorize N5 after the
        # served worker lease has ended.
        assert currentness_guard() is False

        def refs_named(payload: object, key: str) -> list[str]:
            found: list[str] = []
            if isinstance(payload, dict):
                for name, value in payload.items():
                    if name == key and isinstance(value, str):
                        found.append(value)
                    else:
                        found.extend(refs_named(value, key))
            elif isinstance(payload, list):
                for value in payload:
                    found.extend(refs_named(value, key))
            return found

        purpose_markers = refs_named(compiled_payload, "candidate_simulation_purpose")
        assert purpose_markers
        assert set(purpose_markers) == {"candidate_scenario_n5_only"}

        def typed_refs_named(payload: object, key: str) -> list[dict[str, object]]:
            found: list[dict[str, object]] = []
            if isinstance(payload, dict):
                for name, value in payload.items():
                    if name == key and isinstance(value, dict):
                        found.append(value)
                    else:
                        found.extend(typed_refs_named(value, key))
            elif isinstance(payload, list):
                for value in payload:
                    found.extend(typed_refs_named(value, key))
            return found

        source_repository = GenerationSourceRepository(service._artifact_store)
        input_refs = typed_refs_named(
            compiled_payload, "candidate_simulation_n5_input_selected_ref"
        )
        input_ref = None
        for reference_payload in input_refs:
            selected_ref = ArtifactRef.model_validate(reference_payload)
            selected_input = read_private_artifact_in_job_scope(
                lambda selected_ref=selected_ref: source_repository.resolve_candidate_simulation_v5(
                    ref=selected_ref,
                    expected_run_id=str(completed.run_id),
                    expected_job_id=completed.job_id,
                    expected_tenant_id=admitted_scope.tenant_id,
                    expected_cell_id=admitted_scope.cell_id,
                ),
                job_id=completed.job_id,
                run_id=str(completed.run_id),
            )
            if (
                type(selected_input).__name__ == "CandidateSimulationN5InputV5"
                and selected_input.original_candidate_id == input_record.original_candidate_id
            ):
                input_ref = selected_ref
                break
        assert input_ref is not None
        assert input_ref.manifest_profile_sha256 == port_input_ref.manifest_profile_sha256
        assert input_ref.manifest_profile_sha256 == artifact_manifest_profile_sha256(
            v5_input_manifest
        )
        assert artifact_ref_identity_key(port_input_ref) == artifact_ref_identity_key(input_ref)
        assert str(input_ref.artifact_id) in refs_named(
            compiled_payload, "candidate_simulation_n5_input_ref"
        )

        execution_refs = typed_refs_named(
            compiled_payload, "candidate_simulation_execution_selected_ref"
        )
        assert execution_refs
        execution_ref = None
        execution = None
        for reference_payload in execution_refs:
            selected_ref = ArtifactRef.model_validate(reference_payload)
            selected_execution = read_private_artifact_in_job_scope(
                lambda selected_ref=selected_ref: source_repository.resolve_candidate_simulation_v5(
                    ref=selected_ref,
                    expected_run_id=str(completed.run_id),
                    expected_job_id=completed.job_id,
                    expected_tenant_id=admitted_scope.tenant_id,
                    expected_cell_id=admitted_scope.cell_id,
                ),
                job_id=completed.job_id,
                run_id=str(completed.run_id),
            )
            if selected_execution.original_candidate_id == input_record.original_candidate_id:
                execution_ref = selected_ref
                execution = selected_execution
                break
        assert execution_ref is not None
        assert execution is not None
        execution_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(execution_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        execution_read = _generation_source_read_result(execution)
        assert execution_read is not None
        assert execution_ref.manifest_profile_sha256 is not None
        assert (
            execution_ref.manifest_profile_sha256
            == (execution_read.provenance.selected_manifest_profile_sha256)
            == artifact_manifest_profile_sha256(execution_manifest)
        )
        assert str(execution_ref.artifact_id) in refs_named(
            compiled_payload, "candidate_simulation_execution_ref"
        )
        assert type(execution).__name__ == "CandidateSimulationExecutionV5"
        assert execution.authority_purpose == "candidate_scenario_n5_only"
        assert execution.problem_ref == context_job.design_problem_ref
        assert artifact_ref_identity_key(execution.context_job_ref) == (
            artifact_ref_identity_key(context_job_selected_ref)
        )
        assert artifact_ref_identity_key(execution.n5_input_ref) == (
            artifact_ref_identity_key(input_ref)
        )
        assert artifact_ref_identity_key(execution.n4_source_ref) == (
            artifact_ref_identity_key(input_record.n4_source_ref)
        )
        assert artifact_ref_identity_key(execution.n5_result_ref) == (
            artifact_ref_identity_key(observation.simulation_result_ref)
        )
        input_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(input_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert {
            (item.role, str(item.artifact_id), item.manifest_profile_sha256)
            for item in input_manifest.inputs
        } == {
            (
                "n4_source",
                str(input_record.n4_source_ref.artifact_id),
                input_record.n4_source_ref.manifest_profile_sha256,
            ),
            (
                "cycle_substrate_context_job",
                str(context_job_selected_ref.artifact_id),
                context_job_selected_ref.manifest_profile_sha256,
            ),
            (
                "candidate_model_declaration",
                str(input_record.model_declaration_ref.artifact_id),
                input_record.model_declaration_ref.manifest_profile_sha256,
            ),
            (
                "candidate_ncm_spec",
                str(input_record.ncm_ref.artifact_id),
                input_record.ncm_ref.manifest_profile_sha256,
            ),
        }
        execution_manifest = read_private_artifact_in_job_scope(
            lambda: service._artifact_store.get_manifest(execution_ref),
            job_id=completed.job_id,
            run_id=str(completed.run_id),
        )
        assert {
            (item.role, str(item.artifact_id), item.manifest_profile_sha256)
            for item in execution_manifest.inputs
        } == {
            ("n5_input", str(input_ref.artifact_id), input_ref.manifest_profile_sha256),
            (
                "n4_source",
                str(input_record.n4_source_ref.artifact_id),
                input_record.n4_source_ref.manifest_profile_sha256,
            ),
            (
                "cycle_substrate_context_job",
                str(context_job_selected_ref.artifact_id),
                context_job_selected_ref.manifest_profile_sha256,
            ),
            (
                "candidate_model_declaration",
                str(input_record.model_declaration_ref.artifact_id),
                input_record.model_declaration_ref.manifest_profile_sha256,
            ),
            (
                "candidate_ncm_spec",
                str(input_record.ncm_ref.artifact_id),
                input_record.ncm_ref.manifest_profile_sha256,
            ),
            (
                "n5_result",
                str(observation.simulation_result_ref.artifact_id),
                observation.simulation_result_ref.manifest_profile_sha256,
            ),
        }
        assert execution.profile_config_ref.endswith(profile.content_hash)
        assert execution.k_world_ref_before == execution.k_world_ref_after

        # Removal probe: keep the configured profile and N4 markers fixed while
        # changing retained time semantics. N5 must not run; ordinary N4 stays usable.
        calls_before_drift = len(n5_calls)
        alter_next_compilation[0] = True
        second_response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-1f6518cf64aa4a638ec27651477a6322"},
            json={
                "request": raw_request,
                "llm_model": model_id,
                "context": {
                    "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                        mode="json"
                    )
                },
            },
        )
        assert second_response.status_code == 200, second_response.text
        second_job_id = second_response.json()["job_id"]
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=second_job_id,
            )
            == second_job_id
        )
        second_job = service._control_store.get_job(second_job_id)
        assert second_job is not None and second_job.state == "completed"
        assert len(compiled_problems) == 3
        assert cycle_job_profile_selection_ref(compiled_problems[2]) != (
            profile.profile_selection_ref
        )
        assert second_job.progress["stage"] == "n4_proposal_only"
        assert second_job.progress["candidate_proposal_ref"]
        assert "cycle_substrate_context_job_ref" not in second_job.progress
        assert len(n5_calls) == calls_before_drift

        locator = N4CandidateProposalLocator.model_validate(
            second_job.progress["candidate_proposal_ref"]
        )
        second_event = service._control_store.get_job_created_event_payload(second_job.job_id)
        second_scope = _control_job_execution_scope_from_event(second_event)
        second_outbox = service._control_store.get_job_created_outbox_event(second_job.job_id)
        assert second_outbox is not None
        assert _control_job_execution_scope_from_event(second_outbox.payload) == second_scope
        assert second_scope.status == "established"
        assert second_scope.tenant_id and second_scope.cell_id
        proposal = read_private_artifact_in_job_scope(
            lambda: GenerationSourceRepository(
                service._artifact_store
            ).load_candidate_proposal_for_served_job(
                locator,
                job_id=second_job.job_id,
                run_id=str(second_job.run_id),
                tenant_id=second_scope.tenant_id,
                cell_id=second_scope.cell_id,
                raw_request=raw_request,
            ),
            job_id=second_job.job_id,
            run_id=str(second_job.run_id),
        )
        assert type(proposal) is N4CandidateProposalRecordV3
        assert proposal.problem == compiled_problems[2]
        assert proposal.proposal.status == "candidate_limited"
        assert proposal.n5_status == proposal.n8_status == "not_run"
        assert proposal.n9_status == proposal.s8_status == "not_run"

        # A selected profile whose exact set_to rule does not match the real N4
        # proposal must expose that original limited proposal and stop before
        # grammar fallback or downstream candidate processing.
        alter_next_compilation[0] = False
        controlled_recording = _controlled_procurement_recording(
            recording,
            outcome_variable=model_declaration.outcome_variable,
            intensity=2,
        )
        controlled_candidate_gateway.set_fixture(
            controlled_recording,
            problem=_current_compiler_problem(controlled_recording),
        )
        controlled_candidate_gateway.configure_compiler_reply(stable_root_compiler_reply)
        calls_before_nonmatch = len(n5_calls)
        third_response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-4208fbae2cc546cdafe82eed49725d7f"},
            json={
                "request": raw_request,
                "llm_model": model_id,
                "context": {
                    "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                        mode="json"
                    )
                },
            },
        )
        assert third_response.status_code == 200, third_response.text
        third_job_id = third_response.json()["job_id"]
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=third_job_id,
            )
            == third_job_id
        )
        third_job = service._control_store.get_job(third_job_id)
        assert third_job is not None and third_job.state == "completed"
        assert len(compiled_problems) == 4
        assert cycle_job_profile_selection_ref(compiled_problems[3]) == (
            profile.profile_selection_ref
        )
        assert third_job.progress["stage"] == "n4_proposal_only"
        assert third_job.progress["status"] == "candidate_limited"
        assert (
            third_job.progress["candidate_proposal_limitation_code"]
            == "candidate_scenario_profile_action_not_matched"
        )
        assert third_job.progress["candidate_proposal_ref"]
        assert third_job.progress["n5_status"] == "not_run"
        assert third_job.progress["n8_status"] == "not_run"
        assert third_job.progress["n9_status"] == "not_admitted"
        assert third_job.progress["s8_status"] == "blocked"
        scenario_read = third_job.progress["generation_source_read_provenance"]
        selected_scenario_ref = third_job.progress["candidate_proposal_ref"]["artifact_ref"]
        assert scenario_read["canon_read_status"] == "declared_bytes_conformant"
        assert scenario_read["source_materialization"] == "reader_materialized"
        assert scenario_read["producer_attestation_status"] == "not_established"
        assert scenario_read["selected_artifact_id"] == selected_scenario_ref["artifact_id"]
        assert scenario_read["selected_manifest_profile_sha256"] == selected_scenario_ref.get(
            "manifest_profile_sha256"
        )
        assert scenario_read["read_trace"]
        assert (
            scenario_read["read_trace"][-1]["canon_read_status"]
            == (scenario_read["canon_read_status"])
        )
        assert (
            scenario_read["read_trace"][-1]["selected_artifact_id"]
            == (selected_scenario_ref["artifact_id"])
        )
        terminal_events = service._control_store.list_diagnostic_events(job_id=third_job.job_id)
        completed_event = None
        completed_payload = None
        for item in terminal_events:
            if item.event.phase != "job_execution" or item.event.state_after != "completed":
                continue
            payload = read_private_artifact_in_job_scope(
                lambda item=item: service._diagnostic_event_log.load_payload(item),
                job_id=third_job.job_id,
                run_id=str(third_job.run_id),
            )
            if (
                payload is not None
                and payload.get("candidate_proposal_ref")
                == (third_job.progress["candidate_proposal_ref"])
            ):
                completed_event = item
                completed_payload = payload
                break
        assert completed_event is not None
        assert completed_payload is not None
        assert completed_payload["generation_source_read_provenance"] == scenario_read
        assert len(n5_calls) == calls_before_nonmatch
        assert n8_owner_calls == []
        assert n9_owner_calls == []

        scenario_locator = N4CandidateScenarioSourceLocator.model_validate(
            third_job.progress["candidate_proposal_ref"]
        )
        third_event = service._control_store.get_job_created_event_payload(third_job.job_id)
        third_scope = _control_job_execution_scope_from_event(third_event)
        third_outbox = service._control_store.get_job_created_outbox_event(third_job.job_id)
        assert third_outbox is not None
        assert _control_job_execution_scope_from_event(third_outbox.payload) == third_scope
        assert third_scope.status == "established"
        assert third_scope.tenant_id and third_scope.cell_id
        scenario_source = read_private_artifact_in_job_scope(
            lambda: GenerationSourceRepository(
                service._artifact_store
            ).load_candidate_proposal_projection_for_served_job(
                scenario_locator,
                job_id=third_job.job_id,
                run_id=str(third_job.run_id),
                tenant_id=third_scope.tenant_id,
                cell_id=third_scope.cell_id,
                raw_request=raw_request,
                expected_design_problem=compiled_problems[3],
            ),
            job_id=third_job.job_id,
            run_id=str(third_job.run_id),
        )
        assert type(scenario_source) is N4CandidateScenarioSourceRecordV2
        scenario_source = scenario_source.source_record
        assert scenario_source.status == "candidate_limited"
        assert scenario_source.candidate is None
        assert (
            scenario_source.candidate_limitation_code
            == "candidate_scenario_profile_action_not_matched"
        )
        assert scenario_source.proposal.trinity_bundle.policy_spec.interventions
        assert any(
            intervention.kind == "procurement_shock_intensity"
            and intervention.params["intensity"] == 2
            for intervention in scenario_source.proposal.trinity_bundle.policy_spec.interventions
        )
        assert any(
            intervention.kind == "credit_guarantee"
            for intervention in scenario_source.proposal.trinity_bundle.policy_spec.interventions
        )
        assert scenario_source.n5_status == "not_run"
        assert scenario_source.n8_status == "not_run"
        assert scenario_source.n9_status == "not_admitted"
        assert scenario_source.s8_status == "blocked"

        # If the typed source owner cannot persist, keep the original N4 work
        # as a declared limitation; no generated grammar or downstream owner
        # may fill the missing handoff.
        original_persist_candidate_scenario = (
            GenerationSourceRepository.persist_candidate_scenario_source_v3
        )

        def refuse_scenario_source_persistence(_repository, *, source_record):
            del source_record
            raise OSError

        monkeypatch.setattr(
            GenerationSourceRepository,
            "persist_candidate_scenario_source_v3",
            refuse_scenario_source_persistence,
        )
        controlled_recording = _controlled_procurement_recording(
            recording,
            outcome_variable=model_declaration.outcome_variable,
        )
        controlled_candidate_gateway.set_fixture(
            controlled_recording,
            problem=_current_compiler_problem(controlled_recording),
        )
        controlled_candidate_gateway.configure_compiler_reply(stable_root_compiler_reply)
        calls_before_persistence_refusal = len(n5_calls)
        fourth_response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-a543aeab5e6f4419b7dc6de0c0789cfd"},
            json={
                "request": raw_request,
                "llm_model": model_id,
                "context": {
                    "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                        mode="json"
                    )
                },
            },
        )
        assert fourth_response.status_code == 200, fourth_response.text
        fourth_job_id = fourth_response.json()["job_id"]
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=fourth_job_id,
            )
            == fourth_job_id
        )
        fourth_job = service._control_store.get_job(fourth_job_id)
        assert fourth_job is not None and fourth_job.state == "completed"
        assert len(compiled_problems) == 5
        assert fourth_job.progress["stage"] == "n4_proposal_only"
        assert fourth_job.progress["status"] == "not_established"
        assert fourth_job.progress["candidate_proposal_ref"] is None
        assert fourth_job.progress["proposal_persistence_status"] == "not_established"
        assert (
            fourth_job.progress["candidate_proposal_limitation_code"]
            == "candidate_scenario_source_persistence_not_established"
        )
        assert fourth_job.progress["n5_status"] == "not_run"
        assert fourth_job.progress["n8_status"] == "not_run"
        assert fourth_job.progress["n9_status"] == "not_admitted"
        assert fourth_job.progress["s8_status"] == "blocked"
        assert len(n5_calls) == calls_before_persistence_refusal
        assert n8_owner_calls == []
        assert n9_owner_calls == []
        monkeypatch.setattr(
            GenerationSourceRepository,
            "persist_candidate_scenario_source_v3",
            original_persist_candidate_scenario,
        )

        # An explicit zero-dollar request is a real N6 budget limit, not a
        # missing value that may fall through to the HTTP owner's default.
        calls_before_zero_budget = len(n5_calls)
        controllers_before_zero_budget = len(candidate_leaf_controllers)
        compiled_problems_before_zero_budget = len(compiled_problems)
        zero_budget_response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-474b45079dcc466497ce422066b2aa87"},
            json={
                "request": raw_request,
                "llm_model": model_id,
                "run_budget_usd": 0.0,
                "context": {
                    "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                        mode="json"
                    )
                },
            },
        )
        assert zero_budget_response.status_code == 200, zero_budget_response.text
        zero_budget_job_id = zero_budget_response.json()["job_id"]
        assert (
            dispatch_one_control_job(
                store=service._control_store,
                handler=service._process_control_job,
                expected_job_id=zero_budget_job_id,
            )
            == zero_budget_job_id
        )

        zero_budget_job = service._control_store.get_job(zero_budget_job_id)
        assert zero_budget_job is not None and zero_budget_job.state == "completed"
        assert zero_budget_job.progress["status"] == "simulation_only"
        assert zero_budget_job.progress["s8_status"] == "not_run"
        assert zero_budget_job.progress["publication_status"] == "not_run"
        assert len(n5_calls) == calls_before_zero_budget
        assert len(compiled_problems) == compiled_problems_before_zero_budget + 1

        # Prove this is the configured profile path with the worker's exact
        # persisted context/job handoff, rather than an ordinary no-profile
        # simulation-only request that happened not to call N5.
        zero_budget_controllers = tuple(
            controller
            for controller in candidate_leaf_controllers[controllers_before_zero_budget:]
            if controller._candidate_simulation_handoff.job_id == zero_budget_job.job_id
        )
        assert len(zero_budget_controllers) == 1
        zero_budget_controller = zero_budget_controllers[0]
        zero_budget_handoff = zero_budget_controller._candidate_simulation_handoff
        assert zero_budget_handoff is not None
        zero_budget_context_job_selected_ref = ArtifactRef.model_validate(
            zero_budget_job.progress["cycle_substrate_context_job_selected_ref"]
        )
        assert artifact_ref_identity_key(zero_budget_handoff.context_job_ref) == (
            artifact_ref_identity_key(zero_budget_context_job_selected_ref)
        )

        zero_budget_event = service._control_store.get_job_created_event_payload(
            zero_budget_job.job_id
        )
        zero_budget_scope = _control_job_execution_scope_from_event(zero_budget_event)
        assert (
            zero_budget_handoff.profile,
            zero_budget_handoff.profile_config_ref,
            zero_budget_handoff.model_declaration,
            zero_budget_handoff.model_declaration_ref,
            zero_budget_handoff.ncm_ref,
            zero_budget_handoff.job_id,
            zero_budget_handoff.run_id,
            zero_budget_handoff.tenant_id,
            zero_budget_handoff.cell_id,
        ) == (
            profile,
            candidate_simulation_profile_ref(profile),
            model_declaration,
            zero_budget_handoff.model_declaration_ref,
            zero_budget_handoff.ncm_ref,
            zero_budget_job.job_id,
            str(zero_budget_job.run_id),
            zero_budget_scope.tenant_id,
            zero_budget_scope.cell_id,
        )
        zero_budget_source_refs = tuple(
            zero_budget_controller._candidate_scenario_source_refs.values()
        )
        assert len(zero_budget_source_refs) == 1
        zero_budget_source = read_private_artifact_in_job_scope(
            lambda: GenerationSourceRepository(
                service._artifact_store
            ).load_candidate_scenario_source_for_n5(
                zero_budget_source_refs[0],
                expected_run_id=str(zero_budget_job.run_id),
                expected_job_id=zero_budget_job.job_id,
                expected_tenant_id=zero_budget_scope.tenant_id,
                expected_cell_id=zero_budget_scope.cell_id,
            ),
            job_id=zero_budget_job.job_id,
            run_id=str(zero_budget_job.run_id),
        )
        assert type(zero_budget_source) is N4CandidateScenarioSourceRecordV3
        zero_budget_v2 = zero_budget_source.source_record
        zero_budget_v1 = zero_budget_v2.source_record
        assert zero_budget_v2.model_declaration == model_declaration
        assert zero_budget_v2.model_declaration_ref == (zero_budget_handoff.model_declaration_ref)
        assert zero_budget_v2.ncm_ref == zero_budget_handoff.ncm_ref
        assert zero_budget_source.status == "candidate_unverified"
        assert zero_budget_v1.candidate is not None
        assert (
            zero_budget_v1.profile,
            zero_budget_v1.profile_config_ref,
            zero_budget_v1.problem,
            zero_budget_v1.profile.profile_selection_ref,
            zero_budget_v1.context_hash,
            zero_budget_v1.job_id,
            zero_budget_v1.run_id,
            zero_budget_v1.tenant_id,
            zero_budget_v1.cell_id,
            artifact_ref_identity_key(zero_budget_v1.context_job_ref),
        ) == (
            profile,
            zero_budget_handoff.profile_config_ref,
            compiled_problems[-1],
            cycle_job_profile_selection_ref(compiled_problems[-1]),
            zero_budget_handoff.context.content_hash,
            zero_budget_handoff.job_id,
            zero_budget_handoff.run_id,
            zero_budget_scope.tenant_id,
            zero_budget_scope.cell_id,
            artifact_ref_identity_key(zero_budget_context_job_selected_ref),
        )

        zero_budget_compiled_selected_ref = ArtifactRef.model_validate(
            zero_budget_job.progress["compiled_recursive_generation_cycle_artifact_ref"]
        )
        assert (
            str(zero_budget_compiled_selected_ref.artifact_id)
            == zero_budget_job.progress["compiled_recursive_generation_cycle_ref"]
        )
        zero_budget_compiled_payload = read_private_artifact_in_job_scope(
            lambda: read_core_json_artifact(
                service._artifact_store, zero_budget_compiled_selected_ref
            ).value,
            job_id=zero_budget_job.job_id,
            run_id=str(zero_budget_job.run_id),
        )
        zero_budget_compiled_record = CompiledRecursiveGenerationCycleRun.model_validate(
            zero_budget_compiled_payload
        )
        zero_budget_leaf_nodes = zero_budget_compiled_record.recursive_run.leaf_nodes
        assert len(zero_budget_leaf_nodes) == 1
        zero_budget_leaf = zero_budget_leaf_nodes[0].cycle_run
        assert zero_budget_leaf is not None
        zero_budget_cycle = zero_budget_leaf.cycles[-1]
        assert zero_budget_cycle.simulation.status == "simulation_blocked"
        assert zero_budget_cycle.simulation.diagnostics == {
            "port": "N6",
            "reason": "budget_exhausted_for_next_level",
            "scheduler_action": "defer",
            "scheduler_priority": 0.0,
            "candidate_simulation_n4_source_ref": str(zero_budget_source_refs[0].artifact_id),
            "candidate_simulation_n4_source_selected_ref": zero_budget_source_refs[0].model_dump(
                mode="json"
            ),
        }
        assert zero_budget_cycle.value_port.status == "value_blocked"
        assert zero_budget_cycle.value_port.authority_blockers == (
            "budget_exhausted_for_next_level",
        )
        assert zero_budget_cycle.voi_decision.scheduler_action == "defer"
        assert zero_budget_cycle.voi_decision.scheduler_reason == "budget_exhausted_for_next_level"
        assert zero_budget_cycle.simulation.simulation_result_ref is None
        assert zero_budget_cycle.value_port.candidate_n5_l1_routing is None
        # Deferring physical N5 does not erase a current grounding-owner gap.
        # Escalation retains that unmet requirement, without budget permission,
        # an acquisition receipt, a numerical observation, or N8/N9 authority.
        assert zero_budget_cycle.terminal_kind == "acquisition_required"
        assert zero_budget_cycle.voi_decision.next_action == "escalate"
        assert zero_budget_cycle.voi_decision.reason == (
            "terminal_requires_escalation:acquisition_required"
        )
        zero_budget_gap = zero_budget_cycle.grounding.acquisition_requirement
        assert zero_budget_gap is not None
        assert zero_budget_v1.candidate is not None
        assert zero_budget_cycle.grounding.issue_codes == ("cgf_disposition_missing",)
        assert zero_budget_gap.metadata["source"] == "cgf_grounding_coverage"
        assert zero_budget_gap.metadata["authority_purpose"] == "routing_only"
        assert zero_budget_gap.metadata["satisfaction_status"] == "unsatisfied"
        assert zero_budget_gap.metadata["candidate_binding"] == {
            "candidate_id": zero_budget_v1.candidate.candidate_id,
            "candidate_content_hash": zero_budget_v1.candidate.atom.content_hash,
            "design_problem_ref": zero_budget_compiled_record.design_problem_ref,
        }
        assert zero_budget_gap.producer_output_ref == zero_budget_cycle.grounding.report_ref
        assert zero_budget_gap.metadata["grounding_report_ref"] == (
            zero_budget_cycle.grounding.report_ref
        )
        zero_budget_request = zero_budget_cycle.revision_request.strategy_payload[
            "acquisition_request"
        ]
        assert zero_budget_request["driver"] == "budget_exhausted_for_next_level"
        assert zero_budget_request["requirement_gap"] == zero_budget_gap.model_dump(mode="json")
        assert zero_budget_cycle.acquisition_receipt is None
        assert zero_budget_leaf.acquisition_receipts == ()
        assert zero_budget_leaf.terminal_status == "completed"
        assert zero_budget_leaf.value_port.status == "value_blocked"
        assert zero_budget_leaf.promotion_port.status == "not_promoted"
        assert zero_budget_leaf.promotion_port.certified_candidate_ids == ()
        assert n8_owner_calls == []
        assert n9_owner_calls == []
        # This native consumer witness preserves the selected-context
        # candidate boundary. It is deliberately not the separate full-V2
        # two-child/history closeout criterion recorded in N4-V2-decision.json.
        assert candidate_projection.n4_recursive_source_status == "resolved"
        assert candidate_projection.n4_recursive_source_result_status == "generated"
        assert candidate_projection.n4_child_profile_status == "not_established"
        assert candidate_projection.n4_child_profile_limitation_code == (
            "n4_recursive_child_configured_profile_not_established"
        )
        assert candidate_projection.n4_child_profile_bindings == ()
        assert n4_source.k_ref_limitation_code == "full_credal_reference_not_consumed"
        assert n4_source.l2_confidence_vintage is None
        assert n4_source.l2_confidence_forwarded is False
        assert n4_source.credal_reference_payload is None


def test_candidate_child_budget_profile_is_explicit_and_preserves_root_default() -> None:
    from polisyos.runtime.http.services.control.generation_cycle import (
        _resolve_http_recursive_budget,
    )
    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError

    _, default = _resolve_http_recursive_budget(2)
    assert default.recursive_budget.max_depth == 0
    assert default.recursive_budget.max_nodes == 1
    assert "child_budget_profile" not in default.model_dump(mode="json")
    _, selected = _resolve_http_recursive_budget(8, candidate_child_count=2)
    assert selected.requested_max_iterations == 8
    assert selected.effective_max_iterations == 3
    assert selected.clamp_reason == "requested_max_iterations_above_http_cycle_cap_3"
    assert selected.requested_candidate_children == selected.effective_candidate_children == 2
    assert selected.child_budget_profile == "candidate-lever-exploration-at-most-2.v1"
    assert selected.recursive_budget.max_depth == 1
    assert selected.recursive_budget.max_nodes == 3
    for invalid in (0, 3, True):
        with pytest.raises(DesignProblemAuthorityError, match="outside_supported_profile"):
            _resolve_http_recursive_budget(1, candidate_child_count=invalid)


def test_configured_child_intake_refuses_missing_complete_owner_before_n6(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the actual container composition; compiler/source inputs are controlled.

    This is a missing-owner consumer witness, not an ordinary parsed served
    positive. Removing the child intake makes this refusal disappear even though
    the independent manually supplied controller graph tests still pass.
    """
    import asyncio
    from decimal import Decimal

    from polisyos.runtime.http.services.control import generation_cycle as cycle_service
    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
    from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleBudget
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from tests.unit.runtime.quality.test_generation_cycle import (
        _controlled_declared_n4_child_inputs,
    )

    catalog = (
        REPO_ROOT
        / "production_data/datasets_full_phase3full_20260327_183054/dataset_catalog.duckdb"
    )
    if not catalog.is_file():
        pytest.skip(
            "served container owner catalog unavailable; this negative intake remains UNRUN"
        )
    problem, result = _controlled_declared_n4_child_inputs()

    async def controlled_compiler(**_kwargs):
        return problem

    monkeypatch.setattr(cycle_service, "build_design_problem_from_nl_request", controlled_compiler)
    _, resolution = cycle_service._resolve_http_recursive_budget(1, candidate_child_count=2)
    env = build_runtime_api_env(tmp_path, app_kwargs={"candidate_simulation_profiles": ()})
    try:
        service = env["app"].state._control_service
        with pytest.raises(
            DesignProblemAuthorityError, match="n4_recursive_child_context_owner_missing"
        ):
            asyncio.run(
                service.compile_and_run_recursive_generation_cycle(
                    raw_request=problem.nl_provenance.raw_request,
                    context={},
                    model_name=result.model_id,
                    execution_intent="simulate_only",
                    compiler_gateway=None,
                    budget_state=BudgetState(
                        limits={"run": BudgetLimit(key="run", max_usd=Decimal("1"))}
                    ),
                    recursive_budget=RecursiveCycleBudget(
                        **resolution.recursive_budget.model_dump()
                    ),
                    recursive_budget_resolution=resolution,
                    n4_recursive_source=result,
                    cycle_substrate_context_resolver=lambda _problem: None,
                    root_evaluation_context=None,
                )
            )
    finally:
        close_runtime_api_env(env)
