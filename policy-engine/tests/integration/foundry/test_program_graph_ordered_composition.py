"""Exercise ordered composition in Foundry and independently replay its result."""

from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from fractions import Fraction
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
from polisyos.ir.governance.selector_expr import SelectorPredicate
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
    order: tuple[str, str],
    *,
    prerequisite: bool = False,
    a_start: int = 0,
) -> tuple[ArtifactRef, CompileResult]:
    source = validate_core_model_json_artifact(TrinityBundle, case.store, case.trinity_ref)
    spec = PolicySpec(
        schema_version=ORDERED_POLICY_SPEC_SCHEMA_VERSION,
        policy_id=label,
        interventions=[
            InterventionSpec(
                intervention_id="a",
                kind="tax_subsidy",
                priority=order.index("a"),
                target=SelectorPredicate(field="id", operator=SelectorOperator.EQUALS, value=0),
                schedule=ScheduleSpec(start_step=a_start, duration_steps=1),
                params={"rate": Decimal("0.125")},
            ),
            InterventionSpec(
                intervention_id="b",
                kind="tax_subsidy",
                priority=order.index("b"),
                target=SelectorPredicate(
                    field="income", operator=SelectorOperator.GREATER_EQUAL, value=110
                ),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={"rate": Decimal("0.25")},
                execution_prerequisites=["a"] if prerequisite else [],
            ),
        ],
        mechanism_bindings=[
            MechanismBinding(
                binding_id=f"binding_{action}",
                mechanism_id="tax_subsidy",
                intervention_ids=[action],
            )
            for action in ("a", "b")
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
        else:
            selected, rate = [value >= 110 for value in incomes], Fraction(1, 4)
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
        }
        for label, arm, selected, expected_order in (
            ("a_then_b", "a_then_b", None, ("a", "b")),
            ("b_then_a", "b_then_a", None, ("b", "a")),
            ("dependent_joint", "required", ("a", "b"), ("a", "b")),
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
                arm == "required"
            )
            applies = {
                node.node_id: node.op.params["binding_id"]
                for node in graph.nodes
                if node.op is not None and node.op.op_kind == "apply_mechanism"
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
