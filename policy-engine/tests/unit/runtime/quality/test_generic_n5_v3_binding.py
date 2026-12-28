"""Strict generic N5 binding and historical-wire controls."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.core import canon
from polisyos.core.artifacts import input_ref_from_artifact_ref
from polisyos.core.artifacts.manifest import ArtifactRef, CanonInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts import FoundryInputBindingsRef
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContextOwnerError
from polisyos.runtime.quality.generation_cycle import (
    GenerationCycleError,
    GenerationCycleRun,
    JointSimulationPort,
    SimulationPortObservation,
    _bind_generic_n5_request_to_result,
    _generic_n5_canonical_port_issue,
    _joint_simulation_port_outcome,
    _load_unsupported_coupling_result,
    load_joint_simulation_result,
    persist_joint_simulation_result,
)
from polisyos.runtime.quality.generic_simulation_admission import (
    _N5_EXECUTION_V3_SCHEMA,
    _N5_EXECUTION_V4_SCHEMA,
    _N5_EXECUTION_V5_SCHEMA,
    _N5_TYPED_CANON,
    GenericCycleSimulationAdmissionOwner,
    GenericCycleSimulationN5ExecutionV2,
    GenericCycleSimulationN5ExecutionV3,
    GenericCycleSimulationN5ExecutionV4,
    GenericCycleSimulationN5ExecutionV5,
    GenericCycleSimulationN5RequestBindingV1,
    GenericCycleSimulationN5RequestBindingV2,
    GenericN5ExecutionJoinExpectation,
    _n5_typed_execution_content_hash,
    parse_generic_cycle_simulation_n5_execution,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    EnginePlan,
    HorizonSpec,
    JointSimulationHorizonController,
    JointSimulationRequest,
    NCMConditionalComparatorProfile,
)
from polisyos.runtime.quality.model_input_successor_selection import (
    MODEL_INPUT_SUCCESSOR_SELECTION_KIND,
)
from tests.unit.runtime.quality.test_joint_simulation_horizon import _coupling_graph, _request

_PRE_GENERIC_SCHEMAS = tuple(
    f"policyos.runtime.generation_cycle_controller.v{version}" for version in range(1, 6)
)
_GENERIC_FIELDS = tuple(
    field_name
    for field_name in SimulationPortObservation.model_fields
    if field_name.startswith("generic_")
)


def test_unsupported_coupling_result_reopens_only_for_its_exact_request(
    tmp_path: Path,
) -> None:
    """Current readback carries the blocked coupling reason without claiming a run."""
    request = _request().model_copy(update={"coupling_graph": _coupling_graph("shared_resource")})
    produced = JointSimulationHorizonController().run(request)
    produced = _bind_generic_n5_request_to_result(
        produced, GenericCycleSimulationN5RequestBindingV2.from_request(request)
    )
    store = FileSystemCAS(tmp_path / "unsupported-coupling-n5")
    result_ref = persist_joint_simulation_result(produced, store=store)

    reopened = _load_unsupported_coupling_result(
        result_ref,
        store=store,
        expected_request=request,
        expected_receipt_payload_hash=produced.receipt.payload_hash,
    )

    status, blockers = _joint_simulation_port_outcome(reopened, request=request)
    assert status == "simulation_blocked"
    assert "n5_coupling_blocked" in blockers
    assert "unsupported_coupling_class:shared_resource" in blockers
    assert reopened.receipt.authoritative_for == ()
    assert reopened.trajectories == ()

    wrong_request = request.model_copy(update={"seed": request.seed + 1})
    with pytest.raises(GenerationCycleError):
        _load_unsupported_coupling_result(
            result_ref,
            store=store,
            expected_request=wrong_request,
            expected_receipt_payload_hash=produced.receipt.payload_hash,
        )
    with pytest.raises(GenerationCycleError):
        _load_unsupported_coupling_result(
            result_ref,
            store=store,
            expected_request=request,
            expected_receipt_payload_hash="sha256:" + "0" * 64,
        )

    confirmed_request = _request().model_copy(
        update={"horizon": HorizonSpec(start=0, end=0, step=1)}
    )
    confirmed = JointSimulationHorizonController().run(confirmed_request)
    confirmed = _bind_generic_n5_request_to_result(
        confirmed, GenericCycleSimulationN5RequestBindingV2.from_request(confirmed_request)
    )
    confirmed_ref = persist_joint_simulation_result(confirmed, store=store)
    confirmed_readback = load_joint_simulation_result(
        confirmed_ref,
        store=store,
        expected_world_model_record_content_hash=confirmed_request.world_model_record.content_hash,
        expected_atom_ids=tuple(
            atom.intervention_id for atom in confirmed_request.intervention_atoms
        ),
        expected_selected_outcomes=confirmed_request.selected_outcomes,
        expected_receipt_payload_hash=confirmed.receipt.payload_hash,
        expected_request=confirmed_request,
    )
    confirmed_status, _ = _joint_simulation_port_outcome(
        confirmed_readback, request=confirmed_request
    )
    assert confirmed_status == "joint_simulated"
    assert confirmed_readback.trajectories
    with pytest.raises(GenerationCycleError):
        _load_unsupported_coupling_result(
            confirmed_ref,
            store=store,
            expected_request=confirmed_request,
            expected_receipt_payload_hash=confirmed.receipt.payload_hash,
        )


def test_current_joint_receipt_rechecks_the_request_on_every_read(tmp_path: Path) -> None:
    """Reuse one verification within a read, never the result or a changed request."""
    from polisyos.runtime.quality import joint_simulation_horizon as horizon

    request = _request().model_copy(update={"horizon": HorizonSpec(start=0, end=0, step=1)})
    result = _bind_generic_n5_request_to_result(
        JointSimulationHorizonController().run(request),
        GenericCycleSimulationN5RequestBindingV2.from_request(request),
    )
    location = tmp_path / "current-simulation"
    ref = persist_joint_simulation_result(result, store=FileSystemCAS(location))
    reader = FileSystemCAS.open_existing_read_only(location)
    with horizon._receipt_verification_operation(fresh=True):
        first = load_joint_simulation_result(ref, store=reader, expected_request=request)
        verified = horizon._RECEIPT_MEMO.get()
        assert verified is not None and len(verified) == 1
        second = load_joint_simulation_result(ref, store=reader, expected_request=request)
        assert first is not second and first.receipt == second.receipt == result.receipt
        assert first.trajectories and len(verified) == 1
        for change in ({"seed": request.seed + 1}, {"replications": request.replications + 1}):
            with pytest.raises(
                ValueError, match="joint_simulation_result_execution_binding_invalid"
            ):
                load_joint_simulation_result(
                    ref, store=reader, expected_request=request.model_copy(update=change)
                )
            assert len(verified) == 1
    assert horizon._RECEIPT_MEMO.get() is not verified


async def _prepare_generic_facade_owner_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_explicit_n5_profile_axes: bool = False,
) -> dict[str, Any]:
    """Persist bounded candidate owners for direct-port tests, without an NL grant.

    The N4 organ is produced by the existing recorded client. Context, profile,
    source and input views use their actual codecs and owner options in an
    authenticated fixture scope. This is a candidate fixture, not worker lease
    admission, empirical grounding, or a numerical-success witness.
    """
    from polisyos.core.artifacts import ensure_ir_artifact_store, load_core_json_artifact
    from polisyos.ir import (
        NCMSpecRef,
        candidate_ncm_spec_from_declaration,
        load_ncm_spec_default_view,
    )
    from polisyos.ir.model_layer.canon import CanonSpec as IRCanonSpec
    from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContextArtifactOwner
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.generic_simulation_admission import (
        _PROFILE_CANON,
        GenericCycleN5RequestProfileV1,
        GenericCycleSimulationContextHandoffV1,
        GenericCycleSimulationN5InputV1,
        GenericCycleSimulationProfileV1,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import HorizonSpec
    from polisyos.runtime.quality.world_model_record import (
        persist_world_model_record,
        world_model_artifact_views,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
    )
    from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway
    from tests._helpers.generic_n4_served_replay import prepare_generic_n4_served_replay
    from tests.unit.runtime.quality.test_cycle_substrate import (
        _authenticated_tenant_scope,
        _TestCurrentJobExecutionOwner,
    )

    tenant_id, cell_id = "tenant-generic-facade", "cell-generic-facade"
    source = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "bounded-source",
        include_owner_slot_manifest=True,
        owner_knob_dictionary={
            "tax_relief_rate": {
                "default": 0.1,
                "type": "float",
                "min": 0.0,
                "max": 0.5,
                "mechanism_id": "tax_relief_rate",
                "param_path": "params.rate",
            },
            "procurement_shock_intensity": {
                "default": 0.1,
                "type": "float",
                "min": -1.0,
                "max": 1.0,
                "mechanism_id": "procurement_shock_intensity",
                "param_path": "params.intensity",
            },
        },
    )
    with ControlledCandidateGateway() as gateway:
        prepared = await prepare_generic_n4_served_replay(
            tmp_path=tmp_path,
            controlled_candidate_gateway=gateway,
            monkeypatch=monkeypatch,
            tenant_id=tenant_id,
            cell_id=cell_id,
            recording_mode="synthetic_n5_explicit_scope_capture",
            child_count=2,
            synthetic_settled_provider=True,
            source_root=source.root,
        )
    assert prepared.recording["recording_source"] == "synthetic_n5_explicit_scope_second_capture"
    store = prepared.runtime_api_context.store
    problem = prepared.recorded_problem
    inputs = prepared.base_profile.context_inputs
    world = inputs.world_model_record
    views = world_model_artifact_views(world)
    assert len(views.ncm_refs) == 1 and views.substrate_registry_ref is not None
    candidate = next(
        item
        for item in prepared.organ_run.result.candidates
        if item.atom.operator_kind.trinity_kind == prepared.base_profile.rule.operator_kind
    )
    outcome = problem.outcome_of_interest.target_variable
    atoms = tuple(getattr(candidate, "intervention_atoms", ()) or ()) or (candidate.atom,)
    variable_map = JointSimulationPort._joint_simulation_variable_map(
        atoms=atoms,
        outcome=outcome,
        raw_hint=None,
    )
    job_id, run_id, source_run_id = "job-facade", "run-facade", "source-facade"
    with _authenticated_tenant_scope(tenant_id=tenant_id, cell_id=cell_id):
        # The base fixture uses persist_ncm_spec's default codec. The separate
        # configured admission owner's declaration-sidecar codec is not used.
        assert store.get_manifest(views.ncm_refs[0]).canon == CanonInfo.from_spec(
            IRCanonSpec(forbid_floats=False)
        )
        assert load_ncm_spec_default_view(
            ensure_ir_artifact_store(store),
            NCMSpecRef.model_validate(views.ncm_refs[0].model_dump(mode="python")),
        ) == candidate_ncm_spec_from_declaration(prepared.base_declaration)
        assert prepared.organ_run.cycle_substrate_context.world_model_record == world
        assert all(
            item.atom.world_model_record_ref == world.world_model_record_id
            for item in prepared.organ_run.result.candidates
        )
        world_ref = persist_world_model_record(store, world)
        fields = prepared.root_profile.model_dump(mode="python", exclude={"content_hash"})
        n5_fields: dict[str, Any] = {
            "budget_ref": prepared.base_profile.n5.budget_ref,
            "horizon": prepared.base_profile.n5.horizon,
            "baseline_state": prepared.base_profile.n5.baseline_state,
            "comparator_refs": prepared.base_profile.n5.comparator_refs,
            "seed": prepared.base_profile.n5.seed,
            "replications": prepared.base_profile.n5.replications,
        }
        if with_explicit_n5_profile_axes:
            world_slots = {slot.slot_id for slot in world.policy_slot_map}
            engine_variable_map = {
                key: value for key, value in variable_map.items() if key in world_slots
            }
            if not engine_variable_map:
                raise AssertionError("controlled generic source has no WMR-bound engine variables")
            n5_fields.update(
                horizon=HorizonSpec(start=0, end=0, step=1),
                evidence_state=dict(prepared.base_profile.n5.baseline_state),
                comparator_profile=NCMConditionalComparatorProfile(
                    outcome_units={outcome: prepared.base_declaration.outcome_unit_id}
                ),
                engine_variable_map=engine_variable_map,
            )
        fields.update(
            profile_id="generic-facade-owner-fixture",
            world_model_record_ref=world_ref,
            substrate_registry_ref=views.substrate_registry_ref,
            selected_ncm_ref=views.ncm_refs[0],
            context_inputs=inputs,
            n5=GenericCycleN5RequestProfileV1(**n5_fields),
        )
        draft = GenericCycleSimulationProfileV1.model_construct(
            **fields, content_hash="sha256:" + "0" * 64
        )
        profile = GenericCycleSimulationProfileV1.model_validate(
            {
                **fields,
                "content_hash": gy_content_hash(
                    draft.model_dump(mode="json", exclude={"content_hash"})
                ),
            }
        )
        owner = GenericCycleSimulationAdmissionOwner(profiles=(profile,), store=store)
        context = owner.context_for_profile(profile, problem)
        context_owner = CycleSubstrateContextArtifactOwner(
            store=store,
            control_store=_TestCurrentJobExecutionOwner(job_id, run_id),
        )
        context_ref = context_owner.persist_for_current_job(context, problem=problem)
        # Persist a candidate profile fixture using the real owner write law;
        # do not manufacture a VerifiedNLJobScope or claim NL execution admission.
        profile_ref = store.put_json(
            profile.model_dump(mode="json"),
            owner._profile_write_options(
                profile=profile,
                job_id=job_id,
                run_id=run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            ),
            canon_spec=_PROFILE_CANON,
            return_selected_profile=True,
        )
        owner.resolve_profile_historical(
            profile_ref,
            expected_profile=profile,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        handoff = GenericCycleSimulationContextHandoffV1(
            context=context,
            context_job_ref=context_ref,
            profile=profile,
            profile_ref=profile_ref,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        organ = replace(prepared.organ_run, cycle_substrate_context=context)
        repository = GenerationSourceRepository(store)
        source_ref = repository.persist_ref(
            run_id=source_run_id,
            expected_run_id=run_id,
            cycle_index=0,
            problem=problem,
            organ=organ,
            execution_scope="contract_testing",
            job_id=job_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            context_job_ref=context_ref,
            profile_ref=profile_ref,
        )
        input_ref = owner.persist_n5_input(
            handoff=handoff,
            source_ref=source_ref,
            source_run_id=source_run_id,
            child_profile_family_ref=None,
            child_profile_set_ref=None,
            problem=problem,
            cycle_index=0,
            candidate_id=candidate.candidate_id,
            candidate_atom_hash=candidate.atom.content_hash,
            outcome_variable=problem.outcome_of_interest.target_variable,
        )
        input_record = GenericCycleSimulationN5InputV1.model_validate(
            load_core_json_artifact(store, input_ref)
        )
    return {
        "prepared": prepared,
        "store": store,
        "owner": owner,
        "problem": problem,
        "context": context,
        "handoff": handoff,
        "organ": organ,
        "candidate": candidate,
        "source_ref": source_ref,
        "source_run_id": source_run_id,
        "input_ref": input_ref,
        "input_record": input_record,
        "tenant_id": tenant_id,
        "cell_id": cell_id,
    }


def test_semantic_successor_port_seals_final_request_before_content_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real successor result remains bound after a fresh selected CAS read."""
    import copy

    from polisyos.core.artifacts import read_core_json_artifact
    from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo
    from polisyos.runtime.quality.generation_cycle import (
        load_joint_simulation_result,
        persist_joint_simulation_result,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationResult,
        build_content_bound_simulation_receipt,
        verify_simulation_receipt,
    )
    from polisyos.runtime.quality.n5_candidate_content import (
        CONTENT_OBSERVATION_KEY,
        read_generic_program_graph_n5_content_observation,
    )
    from tests._helpers import acquisition_served_history as served
    from tests._helpers.controlled_candidate_profile import ControlledCandidateGateway
    from tests.integration.runtime_quality.test_program_graph_model_input_use_served import (
        _run_activated_held_out_stock_scenario,
    )

    class _SelectedSealChecked(BaseException):
        """Stop after the selected producer boundary and its negative controls."""

    original = JointSimulationPort.run_semantic_successor
    checked: list[tuple[ArtifactRef, ...]] = []

    def check_selected_result(
        port: JointSimulationPort, **kwargs: Any
    ) -> SimulationPortObservation:
        observation = original(port, **kwargs)
        assert observation.status == "joint_simulated"
        assert observation.simulation_result_ref is not None
        assert observation.generic_n5_execution_ref is not None
        assert observation.generic_n5_input_ref is not None
        assert observation.generic_n5_input_ref == kwargs["expected_input_ref"]
        binding = observation.generic_n5_request_binding
        assert binding is not None
        request = binding.request
        fresh = FileSystemCAS(tmp_path / "cas").for_tenant(served.TENANT, served.CELL)
        execution = parse_generic_cycle_simulation_n5_execution(
            read_core_json_artifact(fresh, observation.generic_n5_execution_ref).value
        )
        assert type(execution) is GenericCycleSimulationN5ExecutionV5
        assert execution.result_ref == observation.simulation_result_ref
        assert execution.input_ref == observation.generic_n5_input_ref
        assert execution.semantic_successor_ref == kwargs["semantic_successor_ref"]
        assert execution.request_binding.request_content_hash == binding.request_content_hash
        result = load_joint_simulation_result(
            observation.simulation_result_ref, store=fresh, expected_request=request
        )
        assert result.diagnostics["generic_n5_request_content_hash"] == binding.request_content_hash
        observed = read_generic_program_graph_n5_content_observation(
            result,
            input_ref=kwargs["expected_input_ref"],
            semantic_successor_ref=kwargs["semantic_successor_ref"],
            expected_request=request,
            store=fresh,
        )
        assert observed.predicate_provenance == "recomputed"
        assert observed.completion.status == "recomputed"
        assert not observed.protected_use_allowed

        # A new outer receipt cannot make a removed or altered request binding
        # agree with the producer's retained observation.
        assert port._artifact_store is not None
        for replacement in (None, "sha256:" + "f" * 64):
            payload = copy.deepcopy(result.content_bound_payload())
            if replacement is None:
                del payload["diagnostics"]["generic_n5_request_content_hash"]
            else:
                payload["diagnostics"]["generic_n5_request_content_hash"] = replacement
            assert CONTENT_OBSERVATION_KEY in payload["diagnostics"]
            receipt = build_content_bound_simulation_receipt(
                engine_kind=result.receipt.engine_kind,
                payload=payload,
                diagnostics=payload["diagnostics"],
            )
            forged = JointSimulationResult.model_validate(
                {**payload, "receipt": receipt.model_dump(mode="json")}
            )
            forged._content_payload = payload
            forged_ref = persist_joint_simulation_result(
                forged,
                store=port._artifact_store,
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=served.TENANT, cell_id=served.CELL
                ),
            )
            wire = read_core_json_artifact(fresh, forged_ref).value
            reopened = JointSimulationResult.model_validate(wire)
            reopened._content_payload = {
                key: value for key, value in wire.items() if key != "receipt"
            }
            verify_simulation_receipt(reopened.receipt, reopened.content_bound_payload())
            with pytest.raises(ValueError, match="generic_program_graph_content_result_mismatch"):
                read_generic_program_graph_n5_content_observation(
                    reopened,
                    input_ref=kwargs["expected_input_ref"],
                    semantic_successor_ref=kwargs["semantic_successor_ref"],
                    expected_request=request,
                    store=fresh,
                )
        checked.append(
            (
                observation.generic_n5_input_ref,
                execution.semantic_successor_ref,
                observation.generic_n5_execution_ref,
                observation.simulation_result_ref,
            )
        )
        raise _SelectedSealChecked

    monkeypatch.setattr(JointSimulationPort, "run_semantic_successor", check_selected_result)
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "sk-synthetic-local-gateway-key")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_MAX_RETRIES", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_MAXSIZE", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
    with ControlledCandidateGateway() as gateway:
        for key, value in gateway.environment().items():
            monkeypatch.setenv(key, value)
        with pytest.raises(_SelectedSealChecked):
            _run_activated_held_out_stock_scenario(
                tmp_path, monkeypatch, gateway, methodology_v2=False
            )
    assert len(checked) == 1
    assert all(ref.manifest_profile_sha256 is not None for ref in checked[0])


