"""Exercise ordered composition in Foundry and independently replay its result."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from decimal import Decimal
from fractions import Fraction
from itertools import permutations
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.foundry import (
    CompileRequest,
    ConstraintReport,
    ExecPlan,
    ExecPlanRef,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryExecutionInputBasisRef,
    LoweredIR,
    MethodExecutionBundle,
    MethodMetricBindingSet,
    MethodMetricBindingSetRef,
    ProgramGraph,
    ProgramGraphRef,
    SimulationResultRef,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.execute.actuation import create_program_graph_actuation_selection
from polisyos.foundry.execute.api import admit_execution_source
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.ir.governance.policy_spec import (
    ORDERED_POLICY_SPEC_SCHEMA_VERSION,
    InterventionSpec,
    MechanismBinding,
    PolicySpec,
)
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorAll, SelectorPredicate
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from tests._helpers.program_graph_tax_subsidy_input import (
    ProgramGraphTaxSubsidyInputCase,
    prepare_program_graph_tax_subsidy_input_case,
)

if TYPE_CHECKING:
    from polisyos.core.contracts.foundry import CompileResult


def _compile_arm(
    case: ProgramGraphTaxSubsidyInputCase,
    label: str,
    order: tuple[str, ...],
    *,
    prerequisite: bool = False,
    branch: bool = False,
    ordered_three: bool = False,
    wide_population: bool = False,
    a_start: int = 0,
) -> tuple[ArtifactRef, CompileResult]:
    source = validate_core_model_json_artifact(TrinityBundle, case.store, case.trinity_ref)
    action_target = (
        SelectorPredicate(field="id", operator=SelectorOperator.IN, value=list(range(9)))
        if wide_population
        else SelectorPredicate(field="id", operator=SelectorOperator.EQUALS, value=0)
    )
    income_target = SelectorPredicate(
        field="income", operator=SelectorOperator.GREATER_EQUAL, value=110
    )
    b_target = (
        SelectorAll(clauses=[action_target, income_target]) if wide_population else income_target
    )
    c_target = (
        SelectorAll(
            clauses=[
                action_target,
                SelectorPredicate(
                    field="income", operator=SelectorOperator.GREATER_EQUAL, value=180
                ),
            ]
        )
        if ordered_three
        else SelectorPredicate(field="id", operator=SelectorOperator.EQUALS, value=1)
    )
    spec = PolicySpec(
        schema_version=ORDERED_POLICY_SPEC_SCHEMA_VERSION,
        policy_id=label,
        interventions=[
            InterventionSpec(
                intervention_id="a",
                kind="tax_subsidy",
                priority=None if branch else order.index("a"),
                target=action_target,
                schedule=ScheduleSpec(start_step=a_start, duration_steps=1),
                params={"rate": Decimal("0.125")},
            ),
            InterventionSpec(
                intervention_id="b",
                kind="tax_subsidy",
                priority=None if branch else order.index("b"),
                target=b_target,
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={"rate": Decimal("0.25")},
                execution_prerequisites=["a"] if prerequisite or branch else [],
            ),
            *(
                [
                    InterventionSpec(
                        intervention_id="c",
                        kind="tax_subsidy",
                        priority=order.index("c") if ordered_three else None,
                        target=c_target,
                        schedule=ScheduleSpec(start_step=0, duration_steps=1),
                        params={"rate": Decimal("0.125") if ordered_three else Decimal("0.025")},
                        execution_prerequisites=["a"] if branch else [],
                    )
                ]
                if branch or ordered_three
                else []
            ),
        ],
        mechanism_bindings=[
            MechanismBinding(
                binding_id=f"binding_{action}",
                mechanism_id="tax_subsidy",
                intervention_ids=[action],
            )
            for action in (("a", "b", "c") if branch or ordered_three else ("a", "b"))
        ],
    )
    asset = source.model_copy(update={"policy_spec": spec})
    candidate = persist_policy_candidate_schema(
        case.store,
        PolicyCandidateSchema(
            candidate_id=label,
            trinity_bundle=asset,
            target_population=TargetPopulationSpec(
                population_id="fixture_agents",
                description="Synthetic agent rows for the ordered program oracle.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(case.data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(case.registry_bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(case.store),
        asset,
        inputs=[input_ref_from_artifact_ref(candidate, role="policy_candidate")],
    )
    trinity_ref = ArtifactRef.model_validate(trinity.model_dump(mode="python"))
    compiled = compile_foundry(
        case.store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=trinity_ref,
            registry_bundle_ref=case.registry_bundle_ref,
            return_selected_profile=True,
        ),
    )
    return trinity_ref, compiled


def _graph_ref(compiled: CompileResult) -> ProgramGraphRef:
    (ref,) = [item.ref for item in compiled.derived_refs if item.role == "program_graph"]
    return ProgramGraphRef.model_validate(ref.model_dump(mode="python"))


def _request(
    case: ProgramGraphTaxSubsidyInputCase,
    plan_ref: ExecPlanRef,
    graph_ref: ProgramGraphRef,
    selected: tuple[str, ...] | None,
) -> ExecuteRequest:
    selection = (
        create_program_graph_actuation_selection(
            case.store,
            program_ref=graph_ref,
            exec_plan_ref=plan_ref,
            selected_intervention_ids=selected,
        )
        if selected is not None
        else None
    )
    return ExecuteRequest(
        schema_version="1.1" if selection is not None else "1.0",
        exec_plan_ref=plan_ref,
        input_bindings_ref=case.input_bindings_ref,
        registry_bundle_ref=case.registry_bundle_ref,
        actuation_selection_ref=selection,
        exec_config=FoundryExecConfig(seed=23),
        return_selected_profile=True,
    )


class _Observer:
    def __init__(self) -> None:
        self.calls: list[tuple[list[float], list[bool], float]] = []
        self.positions: list[tuple[str, int, int]] = []
        self.callables: list[str] = []
        self.outcomes: list[str] = []

    def graph_started(self, **_values: Any) -> None:
        pass

    def graph_finished(self, **_values: Any) -> None:
        pass

    def node_finished(self, **_values: Any) -> None:
        pass

    def mechanism_started(self, **values: Any) -> None:
        state = values["state"]
        self.positions.append((values["node_id"], values["step"], values["plan_index"]))
        selected_call = values["selected_call"]
        self.callables.append(f"{selected_call.__module__}.{selected_call.__qualname__}")
        self.calls.append(
            (
                np.asarray(state.agents.income).tolist(),
                np.asarray(values["target_mask"]).tolist(),
                np.asarray(state.government_balance).item(),
            )
        )

    def mechanism_finished(self, **values: Any) -> None:
        self.outcomes.append(values["status"])


def _oracle(
    order: tuple[str, ...],
) -> tuple[list[tuple[list[float], list[bool], float]], list[float], float]:
    """Independently compute the complete ordered fiscal scenario with exact arithmetic."""
    incomes = [Fraction(100), Fraction(200)]
    balance = Fraction(1000)
    calls = []
    for action in order:
        if action == "a":
            selected, rate = [True, False], Fraction(1, 8)
        elif action == "c":
            selected, rate = [False, True], Fraction(1, 40)
        else:
            selected, rate = [value >= 110 for value in incomes], Fraction(1, 4)
        calls.append(([float(value) for value in incomes], selected, float(balance)))
        for index, applies in enumerate(selected):
            if applies:
                amount = incomes[index] * rate
                incomes[index] += amount
                balance -= amount
    return calls, [float(value) for value in incomes], float(balance)


def _three_action_oracle(
    order: tuple[str, ...],
) -> tuple[list[tuple[list[float], list[bool], float]], list[float], float]:
    """Compute every person's exact fiscal state after one of the six real action orders."""
    incomes = [Fraction(value) for value in (100, 105, 110, 115, 120, 125, 130, 135, 140)]
    balance = Fraction(2000)
    calls = []
    for action in order:
        if action == "a":
            selected, rate = [True] * len(incomes), Fraction(1, 8)
        elif action == "b":
            selected, rate = [value >= 110 for value in incomes], Fraction(1, 4)
        else:
            selected, rate = [value >= 180 for value in incomes], Fraction(1, 8)
        calls.append(([float(value) for value in incomes], selected, float(balance)))
        for index, applies in enumerate(selected):
            if applies:
                amount = incomes[index] * rate
                incomes[index] += amount
                balance -= amount
    return calls, [float(value) for value in incomes], float(balance)


