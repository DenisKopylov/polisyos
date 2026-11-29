"""Numerical oracle for an actual bound input consumed by selected Foundry."""

from __future__ import annotations

import json
from decimal import Decimal
from itertools import combinations
from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import input_ref_from_artifact_ref, validate_core_model_json_artifact
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import ConstraintReport, ExecuteRequest, Metrics, StateDelta
from polisyos.foundry.execute import admit_execution_source
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.execute.executor import load_state_snapshot, load_tensor
from tests._helpers.program_graph_tax_subsidy_input import (
    INCOME_VALUES,
    SUBSIDY_RATE,
    execute_program_graph_tax_subsidy_input_case,
    prepare_program_graph_tax_subsidy_input_case,
)


@pytest.mark.integration
def test_selected_program_graph_consumes_persisted_opening_balance(
    tmp_path: Path,
) -> None:
    """A public Foundry execution must consume the bound stock, not an empty default."""
    expected_subsidy = sum(INCOME_VALUES) * SUBSIDY_RATE
    assert expected_subsidy == 37.5

    for opening_balance, expected_final in ((1000, 962.5), (2000, 1962.5)):
        case = prepare_program_graph_tax_subsidy_input_case(
            tmp_path / str(int(opening_balance)),
            opening_balance_usd=opening_balance,
        )
        try:
            execution = execute_program_graph_tax_subsidy_input_case(case)
            reader = FileSystemCAS(case.store_root)
            admission = admit_execution_source(reader, execution.simulation_result_ref)
            assert admission.mode == "single_step_basis"
            assert admission.basis is not None
            assert admission.basis_ref is not None
            assert admission.simulation_result.execution_source_status == "single_step_basis"
            assert admission.simulation_result.execution_input_basis_ref == admission.basis_ref
            assert admission.basis.exec_plan_ref == case.exec_plan_ref
            assert admission.basis.program_graph_ref == case.program_graph_ref
            assert admission.basis.input_bindings_ref == case.input_bindings_ref
            assert admission.basis.bound_state_snapshot_ref == case.bound_state_snapshot_ref
            assert admission.basis.base_state_snapshot_ref == case.bound_state_snapshot_ref
            assert admission.basis.effective_step == 0
            assert admission.simulation_result.state_snapshot_ref is not None

            source = json.loads(reader.get_bytes(case.source_ref))
            assert source == {
                "agents": {"income": list(INCOME_VALUES)},
                "government_balance": opening_balance,
            }
            initial_state = load_state_snapshot(
                reader,
                snapshot_ref=case.bound_state_snapshot_ref,
            )
            final_state = load_state_snapshot(
                reader,
                snapshot_ref=admission.simulation_result.state_snapshot_ref,
            )
            np.testing.assert_allclose(
                np.asarray(initial_state.agents.income),
                np.asarray(INCOME_VALUES),
                rtol=0.0,
                atol=1e-6,
            )
            assert float(np.asarray(initial_state.government_balance).item()) == pytest.approx(
                opening_balance,
                rel=0.0,
                abs=1e-6,
            )
            np.testing.assert_allclose(
                np.asarray(final_state.agents.income),
                np.asarray((112.5, 225.0)),
                rtol=0.0,
                atol=1e-5,
            )
            assert float(np.asarray(final_state.government_balance).item()) == pytest.approx(
                opening_balance - expected_subsidy,
                rel=0.0,
                abs=1e-5,
            )
            assert float(np.asarray(final_state.government_balance).item()) == pytest.approx(
                expected_final,
                rel=0.0,
                abs=1e-5,
            )
        finally:
            case.close()