def _assert_generic_facade_execution(
    case: dict[str, Any], observation: SimulationPortObservation
) -> Any:
    """Reopen the actual selected execution, preserving excluded runtime values."""
    from polisyos.core.artifacts import load_core_json_artifact

    assert observation.generic_n5_execution_ref is not None, "fully_sealed_execution_required"
    body = observation.model_dump(mode="python")
    body.update(
        world_model_record=observation.world_model_record,
        generic_n5_request_binding=observation.generic_n5_request_binding,
    )
    assert SimulationPortObservation.model_validate(body) == observation
    assert observation.generic_n5_input_ref == case["input_ref"]
    assert observation.generic_n4_source_ref == case["source_ref"]
    assert observation.generic_context_job_ref == case["handoff"].context_job_ref
    assert observation.generic_profile_ref == case["handoff"].profile_ref
    assert (
        observation.generic_profile_selection_ref == case["handoff"].profile.profile_selection_ref
    )
    assert observation.generic_n4_child_profile_family_ref is None
    assert observation.generic_n4_child_profile_set_ref is None
    execution = parse_generic_cycle_simulation_n5_execution(
        load_core_json_artifact(case["store"], observation.generic_n5_execution_ref)
    )
    assert execution.status == observation.status
    assert execution.input_ref == case["input_ref"]
    assert execution.result_ref == observation.simulation_result_ref
    assert execution.candidate_id == case["candidate"].candidate_id
    assert execution.candidate_atom_hash == case["candidate"].atom.content_hash
    assert getattr(execution, "request_binding", None) == observation.generic_n5_request_binding
    assert (execution.job_id, execution.run_id, execution.tenant_id, execution.cell_id) == (
        case["handoff"].job_id,
        case["handoff"].run_id,
        case["tenant_id"],
        case["cell_id"],
    )
    assert (
        case["owner"].resolve_n5_execution(observation.generic_n5_execution_ref, expected=execution)
        == execution
    )
    return execution


def _generic_facade_port(case: dict[str, Any]) -> JointSimulationPort:
    return JointSimulationPort(
        repo_root=case["prepared"].source_root,
        artifact_store=case["store"],
        cycle_substrate_context=case["context"],
        generic_cycle_simulation_admission_owner=case["owner"],
        generic_cycle_simulation_handoff=case["handoff"],
    )


def _call_generic_facade(
    case: dict[str, Any], *, currentness: Any = None
) -> SimulationPortObservation:
    return _generic_facade_port(case)(
        candidate=case["candidate"],
        problem=case["problem"],
        cycle_index=0,
        generic_cycle_simulation_input=case["input_record"],
        generic_cycle_simulation_input_ref=case["input_ref"],
        generic_cycle_simulation_currentness_resolver=(
            currentness if currentness is not None else lambda: True
        ),
    )


@pytest.mark.asyncio
async def test_generic_n5_profile_axes_reach_real_persisted_leaf_and_owner_recompute(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The selected profile axes survive the source-bound leaf and typed recompute."""
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationN5InputV1,
        GenericCycleSimulationProfileV1,
    )

    case = await _prepare_generic_facade_owner_case(
        tmp_path,
        monkeypatch,
        with_explicit_n5_profile_axes=True,
    )
    input_record = case["input_record"]
    profile = input_record.profile
    assert input_record.n5 == profile.n5
    assert profile.n5.evidence_state == dict(profile.n5.baseline_state)
    assert profile.n5.comparator_profile is not None
    assert profile.n5.engine_variable_map

    port = _generic_facade_port(case)
    with tenant_scope(None, tenant_id=case["tenant_id"], cell_id=case["cell_id"]):
        assert (
            case["owner"].resolve_n5_input(case["input_ref"], expected=input_record) == input_record
        )
        source = GenerationSourceRepository(case["store"]).load(
            case["source_ref"],
            run_id=case["source_run_id"],
            expected_run_id=case["handoff"].run_id,
            expected_job_id=case["handoff"].job_id,
            expected_tenant_id=case["tenant_id"],
            expected_cell_id=case["cell_id"],
            context_job_ref=case["handoff"].context_job_ref,
            profile_ref=case["handoff"].profile_ref,
        )
        request = case["owner"]._recompute_n5_request(
            input_record=input_record,
            source=source,
            source_candidate=case["candidate"],
            source_context=case["context"],
            port=port,
        )
        binding = GenericCycleSimulationN5RequestBindingV2.from_request(request)
    assert request.evidence_state == profile.n5.evidence_state
    assert request.comparator_profile == profile.n5.comparator_profile
    assert request.engine_plan[
        0
    ].variable_map == JointSimulationPort._joint_simulation_variable_map(
        atoms=tuple(getattr(case["candidate"], "intervention_atoms", ()) or ())
        or (case["candidate"].atom,),
        outcome=input_record.outcome_variable,
        raw_hint=None,
    )
    assert binding.request_content_hash
    assert binding.request.evidence_state == profile.n5.evidence_state
    assert binding.request.comparator_profile == profile.n5.comparator_profile

    stripped_n5 = input_record.n5.model_copy(
        update={"evidence_state": None, "comparator_profile": None, "engine_variable_map": {}}
    )
    profile_fields = {
        name: getattr(profile, name)
        for name in type(profile).model_fields
        if name != "content_hash"
    }
    profile_fields["n5"] = stripped_n5
    stripped_profile_draft = GenericCycleSimulationProfileV1.model_construct(
        **profile_fields,
        content_hash="sha256:" + "0" * 64,
    )
    stripped_profile_body = stripped_profile_draft.model_dump(mode="json", exclude={"content_hash"})
    stripped_profile = GenericCycleSimulationProfileV1.model_validate(
        {
            **stripped_profile_body,
            "content_hash": gy_content_hash(stripped_profile_body),
        }
    )
    input_fields = {
        name: getattr(input_record, name)
        for name in type(input_record).model_fields
        if name != "content_hash"
    }
    input_fields.update(profile=stripped_profile, n5=stripped_n5)
    stripped_input_draft = GenericCycleSimulationN5InputV1.model_construct(
        **input_fields,
        content_hash="sha256:" + "0" * 64,
    )
    stripped_input_body = stripped_input_draft.model_dump(mode="json", exclude={"content_hash"})
    stripped_input = GenericCycleSimulationN5InputV1.model_validate(
        {
            **stripped_input_body,
            "content_hash": gy_content_hash(stripped_input_body),
        }
    )
    with (
        tenant_scope(None, tenant_id=case["tenant_id"], cell_id=case["cell_id"]),
        pytest.raises(
            CycleSubstrateContextOwnerError,
            match="generic_cycle_simulation_n5_input_content_mismatch",
        ),
    ):
        case["owner"].resolve_n5_input(case["input_ref"], expected=stripped_input)


@pytest.mark.asyncio
async def test_generic_port_facade_seals_real_no_run_once_and_detects_finalizer_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real unsupported result stays blocked and has one complete owner execution."""
    from polisyos.core.artifacts import (
        artifact_manifest_profile_sha256,
        read_core_json_artifact,
    )
    from polisyos.runtime.quality import generation_cycle as producer
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationResult,
        verify_simulation_receipt,
    )
    from tests.unit.runtime.quality.test_cycle_substrate import _authenticated_tenant_scope

    case = await _prepare_generic_facade_owner_case(tmp_path, monkeypatch)
    writes: list[ArtifactRef] = []
    persist = case["owner"].persist_n5_execution

    def track_execution(**kwargs: Any) -> ArtifactRef:
        ref = persist(**kwargs)
        writes.append(ref)
        return ref

    monkeypatch.setattr(case["owner"], "persist_n5_execution", track_execution)
    with _authenticated_tenant_scope(tenant_id=case["tenant_id"], cell_id=case["cell_id"]):
        observation = _call_generic_facade(case)
        execution = _assert_generic_facade_execution(case, observation)
        assert writes == [observation.generic_n5_execution_ref]
        assert observation.status == "simulation_blocked"
        assert execution.limitation_code in observation.authority_blockers
        assert observation.simulation_result_ref is not None
        # The numerical consumer intentionally refuses no_run. Inspect its
        # actual selected bytes through Core, without claiming a trajectory.
        result_ref = observation.simulation_result_ref
        assert result_ref.manifest_profile_sha256 is not None
        assert case["store"].verify(result_ref).ok
        manifest = case["store"].get_manifest(result_ref)
        selected = read_core_json_artifact(case["store"], result_ref)
        assert selected.selected_manifest_profile_sha256 == result_ref.manifest_profile_sha256
        assert selected.selected_manifest_profile_sha256 == artifact_manifest_profile_sha256(
            manifest
        )
        assert manifest.kind == producer.JOINT_SIMULATION_RESULT_ARTIFACT_KIND
        assert manifest.media_type == "application/json"
        assert manifest.artifact_schema is not None
        assert manifest.artifact_schema.name == producer.JOINT_SIMULATION_RESULT_ARTIFACT_SCHEMA
        result = JointSimulationResult.model_validate(selected.value)
        assert (
            producer._JOINT_SIMULATION_RESULT_VERSIONS[manifest.artifact_schema.version]
            == result.schema_version
        )
        signed_payload = {key: value for key, value in selected.value.items() if key != "receipt"}
        verify_simulation_receipt(result.receipt, signed_payload)
        assert result.receipt.payload_hash == observation.simulation_ref
        binding = observation.generic_n5_request_binding
        assert binding is not None
        assert result.world_model_record_content_hash == (
            case["context"].world_model_record.content_hash
        )
        assert result.atom_ids == tuple(
            atom.intervention_id for atom in binding.request.intervention_atoms
        )
        assert result.selected_outcomes == binding.request.selected_outcomes
        assert result.horizon == binding.request.horizon
        assert result.diagnostics["generic_n5_request_content_hash"] == binding.request_content_hash
        assert result.receipt.calibration_status in {"no_run", "unsupported_coupling_gated"}
        assert not result.trajectories
        assert result.receipt.trajectory_count == 0
        with pytest.raises(
            producer.GenerationCycleError, match="joint_simulation_result_trajectory_missing"
        ):
            producer.load_joint_simulation_result(result_ref, store=case["store"])
        wrong_canon = replace(_N5_TYPED_CANON, max_depth=_N5_TYPED_CANON.max_depth + 1)
        wrong_options = replace(
            case["owner"]._n5_execution_write_options(execution),
            canon=CanonInfo.from_spec(wrong_canon),
        )
        sibling = case["store"].put_json(
            execution.model_dump(mode="python"),
            wrong_options,
            canon_spec=wrong_canon,
            return_selected_profile=True,
        )
        assert sibling.artifact_id == observation.generic_n5_execution_ref.artifact_id
        assert sibling.manifest_profile_sha256 != (
            observation.generic_n5_execution_ref.manifest_profile_sha256
        )
        with pytest.raises(
            CycleSubstrateContextOwnerError,
            match="generic_cycle_simulation_n5_execution_manifest_mismatch",
        ):
            case["owner"].resolve_n5_execution(sibling, expected=execution)
        repository = GenerationSourceRepository(case["store"])
        source_kwargs = {
            "run_id": execution.source_run_id,
            "expected_run_id": execution.run_id,
            "expected_tenant_id": execution.tenant_id,
            "expected_cell_id": execution.cell_id,
            "context_job_ref": execution.context_job_ref,
            "profile_ref": execution.profile_ref,
        }
        source = repository.load(
            execution.n4_source_ref, expected_job_id=execution.job_id, **source_kwargs
        )
        assert source.generation_result == case["organ"].result
        with pytest.raises(ValueError, match="generation_source_owner_profile_mismatch"):
            repository.load(
                execution.n4_source_ref,
                expected_job_id=execution.job_id + "-wrong",
                **source_kwargs,
            )
        # Removing the actual assembler preserves all ordinary N5 work but
        # destroys the required execution linkage. The semantic oracle detects it.
        writes.clear()
        with monkeypatch.context() as removed:
            removed.setattr(
                JointSimulationPort,
                "_finalize_generic_production",
                lambda _port, production, **_kwargs: production.observation,
            )
            with pytest.raises(AssertionError, match="fully_sealed_execution_required"):
                _assert_generic_facade_execution(case, _call_generic_facade(case))
        assert writes == []
        restored = _call_generic_facade(case)
        _assert_generic_facade_execution(case, restored)
        assert writes == [restored.generic_n5_execution_ref]