_FRESH_READ = """
import json
import sys
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import SimulationResultRef
from polisyos.foundry.execute.api import admit_execution_source, execute
from polisyos.foundry.execute.executor import load_state_snapshot

store = FileSystemCAS(sys.argv[1])
ref = SimulationResultRef.model_validate_json(sys.argv[2])
admitted = admit_execution_source(store, ref)
assert admitted.basis is not None
state = load_state_snapshot(store, snapshot_ref=admitted.simulation_result.state_snapshot_ref)
replay = execute(store, admitted.basis.request)
assert replay.ok
replayed = admit_execution_source(store, replay.simulation_result_ref)
assert replayed.basis is not None
assert replayed.basis.exec_plan_ref == admitted.basis.exec_plan_ref
assert replayed.basis.input_bindings_ref == admitted.basis.input_bindings_ref
assert replayed.basis.actuation_selection_ref == admitted.basis.actuation_selection_ref
state_again = load_state_snapshot(store, snapshot_ref=replayed.simulation_result.state_snapshot_ref)
assert state_again.agents.income.tolist() == state.agents.income.tolist()
assert float(state_again.government_balance) == float(state.government_balance)
print(json.dumps({
    "plan": admitted.basis.exec_plan_ref.model_dump(mode="json"),
    "graph": admitted.basis.program_graph_ref.model_dump(mode="json"),
    "income": state.agents.income.tolist(),
    "balance": float(state.government_balance),
}))
"""


