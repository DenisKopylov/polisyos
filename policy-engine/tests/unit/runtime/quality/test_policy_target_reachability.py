"""Replay native Foundry target search against an independently enumerated small case."""

from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.compiler import CompileReport
from polisyos.core.contracts import (
    CompileRequest,
    ExecPlanRef,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryInputBindingsRef,
    ModelStateResourceLimits,
    ProgramGraphRef,
)
from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagNode
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.security import AccessScope
from polisyos.foundry.compile import compile as compile_foundry
from polisyos.foundry.execute.actuation import create_program_graph_actuation_selection
from polisyos.foundry.methods.catalog import ensure_causal_methods_registered
from polisyos.foundry.methods.catalog.causal.diagnostics import PolicyOverlapDiagnostic
from polisyos.ir.governance import (
    ConstraintSpec,
    InterventionSpec,
    MechanismBinding,
    PolicySpec,
    ScheduleSpec,
    SelectorPredicate,
)
from polisyos.ir.governance.problem_frame import ObjectiveSpec, ProblemFrame, StakeholderSpec
from polisyos.ir.kernel import DEFAULT_METRIC_REGISTRY, MetricRegistry, MetricSpec, RateValue
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.pdc import WorldModelLimitations
from polisyos.runtime.http.routes import context_candidates as context_candidate_routes
from polisyos.runtime.http.routes.context_candidates import (
    ContextCandidateCase,
    ContextCandidateProfile,
)
from polisyos.runtime.http.services.control.context_policy_target import (
    local_policy_target_reading,
    pin_policy_target_context,
)
from polisyos.runtime.quality import policy_target_reachability as owner
from polisyos.runtime.quality.substrate_registry import persist_substrate_registry
from polisyos.runtime.quality.world_model_record import (
    build_world_model_record,
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist import GatewayLLMConfig
from polisyos.scientist.methods.search.measured_decision import (
    MeasuredDecisionResultRef,
    MeasuredDecisionRule,
    MeasuredDecisionSelection,
    materialize_measured_decision,
    persist_measured_decision_rule,
)
from polisyos.scientist.orchestration.llm.cycle import persist_candidate_execution_plan
from polisyos.scientist.policy_design import PolicyCandidateSchema, TargetPopulationSpec
from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema
from tests._helpers import world_model_record as wm
from tests.unit.scientist.methods.search import test_measured_decision as measured_helpers
from tests.unit.scientist.methods.search.test_measured_decision import (
    _frame_ref,
    build_measured_case,
)
from tools.ops_runners.runtime_cli import main as runtime_cli

_CASE = "employment_target_local"
_POPULATION = "local:operations:overall"
_METRICS = {"overall": "agents.is_employed", "small": "agents.is_employed"}
_MASKS = {
    "office": (0, 1, *range(4, 32)),
    "capacity": (0, 1, 2, *range(4, 33)),
    "later": (0, 2, 3, *range(5, 34)),
    "channel": (1, 2, 3, *range(6, 35)),
    "illegal": (*range(36),),
    "underprotected": tuple(range(4, 36)),
    "budget_limited": (0, 1, *range(7, 37)),
    "reserve": (0, 1, 3, *range(4, 29)),
}
_SCHEDULES = {
    "office": (30, 2, Decimal(20), "office"),
    "capacity": (31, 2, Decimal(26), "office"),
    "later": (30, 3, Decimal(23), "office"),
    "channel": (30, 2, Decimal(22), "partner"),
    "illegal": (30, 2, Decimal(1), "office"),
    "underprotected": (30, 2, Decimal(2), "office"),
    "budget_limited": (30, 2, Decimal(61), "office"),
    "reserve": (27, 2, Decimal(17), "office"),
}


def _world(
    root: Path,
    store: FileSystemCAS,
    frame: ProblemFrame,
    decision: MeasuredDecisionResultRef,
    *,
    label: str,
    initially_employed: tuple[int, ...],
    monkeypatch: pytest.MonkeyPatch,
    agent_count: int = 40,
    action_members: dict[str, tuple[int, ...]] | None = None,
    program_selections: dict[str, tuple[str, ...]] | None = None,
) -> tuple[ArtifactRef, dict[str, ExecuteRequest]]:
    root.mkdir()
    agents = {
        name: [values[index % len(values)] for index in range(agent_count)]
        for name, values in wm.FABRIC_PAYLOAD["agents"].items()
    }
    initially_employed_set = set(initially_employed)
    agents["is_employed"] = [index in initially_employed_set for index in range(agent_count)]
    agents["employer_id"] = [
        0 if index in initially_employed_set else -1 for index in range(agent_count)
    ]
    payload = {**wm.FABRIC_PAYLOAD, "agents": agents}
    with monkeypatch.context() as scoped:
        scoped.setattr(wm, "FABRIC_PAYLOAD", payload)
        scoped.setattr(wm, "SNAPSHOT_ID", label)
        snapshot = wm._data_snapshot_ref(store, snapshot_id=label)
        substrate = wm._substrate_registry()
    substrate_ref = persist_substrate_registry(store, substrate)
    wm._write_fabric_world_snapshot(root, snapshot_id=label)
    registry = build_default_registry_bundle(
        store,
        return_selected_profile=True,
        metric_registry=MetricRegistry(
            schema_version=DEFAULT_METRIC_REGISTRY.schema_version,
            metrics={
                **DEFAULT_METRIC_REGISTRY.metrics,
                "overall": MetricSpec(
                    metric_id="overall",
                    unit_id="ratio",
                    description="Modeled terminal placement rate in the selected eligible cohort.",
                ),
            },
        ),
    )
    model = wm._model_spec(snapshot, registry.bundle_ref).model_copy(
        update={"calibrated": False, "calibration_ref": None}
    )
    selected_members = {"prepare": (0, 39), **_MASKS} if action_members is None else action_members
    interventions = [
        InterventionSpec(
            intervention_id=identifier,
            kind="labor_market",
            target=SelectorPredicate(field="id", operator=SelectorOperator.IN, value=list(members)),
            schedule=ScheduleSpec(start_step=0, duration_steps=1),
            params={"employment_threshold": Decimal(0 if identifier == "prepare" else 1)},
            priority=priority,
            execution_prerequisites=["prepare"] if identifier == "capacity" else [],
        )
        for priority, (identifier, members) in enumerate(selected_members.items(), start=1)
    ]
    trinity = TrinityBundle(
        problem_frame=frame.model_copy(update={"hard_constraints": []}),
        policy_spec=PolicySpec(
            schema_version="1.1",
            policy_id="employment_target",
            interventions=interventions,
            mechanism_bindings=[
                MechanismBinding(
                    binding_id=f"{item.intervention_id}_job_match",
                    mechanism_id=item.kind,
                    intervention_ids=[item.intervention_id],
                )
                for item in interventions
            ],
        ),
        model_spec=model,
    )
    candidate = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema(
            candidate_id=f"employment_target_{label}",
            trinity_bundle=trinity,
            target_population=TargetPopulationSpec(
                population_id="employment_target_cohort",
                description=f"A matched local cohort with {agent_count} indexed agents.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(snapshot, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(registry.bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_ref = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        trinity,
        inputs=[
            input_ref_from_artifact_ref(candidate, role="policy_candidate"),
            input_ref_from_artifact_ref(decision, role="policy_target_measured_decision"),
        ],
    )
    ensure_causal_methods_registered()
    signature = PolicyOverlapDiagnostic.signature
    method, exact_trinity = persist_candidate_execution_plan(
        store,
        ExecutionPlan(
            plan_id=f"employment-target-{label}",
            method_dag=[
                MethodDagNode(
                    node_id="policy_overlap",
                    method_fqn=signature.fqn,
                    method_version=signature.version,
                    backend=signature.execution_backend.value,
                    reads_slots=sorted(slot.name for slot in signature.input_slots),
                    writes_slots=sorted(slot.name for slot in signature.output_slots),
                )
            ],
        ),
        ArtifactRef.model_validate(trinity_ref.model_dump()),
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            schema_version="1.2",
            input_kind="trinity",
            policy_ref=exact_trinity,
            registry_bundle_ref=registry.bundle_ref,
            method_execution_plan_ref=method,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.exec_plan_ref is not None, compiled
    report = CompileReport.model_validate(
        load_core_json_artifact(store, compiled.compile_report_ref)
    )
    assert report.program_graph_ref is not None
    program_ref = ProgramGraphRef.model_validate(report.program_graph_ref.model_dump())
    exec_plan = ExecPlanRef.model_validate(compiled.exec_plan_ref.model_dump())
    world = build_world_model_record(
        store,
        fabric_world_ref=wm._fabric_ref(root, snapshot_id=label),
        data_forge_snapshot_binding_path=wm._write_data_forge_binding(root, snapshot_id=label),
        data_snapshot_ref=snapshot,
        model_spec=model,
        skg_causal_prior_ref=wm._skg_ref(root, snapshot_id=label),
        substrate_registry=substrate,
        substrate_registry_artifact_ref=substrate_ref,
        registry_bundle_artifact_ref=registry.bundle_ref,
        region_or_jurisdiction="local-district",
        population_scope=_POPULATION,
        policy_domain=frame.problem_id,
        valid_time_scope="2026-05-24/2026-06-01",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="daily",
        branch_mode=wm.BranchMode.OBSERVED,
        policy_slot_ids=("agents.is_employed",),
        producer_ref="test.employment_target_local",
        required_substrate_families=("firm_fundamentals",),
        program_graph_refs=(str(program_ref.artifact_id),),
        program_graph_view_refs=(program_ref,),
        candidate_only=True,
        limitations=WorldModelLimitations(admissibility_blockers=("controlled_local_fixture",)),
        return_selected_profile=True,
        select_foundry_input_profiles=True,
    )
    views = world_model_artifact_views(load_world_model_record(store, world.record_ref))
    selected_programs = _MASKS if program_selections is None else program_selections
    runs = {
        identifier: ExecuteRequest(
            schema_version="1.1",
            exec_plan_ref=exec_plan,
            registry_bundle_ref=views.registry_bundle_ref,
            input_bindings_ref=FoundryInputBindingsRef.model_validate(
                views.input_bindings_ref.model_dump()
            ),
            actuation_selection_ref=create_program_graph_actuation_selection(
                store,
                program_ref=program_ref,
                exec_plan_ref=exec_plan,
                selected_intervention_ids=(
                    program_selections[identifier]
                    if program_selections is not None
                    else (("capacity", "prepare") if identifier == "capacity" else (identifier,))
                ),
            ),
            exec_config=FoundryExecConfig(seed=11),
            return_selected_profile=True,
        )
        for identifier in selected_programs
    }
    return world.record_ref, runs


@pytest.fixture
def target_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FileSystemCAS, owner.PolicyTargetRequest]:
    store = FileSystemCAS(tmp_path / "cas")
    frame, measured = build_measured_case(store, case_id=_CASE, rule_owner="local-stand")
    cap = ConstraintSpec(
        constraint_id="local_placement_cap",
        slot_id="overall",
        operator="<=",
        value=RateValue(value=Decimal(".85")),
    )
    frame = frame.model_copy(update={"hard_constraints": [*frame.hard_constraints, cap]})
    frame_ref = _frame_ref(store, frame)
    rule_ref = persist_measured_decision_rule(
        store,
        MeasuredDecisionRule(
            case_id=_CASE,
            revision="local-placement-v1",
            rule_owner="local-stand",
            source_ref=frame_ref,
            constraints=tuple(frame.hard_constraints),
            measurement_definitions=measured.measurement_definitions,
            protected_groups={"small_floor": "small_group"},
        ),
    )
    decision = materialize_measured_decision(
        store, measured.model_copy(update={"frame_ref": frame_ref, "rule_ref": rule_ref})
    )
    sources = {
        "base": _world(
            tmp_path / "base",
            store,
            frame,
            decision,
            label="baseline",
            initially_employed=(),
            monkeypatch=monkeypatch,
        ),
        "held": _world(
            tmp_path / "held",
            store,
            frame,
            decision,
            label="stabilized",
            initially_employed=(39,),
            monkeypatch=monkeypatch,
        ),
    }
    space = owner.PolicyTargetSpace(
        decision_ref=decision,
        cohort_alternative_id="balanced",
        target_metric="overall",
        outcome_slots=_METRICS,
        resource_id="placement_desks",
        resource_unit="desk",
        currency="USD",
        base_world="base",
        world_refs={key: ref for key, (ref, _) in sources.items()},
        programs=tuple(
            owner.PolicyTargetProgram(
                program_id=identifier,
                channel=channel,
                capacity_required=capacity,
                delivery_days=days,
                spend=cost,
                runs={key: requests[identifier] for key, (_, requests) in sources.items()},
            )
            for identifier, (capacity, days, cost, channel) in _SCHEDULES.items()
        ),
    )
    return store, owner.PolicyTargetRequest(
        space=space,
        target=Decimal(".8"),
        limits=owner.PolicyTargetLimits(
            capacity=30,
            deadline_days=2,
            budget=Decimal(60),
            channels=("office",),
            extra_capacity_limit=2,
            capacity_unit_price=Decimal(7),
            extension_days_limit=1,
            day_price=Decimal(30),
            channel_prices={"partner": Decimal(12)},
        ),
    )


def test_policy_target_rejects_seed_difference_between_selected_worlds(
    target_case: tuple[FileSystemCAS, owner.PolicyTargetRequest],
) -> None:
    store, request = target_case
    programs = []
    for program in request.space.programs:
        runs = {
            world_id: (
                run.model_copy(
                    update={"exec_config": run.exec_config.model_copy(update={"seed": 12})}
                )
                if world_id == "held"
                else run
            )
            for world_id, run in program.runs.items()
        }
        programs.append(program.model_copy(update={"runs": runs}))
    mismatched_space = request.space.model_copy(update={"programs": tuple(programs)})

    with pytest.raises(ValueError, match="policy_target_cross_world_seed_mismatch"):
        owner.execute_policy_target(store, request.model_copy(update={"space": mismatched_space}))


def _write(path: Path, value: object) -> None:
    assert isinstance(value, (owner.PolicyTargetRequest, ArtifactRef, owner.PolicyTargetRead))
    path.write_text(value.model_dump_json(indent=2) + "\n", encoding="utf-8")


def _execute_and_read(
    store: FileSystemCAS, request: owner.PolicyTargetRequest
) -> owner.PolicyTargetRead:
    """Run the frozen request through native Foundry and reopen its result."""
    ref = owner.execute_policy_target(store, request)
    return owner.read_policy_target(store, ref)


def test_native_target_continues_after_pair_refusal_within_attempt_budget(
    target_case: tuple[FileSystemCAS, owner.PolicyTargetRequest],
    tmp_path: Path,
) -> None:
    """Replay independent witnesses without treating a refused program as covered."""
    store, request = target_case
    reader = FileSystemCAS(tmp_path / "cas")
    programs = {program.program_id: program for program in request.space.programs}
    reserve = programs["reserve"]
    held = reserve.runs["held"]
    unavailable = reserve.model_copy(
        update={
            "runs": {
                **reserve.runs,
                "held": held.model_copy(
                    update={"exec_config": held.exec_config.model_copy(update={"max_steps": 0})}
                ),
            },
        }
    )
    witness = programs["office"]

    def run(
        order: tuple[owner.PolicyTargetProgram, ...],
        max_programs: int,
        *,
        limits: ModelStateResourceLimits | None = None,
    ) -> owner.PolicyTargetRead:
        selected = request.model_copy(
            update={
                "space": request.space.model_copy(update={"programs": order}),
                "target": Decimal(".7"),
                "max_programs": max_programs,
            }
        )
        ref = owner.execute_policy_target(store, selected, limits=limits)
        return owner.read_policy_target(reader, ref)

    orders = ((unavailable, witness), (witness, unavailable))
    readings = [run(order, 2) for order in orders]
    assert [reading.target_status for reading in readings] == ["witnessed_reachable"] * 2
    for reading, order in zip(readings, orders, strict=True):
        assert reading.total_program_ids == tuple(program.program_id for program in order)
        assert reading.remaining_program_ids == ("reserve",)
        assert reading.frontier_status == "open"
        assert reading.closure_ref is None
        assert reading.confirmed_ceiling is None
        assert reading.stop_reason == "native_execution_unavailable"
        assert tuple(row.program_id for row in reading.readings) == ("office",)
        assert reading.outcome_overlaps == ()
        assert reading.least_spend == Decimal(20)
        assert reading.least_spend_scope == "best_found_over_observed_programs"

    limited = run(orders[0], 1)
    assert limited.stop_reason == "trial_budget"
    assert limited.target_status == "unresolved"
    assert limited.frontier_status == "open"
    assert limited.readings == ()
    assert limited.remaining_program_ids == ("reserve", "office")
    assert "native_execution_unavailable" in limited.proof_limitations

    receipt = owner._read(reader, readings[0].result_ref, owner._RESULT, owner._RunReceipt)
    failed, succeeded = receipt.trials
    assert failed.program_id == "reserve" and set(failed.results) == {"base"}
    assert failed.refusal is not None and failed.refusal.world_id == "held"
    assert failed.refusal.notes[-1] == "max_steps_reached:0>=0"
    limited_receipt = owner._read(reader, limited.result_ref, owner._RESULT, owner._RunReceipt)
    (limited_trial,) = limited_receipt.trials
    assert limited_trial.program_id == failed.program_id
    assert limited_trial.results.keys() == failed.results.keys()
    assert limited_trial.refusal == failed.refusal

    wrong_prefix = failed.model_copy(update={"results": {"base": succeeded.results["base"]}})
    substituted = receipt.model_copy(update={"trials": (wrong_prefix, succeeded)})
    wrong_ref = owner._persist(
        store, substituted, owner._RESULT, owner._receipt_inputs(substituted)
    )
    with pytest.raises(ValueError, match="policy_target_reopened_execution_basis_mismatch"):
        owner.read_policy_target(reader, wrong_ref)

    # An older receipt stopped on the refusal and only contained complete trials.
    witness_first = owner._read(reader, readings[1].result_ref, owner._RESULT, owner._RunReceipt)
    historical = witness_first.model_copy(update={"trials": witness_first.trials[:1]})
    historical_ref = owner._persist(
        store, historical, owner._RESULT, owner._receipt_inputs(historical)
    )
    payload = load_core_json_artifact(reader, historical_ref)
    assert "refusal" not in payload["trials"][0]
    previous = owner.read_policy_target(reader, historical_ref)
    assert previous.target_status == "witnessed_reachable"
    assert previous.frontier_status == "open"

    with pytest.raises(ValueError, match="policy_target_context_result_not_current"):
        pin_policy_target_context(
            cas=reader,
            result_ref=readings[0].result_ref,
            program_id="office",
            tenant_id="tenant",
            cell_id="cell",
            subject="reviewer",
        )

    with pytest.raises(ValueError, match="state_snapshot_bounded_read_refused"):
        run(orders[0], 2, limits=ModelStateResourceLimits(max_snapshot_payload_bytes=1))


def test_native_target_bound_and_false_closure(
    target_case: tuple[FileSystemCAS, owner.PolicyTargetRequest],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store, request = target_case
    request_path = tmp_path / "target-request.json"
    _write(request_path, request)
    command = ["scientist", "reach-policy-target", "--cas-root", str(tmp_path / "cas")]
    status = runtime_cli([*command, "--request", str(request_path)])
    output = capsys.readouterr()
    assert status == 0, output.err
    full = owner.PolicyTargetRead.model_validate_json(output.out)
    # Bind the actual persisted owner result, then exercise the same readback
    # path used by the scoped HTTP consumer without replacing read_policy_target.
    binding = pin_policy_target_context(
        cas=store,
        result_ref=full.result_ref,
        program_id="office",
        tenant_id="tenant-a",
        cell_id="cell-a",
        subject="reviewer-a",
    )
    case = ContextCandidateCase(
        tenant_id="tenant-a",
        cell_id="cell-a",
        subject="reviewer-a",
        selection=SimpleNamespace(case_id="policy-target-case"),  # type: ignore[arg-type]
        gateway=GatewayLLMConfig(
            base_url="http://127.0.0.1:3001",
            api_key="",
            timeout_s=20,
            max_retries=0,
            default_provider="local-test",
        ),
        model="local-test-model",
        policy_target_context=binding,
        context_mode="local_policy_target_read_only",
    )
    profile = ContextCandidateProfile(cas=store, rights=object(), cases=(case,))
    scope = AccessScope.from_dict(
        {
            "tenant_id": "tenant-a",
            "cell_id": "cell-a",
            "user_sub": "reviewer-a",
            "roles": ["analyst"],
        }
    )
    projection = profile.read_policy_target_for_case(scope=scope, case_id="policy-target-case")
    local_reading = local_policy_target_reading(projection)
    assert projection.result_ref == full.result_ref
    assert projection.result_sha256 == binding.result_sha256
    assert projection.program_id == "office"
    assert projection.cohort_alternative_id == full.cohort_alternative_id
    assert projection.target_metric == full.target_metric == "overall"
    assert projection.outcome_slot == full.outcome_slots["overall"]
    assert projection.target_unit == full.unit
    assert projection.population_ref == full.outcome_basis["overall"].population_ref
    assert projection.window == full.outcome_basis["overall"].window
    assert projection.denominator == 40
    assert projection.required_successes == full.required_successes == 32
    assert local_reading.authority == "finite_candidate_comparison_only"
    assert local_reading.event_equivalence == "not_established"
    assert not {
        "result_ref",
        "space_ref",
        "decision_ref",
        "result_sha256",
        "input_worlds",
    }.intersection(local_reading.model_dump(mode="python"))
    app = FastAPI()
    app.state.runtime_context_candidates = profile
    app.include_router(context_candidate_routes.router)
    app.dependency_overrides[context_candidate_routes._READ_POLICY_TARGET] = lambda: None

    @app.middleware("http")
    async def bind_local_case_scope(request: Request, call_next):
        request.state.access_scope = scope
        return await call_next(request)

    with TestClient(app) as client:
        delivered = client.get(
            "/api/v1/evidence/context-candidates/policy-target-case/policy-target"
        )
    assert delivered.status_code == 200, delivered.text
    payload = delivered.json()
    assert payload["program_id"] == "office"
    assert payload["cohort_alternative_id"] == full.cohort_alternative_id
    assert payload["target_metric"] == "overall"
    assert payload["window"]["window_days"] == 7
    assert payload["authority"] == "finite_candidate_comparison_only"
    assert not {
        "result_ref",
        "space_ref",
        "decision_ref",
        "result_sha256",
        "input_worlds",
        "population_ref",
    }.intersection(payload)
    assert not {"world_ref", "result_ref", "coverage_ref"}.intersection(payload["window"])
    ref_path = tmp_path / "target-ref.json"
    _write(ref_path, full.result_ref)
    fresh = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            *command,
            "--read",
            str(ref_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert fresh.returncode == 0, fresh.stderr
    assert owner.PolicyTargetRead.model_validate_json(fresh.stdout) == full
    assert full.outcome_basis["overall"].denominator == 40
    assert full.outcome_basis["small"].denominator == 4
    for basis in full.outcome_basis.values():
        assert basis.window.end_event == "completed"
        assert basis.window.window_days == 7
        assert set(basis.world_slots) == {"base", "held"}
        assert all(
            binding.state_path == "agents.is_employed" for binding in basis.world_slots.values()
        )
        assert basis.slot_selection == "consumer_asserted"
        assert basis.event_equivalence == "not_established"
    _write(tmp_path / "fresh-reader.json", full)

    # The independent finite ledger derives each rate from the declared eligible
    # target IDs. The held world already employed 39 unless preparation clears it.
    actual = {
        row.program_id: {
            world.world_id: (
                world.outcomes["overall"].successes,
                world.outcomes["small"].successes,
            )
            for world in row.world_results
        }
        for row in full.readings
    }
    oracle = {
        program_id: {
            "base": (len(set(members)), len(set(members) & set(range(4)))),
            "held": (
                len(set(members) | ({39} if program_id != "capacity" else set())),
                len(set(members) & set(range(4))),
            ),
        }
        for program_id, members in _MASKS.items()
    }
    # Independently enumerate all programs under the legal, group, and operational conditions.
    independently_feasible = {
        name: min(overall for overall, _ in oracle[name].values())
        for name, (capacity, days, spend, channel) in _SCHEDULES.items()
        if capacity <= 30
        and days <= 2
        and spend <= 60
        and channel == "office"
        and all(26 <= overall <= 34 and small >= 2 for overall, small in oracle[name].values())
    }
    independently_best = max(independently_feasible, key=independently_feasible.__getitem__)
    independently_ceiling_program = min(
        independently_feasible,
        key=lambda name: (
            -max(overall for overall, _ in oracle[name].values()),
            name,
        ),
    )
    independent_prices = {
        "capacity": (_SCHEDULES["capacity"][0] - 30) * 7,
        "channel": 12,
        "deadline": (_SCHEDULES["later"][1] - 2) * 30,
    }
    assert actual == oracle
    assert full.required_successes == 32
    assert full.remaining_gap_count == 2
    assert full.least_spend_program_ids == ()
    assert full.least_spend is None and full.least_spend_scope is None
    assert full.frontier_status == "proved_on_frozen_space"
    assert full.target_status == "unreachable_on_frozen_space"
    assert full.best_program_id == independently_best == "office"
    assert full.best_level is not None and full.best_level.successes == 30
    assert full.confirmed_ceiling is not None and full.confirmed_ceiling.successes == 31
    assert full.confirmed_ceiling_scope == (
        "complete_feasible_frozen_program_menu_across_declared_model_worlds"
    )
    assert full.confirmed_ceiling.successes == max(
        overall for overall, _ in oracle[independently_ceiling_program].values()
    )
    assert full.confirmed_ceiling_witness is not None
    assert (full.confirmed_ceiling_witness.program_id, full.confirmed_ceiling_witness.world_id) == (
        independently_ceiling_program,
        "held",
    )
    assert full.remaining_gap == Decimal(".05")
    assert not full.reaches_target

    office = next(row for row in full.readings if row.program_id == "office")
    world_range = office.model_world_range
    assert world_range.program_id == "office" and world_range.metric_id == "overall"
    assert world_range.semantics == "exact_min_max_over_declared_model_worlds"
    assert world_range.denominator == 40
    assert (world_range.lower.successes, world_range.upper.successes) == (30, 31)
    assert (world_range.lower_world_id, world_range.upper_world_id) == ("base", "held")
    by_world = {row.world_id: row for row in office.world_results}
    assert world_range.lower_result_ref == by_world["base"].result_ref
    assert world_range.upper_result_ref == by_world["held"].result_ref
    tampered_range = world_range.model_dump(mode="python")
    tampered_range["lower_result_ref"] = world_range.upper_result_ref
    tampered_reading = office.model_dump(mode="python")
    tampered_reading["model_world_range"] = tampered_range
    with pytest.raises(ValueError, match="policy_target_model_world_range_lower_binding_mismatch"):
        owner.PolicyTargetProgramReading.model_validate(tampered_reading)
    tampered_range["denominator"] = world_range.denominator + 1
    with pytest.raises(ValueError, match="policy_target_model_world_range_invalid"):
        owner.PolicyTargetModelWorldRange.model_validate(tampered_range)
    assert full.hard_legal_ceiling[0].limit == Decimal(".85")
    assert not next(row for row in full.readings if row.program_id == "illegal").hard_limits_pass
    assert not next(
        row for row in full.readings if row.program_id == "underprotected"
    ).hard_limits_pass
    over_budget = next(row for row in full.readings if row.program_id == "budget_limited")
    assert over_budget.hard_limits_pass and over_budget.conservative_level.ratio == request.target
    assert over_budget.operational_limits == ("budget",)
    assert full.binding_resources == ("capacity", "deadline", "channel", "budget")
    assert [repair.coordinate for repair in full.repairs] == ["capacity", "channel", "deadline"]
    assert {repair.coordinate: repair.price for repair in full.repairs} == independent_prices
    assert full.minimum_repair is not None and full.minimum_repair.price == Decimal(7)
    assert full.minimum_repair.program_id == "capacity"
    assert full.minimum_repair_scope == "minimum_over_frozen_menu"

    selected = owner._read(store, full.result_ref, owner._RESULT, owner._RunReceipt)

    # Reopen the persisted exact outcomes against a new target. The model-world
    # range crosses the threshold, so its maximum is not an impossibility proof.
    straddling = selected.model_copy(
        update={"request": request.model_copy(update={"target": Decimal(".76")})}
    )
    straddling_ref = owner._persist(
        store, straddling, owner._RESULT, owner._receipt_inputs(straddling)
    )
    straddling_read = owner.read_policy_target(store, straddling_ref)
    assert not straddling_read.reaches_target
    assert straddling_read.target_status == "model_world_sensitive"
    assert straddling_read.next_action == "review_model_world_sensitivity"
    assert straddling_read.best_level is not None and straddling_read.best_level.successes == 30
    assert straddling_read.confirmed_ceiling is not None
    assert straddling_read.confirmed_ceiling.successes == 31
    assert straddling_read.confirmed_ceiling_witness is not None
    assert straddling_read.confirmed_ceiling_witness.program_id == "office"
    assert straddling_read.confirmed_ceiling_witness.world_id == "held"
    straddling_office = next(row for row in straddling_read.readings if row.program_id == "office")
    assert straddling_office.model_world_range.lower.successes == 30
    assert straddling_office.model_world_range.upper.successes == 31

    # A fresh native replay at a lower goal. The best outcome and the
    # least-spend qualifying program answer different questions.
    lower_goal = request.model_copy(update={"target": Decimal(".7")})
    lower = _execute_and_read(store, lower_goal)
    assert lower.required_successes == 28
    assert lower.remaining_gap_count == 0
    assert lower.best_program_id == "office"
    assert lower.best_level is not None and lower.best_level.successes == 30
    assert lower.least_spend == Decimal(17)
    assert lower.least_spend_program_ids == ("reserve",)
    assert lower.least_spend_scope == "minimum_over_frozen_menu"

    # Removing the cheaper qualifying program leaves the next candidate as an
    # observed minimum, with the result explicitly limited by the open menu.
    without_reserve = _execute_and_read(
        store, lower_goal.model_copy(update={"max_programs": len(request.space.programs) - 1})
    )
    assert without_reserve.frontier_status == "open"
    assert without_reserve.best_program_id == "office"
    assert without_reserve.least_spend == Decimal(20)
    assert without_reserve.least_spend_program_ids == ("office",)
    assert without_reserve.least_spend_scope == "best_found_over_observed_programs"
    assert all(
        "reserve" not in {row.left_program_id, row.right_program_id}
        for row in without_reserve.outcome_overlaps
    )
    assert len(without_reserve.outcome_overlaps) == 2 * (7 * 6 // 2)

    # Equal declared costs retain every qualifying minimizer in stable order.
    tied_space = request.space.model_copy(
        update={
            "programs": tuple(
                program.model_copy(update={"spend": Decimal(20)})
                if program.program_id == "reserve"
                else program
                for program in request.space.programs
            )
        }
    )
    tied = _execute_and_read(store, lower_goal.model_copy(update={"space": tied_space}))
    assert tied.least_spend == Decimal(20)
    assert tied.least_spend_program_ids == ("office", "reserve")
    assert tied.least_spend_scope == "minimum_over_frozen_menu"

    # An exact decimal just above 28/40 requires the twenty-ninth success.
    near_boundary = _execute_and_read(
        store, request.model_copy(update={"target": Decimal(".7000000001")})
    )
    assert near_boundary.required_successes == 29
    assert near_boundary.remaining_gap_count == 0
    assert near_boundary.least_spend == Decimal(20)
    assert near_boundary.least_spend_program_ids == ("office",)

    ticks_without_observations = iter((0.0, 2.0, 2.0))
    with monkeypatch.context() as scoped:
        scoped.setattr(owner, "monotonic", lambda: next(ticks_without_observations))
        no_observations_ref = owner.execute_policy_target(
            store, lower_goal.model_copy(update={"wall_seconds": 1.0})
        )
    no_observations = owner.read_policy_target(store, no_observations_ref)
    assert no_observations.required_successes == 28
    assert no_observations.remaining_gap_count is None
    assert no_observations.best_level is None
    assert no_observations.least_spend_program_ids == ()
    assert no_observations.least_spend is None
    assert no_observations.least_spend_scope is None

    # Independently enumerate successful positions in the common 40-person
    # world. The held world keeps person 39 employed except when the native
    # capacity bundle also runs its prepare action. These are outcome counts,
    # not a claim that separate policies execute jointly.
    successful_positions = {
        program_id: {
            "base": set(members),
            "held": set(members) | ({39} if program_id != "capacity" else set()),
        }
        for program_id, members in _MASKS.items()
    }
    expected_overlaps = []
    for world_id in ("base", "held"):
        for left, right in combinations(sorted(_MASKS), 2):
            left_members = successful_positions[left][world_id]
            right_members = successful_positions[right][world_id]
            expected_overlaps.append(
                (
                    world_id,
                    left,
                    right,
                    40,
                    len(left_members & right_members),
                    len(left_members - right_members),
                    len(right_members - left_members),
                    40 - len(left_members | right_members),
                )
            )
    assert tuple(
        (
            row.world_id,
            row.left_program_id,
            row.right_program_id,
            row.denominator,
            row.both,
            row.left_only,
            row.right_only,
            row.neither,
        )
        for row in full.outcome_overlaps
    ) == tuple(expected_overlaps)
    assert len(full.outcome_overlaps) == 2 * (len(_MASKS) * (len(_MASKS) - 1) // 2)

    c = owner.PolicyTargetLimits.model_validate({**request.limits.model_dump(), "capacity": 31})
    upgraded = request.model_copy(update={"limits": c})
    raised = owner.read_policy_target(store, owner.execute_policy_target(store, upgraded))
    assert raised.reaches_target and raised.best_program_id == "capacity"
    assert raised.minimum_repair is None and not raised.binding_resources
    assert (
        raised.confirmed_ceiling is not None and raised.confirmed_ceiling.exact() >= request.target
    )
    assert raised.hard_legal_ceiling == full.hard_legal_ceiling
    _write(tmp_path / "resource-raised-reader.json", raised)

    # Use staffing hours instead of desks. Resource and price transform
    # together, whilst the native outcome and hard cap stay independently fixed.
    staffing = request.space.model_copy(
        update={
            "resource_id": "staffed_service_time",
            "resource_unit": "staff_hour",
            "programs": tuple(
                program.model_copy(update={"capacity_required": 10 * program.capacity_required})
                for program in request.space.programs
            ),
        }
    )
    staffing_limits = request.limits.model_copy(
        update={
            "capacity": 300,
            "extra_capacity_limit": 20,
            "capacity_unit_price": Decimal(".7"),
            "channel_prices": {"partner": Decimal(3)},
        }
    )
    same_goal = request.model_copy(update={"space": staffing, "limits": staffing_limits})
    converted = owner.read_policy_target(store, owner.execute_policy_target(store, same_goal))
    assert converted.resource_unit == "staff_hour"
    assert converted.confirmed_ceiling == full.confirmed_ceiling
    assert converted.minimum_repair is not None and converted.minimum_repair.coordinate == "channel"
    assert converted.minimum_repair.price == Decimal(3)
    staffing_repair = next(item for item in converted.repairs if item.coordinate == "capacity")
    assert staffing_repair.capacity == 310 and staffing_repair.price == Decimal(7)
    assert converted.hard_legal_ceiling == full.hard_legal_ceiling
    assert not next(
        row for row in converted.readings if row.program_id == "illegal"
    ).hard_limits_pass
    _write(tmp_path / "alternate-resource-reader.json", converted)

    # Stop real work after the first completed family, while controlling only
    # the timer to make the wall cutoff deterministic in the test.
    ticks = iter((0.0, 0.0, 0.0, 2.0, 2.0))
    with monkeypatch.context() as scoped:
        scoped.setattr(owner, "monotonic", lambda: next(ticks))
        timed_request = request.model_copy(update={"wall_seconds": 1.0})
        timed_ref = owner.execute_policy_target(store, timed_request)
    timed = owner.read_policy_target(store, timed_ref)
    assert timed.stop_reason == "wall_time" and timed.best_level == full.best_level
    assert timed.frontier_status == "open" and timed.confirmed_ceiling is None
    assert timed.target_status == "unresolved"
    assert len(timed.remaining_program_ids) == len(oracle) - 1
    _write(tmp_path / "timed-reader.json", timed)

    unbound_slot = request.space.model_copy(
        update={
            "outcome_slots": {
                **request.space.outcome_slots,
                "overall": "agents.__missing__",
            }
        }
    )
    with pytest.raises(ValueError, match="policy_target_world_outcome_slot_unbound"):
        owner.execute_policy_target(store, request.model_copy(update={"space": unbound_slot}))

    assert "reserve" in independently_feasible
    first, *other, reserve = selected.trials
    assert reserve.program_id == "reserve"
    for name, mutation, limitation in (
        ("no-closure", {"closure_ref": None}, "closure_missing"),
        (
            "missing-branch",
            {"trials": selected.trials[:-1]},
            "program_denominator_incomplete",
        ),
    ):
        altered = selected.model_copy(update=mutation)
        forged = owner._persist(store, altered, owner._RESULT, owner._receipt_inputs(altered))
        result = owner.read_policy_target(store, forged)
        assert result.stop_reason == "enumerated"
        assert result.best_level == full.best_level and result.confirmed_ceiling is None
        assert result.confirmed_ceiling_scope is None
        assert result.frontier_status == "open"
        assert result.target_status == "unresolved"
        assert limitation in result.proof_limitations
        assert result.minimum_repair_scope == "best_found_over_observed_programs"
        _write(tmp_path / f"{name}-reader.json", result)

    substituted = reserve.model_copy(update={"results": first.results})
    altered = selected.model_copy(update={"trials": (first, *other, substituted)})
    forged = owner._persist(store, altered, owner._RESULT, owner._receipt_inputs(altered))
    with pytest.raises(ValueError, match="policy_target_reopened_execution_basis_mismatch"):
        owner.read_policy_target(store, forged)
    _write(tmp_path / "substituted-branch-ref.json", forged)
    (tmp_path / "independent-enumeration.json").write_text(
        json.dumps(
            {
                "programs": oracle,
                "feasible": independently_feasible,
                "best": independently_best,
                "ceiling": [independently_feasible[independently_best], 40],
                "single_change_prices_usd": independent_prices,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def test_native_target_combo_budget_boundary_and_order_stable_selection(
    target_case: tuple[FileSystemCAS, owner.PolicyTargetRequest],
) -> None:
    """Apply a shared budget at its boundary and select tied evidence stably."""
    store, initial = target_case
    source_programs = {program.program_id: program for program in initial.space.programs}
    channel = source_programs["channel"]
    later = source_programs["later"]
    capacity = source_programs["capacity"]
    schedules = {
        "a": (channel, 30, Decimal(20)),
        "a_alias": (later, 30, Decimal(20)),
        "a+b": (capacity, 31, Decimal(40)),
    }
    programs = tuple(
        owner.PolicyTargetProgram(
            program_id=program_id,
            channel=source.channel,
            capacity_required=capacity,
            delivery_days=source.delivery_days,
            spend=spend,
            runs=source.runs,
        )
        for program_id, (source, capacity, spend) in schedules.items()
    )
    space = initial.space.model_copy(update={"programs": programs})

    def run(
        order: tuple[owner.PolicyTargetProgram, ...], budget: Decimal
    ) -> owner.PolicyTargetRead:
        request = owner.PolicyTargetRequest(
            space=space.model_copy(update={"programs": order}),
            target=Decimal(".7"),
            limits=owner.PolicyTargetLimits(
                capacity=31,
                deadline_days=3,
                budget=budget,
                channels=("office", "partner"),
            ),
        )
        return owner.read_policy_target(store, owner.execute_policy_target(store, request))

    reversed_programs = tuple(reversed(programs))
    exact_forward = run(programs, Decimal(40))
    exact_reverse = run(reversed_programs, Decimal(40))
    below_forward = run(programs, Decimal("39.999999"))

    assert exact_forward.best_program_id == exact_reverse.best_program_id == "a"
    assert exact_forward.reaches_target and exact_reverse.reaches_target
    assert below_forward.best_program_id == "a"
    assert below_forward.reaches_target
    for result in (exact_forward, exact_reverse):
        readings = {row.program_id: row for row in result.readings}
        assert readings["a"].conservative_level == readings["a_alias"].conservative_level
        assert readings["a+b"].operational_limits == ()
    readings = {row.program_id: row for row in below_forward.readings}
    assert readings["a+b"].operational_limits == ("budget",)

    receipt = owner._read(store, exact_forward.result_ref, owner._RESULT, owner._RunReceipt)
    trial_index = next(
        index for index, trial in enumerate(receipt.trials) if trial.program_id == "a_alias"
    )
    source_trial = next(trial for trial in receipt.trials if trial.program_id == "a+b")
    substituted_trials = list(receipt.trials)
    substituted_trials[trial_index] = substituted_trials[trial_index].model_copy(
        update={"results": source_trial.results}
    )
    substituted = receipt.model_copy(update={"trials": tuple(substituted_trials)})
    forged = owner._persist(store, substituted, owner._RESULT, owner._receipt_inputs(substituted))
    with pytest.raises(ValueError, match="policy_target_reopened_execution_basis_mismatch"):
        owner.read_policy_target(store, forged)


def test_native_thousand_person_joint_program_and_control_overlap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reopen a synthetic thousand-person case and simulate each joint menu.

    The group selectors declare only candidate eligibility. Every reported
    outcome comes from a native Foundry execution and its saved poststate.
    """
    store = FileSystemCAS(tmp_path / "cas")
    sizes = {"overall": 1000, "small": 100}
    with monkeypatch.context() as scoped:
        scoped.setattr(measured_helpers, "_SIZES", sizes)
        definitions = {group: measured_helpers._definition(store, group) for group in sizes}
        floor = ConstraintSpec(
            constraint_id="small_floor",
            slot_id="small",
            operator=">=",
            value=RateValue(value=Decimal(".5")),
        )
        frame = ProblemFrame(
            problem_id="employment_target_thousand",
            domain="custom",
            stakeholders=[
                StakeholderSpec(
                    stakeholder_id="small_group",
                    entity_type="agent",
                    role="protected service staff",
                    attributes={"protection": True},
                )
            ],
            objectives=[
                ObjectiveSpec(
                    objective_id="timely",
                    metric_id="overall",
                    direction="maximize",
                    target=Decimal(".50"),
                )
            ],
            hard_constraints=[floor],
        )
        frame_ref = _frame_ref(store, frame)
        rule_ref = persist_measured_decision_rule(
            store,
            MeasuredDecisionRule(
                case_id=frame.problem_id,
                revision="employment-floor-v1",
                rule_owner="local-stand",
                source_ref=frame_ref,
                constraints=(floor,),
                measurement_definitions=definitions,
                protected_groups={"small_floor": "small_group"},
            ),
        )
        baseline_overall = measured_helpers._observed(
            store,
            "overall",
            400,
            definitions["overall"],
            subgroup_completions=60,
            eligible_count=1000,
        )
        baseline_small = measured_helpers._observed(
            store,
            "small",
            60,
            definitions["small"],
            eligible_count=100,
        )
        alternate_overall = measured_helpers._observed(
            store,
            "overall",
            410,
            definitions["overall"],
            subgroup_completions=60,
            eligible_count=1000,
        )
        alternate_small = measured_helpers._observed(
            store,
            "small",
            60,
            definitions["small"],
            eligible_count=100,
        )
        selection = MeasuredDecisionSelection(
            frame_ref=frame_ref,
            rule_ref=rule_ref,
            measurement_definitions=definitions,
            measurement_groups={"small": "small_group"},
            cohort_start=measured_helpers._START.date(),
            cohort_end=measured_helpers._COHORT_END,
            as_of=measured_helpers._AS_OF,
            alternatives={
                "baseline": {"overall": baseline_overall, "small": baseline_small},
                "alternate": {"overall": alternate_overall, "small": alternate_small},
            },
        )
        decision = materialize_measured_decision(store, selection)

    baseline_ids = frozenset((*range(60), *range(100, 440)))
    eligible_ids = tuple(range(440, 1000))
    action_a_ids = eligible_ids[:50]
    action_b_ids = (*action_a_ids[:25], *eligible_ids[50:85])
    control_b_ids = (*action_a_ids[:20], *eligible_ids[50:90])
    action_members = {
        "action_a": action_a_ids,
        "action_b": action_b_ids,
        "control_b20": control_b_ids,
    }
    program_selections = {
        "baseline": (),
        "A": ("action_a",),
        "B": ("action_b",),
        "A+B": ("action_a", "action_b"),
        "B20": ("control_b20",),
        "A+B20": ("action_a", "control_b20"),
    }
    world_ref, runs = _world(
        tmp_path / "thousand-person-world",
        store,
        frame,
        decision,
        label="employment-thousand",
        initially_employed=tuple(sorted(baseline_ids)),
        monkeypatch=monkeypatch,
        agent_count=1000,
        action_members=action_members,
        program_selections=program_selections,
    )
    schedules = {
        "baseline": (0, Decimal(0)),
        "A": (1, Decimal(40)),
        "B": (1, Decimal(50)),
        "A+B": (2, Decimal(90)),
        "B20": (1, Decimal(50)),
        "A+B20": (2, Decimal(90)),
    }

    def make_program(program_id: str) -> owner.PolicyTargetProgram:
        capacity, spend = schedules[program_id]
        return owner.PolicyTargetProgram(
            program_id=program_id,
            channel="office",
            capacity_required=capacity,
            delivery_days=1,
            spend=spend,
            runs={"base": runs[program_id]},
        )

    primary_programs = tuple(make_program(name) for name in ("baseline", "A", "B", "A+B"))
    primary_space = owner.PolicyTargetSpace(
        decision_ref=decision,
        cohort_alternative_id="baseline",
        target_metric="overall",
        outcome_slots=_METRICS,
        resource_id="placement_desks",
        resource_unit="desk",
        currency="USD",
        base_world="base",
        world_refs={"base": world_ref},
        programs=primary_programs,
    )
    limits = owner.PolicyTargetLimits(
        capacity=2,
        deadline_days=1,
        budget=Decimal(100),
        channels=("office",),
    )
    goal_44 = owner.read_policy_target(
        store,
        owner.execute_policy_target(
            store,
            owner.PolicyTargetRequest(space=primary_space, target=Decimal(".44"), limits=limits),
        ),
    )
    goal_50 = owner.read_policy_target(
        store,
        owner.execute_policy_target(
            store,
            owner.PolicyTargetRequest(space=primary_space, target=Decimal(".50"), limits=limits),
        ),
    )

    def terminal_successes(result: owner.PolicyTargetRead, program_id: str) -> frozenset[int]:
        reading = next(row for row in result.readings if row.program_id == program_id)
        world = reading.world_results[0]
        execution = owner.admit_execution_source(store, world.result_ref)
        snapshot_ref = execution.simulation_result.state_snapshot_ref
        assert snapshot_ref is not None
        state = owner.load_state_snapshot(store, snapshot_ref=snapshot_ref)
        employed = owner.get_state_path(state, "agents.is_employed").tolist()
        return frozenset(index for index, value in enumerate(employed) if value)

    observed_baseline = terminal_successes(goal_44, "baseline")
    observed_a = terminal_successes(goal_44, "A")
    observed_b = terminal_successes(goal_44, "B")
    observed_ab = terminal_successes(goal_44, "A+B")
    new_a = observed_a - observed_baseline
    new_b = observed_b - observed_baseline
    new_ab = observed_ab - observed_baseline
    assert observed_baseline == baseline_ids
    assert len(observed_baseline) == 400
    assert len(new_a) == 50 and new_a == frozenset(action_a_ids)
    assert len(new_b) == 60 and new_b == frozenset(action_b_ids)
    assert len(new_a & new_b) == 25
    assert len(new_ab) == 85 and new_ab == new_a | new_b
    assert len(observed_ab) == 485
    assert all(row.hard_limits_pass for row in goal_44.readings)
    assert goal_44.outcome_basis["overall"].denominator == 1000
    assert goal_44.outcome_basis["small"].denominator == 100
    assert goal_44.required_successes == 440
    assert goal_44.readings[0].world_results[0].outcomes["small"].successes == 60
    assert goal_44.best_program_id == "A+B"
    assert goal_44.frontier_status == goal_50.frontier_status == "proved_on_frozen_space"
    assert goal_44.reaches_target and goal_44.least_spend == Decimal(40)
    assert goal_44.least_spend_program_ids == ("A",)
    assert next(row for row in goal_44.readings if row.program_id == "A+B").spend == Decimal(90)
    final_overlap = next(
        row
        for row in goal_44.outcome_overlaps
        if (row.left_program_id, row.right_program_id) == ("A", "B")
    )
    assert (final_overlap.both, final_overlap.left_only, final_overlap.right_only) == (
        425,
        25,
        35,
    )
    assert final_overlap.neither == 515
    assert not goal_50.reaches_target
    assert goal_50.best_program_id == "A+B"
    assert goal_50.best_level is not None and goal_50.best_level.successes == 485
    assert goal_50.confirmed_ceiling is not None and goal_50.confirmed_ceiling.successes == 485
    assert goal_50.confirmed_ceiling_scope == (
        "complete_feasible_frozen_program_menu_across_declared_model_worlds"
    )
    assert goal_50.confirmed_ceiling_witness is not None
    assert (
        goal_50.confirmed_ceiling_witness.program_id,
        goal_50.confirmed_ceiling_witness.world_id,
    ) == (
        "A+B",
        "base",
    )
    assert goal_50.target_status == "unreachable_on_frozen_space"
    assert goal_50.required_successes == 500
    assert goal_50.remaining_gap_count == 15
    assert goal_50.current_limits.budget == Decimal(100)
    assert "A+B20" not in goal_50.total_program_ids

    control_space = primary_space.model_copy(
        update={"programs": tuple(make_program(name) for name in ("B20", "A+B20"))}
    )
    control = owner.read_policy_target(
        store,
        owner.execute_policy_target(
            store,
            owner.PolicyTargetRequest(space=control_space, target=Decimal(".50"), limits=limits),
        ),
    )
    observed_control_b = terminal_successes(control, "B20")
    observed_control_ab = terminal_successes(control, "A+B20")
    new_control_b = observed_control_b - observed_baseline
    new_control_ab = observed_control_ab - observed_baseline
    assert len(new_control_b) == 60 and new_control_b == frozenset(control_b_ids)
    assert len(new_a & new_control_b) == 20
    assert len(new_control_ab) == 90 and new_control_ab == new_a | new_control_b
    assert len(observed_control_ab) == 490
    assert control.total_program_ids == ("B20", "A+B20")
    assert control.best_program_id == "A+B20"
    assert control.remaining_gap_count == 10