@pytest.mark.asyncio
async def test_generic_port_facade_seals_late_currentness_false_and_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A post-controller lease change seals a blocked execution with its exact code."""
    from polisyos.runtime.quality.generation_cycle import GenerationCycleError
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationHorizonController
    from tests.unit.runtime.quality.test_cycle_substrate import _authenticated_tenant_scope

    case = await _prepare_generic_facade_owner_case(tmp_path, monkeypatch)
    run = JointSimulationHorizonController.run
    finished = {"value": False}

    def run_then_expire(controller: Any, request: Any) -> Any:
        result = run(controller, request)
        finished["value"] = True
        return result

    monkeypatch.setattr(JointSimulationHorizonController, "run", run_then_expire)
    with _authenticated_tenant_scope(tenant_id=case["tenant_id"], cell_id=case["cell_id"]):
        for raises in (False, True):
            finished["value"] = False
            post_checks = 0
            original_error = GenerationCycleError(
                "controlled_late_lease_error", "lease read failed"
            )

            def currentness(
                *,
                should_raise: bool = raises,
                error: GenerationCycleError = original_error,
            ) -> bool:
                nonlocal post_checks
                if not finished["value"]:
                    return True
                post_checks += 1
                if should_raise:
                    raise error
                return False

            observation = _call_generic_facade(case, currentness=currentness)
            execution = _assert_generic_facade_execution(case, observation)
            expected = (
                original_error.code
                if raises
                else "generic_cycle_simulation_worker_lease_not_current"
            )
            assert post_checks == 1
            assert observation.status == execution.status == "simulation_blocked"
            assert execution.limitation_code == expected
            assert expected in observation.authority_blockers
            assert observation.simulation_result_ref is not None


@pytest.mark.asyncio
async def test_generic_port_facade_seals_admitted_request_and_result_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failures after real input admission cannot expose an unsealed binding DTO."""
    from polisyos.runtime.quality import generation_cycle as producer
    from tests.unit.runtime.quality.test_cycle_substrate import _authenticated_tenant_scope

    case = await _prepare_generic_facade_owner_case(tmp_path, monkeypatch)
    controls = (
        ("state", "n5_program_state_unavailable"),
        ("request", "generic_cycle_simulation_n5_typed_request_binding_invalid"),
        ("result", "generic_cycle_simulation_n5_result_request_binding_invalid"),
        ("persistence", "joint_simulation_result_persistence_failed"),
    )
    with _authenticated_tenant_scope(tenant_id=case["tenant_id"], cell_id=case["cell_id"]):
        for stage, expected in controls:
            with monkeypatch.context() as refusal:
                if stage == "state":

                    def refuse_state(*_args: Any, **_kwargs: Any) -> Any:
                        raise ValueError("controlled_state_binding_failed")

                    refusal.setattr(
                        JointSimulationPort, "_request_with_bound_program_state", refuse_state
                    )
                elif stage == "request":

                    def refuse_request(*_args: Any, **_kwargs: Any) -> Any:
                        raise ValueError("controlled_request_binding_failed")

                    refusal.setattr(
                        GenericCycleSimulationN5RequestBindingV2,
                        "from_request",
                        classmethod(refuse_request),
                    )
                elif stage == "result":

                    def refuse_result(*_args: Any, **_kwargs: Any) -> Any:
                        raise producer.ProofReceiptError("controlled_result_binding_failed")

                    refusal.setattr(producer, "_bind_generic_n5_request_to_result", refuse_result)
                else:

                    def refuse_persistence(*_args: Any, **_kwargs: Any) -> Any:
                        raise producer.GenerationCycleError(
                            "controlled_result_write", "write failed"
                        )

                    refusal.setattr(producer, "persist_joint_simulation_result", refuse_persistence)
                observation = _call_generic_facade(case)
                execution = _assert_generic_facade_execution(case, observation)
            assert observation.status == execution.status == "simulation_blocked"
            assert execution.limitation_code == expected
            assert expected in observation.authority_blockers
            assert observation.simulation_result_ref is None
            detail_key, original_detail = {
                "state": ("state_error", "controlled_state_binding_failed"),
                "request": ("binding_error", "controlled_request_binding_failed"),
                "result": ("binding_error", "controlled_result_binding_failed"),
                "persistence": ("persistence_error", "controlled_result_write"),
            }[stage]
            assert original_detail in observation.diagnostics[detail_key]


def test_pre_v6_history_refuses_every_supplied_generic_field_even_when_null() -> None:
    """Old schemas cannot acquire generic input-only fields by default projection."""
    assert "generic_n5_request_binding" in _GENERIC_FIELDS
    assert SimulationPortObservation.model_fields["generic_n5_request_binding"].exclude is True
    for schema_version in _PRE_GENERIC_SCHEMAS:
        for field_name in _GENERIC_FIELDS:
            for supplied_value in (None, {"malformed": True}):
                payload = {
                    "schema_version": schema_version,
                    "cycles": [{"simulation": {field_name: supplied_value}}],
                }
                with pytest.raises(
                    ValidationError,
                    match="generation_cycle_pre_v6_cannot_carry_generic_simulation",
                ):
                    GenerationCycleRun.model_validate(payload)


def _artifact_ref(kind: str, digit: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=f"sha256:{digit * 64}",
        kind=kind,
        media_type="application/json",
    )


def _execution_payload(
    *, request_binding: GenericCycleSimulationN5RequestBindingV1 | None
) -> dict[str, Any]:
    request = _request()
    payload: dict[str, Any] = {
        "schema_version": "policyos.runtime.generic_cycle_simulation_n5_execution.v2",
        "authority_purpose": "cycle_input_candidate_only",
        "status": "joint_simulated",
        "job_id": "job-test",
        "run_id": "run-test",
        "source_run_id": "source-run-test",
        "tenant_id": "tenant-test",
        "cell_id": "cell-test",
        "input_ref": _artifact_ref("runtime.quality.generic_cycle_simulation_n5_input", "1"),
        "result_ref": _artifact_ref("polisyos.runtime.joint_simulation_result", "2"),
        "n4_source_ref": _artifact_ref("runtime.generation_source_handoff", "3"),
        "n4_child_profile_family_ref": None,
        "n4_child_profile_set_ref": None,
        "context_job_ref": _artifact_ref("runtime.quality.cycle_substrate_context_job", "4"),
        "profile_ref": _artifact_ref("runtime.quality.generic_cycle_simulation_profile", "5"),
        "child_selection": None,
        "profile_selection_ref": "sha256:" + "6" * 64,
        "world_model_record_content_hash": request.world_model_record.content_hash,
        "candidate_id": "candidate-test",
        "candidate_atom_hash": "sha256:" + "7" * 64,
        "outcome_variable": request.selected_outcomes[0],
        "limitation_code": None,
    }
    if request_binding is not None:
        payload["request_binding"] = request_binding
    draft = GenericCycleSimulationN5ExecutionV2.model_construct(
        **payload,
        content_hash="sha256:" + "0" * 64,
    )
    normalized = draft.model_dump(mode="json", exclude={"content_hash"})
    return {**normalized, "content_hash": gy_content_hash(normalized)}


def test_generic_n5_execution_v2_requires_content_bound_full_request() -> None:
    """Historical V2 keeps its JSON-normalized Any request and remains readable."""
    request = _request()
    request_binding = GenericCycleSimulationN5RequestBindingV1(
        request=request,
        request_content_hash=gy_content_hash(request.model_dump(mode="json")),
    )
    parsed = GenericCycleSimulationN5ExecutionV2.model_validate(
        _execution_payload(request_binding=request_binding)
    )
    assert parsed.request_binding is not None
    legacy_request = JointSimulationRequest.model_validate(request.model_dump(mode="json"))
    assert parsed.request_binding.request == legacy_request
    assert parsed.request_binding.request != request
    assert parsed.request_binding.request_content_hash == request_binding.request_content_hash
    legacy_rate = parsed.request_binding.request.intervention_atoms[0].direct_effect_bundle.params[
        "rate"
    ]
    assert isinstance(legacy_rate, str)

    missing_binding = _execution_payload(request_binding=None)
    with pytest.raises(
        ValidationError,
        match="generic_cycle_simulation_n5_execution_request_binding_missing",
    ):
        GenericCycleSimulationN5ExecutionV2.model_validate(missing_binding)

    bad_binding = request_binding.model_dump(mode="json")
    bad_binding["request_content_hash"] = "sha256:" + "f" * 64
    with pytest.raises(
        ValidationError,
        match="generic_cycle_simulation_n5_request_content_hash_mismatch",
    ):
        GenericCycleSimulationN5RequestBindingV1.model_validate(bad_binding)


def _execution_v3_record(
    request_binding: GenericCycleSimulationN5RequestBindingV2,
) -> GenericCycleSimulationN5ExecutionV3:
    payload = _execution_payload(request_binding=None)
    assert payload.pop("request_binding", None) is None
    payload["schema_version"] = _N5_EXECUTION_V3_SCHEMA
    payload.pop("content_hash")
    draft = GenericCycleSimulationN5ExecutionV3.model_construct(
        **payload,
        request_binding=request_binding,
        content_hash="sha256:" + "0" * 64,
    )
    return GenericCycleSimulationN5ExecutionV3.model_validate(
        {
            **draft.model_dump(mode="python", exclude={"content_hash"}),
            "content_hash": _n5_typed_execution_content_hash(draft),
        }
    )


def _blocked_execution_v4_record(
    request_binding: GenericCycleSimulationN5RequestBindingV2,
    obligation_set_ref: ArtifactRef,
) -> GenericCycleSimulationN5ExecutionV4:
    payload = _execution_payload(request_binding=None)
    assert payload.pop("request_binding", None) is None
    payload.update(
        schema_version=_N5_EXECUTION_V4_SCHEMA,
        status="simulation_blocked",
        result_ref=None,
        limitation_code="n5_model_input_obligations_required",
        model_input_obligation_set_ref=obligation_set_ref,
    )
    payload.pop("content_hash")
    draft = GenericCycleSimulationN5ExecutionV4.model_construct(
        **payload,
        request_binding=request_binding,
        content_hash="sha256:" + "0" * 64,
    )
    return GenericCycleSimulationN5ExecutionV4.model_validate(
        {
            **draft.model_dump(mode="python", exclude={"content_hash"}),
            "content_hash": _n5_typed_execution_content_hash(draft),
        }
    )


def _rehashed_v4_record(
    record: GenericCycleSimulationN5ExecutionV4, **changes: Any
) -> GenericCycleSimulationN5ExecutionV4:
    draft = record.model_copy(update=changes)
    return GenericCycleSimulationN5ExecutionV4.model_validate(
        {
            **draft.model_dump(mode="python", exclude={"content_hash"}),
            "content_hash": _n5_typed_execution_content_hash(draft),
        }
    )