@pytest.mark.integration
def test_ordered_program_reads_the_first_action_in_second_actual_call(tmp_path: Path) -> None:
    """Compare both orders, the allowed branch, and an unavailable actual prerequisite."""
    case = prepare_program_graph_tax_subsidy_input_case(
        tmp_path, opening_balance_usd=1000, minimum_balance_usd=900
    )
    receipts: dict[str, Any] = {}
    try:
        compiled_arms = {
            "a_then_b": _compile_arm(case, "a_then_b", ("a", "b")),
            "b_then_a": _compile_arm(case, "b_then_a", ("b", "a")),
            "required": _compile_arm(case, "required", ("a", "b"), prerequisite=True),
            "branch": _compile_arm(case, "branch", ("a", "b", "c"), branch=True),
        }
        for label, arm, selected, expected_order in (
            ("a_then_b", "a_then_b", None, ("a", "b")),
            ("b_then_a", "b_then_a", None, ("b", "a")),
            ("dependent_joint", "required", ("a", "b"), ("a", "b")),
            ("branching_actions", "branch", None, ("a", "b", "c")),
            ("independent_a", "required", ("a",), ("a",)),
            ("held_b", "required", ("b",), ()),
        ):
            trinity_ref, compiled = compiled_arms[arm]
            assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
            graph_ref = _graph_ref(compiled)
            graph = validate_core_model_json_artifact(ProgramGraph, case.store, graph_ref)
            assert graph.ir_ref == trinity_ref
            assert graph.lowered_ir_ref is not None
            lowering = validate_core_model_json_artifact(
                LoweredIR, case.store, graph.lowered_ir_ref
            )
            assert lowering.composition_rule == "priority_and_preconditions.v1"
            assert any(edge.relation == "execution_precondition" for edge in graph.edges) is (
                arm in {"required", "branch"}
            )
            applies = {
                node.node_id: node.op.params["binding_id"]
                for node in graph.nodes
                if node.op is not None and node.op.op_kind == "apply_mechanism"
            }
            if arm == "branch":
                action_nodes = {
                    binding.removeprefix("binding_"): node for node, binding in applies.items()
                }
                assert {
                    (edge.src, edge.dst, edge.relation)
                    for edge in graph.edges
                    if edge.relation == "execution_precondition"
                    and edge.src in applies
                    and edge.dst in applies
                } == {
                    (action_nodes["a"], action_nodes["b"], "execution_precondition"),
                    (action_nodes["a"], action_nodes["c"], "execution_precondition"),
                }
            for node in graph.nodes:
                if node.node_id in applies:
                    assert {"agents.income", "government.balance"} <= set(node.outputs)
            request = _request(case, compiled.exec_plan_ref, graph_ref, selected)
            proof = _Observer()
            executed = execute_foundry(case.store, request, observer=proof)
            assert executed.method_execution_bundle_ref is not None, executed.notes
            capture = validate_core_model_json_artifact(
                MethodExecutionBundle, case.store, executed.method_execution_bundle_ref
            )
            captured_calls = [
                (row.node_id, row.plan_index)
                for row in capture.occurrences
                if row.node_id in applies and row.status == "succeeded"
            ]
            assert captured_calls == [(node, position) for node, _, position in proof.positions]
            receipts[label] = {
                "graph_ref": graph_ref.model_dump(mode="json"),
                "lowering_ref": graph.lowered_ir_ref.model_dump(mode="json"),
                "edges": [edge.model_dump(mode="json") for edge in graph.edges],
                "compile_report_ref": compiled.compile_report_ref.model_dump(mode="json"),
                "actual_arguments": proof.calls,
                "actual_callables": proof.callables,
                "actual_step_positions": [
                    (applies[node], step, position) for node, step, position in proof.positions
                ],
                "captured_occurrences": [
                    (row.node_id, row.plan_index, row.status) for row in capture.occurrences
                ],
                "request": request.model_dump(mode="json"),
                "result": executed.model_dump(mode="json"),
            }
            if not expected_order:
                assert not executed.ok and executed.simulation_result_ref is None
                assert any(
                    "ordered_composition_required_predecessor_unavailable" in note
                    for note in executed.notes
                ), executed.notes
                assert proof.calls == []
                assert [
                    applies[row.node_id] for row in capture.occurrences if row.status == "failed"
                ] == ["binding_b"]
                continue
            expected_calls, expected_income, expected_balance = _oracle(expected_order)
            assert executed.ok and executed.simulation_result_ref is not None, executed.notes
            (constraint_ref,) = [
                item.ref for item in executed.derived_refs if item.role == "constraint_report"
            ]
            report = validate_core_model_json_artifact(ConstraintReport, case.store, constraint_ref)
            assert report.ok and report.total_constraints == 1
            (reserve,) = report.violations
            assert reserve.slot_id == "government.balance" and not reserve.violated
            assert Decimal(reserve.expected) == 900
            assert Decimal(reserve.actual) == Decimal(str(expected_balance))
            assert proof.calls == expected_calls
            assert proof.outcomes == ["returned"] * len(expected_order)
            event_positions = receipts[label]["actual_step_positions"]
            assert [binding for binding, _, _ in event_positions] == [
                f"binding_{action}" for action in expected_order
            ]
            indexes = [index for _, step, index in event_positions if step == 0]
            assert len(indexes) == len(expected_order) and indexes == sorted(set(indexes))
            fresh = subprocess.run(
                (
                    sys.executable,
                    "-B",
                    "-c",
                    _FRESH_READ,
                    str(case.store_root),
                    executed.simulation_result_ref.model_dump_json(),
                ),
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert fresh.returncode == 0, fresh.stderr
            readback = json.loads(fresh.stdout.splitlines()[-1])
            assert readback["plan"] == compiled.exec_plan_ref.model_dump(mode="json")
            assert readback["graph"] == graph_ref.model_dump(mode="json")
            assert readback["income"] == expected_income
            assert readback["balance"] == expected_balance
            receipts[label]["fresh_readback"] = readback
            receipts[label]["fraction_oracle"] = {
                "arguments": expected_calls,
                "income": expected_income,
                "balance": expected_balance,
            }
        assert receipts["a_then_b"]["fresh_readback"]["income"] == [140.625, 250.0]
        assert receipts["b_then_a"]["fresh_readback"]["income"] == [112.5, 250.0]
    finally:
        case.close()
    (tmp_path / "ordered-proof.json").write_text(json.dumps(receipts, indent=2), encoding="utf-8")


@pytest.mark.integration
def test_all_six_registered_action_orders_match_nine_person_oracle_and_shared_reserve(
    tmp_path: Path,
) -> None:
    """Replay every order through native Foundry execution for a varied nine-person cohort."""
    case = prepare_program_graph_tax_subsidy_input_case(
        tmp_path,
        opening_balance_usd=2000,
        minimum_balance_usd=1400,
        income_values=(100, 105, 110, 115, 120, 125, 130, 135, 140),
    )
    try:
        for order in permutations(("a", "b", "c")):
            label = "six_order_" + "_then_".join(order)
            trinity_ref, compiled = _compile_arm(
                case,
                label,
                order,
                ordered_three=True,
                wide_population=True,
            )
            assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
            graph_ref = _graph_ref(compiled)
            graph = validate_core_model_json_artifact(ProgramGraph, case.store, graph_ref)
            assert graph.ir_ref == trinity_ref
            assert graph.lowered_ir_ref is not None
            lowering = validate_core_model_json_artifact(
                LoweredIR, case.store, graph.lowered_ir_ref
            )
            assert lowering.composition_rule == "priority_and_preconditions.v1"
            assert not any(edge.relation == "execution_precondition" for edge in graph.edges)

            applies = {
                node.node_id: node.op.params["binding_id"]
                for node in graph.nodes
                if node.op is not None and node.op.op_kind == "apply_mechanism"
            }
            observer = _Observer()
            executed = execute_foundry(
                case.store,
                _request(case, compiled.exec_plan_ref, graph_ref, None),
                observer=observer,
            )
            assert executed.ok and executed.simulation_result_ref is not None, executed.notes
            assert executed.method_execution_bundle_ref is not None
            capture = validate_core_model_json_artifact(
                MethodExecutionBundle, case.store, executed.method_execution_bundle_ref
            )
            expected_calls, expected_income, expected_balance = _three_action_oracle(order)
            assert len(observer.calls) == len(order)
            for observed, expected in zip(observer.calls, expected_calls, strict=True):
                np.testing.assert_allclose(observed[0], expected[0], rtol=0, atol=1e-9)
                assert observed[1] == expected[1]
                np.testing.assert_allclose(observed[2], expected[2], rtol=0, atol=1e-9)
            assert observer.outcomes == ["returned"] * len(order)
            assert [applies[node] for node, _, _ in observer.positions] == [
                f"binding_{action}" for action in order
            ]
            assert [
                (row.node_id, row.plan_index)
                for row in capture.occurrences
                if row.node_id in applies and row.status == "succeeded"
            ] == [(node, position) for node, _, position in observer.positions]

            (constraint_ref,) = [
                item.ref for item in executed.derived_refs if item.role == "constraint_report"
            ]
            report = validate_core_model_json_artifact(ConstraintReport, case.store, constraint_ref)
            assert report.ok and report.total_constraints == 1
            (reserve,) = report.violations
            assert reserve.slot_id == "government.balance" and not reserve.violated
            assert Decimal(reserve.expected) == 1400
            assert Decimal(reserve.actual) == Decimal(str(expected_balance))

            independent_reader = FileSystemCAS(case.store_root)
            admitted = admit_execution_source(independent_reader, executed.simulation_result_ref)
            assert admitted.basis is not None
            assert admitted.basis.exec_plan_ref == compiled.exec_plan_ref
            assert admitted.basis.program_graph_ref == graph_ref
            from polisyos.foundry.execute.executor import load_state_snapshot

            state = load_state_snapshot(
                independent_reader,
                snapshot_ref=admitted.simulation_result.state_snapshot_ref,
            )
            np.testing.assert_allclose(state.agents.income, expected_income, rtol=0, atol=1e-9)
            np.testing.assert_allclose(
                float(state.government_balance), expected_balance, rtol=0, atol=1e-9
            )
    finally:
        case.close()


def _replace_selected_artifact(
    case: ProgramGraphTaxSubsidyInputCase,
    original_ref: ArtifactRef,
    payload: dict[str, Any],
    input_changes: dict[str, ArtifactRef] | None = None,
) -> ArtifactRef:
    original = case.store.get_manifest(original_ref)
    replacements = input_changes or {}
    return case.store.put_json(
        payload,
        PutOptions(
            kind=original.kind,
            media_type=original.media_type,
            schema=original.artifact_schema,
            producer=original.producer,
            inputs=[
                input_ref_from_artifact_ref(replacements[edge.role], role=edge.role)
                if edge.role in replacements
                else edge
                for edge in original.inputs
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _persist_variant_plan(
    case: ProgramGraphTaxSubsidyInputCase,
    original_plan_ref: ExecPlanRef,
    plan: ExecPlan,
    graph_ref: ProgramGraphRef,
) -> ExecPlanRef:
    manifest = case.store.get_manifest(original_plan_ref)
    (binding_edge,) = [item for item in manifest.inputs if item.role == "method_metric_bindings"]
    binding_ref = MethodMetricBindingSetRef(
        artifact_id=binding_edge.artifact_id,
        manifest_profile_sha256=binding_edge.manifest_profile_sha256,
    )
    binding_set = validate_core_model_json_artifact(MethodMetricBindingSet, case.store, binding_ref)
    if binding_set.program_graph_ref != graph_ref:
        binding_ref = MethodMetricBindingSetRef.model_validate(
            _replace_selected_artifact(
                case,
                binding_ref,
                binding_set.model_copy(update={"program_graph_ref": graph_ref}).model_dump(
                    mode="json"
                ),
                {"program_graph": graph_ref},
            ).model_dump(mode="python")
        )
    return ExecPlanRef.model_validate(
        _replace_selected_artifact(
            case,
            original_plan_ref,
            plan.model_copy(update={"program_ref": graph_ref}).model_dump(mode="json"),
            {"program_graph": graph_ref, "method_metric_bindings": binding_ref},
        ).model_dump(mode="python")
    )


def _rebind_result_to_mutant(
    case: ProgramGraphTaxSubsidyInputCase,
    original_result_ref: SimulationResultRef,
    plan_ref: ExecPlanRef,
    graph_ref: ProgramGraphRef,
) -> SimulationResultRef:
    admitted = admit_execution_source(case.store, original_result_ref)
    assert admitted.basis is not None and admitted.basis_ref is not None
    basis = admitted.basis.model_copy(
        update={
            "exec_plan_ref": plan_ref,
            "program_graph_ref": graph_ref,
            "request": admitted.basis.request.model_copy(update={"exec_plan_ref": plan_ref}),
        }
    )
    basis_ref = FoundryExecutionInputBasisRef.model_validate(
        _replace_selected_artifact(
            case, admitted.basis_ref, basis.model_dump(mode="json")
        ).model_dump(mode="python")
    )
    result = admitted.simulation_result.model_copy(
        update={"exec_plan_ref": plan_ref, "execution_input_basis_ref": basis_ref}
    )
    return SimulationResultRef.model_validate(
        _replace_selected_artifact(
            case,
            original_result_ref,
            result.model_dump(mode="json"),
            {"exec_plan": plan_ref, "execution_input_basis": basis_ref},
        ).model_dump(mode="python")
    )


@pytest.mark.integration
def test_neither_a_compile_marker_nor_flat_graph_can_replace_ordered_prerequisite(
    tmp_path: Path,
) -> None:
    """Delete the actual dependency on the selected path while retaining the manifest version."""
    case = prepare_program_graph_tax_subsidy_input_case(tmp_path, opening_balance_usd=1000)
    mutant_receipts: list[dict[str, Any]] = []
    try:
        _, compiled = _compile_arm(case, "selected_prerequisite", ("a", "b"), prerequisite=True)
        assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
        graph_ref = _graph_ref(compiled)
        graph = validate_core_model_json_artifact(ProgramGraph, case.store, graph_ref)
        plan = validate_core_model_json_artifact(ExecPlan, case.store, compiled.exec_plan_ref)
        original = execute_foundry(
            case.store, _request(case, compiled.exec_plan_ref, graph_ref, None)
        )
        assert original.ok and original.simulation_result_ref is not None
        for removed in (("execution_precondition",), ("execution_precondition", "ordered_before")):
            remaining = [edge for edge in graph.edges if edge.relation not in removed]
            assert len(remaining) < len(graph.edges)
            mutated_graph = graph.model_copy(update={"edges": remaining})
            updated_graph_ref = ProgramGraphRef.model_validate(
                _replace_selected_artifact(
                    case,
                    graph_ref,
                    mutated_graph.to_artifact_payload(),
                ).model_dump(mode="python")
            )
            updated_plan_ref = _persist_variant_plan(
                case, compiled.exec_plan_ref, plan, updated_graph_ref
            )
            assert mutated_graph.schema_version == graph.schema_version
            assert mutated_graph.lowered_ir_ref == graph.lowered_ir_ref
            assert updated_graph_ref != graph_ref and updated_graph_ref.manifest_profile_sha256
            observer = _Observer()
            with pytest.raises(
                ValueError, match="ordered_composition_dependency_edges_mismatch"
            ) as mutant_error:
                execute_foundry(
                    case.store,
                    _request(case, updated_plan_ref, updated_graph_ref, None),
                    observer=observer,
                )
            assert observer.calls == []
            mutant_result_ref = _rebind_result_to_mutant(
                case, original.simulation_result_ref, updated_plan_ref, updated_graph_ref
            )
            with pytest.raises(
                ValueError, match="ordered_composition_dependency_edges_mismatch"
            ) as unadmitted:
                admit_execution_source(FileSystemCAS(case.store_root), mutant_result_ref)
            mutant_receipts.append(
                {
                    "removed_relations": removed,
                    "graph_ref": updated_graph_ref.model_dump(mode="json"),
                    "exec_plan_ref": updated_plan_ref.model_dump(mode="json"),
                    "refusal": str(mutant_error.value),
                    "claimed_result_ref": mutant_result_ref.model_dump(mode="json"),
                    "reader_refusal": str(unadmitted.value),
                    "mechanism_invocations": len(observer.calls),
                }
            )
        assert compiled.ok and compiled.compile_report_ref.manifest_profile_sha256
        reversed_order = plan.model_copy(update={"order": list(reversed(plan.order))})
        reversed_plan = _persist_variant_plan(
            case, compiled.exec_plan_ref, reversed_order, graph_ref
        )
        with pytest.raises(
            ValueError, match="ordered_composition_plan_order_mismatch"
        ) as wrong_order:
            execute_foundry(case.store, _request(case, reversed_plan, graph_ref, None))

        _, impossible = _compile_arm(case, "impossible_order", ("b", "a"), prerequisite=True)
        assert not impossible.ok and impossible.exec_plan_ref is None
        assert any("ordered_composition_graph_invalid" in note for note in impossible.notes)

        _, unverified = _compile_arm(
            case, "unavailable_schedule", ("a", "b"), prerequisite=True, a_start=1
        )
        assert unverified.ok and unverified.exec_plan_ref is not None, unverified.notes
        unverified_graph = _graph_ref(unverified)
        blocked = execute_foundry(
            case.store,
            _request(case, unverified.exec_plan_ref, unverified_graph, ("a", "b")),
        )
        assert not blocked.ok and blocked.simulation_result_ref is None
        assert any(
            "ordered_composition_required_predecessor_unavailable" in note for note in blocked.notes
        ), blocked.notes
        (tmp_path / "ordered-falsification.json").write_text(
            json.dumps(
                {
                    "original_graph_ref": graph_ref.model_dump(mode="json"),
                    "original_plan_ref": compiled.exec_plan_ref.model_dump(mode="json"),
                    "retained_compile_report_ref": compiled.compile_report_ref.model_dump(
                        mode="json"
                    ),
                    "graph_schema_version": graph.schema_version,
                    "mutants": mutant_receipts,
                    "reversed_plan_ref": reversed_plan.model_dump(mode="json"),
                    "reversed_order_refusal": str(wrong_order.value),
                    "cyclic_order_refusal": impossible.notes,
                    "inactive_prerequisite_refusal": blocked.notes,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    finally:
        case.close()


@pytest.mark.integration
def test_distinct_method_families_replay_one_saved_observation_and_refuse_stale_link(
    tmp_path: Path,
) -> None:
    """Reconcile two method families through one persisted input and graph edge."""
    from dataclasses import replace
    from io import BytesIO

    from polisyos.core.contracts.foundry import MethodOutputPayload, MethodOutputPayloadV11
    from polisyos.core.contracts.method_input import MethodOutputInputPortSource
    from polisyos.foundry.compile.method_dataflow import resolve_method_output_input_bindings
    from polisyos.foundry.data_plane.bindings import load_input_bindings
    from polisyos.foundry.methods.registry import MethodRegistry
    from tests._helpers.registered_derived_method_input import (
        materialize_registered_method_input_case,
    )
    from tests._helpers.selected_method_output_input import (
        SELECTED_METHOD_OUTPUT_CALLS,
        SelectedMethodOutputConsumer,
        SelectedMethodOutputProducer,
        build_selected_method_output_plan,
        persist_and_compile_selected_method_output_plan,
        prepare_selected_method_output_input_case,
    )

    producer_class = type(
        "D23AccountingProjection",
        (SelectedMethodOutputProducer,),
        {
            "signature": replace(
                SelectedMethodOutputProducer.signature,
                namespace="tests.d23.accounting",
                name="observed_flow_projection",
                family="tests.d23.accounting_projection",
            ),
            "metadata": replace(
                SelectedMethodOutputProducer.metadata,
                description="Controlled accounting-family projection of one selected flow.",
            ),
        },
    )
    consumer_class = type(
        "D23DistributionProjection",
        (SelectedMethodOutputConsumer,),
        {
            "signature": replace(
                SelectedMethodOutputConsumer.signature,
                namespace="tests.d23.distribution",
                name="observed_flow_distribution_projection",
                family="tests.d23.distribution_projection",
            ),
            "metadata": replace(
                SelectedMethodOutputConsumer.metadata,
                description="Controlled distribution-family projection of its linked input.",
            ),
        },
    )
    assert producer_class.signature.family != consumer_class.signature.family

    registry = MethodRegistry.get_instance()
    case: ProgramGraphTaxSubsidyInputCase | None = None
    SELECTED_METHOD_OUTPUT_CALLS.clear()
    try:
        case, metadata = prepare_selected_method_output_input_case(
            tmp_path / "d23-same-observation",
            producer_class=producer_class,
            consumer_class=consumer_class,
        )
        materialized = materialize_registered_method_input_case(case, metadata)
        bindings = load_input_bindings(case.store, materialized.input_bindings_ref)
        (selected_input,) = bindings.selected_method_inputs
        observed_value = float(
            np.load(
                BytesIO(case.store.get_bytes(selected_input.npy_value_ref)),
                allow_pickle=False,
            ).item()
        )

        request = ExecuteRequest(
            exec_plan_ref=case.exec_plan_ref,
            registry_bundle_ref=case.registry_bundle_ref,
            input_bindings_ref=materialized.input_bindings_ref,
            exec_config=FoundryExecConfig(
                schema_version="1.0",
                seed=31,
                method_execution_mode="sequential",
            ),
            return_selected_profile=True,
        )
        first = execute_foundry(case.store, request)
        assert first.ok and first.method_execution_bundle_ref is not None, first.notes
        first_bundle = validate_core_model_json_artifact(
            MethodExecutionBundle, case.store, first.method_execution_bundle_ref
        )

        def captured_method_values(bundle: MethodExecutionBundle) -> dict[str, float]:
            values: dict[str, float] = {}
            for occurrence in bundle.occurrences:
                if occurrence.node_kind != "method":
                    continue
                for slot in occurrence.output_slots:
                    if slot.status != "captured" or slot.output_ref is None:
                        continue
                    manifest = case.store.get_manifest(slot.output_ref)
                    if manifest.artifact_schema.version == "1.1":
                        payload = validate_core_model_json_artifact(
                            MethodOutputPayloadV11, case.store, slot.output_ref
                        )
                        value = float(
                            np.frombuffer(
                                bytes.fromhex(payload.raw_bytes_hex),
                                dtype=np.dtype(payload.value_identity.dtype),
                            )[0]
                        )
                    else:
                        payload = validate_core_model_json_artifact(
                            MethodOutputPayload, case.store, slot.output_ref
                        )
                        value = float(payload.value)
                    values[occurrence.node_id] = value
            return values

        first_outputs = captured_method_values(first_bundle)

        assert first_outputs == {
            "flow.producer": observed_value * 2.0,
            "flow.consumer": observed_value * 6.0,
        }
        assert [
            ("producer", observed_value),
            ("consumer", observed_value * 2.0),
        ] == SELECTED_METHOD_OUTPUT_CALLS
        (consumption,) = first_bundle.method_output_consumptions or ()
        assert consumption.producer_node_id == "flow.producer"
        assert consumption.consumer_node_id == "flow.consumer"
        assert consumption.producer_raw_bytes_sha256 == (
            consumption.consumer_argument_raw_bytes_sha256
        )

        replay = execute_foundry(case.store, request)
        assert replay.ok and replay.method_execution_bundle_ref is not None, replay.notes
        replay_bundle = validate_core_model_json_artifact(
            MethodExecutionBundle, case.store, replay.method_execution_bundle_ref
        )
        assert captured_method_values(replay_bundle) == first_outputs
        (replay_consumption,) = replay_bundle.method_output_consumptions or ()
        assert replay_consumption.producer_node_id == consumption.producer_node_id
        assert replay_consumption.consumer_node_id == consumption.consumer_node_id
        assert replay_consumption.producer_raw_bytes_sha256 == (
            replay_consumption.consumer_argument_raw_bytes_sha256
        )
        assert SELECTED_METHOD_OUTPUT_CALLS[2:] == [
            ("producer", observed_value),
            ("consumer", observed_value * 2.0),
        ]

        stale_plan = build_selected_method_output_plan(
            producer_class=producer_class,
            consumer_class=consumer_class,
            consumer_source=MethodOutputInputPortSource(
                source_kind="method_output",
                producer_node_id="flow.removed_producer",
                output_slot_id="result",
            ),
            plan_id="d23-stale-method-output-binding",
        )
        with pytest.raises(ValueError, match="method_dataflow_producer_node_missing"):
            resolve_method_output_input_bindings(
                stale_plan,
                registry=registry,
                allow_method_output=True,
            )
        stale_compile = persist_and_compile_selected_method_output_plan(case, stale_plan)
        assert not stale_compile.ok, stale_compile.notes
        assert stale_compile.exec_plan_ref is None
    finally:
        SELECTED_METHOD_OUTPUT_CALLS.clear()
        registry.unregister(producer_class.signature.fqn)
        registry.unregister(consumer_class.signature.fqn)
        if case is not None:
            case.close()


@pytest.mark.integration
def test_persisted_method_dag_runs_parallel_join_and_retains_local_failure(
    tmp_path: Path,
) -> None:
    """Exercise the saved method DAG through both runtime schedules and its consumer."""
    import hashlib
    import tracemalloc
    from collections import Counter
    from dataclasses import replace
    from io import BytesIO
    from time import perf_counter, process_time, sleep

    from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagNode
    from polisyos.core.contracts.foundry import (
        FoundryExecConfig,
        MethodExecutionBundle,
        MethodOutputPayload,
        MethodOutputPayloadV11,
    )
    from polisyos.core.contracts.method_input import (
        MethodOutputInputPortSource,
        RegistrySlotInputPortSource,
    )
    from polisyos.foundry.data_plane.bindings import load_input_bindings
    from polisyos.foundry.methods.base import SideEffectProfile
    from polisyos.foundry.methods.catalog.policy.accounting import PeriodFlowToStock
    from polisyos.foundry.methods.registry import MethodRegistry
    from tests._helpers.registered_derived_method_input import (
        materialize_registered_method_input_case,
    )
    from tests._helpers.selected_method_output_input import (
        SelectedMethodOutputConsumer,
        SelectedMethodOutputProducer,
        persist_and_compile_selected_method_output_plan,
        prepare_selected_method_output_input_case,
    )

    calls: list[tuple[str, dict[str, float]]] = []
    base_signature = SelectedMethodOutputProducer.signature
    base_metadata = SelectedMethodOutputProducer.metadata
    base_input = base_signature.get_input_slot("period_flow")
    base_output = base_signature.get_output_slot("result")
    assert base_input is not None and base_output is not None

    def make_method(
        name: str,
        input_slots: tuple[Any, ...],
        output_name: str,
        calculate: Any,
        *,
        delay_seconds: float = 0.0,
        required_deps: tuple[str, ...] = (),
    ) -> type[Any]:
        output_slot = replace(base_output, name=output_name, description=f"Output of {name}.")
        signature = replace(
            base_signature,
            name=name,
            input_slots=frozenset(input_slots),
            output_slots=frozenset({output_slot}),
        )
        metadata = replace(
            base_metadata,
            description=f"Offline registered method fixture {name}.",
            equations={output_name: f"fixture:{name}"},
            assumptions={"empirical_status": "not_established"},
            output_interpretation="Controlled scalar arithmetic for runtime integration only.",
            required_deps=required_deps,
            side_effect_profile=SideEffectProfile.NONE,
        )

        def pure_step(state: Any, params: dict[str, Any]) -> dict[str, np.float64]:
            assert set(params) <= {"__rng__", "__seed__"}
            expected_inputs = {slot.name for slot in input_slots}
            if isinstance(state, Mapping):
                assert set(state) == expected_inputs
                values = {
                    slot_id: float(np.asarray(value).item()) for slot_id, value in state.items()
                }
            else:
                assert len(expected_inputs) == 1
                (input_name,) = tuple(expected_inputs)
                values = {input_name: float(np.asarray(state).item())}
            calls.append((name, values))
            if delay_seconds:
                sleep(delay_seconds)
            return {output_name: np.float64(calculate(values))}

        return type(
            f"RuntimeGraphMethod_{name}",
            (SelectedMethodOutputProducer,),
            {
                "signature": signature,
                "metadata": metadata,
                "side_effect_profile": SideEffectProfile.NONE,
                "runtime_stack": ("numpy",),
                "required_deps": required_deps,
                "pure_step": staticmethod(pure_step),
            },
        )

    left = make_method(
        "runtime_graph_left",
        (base_input,),
        "left_value",
        lambda values: values["period_flow"] + 1.0,
        delay_seconds=0.025,
    )
    right = make_method(
        "runtime_graph_right",
        (),
        "right_value",
        lambda _values: 7.0,
        delay_seconds=0.025,
    )
    left_output = left.signature.get_output_slot("left_value")
    right_output = right.signature.get_output_slot("right_value")
    assert left_output is not None and right_output is not None
    join = make_method(
        "runtime_graph_join",
        (replace(left_output, name="left_input"), replace(right_output, name="right_input")),
        "joined_value",
        lambda values: values["left_input"] + values["right_input"],
    )
    join_reusing_left_output = make_method(
        "runtime_graph_join_reusing_left_output",
        (
            replace(left_output, name="left_input"),
            replace(left_output, name="left_copy_input"),
            replace(right_output, name="right_input"),
        ),
        "joined_value",
        lambda values: (values["left_input"] + values["left_copy_input"] + values["right_input"]),
    )
    join_output = join.signature.get_output_slot("joined_value")
    assert join_output is not None
    tail = make_method(
        "runtime_graph_tail",
        (replace(join_output, name="joined_input"),),
        "tail_value",
        lambda values: values["joined_input"] * 3.0,
    )
    registry = MethodRegistry.get_instance()
    case = None
    fanout_case = None

    def plan_for(
        right_method: type[Any],
        plan_id: str,
        *,
        join_method: type[Any] = join,
        reuse_left_output: bool = False,
    ) -> ExecutionPlan:
        methods = {
            "right": right_method,
            "left": left,
            "join": join_method,
            "tail": tail,
        }
        join_ports = {
            "left_input": MethodOutputInputPortSource(
                source_kind="method_output",
                producer_node_id="left",
                output_slot_id="left_value",
            ),
            "right_input": MethodOutputInputPortSource(
                source_kind="method_output",
                producer_node_id="right",
                output_slot_id="right_value",
            ),
        }
        if reuse_left_output:
            join_ports["left_copy_input"] = MethodOutputInputPortSource(
                source_kind="method_output",
                producer_node_id="left",
                output_slot_id="left_value",
            )
        ports = {
            "right": {},
            "left": {
                "period_flow": RegistrySlotInputPortSource(
                    source_kind="registry_slot", slot_id="period_flow"
                )
            },
            "join": join_ports,
            "tail": {
                "joined_input": MethodOutputInputPortSource(
                    source_kind="method_output",
                    producer_node_id="join",
                    output_slot_id="joined_value",
                )
            },
        }
        nodes = []
        for node_id in ("right", "left", "join", "tail"):
            method_class = methods[node_id]
            signature = method_class.signature
            nodes.append(
                MethodDagNode(
                    node_id=node_id,
                    method_fqn=signature.fqn,
                    method_version=signature.version,
                    backend=signature.execution_backend.value,
                    params={},
                    reads_slots=sorted(signature.input_slot_names),
                    writes_slots=sorted(signature.output_slot_names),
                    state_writes=[],
                    input_ports=ports[node_id],
                )
            )
        return ExecutionPlan(
            schema_version="1.2",
            plan_id=plan_id,
            method_dag=nodes,
        )

    try:
        case, metadata = prepare_selected_method_output_input_case(tmp_path / "method-dag")
        for method_class in (left, right, join, join_reusing_left_output, tail):
            registry.register(method_class, override=True)
        compiled = persist_and_compile_selected_method_output_plan(
            case,
            plan_for(right, "runtime-parallel-method-dag"),
        )
        assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
        (graph_ref,) = [item.ref for item in compiled.derived_refs if item.role == "program_graph"]
        case = replace(
            case,
            exec_plan_ref=compiled.exec_plan_ref,
            program_graph_ref=graph_ref,
            compile_report_ref=compiled.compile_report_ref,
        )
        materialized = materialize_registered_method_input_case(
            case,
            metadata,
            ratio_value=Decimal("-0.03"),
            denominator_value=Decimal("200000000000"),
        )
        bindings = load_input_bindings(case.store, materialized.input_bindings_ref)
        (selected_input,) = bindings.selected_method_inputs
        input_array = np.load(
            BytesIO(case.store.get_bytes(selected_input.npy_value_ref)), allow_pickle=False
        )
        source_value = float(input_array.item())
        expected = {
            "left": source_value + 1.0,
            "right": 7.0,
            "join": source_value + 8.0,
            "tail_input": source_value + 8.0,
        }

        def request_for(
            plan_ref: Any,
            mode: str,
            input_bindings_ref: Any | None = None,
            registry_bundle_ref: Any | None = None,
        ) -> ExecuteRequest:
            return ExecuteRequest(
                exec_plan_ref=plan_ref,
                registry_bundle_ref=(
                    case.registry_bundle_ref if registry_bundle_ref is None else registry_bundle_ref
                ),
                input_bindings_ref=(
                    materialized.input_bindings_ref
                    if input_bindings_ref is None
                    else input_bindings_ref
                ),
                exec_config=FoundryExecConfig(
                    schema_version="1.1" if mode == "async" else "1.0",
                    seed=31,
                    method_execution_mode=mode,
                ),
                return_selected_profile=True,
            )

        def timed_execution(mode: str) -> tuple[Any, float, float, int]:
            calls.clear()
            tracemalloc.start()
            tracemalloc.reset_peak()
            cpu_start = process_time()
            wall_start = perf_counter()
            result = execute_foundry(case.store, request_for(compiled.exec_plan_ref, mode))
            wall_ms = (perf_counter() - wall_start) * 1000.0
            cpu_ms = (process_time() - cpu_start) * 1000.0
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            return result, wall_ms, cpu_ms, peak_bytes

        sequential, sequential_wall_ms, sequential_cpu_ms, sequential_peak_bytes = timed_execution(
            "sequential"
        )
        parallel, parallel_wall_ms, parallel_cpu_ms, parallel_peak_bytes = timed_execution("async")
        assert sequential.ok and sequential.method_execution_bundle_ref is not None, (
            sequential.notes
        )
        assert parallel.ok and parallel.method_execution_bundle_ref is not None, parallel.notes
        sequential_bundle = validate_core_model_json_artifact(
            MethodExecutionBundle, case.store, sequential.method_execution_bundle_ref
        )
        parallel_bundle = validate_core_model_json_artifact(
            MethodExecutionBundle, case.store, parallel.method_execution_bundle_ref
        )
        assert all(item.status == "succeeded" for item in sequential_bundle.occurrences)
        assert all(item.status == "succeeded" for item in parallel_bundle.occurrences)
        assert len(sequential_bundle.runtime_schedules) == 1, (
            "sequential runtime schedule missing: "
            f"schedules={sequential_bundle.runtime_schedules!r}; "
            f"occurrences={[(item.invocation_id, item.node_id, item.node_kind, item.status) for item in sequential_bundle.occurrences]!r}; "
            f"limitations={sequential_bundle.limitations!r}"
        )
        assert len(parallel_bundle.runtime_schedules) == 1, (
            "async runtime schedule missing: "
            f"schedules={parallel_bundle.runtime_schedules!r}; "
            f"occurrences={[(item.invocation_id, item.node_id, item.node_kind, item.status) for item in parallel_bundle.occurrences]!r}; "
            f"limitations={parallel_bundle.limitations!r}"
        )
        (sequential_schedule,) = sequential_bundle.runtime_schedules
        (parallel_schedule,) = parallel_bundle.runtime_schedules
        assert sequential_schedule.mode == "sequential"
        assert parallel_schedule.mode == "async", (
            f"parallel mode fell back: schedule={parallel_schedule!r}; "
            f"limitations={parallel_bundle.limitations!r}"
        )
        assert sequential_schedule.completion == parallel_schedule.completion == "completed"

        def scheduled_node_waves(bundle: MethodExecutionBundle, schedule: Any) -> list[list[str]]:
            node_by_occurrence = {item.occurrence_id: item.node_id for item in bundle.occurrences}
            return [[node_by_occurrence[item] for item in wave] for wave in schedule.waves]

        sequential_waves = scheduled_node_waves(sequential_bundle, sequential_schedule)
        parallel_waves = scheduled_node_waves(parallel_bundle, parallel_schedule)
        assert [len(wave) for wave in sequential_waves] == [1, 1, 1, 1]
        assert len(parallel_waves) == 3 and {"left", "right"} == set(parallel_waves[0])
        assert parallel_waves[1:] == [["join"], ["tail"]]
        assert {name for name, _ in calls} == {
            "runtime_graph_left",
            "runtime_graph_right",
            "runtime_graph_join",
            "runtime_graph_tail",
        }
        assert dict(calls)["runtime_graph_tail"]["joined_input"] == expected["tail_input"]

        def captured_values(bundle: MethodExecutionBundle) -> dict[str, float]:
            values: dict[str, float] = {}
            for occurrence in bundle.occurrences:
                for slot in occurrence.output_slots:
                    if slot.status != "captured" or slot.output_ref is None:
                        continue
                    manifest = case.store.get_manifest(slot.output_ref)
                    if manifest.artifact_schema.version == "1.1":
                        payload = validate_core_model_json_artifact(
                            MethodOutputPayloadV11, case.store, slot.output_ref
                        )
                        value = float(
                            np.frombuffer(
                                bytes.fromhex(payload.raw_bytes_hex),
                                dtype=np.dtype(payload.value_identity.dtype),
                            )[0]
                        )
                    else:
                        payload = validate_core_model_json_artifact(
                            MethodOutputPayload, case.store, slot.output_ref
                        )
                        value = float(payload.value)
                    values[occurrence.node_id] = value
            return values

        def captured_value_digests(
            bundle: MethodExecutionBundle,
            artifact_store: Any | None = None,
        ) -> dict[str, str]:
            output_store = case.store if artifact_store is None else artifact_store
            digests: dict[str, str] = {}
            for occurrence in bundle.occurrences:
                for slot in occurrence.output_slots:
                    if slot.status != "captured" or slot.output_ref is None:
                        continue
                    manifest = output_store.get_manifest(slot.output_ref)
                    if manifest.artifact_schema.version == "1.1":
                        payload = validate_core_model_json_artifact(
                            MethodOutputPayloadV11, output_store, slot.output_ref
                        )
                        digest = payload.raw_bytes_sha256
                    else:
                        payload = validate_core_model_json_artifact(
                            MethodOutputPayload, output_store, slot.output_ref
                        )
                        digest = hashlib.sha256(
                            np.asarray(payload.value, dtype=np.float64).tobytes()
                        ).hexdigest()
                    digests[occurrence.node_id] = digest
            return digests

        sequential_values = captured_values(sequential_bundle)
        parallel_values = captured_values(parallel_bundle)
        assert sequential_values == parallel_values
        assert sequential_values["left"] == expected["left"]
        assert sequential_values["right"] == expected["right"]
        assert sequential_values["join"] == expected["join"]
        sequential_method_seeds = {
            item.node_id: item.dispatch.method_seed
            for item in sequential_bundle.occurrences
            if item.dispatch is not None
        }
        parallel_method_seeds = {
            item.node_id: item.dispatch.method_seed
            for item in parallel_bundle.occurrences
            if item.dispatch is not None
        }
        assert sequential_method_seeds == parallel_method_seeds
        assert {
            row.consumer_node_id for row in parallel_bundle.method_output_consumptions or ()
        } == {
            "join",
            "tail",
        }
        parallel_dispatch_by_node = {
            row.node_id: row.dispatch.dispatch_elapsed_ms
            for row in parallel_bundle.occurrences
            if row.dispatch is not None
        }
        sequential_dispatch_by_node = {
            row.node_id: row.dispatch.dispatch_elapsed_ms
            for row in sequential_bundle.occurrences
            if row.dispatch is not None
        }
        parallel_critical_dispatch_ms = sum(
            max(parallel_dispatch_by_node[node_id] or 0.0 for node_id in wave)
            for wave in parallel_waves
        )
        sequential_critical_dispatch_ms = sum(
            max(sequential_dispatch_by_node[node_id] or 0.0 for node_id in wave)
            for wave in sequential_waves
        )
        input_bytes = len(case.store.get_bytes(selected_input.npy_value_ref))
        captured_output_bytes = sum(
            len(case.store.get_bytes(slot.output_ref))
            for occurrence in parallel_bundle.occurrences
            for slot in occurrence.output_slots
            if slot.status == "captured" and slot.output_ref is not None
        )
        print(
            json.dumps(
                {
                    "profile": "one controlled offline comparison; no p95 claim",
                    "nodes": len(parallel_bundle.occurrences),
                    "edges": len(
                        validate_core_model_json_artifact(ProgramGraph, case.store, graph_ref).edges
                    ),
                    "input_bytes": input_bytes,
                    "captured_output_bytes": captured_output_bytes,
                    "sequential_wave_widths": [len(wave) for wave in sequential_waves],
                    "async_wave_widths": [len(wave) for wave in parallel_waves],
                    "sequential_dispatch_critical_ms": sequential_critical_dispatch_ms,
                    "async_dispatch_critical_ms": parallel_critical_dispatch_ms,
                    "sequential_end_to_end_wall_ms": sequential_wall_ms,
                    "async_end_to_end_wall_ms": parallel_wall_ms,
                    "sequential_process_cpu_ms": sequential_cpu_ms,
                    "async_process_cpu_ms": parallel_cpu_ms,
                    "sequential_python_peak_bytes": sequential_peak_bytes,
                    "async_python_peak_bytes": parallel_peak_bytes,
                },
                sort_keys=True,
            )
        )

        original_right_dependencies = right.required_deps
        right.required_deps = ("policyos-test-missing-runtime-dependency-16-10",)
        try:
            calls.clear()
            partial = execute_foundry(
                case.store,
                request_for(compiled.exec_plan_ref, "async"),
            )
        finally:
            right.required_deps = original_right_dependencies
        assert not partial.ok and partial.method_execution_bundle_ref is not None
        partial_bundle = validate_core_model_json_artifact(
            MethodExecutionBundle, case.store, partial.method_execution_bundle_ref
        )
        statuses = {
            item.node_id: item.status
            for item in partial_bundle.occurrences
            if item.node_kind == "method"
        }
        assert statuses == {
            "right": "failed",
            "left": "succeeded",
            "join": "skipped",
            "tail": "skipped",
        }
        assert {
            item.node_id: item.status
            for item in partial_bundle.occurrences
            if item.node_kind == "op"
        } == {"op.merge_state": "succeeded", "op.check_constraints": "succeeded"}
        (partial_schedule,) = partial_bundle.runtime_schedules
        assert partial_schedule.mode == "async" and partial_schedule.completion == "partial"
        partial_waves = scheduled_node_waves(partial_bundle, partial_schedule)
        assert len(partial_waves) == 1 and set(partial_waves[0]) == {"right", "left"}
        assert calls == [("runtime_graph_left", {"period_flow": source_value})]
        assert any(
            occurrence.dispatch is not None
            and occurrence.dispatch.failure_type.endswith(".MethodDependencyUnavailableError")
            for occurrence in partial_bundle.occurrences
            if occurrence.node_id == "right"
        )

        fanout_case, fanout_metadata = prepare_selected_method_output_input_case(
            tmp_path / "method-dag-fanout"
        )
        fanout_compiled = persist_and_compile_selected_method_output_plan(
            fanout_case,
            plan_for(
                right,
                "runtime-method-dag-output-fanout",
                join_method=join_reusing_left_output,
                reuse_left_output=True,
            ),
        )
        assert fanout_compiled.ok and fanout_compiled.exec_plan_ref is not None, (
            fanout_compiled.notes
        )
        (fanout_graph_ref,) = [
            item.ref for item in fanout_compiled.derived_refs if item.role == "program_graph"
        ]
        fanout_case = replace(
            fanout_case,
            exec_plan_ref=fanout_compiled.exec_plan_ref,
            program_graph_ref=fanout_graph_ref,
            compile_report_ref=fanout_compiled.compile_report_ref,
        )
        fanout_materialized = materialize_registered_method_input_case(
            fanout_case,
            fanout_metadata,
            ratio_value=Decimal("-0.03"),
            denominator_value=Decimal("200000000000"),
        )
        calls.clear()
        fanout_sequential = execute_foundry(
            fanout_case.store,
            request_for(
                fanout_compiled.exec_plan_ref,
                "sequential",
                fanout_materialized.input_bindings_ref,
                fanout_case.registry_bundle_ref,
            ),
        )
        fanout_sequential_calls = list(calls)
        calls.clear()
        fanout_async_request = execute_foundry(
            fanout_case.store,
            request_for(
                fanout_compiled.exec_plan_ref,
                "async",
                fanout_materialized.input_bindings_ref,
                fanout_case.registry_bundle_ref,
            ),
        )
        fanout_async_request_calls = list(calls)
        assert fanout_sequential.ok and fanout_sequential.method_execution_bundle_ref is not None, (
            fanout_sequential.notes
        )
        assert (
            fanout_async_request.ok and fanout_async_request.method_execution_bundle_ref is not None
        ), fanout_async_request.notes
        fanout_sequential_bundle = validate_core_model_json_artifact(
            MethodExecutionBundle,
            fanout_case.store,
            fanout_sequential.method_execution_bundle_ref,
        )
        fanout_fallback_bundle = validate_core_model_json_artifact(
            MethodExecutionBundle,
            fanout_case.store,
            fanout_async_request.method_execution_bundle_ref,
        )
        (fanout_sequential_schedule,) = fanout_sequential_bundle.runtime_schedules
        (fanout_fallback_schedule,) = fanout_fallback_bundle.runtime_schedules
        assert fanout_sequential_schedule.mode == "sequential"
        assert fanout_fallback_schedule.mode == "sequential"
        assert "method_dag_async_not_admitted" in fanout_fallback_bundle.limitations
        expected_once = Counter(
            {
                "runtime_graph_left": 1,
                "runtime_graph_right": 1,
                "runtime_graph_join_reusing_left_output": 1,
                "runtime_graph_tail": 1,
            }
        )
        assert Counter(name for name, _ in fanout_sequential_calls) == expected_once
        assert Counter(name for name, _ in fanout_async_request_calls) == expected_once
        assert captured_value_digests(
            fanout_sequential_bundle, fanout_case.store
        ) == captured_value_digests(fanout_fallback_bundle, fanout_case.store)
        fanout_join_call = next(
            values
            for name, values in fanout_async_request_calls
            if name == "runtime_graph_join_reusing_left_output"
        )
        assert fanout_join_call["left_input"] == fanout_join_call["left_copy_input"]
        fanout_digests = captured_value_digests(fanout_fallback_bundle, fanout_case.store)
        join_consumptions = tuple(
            row
            for row in fanout_fallback_bundle.method_output_consumptions or ()
            if row.consumer_node_id == "join"
        )
        assert {
            (
                row.consumer_input_slot_id,
                row.producer_output_slot_id,
                row.producer_raw_bytes_sha256,
                row.consumer_argument_raw_bytes_sha256,
            )
            for row in join_consumptions
        } == {
            ("left_input", "left_value", fanout_digests["left"], fanout_digests["left"]),
            (
                "left_copy_input",
                "left_value",
                fanout_digests["left"],
                fanout_digests["left"],
            ),
            ("right_input", "right_value", fanout_digests["right"], fanout_digests["right"]),
        }
    finally:
        for method_class in (left, right, join, join_reusing_left_output, tail):
            registry.unregister(method_class.signature.fqn)
        if fanout_case is not None:
            fanout_case.close()
        if case is not None:
            case.close()
        registry.unregister(SelectedMethodOutputProducer.signature.fqn)
        registry.unregister(SelectedMethodOutputConsumer.signature.fqn)
        registry.register(PeriodFlowToStock, override=True)