@pytest.mark.integration
@pytest.mark.parametrize("reserve_usd", [10, 12])
def test_shared_reserve_checks_every_action_subset_in_selected_program(
    tmp_path: Path, reserve_usd: int
) -> None:
    """Check the real joint fiscal state against the registered opening-reserve floor."""
    subsidy_targets = (("subsidy_a", 0), ("subsidy_b", 1), ("subsidy_c", 2))
    named_demands = dict.fromkeys((name for name, _ in subsidy_targets), 4)
    trials = [
        (targets, 0)
        for count in range(len(subsidy_targets) + 1)
        for targets in combinations(subsidy_targets, count)
    ]
    if reserve_usd == 10:
        trials.append((subsidy_targets, None))

    store = FileSystemCAS(tmp_path / "shared-reserve")
    for targets, minimum_balance in trials:
        # Compare each compiled intervention set with the independent signed
        # demand calculation. The 10-USD control removes only the floor.
        demand = sum(named_demands[name] for name, _ in targets)
        expected_balance = reserve_usd - demand
        feasible = minimum_balance is None or expected_balance >= minimum_balance
        case = prepare_program_graph_tax_subsidy_input_case(
            tmp_path,
            opening_balance_usd=reserve_usd,
            income_values=(16, 16, 16),
            subsidy_targets=targets,
            subsidy_rate=0.25,
            minimum_balance_usd=minimum_balance,
            store=store,
        )
        result = execute_foundry(
            store,
            ExecuteRequest(
                exec_plan_ref=case.exec_plan_ref,
                registry_bundle_ref=case.registry_bundle_ref,
                input_bindings_ref=case.input_bindings_ref,
                return_selected_profile=True,
            ),
        )

        reader = FileSystemCAS(store.root)
        derived = {item.role: item.ref for item in result.derived_refs}
        report_ref = derived["constraint_report"]
        assert report_ref.manifest_profile_sha256 is not None
        manifest = reader.get_manifest(report_ref)
        for role, ref in (
            ("program_graph", case.program_graph_ref),
            ("exec_plan", case.exec_plan_ref),
        ):
            (actual,) = [item for item in manifest.inputs if item.role == role]
            assert actual == input_ref_from_artifact_ref(ref, role=role)
        report = validate_core_model_json_artifact(ConstraintReport, reader, report_ref)
        metrics = validate_core_model_json_artifact(Metrics, reader, derived["metrics"])
        delta = validate_core_model_json_artifact(StateDelta, reader, derived["state_delta"])
        assert delta.base_ref == case.bound_state_snapshot_ref
        assert metrics.values["applied_nodes"] == len(targets)
        balance_ops = [op for op in delta.ops if op.slot_id == "government.balance"]
        if targets:
            (balance_op,) = balance_ops
            assert balance_op.op == "add" and balance_op.value_ref is not None
            assert load_tensor(reader, balance_op.value_ref).item() == -demand
        else:
            assert not balance_ops

        assert result.ok is report.ok is feasible
        assert report.hard_fail is (not feasible)
        if minimum_balance is None:
            assert report.total_constraints == 0
            assert report.violations == []
        else:
            assert report.total_constraints == 1
            (check,) = report.violations
            assert (check.constraint_id, check.slot_id, check.operator) == (
                "min_balance",
                "government.balance",
                ">=",
            )
            assert check.severity == "hard"
            assert Decimal(check.expected) == minimum_balance
            assert Decimal(check.actual) == expected_balance
            assert check.violated is (not feasible)

        if feasible:
            assert result.simulation_result_ref is not None
            admission = admit_execution_source(reader, result.simulation_result_ref)
            assert (
                admission.basis is not None and admission.basis.exec_plan_ref == case.exec_plan_ref
            )
            assert admission.simulation_result.state_snapshot_ref is not None
            final = load_state_snapshot(
                reader, snapshot_ref=admission.simulation_result.state_snapshot_ref
            )
            assert np.asarray(final.government_balance).item() == expected_balance
            selected_agents = {target for _, target in targets}
            np.testing.assert_array_equal(
                np.asarray(final.agents.income),
                [20 if agent in selected_agents else 16 for agent in range(3)],
            )
        else:
            assert "hard_constraint_violation" in result.notes
            assert result.simulation_result_ref is None