def test_v3_cas_roundtrip_preserves_typed_request_and_rejects_wrong_profile(
    tmp_path: Path,
) -> None:
    """Core CAS tags preserve Any-valued Decimal parameters and pin their canon profile."""
    request = _request()
    rate = request.intervention_atoms[0].direct_effect_bundle.params["rate"]
    assert isinstance(rate, Decimal)

    binding = GenericCycleSimulationN5RequestBindingV2.from_request(request)
    reopened_binding = GenericCycleSimulationN5RequestBindingV2.model_validate(
        canon.from_canonical_bytes(canon.to_canonical_bytes(binding, _N5_TYPED_CANON))
    )
    assert reopened_binding == binding
    assert isinstance(
        reopened_binding.request.intervention_atoms[0].direct_effect_bundle.params["rate"],
        Decimal,
    )

    string_atom = request.intervention_atoms[0].model_copy(
        update={
            "direct_effect_bundle": request.intervention_atoms[0].direct_effect_bundle.model_copy(
                update={"params": {"rate": str(rate)}}
            )
        }
    )
    string_request = request.model_copy(
        update={"intervention_atoms": (string_atom, *request.intervention_atoms[1:])}
    )
    string_binding = GenericCycleSimulationN5RequestBindingV2.from_request(string_request)
    assert string_binding.request_content_hash != binding.request_content_hash

    tag_map_atom = request.intervention_atoms[0].model_copy(
        update={
            "direct_effect_bundle": request.intervention_atoms[0].direct_effect_bundle.model_copy(
                update={"params": {"rate": {"_type": "decimal", "value": "0.20"}}}
            )
        }
    )
    tag_map_request = request.model_copy(
        update={"intervention_atoms": (tag_map_atom, *request.intervention_atoms[1:])}
    )
    with pytest.raises(
        ValueError,
        match="generic_cycle_simulation_n5_request_canonical_roundtrip_mismatch",
    ):
        GenericCycleSimulationN5RequestBindingV2.from_request(tag_map_request)

    legacy_request = request.model_dump(mode="json")
    legacy_rate = legacy_request["intervention_atoms"][0]["direct_effect_bundle"]["params"]["rate"]
    assert isinstance(legacy_rate, str)
    assert JointSimulationRequest.model_validate(legacy_request) != request

    record = _execution_v3_record(binding)
    assert "model_input_obligation_set_ref" not in record.model_dump(mode="python")
    v3_with_new_field = record.model_dump(mode="python")
    v3_with_new_field["model_input_obligation_set_ref"] = _artifact_ref(
        "runtime.quality.model_input_obligation_set", "8"
    )
    with pytest.raises(ValidationError, match="extra_forbidden"):
        parse_generic_cycle_simulation_n5_execution(v3_with_new_field)
    store = FileSystemCAS(tmp_path / "cas")
    owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
    options = owner._n5_execution_write_options(record)
    ref = store.put_json(
        record.model_dump(mode="python"),
        options,
        canon_spec=_N5_TYPED_CANON,
    )
    reopened = parse_generic_cycle_simulation_n5_execution(
        canon.from_canonical_bytes(store.get_bytes(ref))
    )
    assert type(reopened) is GenericCycleSimulationN5ExecutionV3
    assert reopened == record
    assert isinstance(
        reopened.request_binding.request.intervention_atoms[0].direct_effect_bundle.params["rate"],
        Decimal,
    )
    assert owner._manifest_matches_record(store.get_manifest(ref), ref, options)

    wrong_canon = canon.CanonSpec(forbid_floats=False)
    wrong_options = replace(options, canon=CanonInfo.from_spec(wrong_canon))
    wrong_ref = store.put_json(
        record.model_dump(mode="python"),
        wrong_options,
        canon_spec=wrong_canon,
    )
    with pytest.raises(
        CycleSubstrateContextOwnerError,
        match="generic_cycle_simulation_n5_execution_manifest_mismatch",
    ):
        owner.resolve_n5_execution(wrong_ref, expected=record)

    with pytest.raises(
        ValueError,
        match="generic_cycle_simulation_input_integrity_failed",
    ):
        owner.resolve_n5_execution(ref, expected=record)


def test_v4_blocked_model_input_set_is_selected_and_manifest_bound(tmp_path: Path) -> None:
    """Only the new blocked V4 execution can carry the selected set."""
    request = _request()
    request_binding = GenericCycleSimulationN5RequestBindingV2.from_request(request)
    obligation_ref = ArtifactRef(
        artifact_id="sha256:" + "8" * 64,
        kind="runtime.quality.model_input_obligation_set",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "9" * 64,
    )
    record = _blocked_execution_v4_record(request_binding, obligation_ref)
    assert record.content_hash == _n5_typed_execution_content_hash(record)

    owner = GenericCycleSimulationAdmissionOwner(
        profiles=(), store=FileSystemCAS(tmp_path / "obligation-cas")
    )
    options = owner._n5_execution_write_options(record)
    expected_edge = input_ref_from_artifact_ref(obligation_ref, role="model_input_obligation_set")
    assert [edge for edge in options.inputs if edge.role == "model_input_obligation_set"] == [
        expected_edge
    ]
    execution_ref = owner._store.put_json(
        record.model_dump(mode="python"), options, canon_spec=_N5_TYPED_CANON
    )
    reopened = parse_generic_cycle_simulation_n5_execution(
        canon.from_canonical_bytes(owner._store.get_bytes(execution_ref))
    )
    assert reopened == record
    assert owner._manifest_matches_record(
        owner._store.get_manifest(execution_ref), execution_ref, options
    )

    result_ref = _artifact_ref("polisyos.runtime.joint_simulation_result", "2")
    with pytest.raises(
        ValidationError,
        match="generic_cycle_simulation_n5_execution_model_input_obligation_binding_invalid",
    ):
        _rehashed_v4_record(
            record,
            status="joint_simulated",
            result_ref=result_ref,
            limitation_code=None,
        )
    with pytest.raises(
        ValidationError,
        match="generic_cycle_simulation_n5_execution_model_input_obligation_binding_invalid",
    ):
        _rehashed_v4_record(record, result_ref=result_ref)
    with pytest.raises(
        ValidationError,
        match="generic_cycle_simulation_n5_execution_model_input_obligation_binding_invalid",
    ):
        _rehashed_v4_record(
            record,
            model_input_obligation_set_ref=obligation_ref.model_copy(
                update={"manifest_profile_sha256": None}
            ),
        )

    legacy_binding = GenericCycleSimulationN5RequestBindingV1(
        request=request,
        request_content_hash=gy_content_hash(request.model_dump(mode="json")),
    )
    v2_payload = _execution_payload(request_binding=legacy_binding)
    v2_payload["model_input_obligation_set_ref"] = obligation_ref.model_dump(mode="python")
    with pytest.raises(ValidationError, match="extra_forbidden"):
        GenericCycleSimulationN5ExecutionV2.model_validate(v2_payload)


def _v5_execution_metadata_case(
    tmp_path: Path,
) -> tuple[FileSystemCAS, GenericCycleSimulationAdmissionOwner, Any, ArtifactRef, ArtifactRef]:
    """Persist schema/manifest fixtures, without claiming source or result replay."""
    original = _request()
    profile = "sha256:" + "b" * 64
    successor_ref = _artifact_ref(MODEL_INPUT_SUCCESSOR_SELECTION_KIND, "a").model_copy(
        update={"manifest_profile_sha256": profile}
    )
    plan = EnginePlan(
        engine_kind="program_graph",
        objective_ref=original.engine_plan[0].objective_ref,
        program_compilation_ref=_artifact_ref("compiler.compile_report", "c").model_copy(
            update={"manifest_profile_sha256": profile}
        ),
        program_semantic_input_bindings_ref=FoundryInputBindingsRef(
            artifact_id="sha256:" + "d" * 64, manifest_profile_sha256=profile
        ),
    )
    request = original.model_copy(update={"engine_plan": (plan,)})
    binding = GenericCycleSimulationN5RequestBindingV2.from_request(request)
    previous = _execution_v3_record(GenericCycleSimulationN5RequestBindingV2.from_request(original))
    payload = previous.model_dump(mode="python", exclude={"content_hash", "schema_version"})
    payload.update(
        schema_version=_N5_EXECUTION_V5_SCHEMA,
        request_binding=binding,
        result_ref=previous.result_ref.model_copy(update={"manifest_profile_sha256": profile}),
        semantic_successor_ref=successor_ref,
        action_job_id="protected-action-job",
    )
    draft = GenericCycleSimulationN5ExecutionV5.model_construct(
        **payload, content_hash="sha256:" + "0" * 64
    )
    record = GenericCycleSimulationN5ExecutionV5.model_validate(
        {**payload, "content_hash": _n5_typed_execution_content_hash(draft)}
    )
    assert "semantic_successor_ref" not in previous.model_dump(mode="python")

    store = FileSystemCAS(tmp_path / "successor-cas")
    owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
    options = owner._n5_execution_write_options(record)
    edge = input_ref_from_artifact_ref(successor_ref, role="semantic_successor")
    assert options.inputs.count(edge) == 1
    assert options.same_input_closure.job_id == record.action_job_id
    assert record.job_id == previous.job_id
    body = record.model_dump(mode="python")
    ref = store.put_json(body, options, canon_spec=_N5_TYPED_CANON, return_selected_profile=True)
    return store, owner, record, ref, successor_ref


def test_v5_execution_requires_independent_successor_and_exact_manifest_edge(
    tmp_path: Path,
) -> None:
    """Reject the same execution bytes with a different selected input edge."""
    store, owner, record, ref, successor_ref = _v5_execution_metadata_case(tmp_path)
    options = owner._n5_execution_write_options(record)
    edge = input_ref_from_artifact_ref(successor_ref, role="semantic_successor")
    body = record.model_dump(mode="python")
    reopened = parse_generic_cycle_simulation_n5_execution(
        canon.from_canonical_bytes(store.get_bytes(ref))
    )
    assert type(reopened) is GenericCycleSimulationN5ExecutionV5
    assert reopened == record

    other_selection = successor_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "e" * 64}
    )
    for expected in (None, other_selection):
        with pytest.raises(
            CycleSubstrateContextOwnerError,
            match="generic_cycle_simulation_n5_semantic_successor_selection_mismatch",
        ):
            owner.resolve_n5_execution(
                ref, expected=record, expected_semantic_successor_ref=expected
            )
    wrong_edge = input_ref_from_artifact_ref(other_selection, role="semantic_successor")
    wrong_options = replace(
        options, inputs=[wrong_edge if row == edge else row for row in options.inputs]
    )
    wrong_ref = store.put_json(
        body, wrong_options, canon_spec=_N5_TYPED_CANON, return_selected_profile=True
    )
    assert wrong_ref.artifact_id == ref.artifact_id
    assert wrong_ref.manifest_profile_sha256 != ref.manifest_profile_sha256
    with pytest.raises(
        CycleSubstrateContextOwnerError,
        match="generic_cycle_simulation_n5_execution_manifest_mismatch",
    ):
        owner.resolve_n5_execution(
            wrong_ref, expected=record, expected_semantic_successor_ref=successor_ref
        )


@pytest.mark.parametrize(
    "fault",
    [None, "missing", "foreign_profile", "ambiguous", "wrong_selection", "replay_removed"],
)
def test_durable_successor_lookup_requires_unique_profile_and_owner_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    """Real CAS metadata selects refs; this test isolates the deeper source replay.

    The served crash/reentry scenario supplies genuine producer output. These
    fixtures prove inventory completeness, exact profiles and the mandatory
    replay call without treating their constructed execution as numerical work.
    """
    from types import SimpleNamespace

    store, owner, record, ref, semantic_ref = _v5_execution_metadata_case(tmp_path)
    expected = GenericN5ExecutionJoinExpectation(
        input_ref=record.input_ref,
        result_ref=None,
        status="simulation_blocked",
        model_input_obligation_set_ref=None,
        n4_source_ref=record.n4_source_ref,
        context_job_ref=record.context_job_ref,
        profile_ref=record.profile_ref,
        child_family_ref=record.n4_child_profile_family_ref,
        child_set_ref=record.n4_child_profile_set_ref,
        profile_selection_ref=record.profile_selection_ref,
        design_problem_ref="sha256:" + "1" * 64,
        outcome_variable=record.outcome_variable,
        cycle_index=1,
        candidate_id=record.candidate_id,
        candidate_atom_hash=record.candidate_atom_hash,
        world_model_record_content_hash=record.world_model_record_content_hash,
        job_id=record.job_id,
        run_id=record.run_id,
        source_run_id=record.source_run_id,
        tenant_id=record.tenant_id,
        cell_id=record.cell_id,
    )
    calls = []

    def replay(selected: ArtifactRef, *, expected: GenericN5ExecutionJoinExpectation) -> Any:
        calls.append(selected)
        assert selected == ref
        assert expected.result_ref == record.result_ref
        assert expected.semantic_successor_ref == semantic_ref
        assert expected.input_ref == record.input_ref
        assert expected.status == "joint_simulated"
        if fault == "replay_removed":
            return SimpleNamespace(status="unavailable", code="missing_result"), None
        return SimpleNamespace(status="resolved", execution=record), object()

    monkeypatch.setattr(owner, "resolve_n5_execution_join_with_result", replay)
    expected_reason = None
    if fault == "missing":
        store = FileSystemCAS(tmp_path / "empty-cas")
        owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
        expected_reason = "generic_n5_recovery_output_not_established"
    elif fault in {"foreign_profile", "ambiguous"}:
        options = owner._n5_execution_write_options(record)
        selected_canon = _N5_TYPED_CANON
        if fault == "foreign_profile":
            options = replace(
                options, producer=options.producer.model_copy(update={"version": "2"})
            )
            expected_reason = "generic_n5_recovery_manifest_mismatch"
        else:
            selected_canon = replace(_N5_TYPED_CANON, max_depth=_N5_TYPED_CANON.max_depth + 1)
            options = replace(options, canon=CanonInfo.from_spec(selected_canon))
            expected_reason = "generic_n5_recovery_output_ambiguous"
        store.put_json(
            record.model_dump(mode="python"),
            options,
            canon_spec=selected_canon,
            return_selected_profile=True,
        )
    elif fault == "wrong_selection":
        semantic_ref = semantic_ref.model_copy(
            update={"manifest_profile_sha256": "sha256:" + "e" * 64}
        )
        expected_reason = "generic_n5_recovery_execution_mismatch"
    elif fault == "replay_removed":
        expected_reason = "missing_result"
    args = {
        "expected": expected,
        "semantic_successor_ref": semantic_ref,
        "action_job_id": record.action_job_id,
    }
    if expected_reason is None:
        assert owner.recover_semantic_successor_execution(**args) == (ref, record)
        assert calls == [ref]
    else:
        with pytest.raises(CycleSubstrateContextOwnerError, match=expected_reason):
            owner.recover_semantic_successor_execution(**args)
        assert calls == ([ref] if fault == "replay_removed" else [])


def test_v3_request_roundtrip_refuses_loss_across_the_complete_any_graph() -> None:
    """Open Any values must survive the actual typed request codec without loss."""
    request = _request()

    class CustomStringKey(str):
        pass

    class StringKeyEnum(StrEnum):
        TYPED = "typed-key"

    unsupported_roundtrips = (
        request.model_copy(
            update={"world_credal_state_before": {"ordered_values": ("low", "high")}}
        ),
        request.model_copy(
            update={"world_credal_state_before": {"embedded_model": request.horizon}}
        ),
        request.model_copy(update={"world_credal_state_before": {"negative_zero": -0.0}}),
        request.model_copy(
            update={
                "world_credal_state_before": {
                    "non_utc_datetime": datetime(
                        2026, 10, 11, 12, tzinfo=timezone(timedelta(hours=2))
                    )
                }
            }
        ),
        request.model_copy(
            update={"world_credal_state_before": {"naive_datetime": datetime(2026, 10, 11, 12)}}
        ),
        request.model_copy(
            update={
                "world_credal_state_before": {"nested": {CustomStringKey("typed-key"): "value"}}
            }
        ),
        request.model_copy(
            update={"world_credal_state_before": {"nested": {StringKeyEnum.TYPED: "value"}}}
        ),
    )
    for candidate in unsupported_roundtrips:
        with pytest.raises(
            ValueError,
            match="generic_cycle_simulation_n5_request_canonical_roundtrip_mismatch",
        ):
            GenericCycleSimulationN5RequestBindingV2.from_request(candidate)

    plain_string_request = request.model_copy(
        update={"world_credal_state_before": {"nested": {"typed-key": "value"}}}
    )
    plain_string_binding = GenericCycleSimulationN5RequestBindingV2.from_request(
        plain_string_request
    )
    retained_keys = plain_string_binding.request.world_credal_state_before["nested"].keys()
    assert list(retained_keys) == ["typed-key"]
    assert all(type(key) is str for key in retained_keys)

    unsupported_value = request.model_copy(
        update={"world_credal_state_before": {"unsupported_set": {"left", "right"}}}
    )
    with pytest.raises(
        ValueError,
        match="generic_cycle_simulation_n5_request_canonical_roundtrip_invalid",
    ):
        GenericCycleSimulationN5RequestBindingV2.from_request(unsupported_value)

    unsupported_object = request.model_copy(
        update={"world_credal_state_before": {"unsupported_object": object()}}
    )
    with pytest.raises(
        ValueError,
        match="generic_cycle_simulation_n5_request_canonical_roundtrip_invalid",
    ):
        GenericCycleSimulationN5RequestBindingV2.from_request(unsupported_object)


def test_v3_binding_rejects_tampered_hash_profile_and_unknown_execution_version() -> None:
    """A typed binding cannot be detached from its request or declared canon profile."""
    binding = GenericCycleSimulationN5RequestBindingV2.from_request(_request())
    tampered = binding.model_dump(mode="python")
    tampered["request_content_hash"] = "sha256:" + "f" * 64
    with pytest.raises(
        ValidationError,
        match="generic_cycle_simulation_n5_request_content_hash_mismatch",
    ):
        GenericCycleSimulationN5RequestBindingV2.model_validate(tampered)

    wrong_profile = binding.model_dump(mode="python")
    wrong_profile["canon_profile_id"] = "polisyos.core.canon.json@0.2.0:sha256:" + "0" * 64
    with pytest.raises(ValidationError):
        GenericCycleSimulationN5RequestBindingV2.model_validate(wrong_profile)

    with pytest.raises(
        ValueError,
        match="generic_cycle_simulation_n5_execution_schema_unsupported",
    ):
        parse_generic_cycle_simulation_n5_execution(
            {"schema_version": "policyos.runtime.generic_cycle_simulation_n5_execution.v99"}
        )


def test_typed_request_binding_includes_explicit_ncm_optins_and_keeps_legacy_none_shape() -> None:
    request = _request()
    legacy_binding = GenericCycleSimulationN5RequestBindingV2.from_request(request)
    legacy_body = request.model_dump(mode="json")
    assert legacy_body["evidence_state"] is None
    assert "comparator_profile" not in legacy_body

    outcome = request.selected_outcomes[0]
    opted_request = request.model_copy(
        update={
            "horizon": HorizonSpec(start=0, end=0, step=1),
            "evidence_state": {outcome: request.baseline_state[outcome]},
            "comparator_profile": NCMConditionalComparatorProfile(
                outcome_units={outcome: "synthetic_unit"}
            ),
        }
    )
    opted_binding = GenericCycleSimulationN5RequestBindingV2.from_request(opted_request)
    assert opted_binding.request_content_hash != legacy_binding.request_content_hash
    assert opted_binding.request.evidence_state == {outcome: request.baseline_state[outcome]}
    assert opted_binding.request.comparator_profile is not None
    assert opted_binding.request.comparator_profile.outcome_units == {outcome: "synthetic_unit"}


def test_generic_n5_rejects_instance_shadowing_of_canonical_port() -> None:
    """A test/custom callable cannot pass as the runtime N5 producer."""
    port = JointSimulationPort()

    def shadowed_call(**_kwargs: object) -> None:
        return None

    port.__dict__["__call__"] = shadowed_call
    issue = _generic_n5_canonical_port_issue(
        port,
        owner=object(),  # type: ignore[arg-type]
        handoff=object(),  # type: ignore[arg-type]
        child_selection=None,
        child_set_ref=None,
        artifact_store=object(),  # type: ignore[arg-type]
        cycle_substrate_context=None,
    )
    if issue != "generic_cycle_simulation_canonical_n5_port_required":
        pytest.fail("N5 refused to reject the instance-shadowed port")


def test_generic_n5_receiver_guard_consumes_whole_owner_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admit the stock receiver, while real config/dispatch mutations stay refused.

    This checks the receiver guard; the served native test separately establishes
    the actual source, simulation, persistence and public-reader properties.
    """
    from polisyos.runtime.quality import n5_execution_basis
    from tests.unit.runtime.quality.test_generation_cycle import (
        _generic_n5_scope_owner_and_handoff,
        _generic_n5_scoped_source_case,
    )

    case = _generic_n5_scoped_source_case(tmp_path, tenant_id="tenant-receiver-guard")
    owner, handoff, _profile = _generic_n5_scope_owner_and_handoff(case)
    port = JointSimulationPort(
        artifact_store=case["store"],
        cycle_substrate_context=case["context"],
        generic_cycle_simulation_admission_owner=owner,
        generic_cycle_simulation_handoff=handoff,
    )

    def issue() -> str | None:
        return _generic_n5_canonical_port_issue(
            port,
            owner=owner,
            handoff=handoff,
            child_selection=None,
            child_set_ref=None,
            artifact_store=case["store"],
            cycle_substrate_context=case["context"],
        )

    controller = port._controller
    assert issue() is None
    # Constructor-owned scratch state is not an executable override or a
    # different numerical quantity. An instance-key allowlist conflates these.
    controller._extra_unconsumed_diagnostic = None
    assert issue() is None
    del controller._extra_unconsumed_diagnostic

    prepared = controller._prepared_configuration
    original_settings = controller._settings
    changed = original_settings.model_copy(update={"disable_coupling_gate": True})
    try:
        controller._settings = changed
        assert issue() == "generic_cycle_simulation_canonical_n5_controller_required"
        # Changing preparation and alias together must still fail the current
        # default production quantity, rather than laundering their equality.
        controller._prepared_configuration = prepared.model_copy(
            update={"runtime_settings": changed}
        )
        assert issue() == "generic_cycle_simulation_canonical_n5_controller_required"
    finally:
        controller._prepared_configuration = prepared
        controller._settings = original_settings
    assert issue() is None

    controller.__dict__["_select_engine"] = lambda _request: None
    assert issue() == "generic_cycle_simulation_canonical_n5_controller_required"
    del controller.__dict__["_select_engine"]
    port.__dict__["_resolve_joint_simulation_ncm"] = lambda **_kwargs: None
    assert issue() == "generic_cycle_simulation_canonical_n5_port_required"
    with monkeypatch.context() as removed:
        removed.setattr(n5_execution_basis, "_default_receiver_protocol", lambda _receiver: None)
        assert issue() is None, "removing the real dispatch gate must defeat the refusal oracle"
    assert issue() == "generic_cycle_simulation_canonical_n5_port_required"
    del port.__dict__["_resolve_joint_simulation_ncm"]
    assert issue() is None


def test_generic_request_binding_without_source_refs_cannot_enter_n8() -> None:
    """A detached request marker is not a generic source chain."""
    request = _request()
    binding = GenericCycleSimulationN5RequestBindingV1(
        request=request,
        request_content_hash=gy_content_hash(request.model_dump(mode="json")),
    )
    with pytest.raises(
        ValidationError,
        match="generic_cycle_simulation_request_binding_without_source_refs",
    ):
        SimulationPortObservation(
            candidate_id="candidate-test",
            status="joint_simulated",
            generic_n5_request_binding=binding,
        )


@pytest.mark.parametrize(
    ("tenant_id", "cell_id", "expected_scope_error"),
    [
        ("tenant-scoped", "generic-n5-replay-cell", None),
        (
            "tenant-foreign",
            "generic-n5-replay-cell",
            "generation_source_owner_profile_mismatch",
        ),
        (
            "tenant-scoped",
            "cell-foreign",
            "generation_source_owner_profile_mismatch",
        ),
    ],
)
def test_generic_n5_execution_replay_loads_the_actual_source_in_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tenant_id: str,
    cell_id: str,
    expected_scope_error: str | None,
) -> None:
    """N5 replay opens real N4 CAS bytes under the persisted tenant/cell identity."""
    from dataclasses import replace

    from polisyos.runtime.quality import design_generation as n4
    from polisyos.runtime.quality.cycle_substrate import (
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
    )
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceHandoff,
        GenerationSourceRepository,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationN5ExecutionV1,
        GenericCycleSimulationN5InputV1,
    )
    from tests.unit.runtime.quality.test_cycle_substrate import _cycle_context
    from tests.unit.runtime.quality.test_design_generation import _test_design_problem

    problem = _test_design_problem()
    context = _cycle_context(
        domain=problem.domain,
        design_problem_ref=cycle_job_design_problem_ref(problem),
    )
    context_job_ref = _artifact_ref("runtime.quality.cycle_substrate_context_job", "1")
    profile_ref = _artifact_ref("runtime.quality.generic_cycle_simulation_profile", "2")
    store = FileSystemCAS(tmp_path / "generic-n5-replay-source-cas")
    run_id = "generic-n5-replay-run"
    source_run_id = "generic-n5-replay-source-run"
    job_id = "generic-n5-replay-job"
    source_cell_id = "generic-n5-replay-cell"
    source_tenant_id = "tenant-scoped"
    result = n4.GenerationUnderAResult(
        status="generation_unavailable",
        design_problem_ref=cycle_job_design_problem_ref(problem),
        model_id="synthetic-c2",
        preflight=n4.ModelProfilePreflight(
            status="gateway_unavailable",
            model_id="synthetic-c2",
        ),
        diversity_report=n4.GenerationDiversityReport(
            min_required=1,
            candidate_count=0,
            unique_diversity_key_count=0,
        ),
    )
    source_ref = GenerationSourceRepository(store).persist_ref(
        run_id=source_run_id,
        cycle_index=0,
        problem=problem,
        organ=replace(result.as_organ_run(), cycle_substrate_context=context),
        execution_scope="contract_testing",
        job_id=job_id,
        expected_run_id=run_id,
        tenant_id=source_tenant_id,
        cell_id=source_cell_id,
        context_job_ref=context_job_ref,
        profile_ref=profile_ref,
    )
    input_record = GenericCycleSimulationN5InputV1.model_construct(
        job_id=job_id,
        run_id=run_id,
        source_run_id=source_run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        design_problem_ref=cycle_job_design_problem_ref(problem),
        cycle_index=0,
        n4_source_ref=source_ref,
        n4_child_profile_family_ref=None,
        n4_child_profile_set_ref=None,
        child_selection=None,
        context_job_ref=context_job_ref,
        profile_ref=profile_ref,
        profile=object(),
        candidate_id="candidate_0123456789abcdef",
        candidate_atom_hash="sha256:" + "3" * 64,
        outcome_variable="controlled-outcome",
        n5=object(),
        content_hash="sha256:" + "4" * 64,
    )
    record = GenericCycleSimulationN5ExecutionV1.model_construct(
        status="simulation_blocked",
        job_id=job_id,
        run_id=run_id,
        source_run_id=source_run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        input_ref=_artifact_ref("runtime.quality.generic_cycle_simulation_n5_input", "5"),
        result_ref=None,
        n4_source_ref=source_ref,
        n4_child_profile_family_ref=None,
        n4_child_profile_set_ref=None,
        child_selection=None,
        context_job_ref=context_job_ref,
        profile_ref=profile_ref,
        profile_selection_ref=cycle_job_profile_selection_ref(problem),
        world_model_record_content_hash=context.world_model_record.content_hash,
        candidate_id=input_record.candidate_id,
        candidate_atom_hash=input_record.candidate_atom_hash,
        outcome_variable=input_record.outcome_variable,
        limitation_code="controlled-source-load-test",
        content_hash="sha256:" + "6" * 64,
    )
    owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)

    class _AfterSourceLoadError(Exception):
        pass

    def stop_after_source_load(*_args: object, **_kwargs: object) -> object:
        raise _AfterSourceLoadError

    monkeypatch.setattr(owner, "resolve_profile_historical", stop_after_source_load)
    observed_loads: list[dict[str, object]] = []
    original_load = GenerationSourceRepository.load

    def recording_load(
        repository: GenerationSourceRepository,
        ref: ArtifactRef | str,
        *,
        run_id: str,
        expected_run_id: str | None = None,
        expected_job_id: str | None = None,
        expected_tenant_id: str | None = None,
        expected_cell_id: str | None = None,
        context_job_ref: ArtifactRef | None = None,
        profile_ref: ArtifactRef | None = None,
        n4_child_profile_family_ref: ArtifactRef | None = None,
    ) -> GenerationSourceHandoff:
        observed_loads.append(
            {
                "expected_tenant_id": expected_tenant_id,
                "expected_cell_id": expected_cell_id,
            }
        )
        return original_load(
            repository,
            ref,
            run_id=run_id,
            expected_run_id=expected_run_id,
            expected_job_id=expected_job_id,
            expected_tenant_id=expected_tenant_id,
            expected_cell_id=expected_cell_id,
            context_job_ref=context_job_ref,
            profile_ref=profile_ref,
            n4_child_profile_family_ref=n4_child_profile_family_ref,
        )

    monkeypatch.setattr(GenerationSourceRepository, "load", recording_load)

    if expected_scope_error is None:
        with pytest.raises(_AfterSourceLoadError):
            owner._replay_n5_execution_sources(record, input_record)
    else:
        with pytest.raises(ValueError, match=expected_scope_error):
            owner._replay_n5_execution_sources(record, input_record)

    assert len(observed_loads) == 1
    assert observed_loads[0]["expected_tenant_id"] == tenant_id
    assert observed_loads[0]["expected_cell_id"] == cell_id


def test_generic_profile_join_refuses_v5_context_without_exact_selected_ncm_view(
    tmp_path: Path,
) -> None:
    """A current V5 source context joins only to its exact immutable N5 profile."""

    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.ir.analytics.ncm import (
        candidate_ncm_spec_from_declaration,
        persist_ncm_spec,
    )
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationContextInputs,
        CandidateSimulationSyntheticModelDeclarationV1,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CandidateLeverEvidence,
        build_candidate_cycle_substrate_context,
        cycle_job_profile_selection_ref,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleN5RequestProfileV1,
        GenericCycleSimulationProfileV1,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import HorizonSpec
    from polisyos.runtime.quality.substrate_registry import (
        DEFAULT_L2_SCHOLAR_KG_PATH,
        persist_substrate_registry,
    )
    from polisyos.runtime.quality.world_model_record import (
        derive_candidate_scenario_world_model_record,
        persist_world_model_record,
        world_model_artifact_views,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        _authenticated_fixture_scope,
        build_candidate_cycle_substrate_owner_fixture,
    )
    from tests._helpers.controlled_candidate_profile import (
        _capture_controlled_skg_source,
        _materialize_controlled_world_model_record,
    )

    def hash_model(model_type: type[Any], fields: dict[str, Any]) -> Any:
        draft = model_type.model_construct(
            **fields,
            content_hash="sha256:" + "0" * 64,
        )
        body = draft.model_dump(mode="json", exclude={"content_hash"})
        return model_type.model_validate({**body, "content_hash": gy_content_hash(body)})

    fixture = build_candidate_cycle_substrate_owner_fixture(tmp_path)
    seed_context = fixture.context
    problem = fixture.resolved_context_job.problem
    tenant_id = "tenant-candidate-source-profile-fixture"
    cell_id = "cell-candidate-source-profile-fixture"
    with _authenticated_fixture_scope(tenant_id=tenant_id, cell_id=cell_id):
        registry_ref = persist_substrate_registry(
            fixture.artifact_store,
            seed_context.substrate_registry,
        )
    declaration_fields = {
        "profile_config_ref": "runtime-config:b27-v5-n5-composition",
        "profile_content_hash": gy_content_hash("controlled-v5-profile"),
        "profile_selection_ref": cycle_job_profile_selection_ref(problem),
        "target_world_slot": problem.candidate_lever_space.candidate_levers[0].target_slot,
        "outcome_variable": problem.outcome_of_interest.target_variable,
        "target_unit_id": "synthetic_score",
        "outcome_unit_id": "synthetic_score",
        "target_baseline": 0.0,
        "outcome_baseline": 0.0,
        "outcome_per_target_unit": 0.5,
        "outcome_noise_stddev": 0.01,
        "assumption": "declared_candidate_scm_not_empirically_grounded",
    }
    declaration = hash_model(CandidateSimulationSyntheticModelDeclarationV1, declaration_fields)
    ncm = candidate_ncm_spec_from_declaration(declaration)
    selected_skg_source = _capture_controlled_skg_source(fixture.root / DEFAULT_L2_SCHOLAR_KG_PATH)
    with _authenticated_fixture_scope(tenant_id=tenant_id, cell_id=cell_id):
        ncm_ref = ArtifactRef.model_validate(
            persist_ncm_spec(ensure_ir_artifact_store(fixture.artifact_store), ncm).model_dump(
                mode="python"
            )
        )
        materialized_world = _materialize_controlled_world_model_record(
            source_world_model_record=seed_context.world_model_record,
            artifact_store=fixture.artifact_store,
            tmp_path=tmp_path / "materialized-generic-profile",
            source_root=fixture.root,
            substrate_registry=seed_context.substrate_registry,
            selected_registry_entry_hashes=seed_context.selected_registry_entry_hashes,
            substrate_registry_ref=registry_ref,
            policy_slot_ids=(declaration.target_world_slot, declaration.outcome_variable),
            selected_skg_source=selected_skg_source,
            tenant_id=tenant_id,
            cell_id=cell_id,
            ncm_view_refs=(ncm_ref,),
            candidate_baseline_state={
                declaration.target_world_slot: declaration.target_baseline,
                declaration.outcome_variable: declaration.outcome_baseline,
            },
            candidate_outcome_state_paths={
                # Explicit scalar fixture aliases onto real GlobalState fields;
                # no physical measurement or educational semantics are asserted.
                declaration.target_world_slot: "market.total_demand",
                declaration.outcome_variable: "market.total_supply",
            },
        )
        world = derive_candidate_scenario_world_model_record(
            materialized_world,
            ncm_artifact_ref=ncm_ref,
            declaration_content_hash=declaration.content_hash,
            substrate_registry_view_ref=registry_ref,
        )
        world_ref = persist_world_model_record(fixture.artifact_store, world)
    views = world_model_artifact_views(world)
    assert views.substrate_registry_ref == registry_ref
    assert views.ncm_refs == (ncm_ref,)

    context = build_candidate_cycle_substrate_context(
        fixture.root,
        problem=problem,
        world_model_record=world,
        substrate_registry=seed_context.substrate_registry,
    )
    assert context.source_profile is not None
    assert context.source_profile.source_currentness_status == "not_established"
    assert context.candidate_levers

    def build_profile(
        *,
        candidate_levers: tuple[CandidateLeverEvidence, ...] = (),
        selected_ncm_ref: ArtifactRef = ncm_ref,
        context_inputs_override: CandidateSimulationContextInputs | None = None,
    ) -> GenericCycleSimulationProfileV1:
        inputs = context_inputs_override or CandidateSimulationContextInputs(
            substrate_registry=context.substrate_registry,
            selected_registry_entry_hashes=context.selected_registry_entry_hashes,
            world_model_record=world,
            intervention_substrate=context.intervention_substrate,
            candidate_levers=candidate_levers,
            transport_context=None,
            source_pack_content_hash=gy_content_hash("reusable-profile-source-pack"),
            substrate_input_content_hash=gy_content_hash("reusable-profile-substrate-input"),
        )
        fields = {
            "profile_id": "generic-profile-v5-composition-test",
            "profile_selection_ref": cycle_job_profile_selection_ref(problem),
            "profile_selection_kind": "problem",
            "world_model_record_ref": world_ref,
            "substrate_registry_ref": registry_ref,
            "selected_ncm_ref": selected_ncm_ref,
            "context_inputs": inputs,
            "n5": GenericCycleN5RequestProfileV1(
                budget_ref="budget://profile-join-test",
                horizon=HorizonSpec(start=0, end=0, step=1),
                baseline_state={problem.outcome_of_interest.target_variable: 0.0},
            ),
            "limitations": (
                "controlled_inputs_only",
                "currentness_not_established",
                "n5_simulation_not_world_evidence",
                "n9_not_admitted",
                "s8_blocked",
                "source_truth_not_established",
            ),
        }
        return hash_model(GenericCycleSimulationProfileV1, fields)

    profile = build_profile()
    assert profile.selected_ncm_ref.manifest_profile_sha256 is not None
    owner = GenericCycleSimulationAdmissionOwner(profiles=(profile,), store=fixture.artifact_store)
    with _authenticated_fixture_scope(tenant_id=tenant_id, cell_id=cell_id):
        owner._verify_default_ncm(profile.selected_ncm_ref)
    assert (
        context.substrate_input_content_hash != profile.context_inputs.substrate_input_content_hash
    )
    assert context.source_pack_content_hash != profile.context_inputs.source_pack_content_hash
    assert GenericCycleSimulationAdmissionOwner.context_matches_profile(context, profile, problem)

    # A declared generic row has a different context binding and cannot be
    # silently replaced by the source owner's cycle-bound row.
    generic_context = GenericCycleSimulationAdmissionOwner.context_for_profile(profile, problem)
    current_row = context.candidate_levers[0]
    declared_row = current_row.model_copy(
        update={
            "context_binding_hash": generic_context.context_binding_hash,
            "substrate_input_content_hash": generic_context.substrate_input_content_hash,
        }
    )
    declared_profile = build_profile(candidate_levers=(declared_row,))
    assert not GenericCycleSimulationAdmissionOwner.context_matches_profile(
        context,
        declared_profile,
        problem,
    )
    changed_ncm = ArtifactRef.model_validate(
        {
            **ncm_ref.model_dump(mode="python"),
            "artifact_id": "sha256:" + "9" * 64,
        }
    )
    assert not GenericCycleSimulationAdmissionOwner.context_matches_profile(
        context,
        build_profile(selected_ncm_ref=changed_ncm),
        problem,
    )
    mismatched_l6_inputs = profile.context_inputs.model_copy(
        update={"intervention_substrate": None}
    )
    assert not GenericCycleSimulationAdmissionOwner.context_matches_profile(
        context,
        build_profile(context_inputs_override=mismatched_l6_inputs),
        problem,
    )

    revised_problem = problem.model_copy(
        update={
            "runtime_hints": {
                **problem.runtime_hints,
                "generation_cycle_grammar": ("seed", "counterexample_driven"),
                "generation_cycle_revision": {"revision_strategy": "counterexample"},
            }
        }
    )
    assert cycle_job_profile_selection_ref(revised_problem) == profile.profile_selection_ref
    assert not GenericCycleSimulationAdmissionOwner.context_matches_profile(
        context,
        profile,
        revised_problem,
    )
    revised_context = build_candidate_cycle_substrate_context(
        fixture.root,
        problem=revised_problem,
        world_model_record=context.world_model_record,
        substrate_registry=context.substrate_registry,
    )
    assert revised_context.design_problem_ref != context.design_problem_ref
    assert revised_context.substrate_input_content_hash != context.substrate_input_content_hash
    assert revised_context.candidate_levers != context.candidate_levers
    from polisyos.runtime.quality.generation_cycle import (
        _cycle_substrate_revision_scope_projection,
    )

    assert _cycle_substrate_revision_scope_projection(revised_context) == (
        _cycle_substrate_revision_scope_projection(context)
    )
    assert GenericCycleSimulationAdmissionOwner.context_matches_profile(
        revised_context,
        profile,
        revised_problem,
    )
    assert not GenericCycleSimulationAdmissionOwner.context_matches_profile(
        revised_context,
        declared_profile,
        revised_problem,
    )


def test_generic_owner_join_distinguishes_selected_mismatch_from_unknown_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selected record cannot be paired with another cycle or result reference."""
    binding = GenericCycleSimulationN5RequestBindingV2.from_request(_request())
    original = _execution_v3_record(binding)
    selected_input = original.input_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "a" * 64}
    )
    assert original.result_ref is not None
    selected_result = original.result_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "b" * 64}
    )
    draft = original.model_copy(update={"input_ref": selected_input, "result_ref": selected_result})
    record = GenericCycleSimulationN5ExecutionV3.model_validate(
        {
            **draft.model_dump(mode="python", exclude={"content_hash"}),
            "content_hash": _n5_typed_execution_content_hash(draft),
        }
    )
    store = FileSystemCAS(tmp_path / "typed-owner-join")
    owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
    ref = store.put_json(
        record.model_dump(mode="python"),
        owner._n5_execution_write_options(record),
        canon_spec=_N5_TYPED_CANON,
        return_selected_profile=True,
    )
    expectation = GenericN5ExecutionJoinExpectation(
        input_ref=record.input_ref,
        result_ref=record.result_ref,
        status=record.status,
        model_input_obligation_set_ref=getattr(record, "model_input_obligation_set_ref", None),
        n4_source_ref=record.n4_source_ref,
        context_job_ref=record.context_job_ref,
        profile_ref=record.profile_ref,
        child_family_ref=record.n4_child_profile_family_ref,
        child_set_ref=record.n4_child_profile_set_ref,
        profile_selection_ref=record.profile_selection_ref,
        design_problem_ref="sha256:" + "f" * 64,
        outcome_variable=record.outcome_variable,
        cycle_index=0,
        candidate_id=record.candidate_id,
        candidate_atom_hash=record.candidate_atom_hash,
        world_model_record_content_hash=record.world_model_record_content_hash,
        job_id=record.job_id,
        run_id=record.run_id,
        source_run_id=record.source_run_id,
        tenant_id=record.tenant_id,
        cell_id=record.cell_id,
    )
    expectation_payload = expectation.model_dump(mode="python")
    del expectation_payload["model_input_obligation_set_ref"]
    with pytest.raises(ValidationError, match="model_input_obligation_set_ref"):
        GenericN5ExecutionJoinExpectation.model_validate(expectation_payload)
    for change in (
        {"job_id": "foreign-job"},
        {"run_id": "foreign-run"},
        {"candidate_id": "foreign-candidate"},
        {"tenant_id": "foreign-tenant"},
        {
            "input_ref": ArtifactRef.model_validate(
                {**selected_input.model_dump(mode="json"), "artifact_id": "sha256:" + "c" * 64}
            )
        },
        {
            "result_ref": ArtifactRef.model_validate(
                {**selected_result.model_dump(mode="json"), "artifact_id": "sha256:" + "d" * 64}
            )
        },
    ):
        outcome = owner.resolve_n5_execution_join(
            ref, expected=expectation.model_copy(update=change)
        )
        if "tenant_id" in change:
            assert outcome.status == "invalid"
            assert outcome.code == "generic_n5_execution_scope_refused"
        else:
            assert outcome.status == "mismatch"
        assert outcome.execution is None

    missing = ArtifactRef.model_validate(
        {**ref.model_dump(mode="json"), "artifact_id": "sha256:" + "e" * 64}
    )
    assert owner.resolve_n5_execution_join(missing, expected=expectation).status == "unavailable"
    # A structurally correct record with unavailable dependencies is not proof
    # that the full owner replay succeeded.
    unknown = owner.resolve_n5_execution_join(ref, expected=expectation)
    assert unknown.status in {"unavailable", "not_established"}
    assert unknown.execution is None

    from polisyos.core.artifacts import ArtifactOwnershipError
    from polisyos.core.artifacts.ownership import (
        ArtifactPublicReadClosureUnavailableError,
        ArtifactReadOnlyUnavailableError,
        ArtifactTransactionPendingError,
    )

    errors = (
        (ArtifactReadOnlyUnavailableError("source unavailable"), "unavailable"),
        (
            ArtifactTransactionPendingError(record.input_ref.artifact_id, surface="manifest"),
            "unavailable",
        ),
        (ArtifactPublicReadClosureUnavailableError("record", operation="read"), "unavailable"),
    )
    for error, expected_status in errors:

        def refuse_manifest(*args: Any, _error: Exception = error, **kwargs: Any) -> bytes:
            del args, kwargs
            raise _error

        with monkeypatch.context() as scope:
            scope.setattr(store, "get_raw_manifest_bytes", refuse_manifest)
            observed = owner.resolve_n5_execution_join(ref, expected=expectation)
        assert observed.status == expected_status
        assert observed.execution is None

    from polisyos.runtime.http.errors import RuntimeDependencyUnavailableError

    # The actual owner refusal, including an explicit backend wrapper, is never
    # converted to an invalid/unavailable join. Typed owner unavailability is
    # still a candidate limitation despite being an ownership-error subtype.
    for cause in (
        ArtifactOwnershipError("foreign tenant"),
        PermissionError("backing store permission"),
        ArtifactReadOnlyUnavailableError("source unavailable"),
    ):

        def wrapped_manifest(*args: Any, _cause: Exception = cause, **kwargs: Any) -> bytes:
            del args, kwargs
            raise RuntimeDependencyUnavailableError("backend") from _cause

        with monkeypatch.context() as scope:
            scope.setattr(store, "get_raw_manifest_bytes", wrapped_manifest)
            if isinstance(cause, ArtifactReadOnlyUnavailableError):
                assert owner.resolve_n5_execution_join(ref, expected=expectation).status == (
                    "unavailable"
                )
            else:
                with pytest.raises(type(cause)) as refusal:
                    owner.resolve_n5_execution_join(ref, expected=expectation)
                assert refusal.value is cause


def test_n8_input_read_distinguishes_wrapped_owner_denial_from_unavailability() -> None:
    """N8 preserves a selected input refusal before its owner join is available."""
    from types import SimpleNamespace

    from polisyos.core.artifacts import ArtifactOwnershipError
    from polisyos.core.artifacts.ownership import ArtifactReadOnlyUnavailableError
    from polisyos.runtime.http.errors import RuntimeDependencyUnavailableError
    from polisyos.runtime.quality.generation_cycle import _replay_generic_n5_observation

    marker = object()
    simulation = SimpleNamespace(
        generic_n4_source_ref=marker,
        generic_context_job_ref=marker,
        generic_profile_ref=marker,
        generic_n4_child_profile_family_ref=None,
        generic_n4_child_profile_set_ref=None,
        generic_n5_input_ref=marker,
        generic_n5_execution_ref=marker,
        generic_profile_selection_ref=marker,
        generic_n5_request_binding=None,
    )

    class RefusingOwner:
        def __init__(self, cause: Exception) -> None:
            self.cause = cause

        def get_raw_manifest_bytes(self, _ref: object) -> bytes:
            raise RuntimeDependencyUnavailableError("backend") from self.cause

        def get_manifest(self, _ref: object) -> object:
            raise AssertionError("raw selected view failed before typed manifest")

        def get_bytes(self, _ref: object) -> bytes:
            raise AssertionError("raw selected view failed before payload")

    def read(cause: Exception) -> str | None:
        return _replay_generic_n5_observation(
            simulation=simulation,  # type: ignore[arg-type]
            candidate=object(),
            problem=object(),  # type: ignore[arg-type]
            world_model_record_content_hash="sha256:" + "0" * 64,
            artifact_store=RefusingOwner(cause),  # type: ignore[arg-type]
            cycle_index=0,
            handoff=None,
            child_selection=None,
            verified_scope=None,
            source_run_id=None,
        )[0]

    assert read(ArtifactOwnershipError("owner denied")) == (
        "generic_cycle_simulation_artifact_scope_refused"
    )
    assert read(ArtifactReadOnlyUnavailableError("source unavailable")) == (
        "n5_execution_request_provenance_not_established"
    )
    with pytest.raises(PermissionError):
        read(PermissionError("filesystem permission"))
    unavailable = ArtifactReadOnlyUnavailableError("reader unavailable")
    unavailable.__cause__ = ArtifactOwnershipError("nested owner denial")
    assert read(unavailable) == "generic_cycle_simulation_artifact_scope_refused"
    unavailable.__cause__ = PermissionError("nested filesystem permission")
    with pytest.raises(PermissionError):
        read(unavailable)


@pytest.mark.asyncio
async def test_committed_execution_readback_retries_only_real_cas_wait_without_rewriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use actual source/CAS codecs; no numerical controller or new permit runs."""
    import sys
    import time

    from polisyos.common.canonical_profile import CanonicalProfileRefusalError
    from polisyos.core.artifacts import ArtifactIntegrityError, load_core_json_artifact
    from polisyos.core.artifacts.ownership import ArtifactOwnershipError
    from polisyos.runtime.http.resilience import (
        _BlockingDependencyWaitTimeoutError,
        build_runtime_cas_guard,
    )
    from polisyos.runtime.quality import generic_simulation_admission as admission_module
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleController,
        GenerationCycleError,
        _JointSimulationBindingMismatchError,
        _JointSimulationProduction,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        _N5_EXECUTION_KIND,
        GenericN5ExecutionJoinExpectation,
        _GenericN5ExecutionReadbackTimeoutError,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationHorizonController
    from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient
    from tests.unit.runtime.quality.test_cycle_substrate import _authenticated_tenant_scope

    numerical_calls = []

    def no_numerical_work(*_args, **_kwargs):
        numerical_calls.append("forbidden")
        raise AssertionError("readback must never rerun N5")

    monkeypatch.setattr(JointSimulationHorizonController, "run", no_numerical_work)
    case = await _prepare_generic_facade_owner_case(tmp_path, monkeypatch)
    store, owner = case["store"], case["owner"]
    monkeypatch.setattr(GatewayLLMClient, "generate", no_numerical_work)
    monkeypatch.setattr(GatewayLLMClient, "generate_stream", no_numerical_work)
    monkeypatch.setattr(
        GenericCycleSimulationAdmissionOwner,
        "prepare_initial_method_input_request",
        no_numerical_work,
    )
    guard = build_runtime_cas_guard()
    assert guard._timeout_seconds == 1.5

    def slow_read():
        time.sleep(1.6)

    try:
        with pytest.raises(_BlockingDependencyWaitTimeoutError) as timed:
            guard.run(slow_read)
        wait = timed.value
    finally:
        guard.close()
    assert wait.dependency == "content_addressed_storage"
    writes = []
    verify_reads = []
    put = store.put_json
    verify = owner._verify_json_artifact
    remaining = 0
    failure = "wait"
    lose_write_ack = False
    damaged = []

    def track_write(value, options, **kwargs):
        ref = put(value, options, **kwargs)
        if options.kind == _N5_EXECUTION_KIND:
            writes.append(ref)
            if lose_write_ack:
                raise OSError("controlled_unknown_write_ack")
        return ref

    def fail_selected_read(ref, *, expected_kind):
        nonlocal remaining
        if expected_kind != _N5_EXECUTION_KIND:
            return verify(ref, expected_kind=expected_kind)
        # Count starts of the two COMPLETE pure-readback attempts. Nested
        # consumer verifications still execute, but are not new proof attempts.
        if sys._getframe(1).f_code is not owner._readback_written_n5_execution.__code__:
            return verify(ref, expected_kind=expected_kind)
        verify_reads.append(ref)
        if remaining:
            remaining -= 1
            if failure == "wait":
                raise wait
            if failure == "wrapped_wait":
                # Controlled wrapper, not a diagnosis of the historical R5 failure.
                raise GenerationCycleError(
                    "joint_simulation_semantic_sources_unavailable"
                ) from wait
            if failure == "source_refusal_wait":
                raise GenerationCycleError(
                    "joint_simulation_semantic_sources_unavailable",
                    source_refusal_code="artifact_profile_mismatch",
                ) from wait
            if failure == "missing_source_field":
                malformed_wrapper = GenerationCycleError(
                    "joint_simulation_semantic_sources_unavailable"
                )
                del malformed_wrapper.__dict__["source_refusal_code"]
                raise malformed_wrapper from wait
            if failure == "semantic_wait":
                raise GenerationCycleError("joint_simulation_result_integrity_invalid") from wait
            if failure == "arbitrary_wait":
                raise ValueError("controlled_semantic_refusal") from wait
            if failure == "context_only":
                contextual = GenerationCycleError("joint_simulation_semantic_sources_unavailable")
                contextual.__context__ = wait
                raise contextual
            if failure == "binding_wait":
                raise _JointSimulationBindingMismatchError(
                    "joint_simulation_semantic_sources_unavailable"
                ) from wait
            if failure == "cycle":
                cyclic = GenerationCycleError("joint_simulation_semantic_sources_unavailable")
                cyclic.__cause__ = cyclic
                raise cyclic
            if failure == "deep":
                chained = wait
                for _ in range(7):
                    parent = GenerationCycleError("joint_simulation_semantic_sources_unavailable")
                    parent.__cause__ = chained
                    chained = parent
                raise chained
            if failure == "subclass_wait":

                class UntrustedWaitError(_BlockingDependencyWaitTimeoutError):
                    pass

                raise UntrustedWaitError("content_addressed_storage", diagnostic=wait.diagnostic())
            if failure == "ownership_wait":
                raise ArtifactOwnershipError("controlled_owner_denial") from wait
            if failure == "integrity_wait":
                raise ArtifactIntegrityError("controlled_integrity_refusal") from wait
            if failure == "codec_wait":
                raise CanonicalProfileRefusalError("canon_profile_absent") from wait
            if failure == "absent_wait":
                raise FileNotFoundError("controlled_absence") from wait
            if failure == "wrapped_ownership_wait":
                denial = ArtifactOwnershipError("controlled_owner_denial")
                denial.__cause__ = wait
                raise GenerationCycleError(
                    "joint_simulation_semantic_sources_unavailable"
                ) from denial
            if failure == "wrong_code":
                noncanonical = _BlockingDependencyWaitTimeoutError(
                    "content_addressed_storage", diagnostic=wait.diagnostic()
                )
                noncanonical.code = "not_the_canonical_cas_timeout"
                raise noncanonical
            if failure == "fake":
                fake = RuntimeError("not a real wait timeout")
                fake.code = "content_addressed_storage_timeout"
                raise fake
            if failure == "profile":
                return verify(
                    ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64}),
                    expected_kind=expected_kind,
                )
            if failure == "foreign":
                with _authenticated_tenant_scope(tenant_id="foreign-owner", cell_id="foreign"):
                    return verify(ref, expected_kind=expected_kind)
            if failure == "corrupt":
                path = store._target._paths(ref.artifact_id)[0]
                damaged.append((path, path.read_bytes()))
                path.write_bytes(b"not the committed payload")
        return verify(ref, expected_kind=expected_kind)

    def persist():
        return owner.persist_n5_execution(
            input_ref=case["input_ref"],
            input_record=case["input_record"],
            result_ref=None,
            request_binding=binding,
            status="simulation_blocked",
            limitation_code="test_no_numerical_run",
            world_model_record_content_hash=case[
                "input_record"
            ].profile.context_inputs.world_model_record.content_hash,
        )

    monkeypatch.setattr(store, "put_json", track_write)
    monkeypatch.setattr(owner, "_verify_json_artifact", fail_selected_read)
    with _authenticated_tenant_scope(tenant_id=case["tenant_id"], cell_id=case["cell_id"]):
        source, candidate, context, port = owner._replay_n5_input_sources(case["input_record"])
        request = owner._recompute_n5_request(
            input_record=case["input_record"],
            source=source,
            source_candidate=candidate,
            source_context=context,
            port=port,
        )
        binding = GenericCycleSimulationN5RequestBindingV2.from_request(request)
        remaining = 1
        ref = persist()
        assert writes == [ref]
        assert verify_reads[0] == verify_reads[1] == ref
        record = parse_generic_cycle_simulation_n5_execution(load_core_json_artifact(store, ref))
        assert owner.resolve_n5_execution(ref, expected=record) == record
        assert type(record) is GenericCycleSimulationN5ExecutionV3
        assert record.input_ref == case["input_ref"]

        from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref

        expectation = GenericN5ExecutionJoinExpectation(
            input_ref=record.input_ref,
            result_ref=record.result_ref,
            status=record.status,
            model_input_obligation_set_ref=None,
            n4_source_ref=record.n4_source_ref,
            context_job_ref=record.context_job_ref,
            profile_ref=record.profile_ref,
            child_family_ref=record.n4_child_profile_family_ref,
            child_set_ref=record.n4_child_profile_set_ref,
            profile_selection_ref=record.profile_selection_ref,
            profile=case["handoff"].profile,
            child_selection=case["input_record"].child_selection,
            design_problem_ref=cycle_job_design_problem_ref(case["problem"]),
            outcome_variable=record.outcome_variable,
            cycle_index=case["input_record"].cycle_index,
            candidate_id=record.candidate_id,
            candidate_atom_hash=record.candidate_atom_hash,
            world_model_record_content_hash=record.world_model_record_content_hash,
            job_id=record.job_id,
            run_id=record.run_id,
            source_run_id=record.source_run_id,
            tenant_id=record.tenant_id,
            cell_id=record.cell_id,
        )
        resolve_basis = GenericCycleSimulationAdmissionOwner._resolve_n5_execution_with_program_graph_input_basis
        attempts = 0

        def transient_join_wait(replay_owner, ref, *, expected):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise GenerationCycleError(
                    "joint_simulation_semantic_sources_unavailable"
                ) from wait
            return resolve_basis(replay_owner, ref, expected=expected)

        with monkeypatch.context() as retry:
            retry.setattr(
                GenericCycleSimulationAdmissionOwner,
                "_resolve_n5_execution_with_program_graph_input_basis",
                transient_join_wait,
            )
            retried = owner.resolve_n5_execution_join(ref, expected=expectation)
        assert attempts == 2
        assert retried.status == "resolved"

        attempts = 0

        def persistent_join_wait(*_args, **_kwargs):
            nonlocal attempts
            attempts += 1
            raise GenerationCycleError("joint_simulation_semantic_sources_unavailable") from wait

        with monkeypatch.context() as retry:
            retry.setattr(
                GenericCycleSimulationAdmissionOwner,
                "_resolve_n5_execution_with_program_graph_input_basis",
                persistent_join_wait,
            )
            still_unavailable = owner.resolve_n5_execution_join(ref, expected=expectation)
        assert attempts == 2
        assert still_unavailable.status == "not_established"
        assert still_unavailable.code == "joint_simulation_semantic_sources_unavailable"

        attempts = 0

        def semantic_join_refusal(*_args, **_kwargs):
            nonlocal attempts
            attempts += 1
            raise GenerationCycleError("joint_simulation_result_integrity_invalid")

        with monkeypatch.context() as retry:
            retry.setattr(
                GenericCycleSimulationAdmissionOwner,
                "_resolve_n5_execution_with_program_graph_input_basis",
                semantic_join_refusal,
            )
            semantically_invalid = owner.resolve_n5_execution_join(ref, expected=expectation)
        assert attempts == 1
        assert semantically_invalid.status == "not_established"
        assert semantically_invalid.code == "joint_simulation_result_integrity_invalid"

        # The actual nested availability family must exercise the same full
        # readback and preserve its write-once bound, not a per-CAS retry layer.
        failure = "wrapped_wait"
        writes.clear()
        verify_reads.clear()
        remaining = 1
        wrapped_ref = persist()
        assert writes == [wrapped_ref] and verify_reads == [wrapped_ref, wrapped_ref]
        assert (
            parse_generic_cycle_simulation_n5_execution(
                load_core_json_artifact(store, wrapped_ref)
            ).input_ref
            == case["input_ref"]
        )

        # Removing this recognizer restores the genuine wrapper refusal.
        matcher = admission_module._written_n5_readback_wait_timeout
        with monkeypatch.context() as removal:
            removal.setattr(
                admission_module, "_written_n5_readback_wait_timeout", lambda _error: None
            )
            writes.clear()
            verify_reads.clear()
            remaining = 1
            with pytest.raises(GenerationCycleError) as removed:
                persist()
            assert removed.value.__cause__ is wait
            assert len(writes) == 1 and verify_reads == [writes[0]]
        assert admission_module._written_n5_readback_wait_timeout is matcher
        writes.clear()
        verify_reads.clear()
        remaining = 1
        restored_ref = persist()
        assert writes == [restored_ref] and verify_reads == [restored_ref, restored_ref]
        failure = "wait"
        writes.clear()
        verify_reads.clear()
        remaining = 2
        with pytest.raises(_GenericN5ExecutionReadbackTimeoutError) as exhausted:
            persist()
        assert len(writes) == 1 and verify_reads == [writes[0], writes[0]]
        assert exhausted.value.unverified_execution_ref == writes[0]
        assert exhausted.value.wait_error is wait and exhausted.value.__cause__ is wait
        controller = GenerationCycleController(
            cycle_substrate_context=case["context"],
            artifact_store=store,
            authority_scope="contract_testing",
            repo_root=case["prepared"].source_root,
        )
        # Exercise the normal outer generic catch selector, not a supplied code.
        forwarded_code = str(
            getattr(exhausted.value, "code", None) or "generic_cycle_simulation_n5_refused"
        )
        assert forwarded_code == "content_addressed_storage_timeout"
        refusal = controller._generic_cycle_simulation_refusal(
            candidate=case["candidate"],
            code=forwarded_code,
            candidate_local_exception=exhausted.value,
        )
        assert refusal.status == "simulation_blocked"
        assert refusal.diagnostics["reason"] == "content_addressed_storage_timeout"
        assert refusal.authority_blockers == ("content_addressed_storage_timeout",)
        assert refusal.generic_n5_execution_ref is None and refusal.simulation_result_ref is None
        assert refusal.diagnostics["unverified_committed_execution_locator"] == {
            "ref": writes[0].model_dump(mode="json"),
            "verification_status": "not_established",
        }
        assert refusal.diagnostics["readback_error_code"] == "content_addressed_storage_timeout"
        post_failure = refusal.diagnostics["post_production_failure"]
        assert post_failure["phase"] == "execution_readback"
        assert post_failure["unverified_locators"] == {
            "input_ref": {
                "ref": case["input_ref"].model_dump(mode="json"),
                "verification_status": "not_established",
            },
            "execution_ref": {
                "ref": writes[0].model_dump(mode="json"),
                "verification_status": "not_established",
            },
        }
        assert post_failure["cause_chain"][1]["structured_cause_code"] == (
            "content_addressed_storage_timeout"
        )
        cause = refusal.diagnostics["readback_error_context"]
        assert cause["dependency"] == "content_addressed_storage"
        assert cause["timeout_seconds"] == "1.5"
        assert cause["underlying_work_outcome"] == "not_established"
        assert "slow_read" in cause["operation"]

        failure = "wrapped_wait"
        writes.clear()
        verify_reads.clear()
        remaining = 2
        with pytest.raises(_GenericN5ExecutionReadbackTimeoutError) as wrapped_exhausted:
            persist()
        assert len(writes) == 1 and verify_reads == [writes[0], writes[0]]
        assert wrapped_exhausted.value.unverified_execution_ref == writes[0]
        assert wrapped_exhausted.value.wait_error is wait
        assert type(wrapped_exhausted.value.__cause__) is GenerationCycleError
        assert wrapped_exhausted.value.__cause__.__cause__ is wait
        wrapped_refusal = controller._generic_cycle_simulation_refusal(
            candidate=case["candidate"],
            code=wrapped_exhausted.value.code,
            candidate_local_exception=wrapped_exhausted.value,
        )
        assert (
            wrapped_refusal.generic_n5_execution_ref
            is wrapped_refusal.simulation_result_ref
            is None
        )
        wrapped_failure = wrapped_refusal.diagnostics["post_production_failure"]
        assert wrapped_failure["unverified_locators"]["execution_ref"]["ref"] == writes[
            0
        ].model_dump(mode="json")
        assert (
            wrapped_failure["cause_chain"][1]["code"]
            == "joint_simulation_semantic_sources_unavailable"
        )
        assert (
            wrapped_failure["cause_chain"][2]["structured_cause_code"]
            == "content_addressed_storage_timeout"
        )

        for selected_failure, exception in [
            ("semantic_wait", GenerationCycleError),
            ("source_refusal_wait", GenerationCycleError),
            ("missing_source_field", GenerationCycleError),
            ("binding_wait", _JointSimulationBindingMismatchError),
            ("cycle", GenerationCycleError),
            ("deep", GenerationCycleError),
            ("subclass_wait", _BlockingDependencyWaitTimeoutError),
            ("arbitrary_wait", ValueError),
            ("context_only", GenerationCycleError),
            ("ownership_wait", ArtifactOwnershipError),
            ("wrapped_ownership_wait", GenerationCycleError),
            ("integrity_wait", ArtifactIntegrityError),
            ("codec_wait", CanonicalProfileRefusalError),
            ("absent_wait", FileNotFoundError),
            ("wrong_code", _BlockingDependencyWaitTimeoutError),
            ("fake", RuntimeError),
            ("profile", ArtifactOwnershipError),
            ("foreign", ArtifactOwnershipError),
            ("corrupt", ValueError),
        ]:
            failure = selected_failure
            writes.clear()
            verify_reads.clear()
            remaining = 1
            try:
                with pytest.raises(exception) as rejected:
                    persist()
                assert not isinstance(rejected.value, _GenericN5ExecutionReadbackTimeoutError)
                assert len(writes) == 1 and verify_reads == [writes[0]]
                code = str(
                    getattr(rejected.value, "code", None) or "generic_cycle_simulation_n5_refused"
                )
                forwarded = controller._generic_cycle_simulation_refusal(
                    candidate=case["candidate"], code=code, candidate_local_exception=rejected.value
                )
                assert forwarded.status == "simulation_blocked"
                assert forwarded.generic_n5_execution_ref is forwarded.simulation_result_ref is None
                failure_record = forwarded.diagnostics["post_production_failure"]
                assert failure_record["phase"] == "execution_readback"
                assert failure_record["unverified_locators"]["execution_ref"]["ref"] == (
                    writes[0].model_dump(mode="json")
                )
                if selected_failure in {
                    "wrong_code",
                    "fake",
                    "profile",
                    "foreign",
                    "corrupt",
                    "cycle",
                    "deep",
                    "subclass_wait",
                }:
                    assert not any(
                        "structured_cause_code" in row for row in failure_record["cause_chain"]
                    )
                else:
                    assert any(
                        row.get("structured_cause_code") == "content_addressed_storage_timeout"
                        for row in failure_record["cause_chain"]
                    )
            finally:
                for path, body in damaged:
                    path.write_bytes(body)
                damaged.clear()
        failure = "wait"
        remaining = 0
        port = _generic_facade_port(case)
        production = _JointSimulationProduction(
            observation=SimulationPortObservation(
                candidate_id=case["candidate"].candidate_id,
                status="simulation_blocked",
                authority_blockers=("test_no_numerical_run",),
                diagnostics={"reason": "test_no_numerical_run"},
            ),
            admitted_input=case["input_record"],
            admitted_input_ref=case["input_ref"],
            result=None,
            request_binding=binding,
        )
        monkeypatch.setattr(port, "_produce", lambda **_kwargs: production)
        outer = GenerationCycleController(
            cycle_substrate_context=case["context"],
            artifact_store=store,
            simulation_port=port,
            generic_cycle_simulation_admission_owner=owner,
            generic_cycle_simulation_handoff=case["handoff"],
            generic_cycle_simulation_currentness_resolver=lambda: True,
            authority_scope="contract_testing",
            repo_root=case["prepared"].source_root,
        )
        outer._source_run_id = case["source_run_id"]
        monkeypatch.setattr(
            outer,
            "_prepare_generic_cycle_simulation_n5_input",
            lambda **_kwargs: (case["input_ref"], case["input_record"]),
        )
        for inner in (
            ArtifactOwnershipError("controlled_owner_denial"),
            ValueError("controlled_corrupt_payload"),
        ):
            writes.clear()
            wrapped = GenerationCycleError("joint_simulation_semantic_sources_unavailable")
            wrapped.__cause__ = inner

            def refuse_join(*_args, error=wrapped, **_kwargs):
                raise error

            monkeypatch.setattr(owner, "resolve_n5_execution_join", refuse_join)
            observed = outer._run_generic_cycle_simulation_n5(
                candidate=case["candidate"],
                problem=case["problem"],
                cycle_index=0,
            )
            assert len(writes) == 1
            assert observed.status == "simulation_blocked"
            assert observed.generic_n5_execution_ref is observed.simulation_result_ref is None
            assert observed.authority_blockers == ("joint_simulation_semantic_sources_unavailable",)
            diagnostic = observed.diagnostics["post_production_failure"]
            assert diagnostic["phase"] == "outer_join_validation"
            assert diagnostic["unverified_locators"]["execution_ref"]["ref"] == writes[
                0
            ].model_dump(mode="json")
            assert (
                diagnostic["cause_chain"][1]["exception_type"]
                == type(inner).__module__ + "." + type(inner).__qualname__
            )
            assert not any("structured_cause_code" in row for row in diagnostic["cause_chain"])
        # A failed writer acknowledgment cannot disclose a ref inferred from
        # the test's underlying CAS. The port knows only the admitted input.
        writes.clear()
        lose_write_ack = True
        unknown = outer._run_generic_cycle_simulation_n5(
            candidate=case["candidate"], problem=case["problem"], cycle_index=0
        )
        assert len(writes) == 1
        assert unknown.status == "simulation_blocked"
        assert unknown.generic_n5_execution_ref is unknown.simulation_result_ref is None
        unknown_failure = unknown.diagnostics["post_production_failure"]
        assert unknown_failure["phase"] == "execution_seal"
        assert set(unknown_failure["unverified_locators"]) == {"input_ref"}
        lose_write_ack = False

        from polisyos.runtime.quality import generation_cycle as boundary_owner

        fresh = GenerationCycleError("joint_simulation_semantic_sources_unavailable")
        fresh.__cause__ = ArtifactOwnershipError("controlled_owner_denial")
        monkeypatch.setattr(
            owner,
            "resolve_n5_execution_join",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(fresh),
        )
        with monkeypatch.context() as removed:
            removed.setattr(
                boundary_owner,
                "_retain_generic_n5_post_production_failure",
                lambda *_args, **_kwargs: None,
            )
            without_capture = outer._run_generic_cycle_simulation_n5(
                candidate=case["candidate"], problem=case["problem"], cycle_index=0
            )
            assert without_capture.status == "simulation_blocked"
            assert "post_production_failure" not in without_capture.diagnostics
        restored = outer._run_generic_cycle_simulation_n5(
            candidate=case["candidate"], problem=case["problem"], cycle_index=0
        )
        assert restored.diagnostics["post_production_failure"]["phase"] == "outer_join_validation"
        from polisyos.runtime.quality.generic_simulation_admission import (
            _retain_generic_n5_post_production_failure,
        )
        from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationControllerError

        class HostileCauseError(JointSimulationControllerError):
            def __getattribute__(self, name):
                if name in {"code", "context"}:
                    raise RuntimeError("diagnostic metadata must not replace refusal")
                return super().__getattribute__(name)

        malformed = JointSimulationControllerError("ncm_outcome_non_finite", context={"outcome": 1})
        for inner in (HostileCauseError("controlled_original_refusal"), malformed):
            _retain_generic_n5_post_production_failure(
                inner, phase="outer_join_validation", input_ref=case["input_ref"]
            )
            retained = controller._generic_cycle_simulation_refusal(
                candidate=case["candidate"],
                code="controlled_original_refusal",
                candidate_local_exception=inner,
            )
            assert retained.status == "simulation_blocked"
            assert retained.authority_blockers == ("controlled_original_refusal",)
            assert retained.generic_n5_execution_ref is retained.simulation_result_ref is None
            retained_failure = retained.diagnostics["post_production_failure"]
            assert retained_failure["unverified_locators"]["input_ref"]["ref"] == case[
                "input_ref"
            ].model_dump(mode="json")
            assert (
                retained_failure["cause_chain"][0]["structured_cause_status"] == "not_established"
            )
        # Malformed copied refs and extra-field subclasses are not usable
        # diagnostic locators, and cannot replace the deciding ownership error.
        malformed_ref = case["input_ref"].model_copy(update={"manifest_profile_sha256": object()})

        class ExtraArtifactRef(ArtifactRef):
            extra_payload: object

        extra_ref = ExtraArtifactRef(
            **case["input_ref"].model_dump(mode="python"), extra_payload=object()
        )
        for invalid_ref in (malformed_ref, extra_ref):
            original = ArtifactOwnershipError("controlled_owner_denial")
            _retain_generic_n5_post_production_failure(
                original, phase="execution_readback", execution_ref=invalid_ref
            )
            declined = controller._generic_cycle_simulation_refusal(
                candidate=case["candidate"],
                code="controlled_owner_denial",
                candidate_local_exception=original,
            )
            assert declined.status == "simulation_blocked"
            assert declined.authority_blockers == ("controlled_owner_denial",)
            context = declined.diagnostics["post_production_failure"]
            assert context["unverified_locators"] == {}
            assert context["unavailable_locator_fields"] == ["execution_ref"]
            assert context["cause_chain"][0]["exception_type"].endswith("ArtifactOwnershipError")
        from polisyos.common.exception_metadata import _exception_instance_dict
        from polisyos.runtime.quality.generic_simulation_admission import (
            _GenericN5PostProductionFailure,
        )

        grafted = ArtifactOwnershipError("controlled_owner_denial")
        _exception_instance_dict(grafted)["_generic_n5_post_production_failure"] = (
            _GenericN5PostProductionFailure(phase="outer_join_validation", result_ref=malformed_ref)
        )
        rendered = controller._generic_cycle_simulation_refusal(
            candidate=case["candidate"],
            code="controlled_owner_denial",
            candidate_local_exception=grafted,
        )
        assert rendered.status == "simulation_blocked"
        assert rendered.diagnostics["post_production_failure"]["unverified_locators"] == {}
        assert rendered.diagnostics["post_production_failure"]["unavailable_locator_fields"] == [
            "result_ref"
        ]
        assert numerical_calls == []
