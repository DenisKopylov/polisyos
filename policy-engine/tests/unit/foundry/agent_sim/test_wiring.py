from __future__ import annotations

import jax.numpy as jnp
import numpy as np
import pytest

from polisyos.core.contracts import DataTrust, ValueOuterSet
from polisyos.foundry.agent_sim.distributions import compute_gini_hard, compute_palma_ratio
from polisyos.foundry.agent_sim.wiring import (
    ContractsDistributionAwareExecutor,
    ContractsGraphAwareExecutor,
    ContractsPopulationAwareExecutor,
    FirmLifecycleEventBatch,
    FirmLifecycleEventType,
    InterventionMechanismConfig,
    ProcurementShockBatch,
    multiplex_layer_code,
)
from polisyos.foundry.contracts.state import (
    AgentSimRuntimeState,
    CellState,
    GlobalState,
    HouseholdCellState,
    ModelAgentBooleanState,
    ProcurementGraphState,
)
from polisyos.ir.governance.policy_spec import CompiledLexIntervention, InterventionSpec
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.observation.contracts import MultiplexGraphLayerId


def _household_value_outer_set(
    *,
    lower: tuple[float, ...] = (20.0, 150.0),
    upper: tuple[float, ...] = (40.0, 150.0),
    identification_mode: str = "proxy_identified",
) -> ValueOuterSet:
    return ValueOuterSet.interval_box(
        coordinates=tuple(f"household_cells.disposable_income[{idx}]" for idx in range(len(lower))),
        lower=lower,
        upper=upper,
        identification_mode=identification_mode,
        assumptions=("d3_bias_corrected_household_bounds",),
        assumption_status="externally_supported",
        calibration_scope={
            "population": "synthetic_household_cells",
            "regime": "test_regime",
            "measurement": "household_distribution",
        },
        data_trust=DataTrust(
            tier="derived_proxy",
            trust_cap=0.6,
            trust_multiplier=0.6,
            min_coverage=0.35,
            max_coverage=0.85,
            promotion_floor=0.5,
            authority_ref="repo://l5/measurement_registry.json#/trust_tiers/derived_proxy",
        ),
        world_model_record_ref="world_model_record_test",
        epoch="test_regime",
        representation_status="certified",
    )


def _base_multiscale_state(*, n_agents: int = 4, n_firms: int = 3) -> GlobalState:
    return GlobalState.empty(
        n_agents=n_agents,
        n_firms=n_firms,
        n_cells=3,
        n_household_cells=2,
    ).replace(
        cells=CellState.empty(3),
        household_cells=HouseholdCellState.empty(2).replace(
            cell_id=np.asarray([0, 1], dtype=np.int32),
            disposable_income=np.asarray([30.0, 150.0], dtype=np.float32),
            value_outer_set=_household_value_outer_set(),
        ),
    )


def test_population_executor_updates_cell_firm_count_from_firm_events() -> None:
    state = _base_multiscale_state(n_agents=2, n_firms=3).replace(
        agents=GlobalState.empty(n_agents=2, n_firms=3).agents.replace(
            active=np.asarray([True, True]),
            household_cell_id=np.asarray([0, 1], dtype=np.int32),
            is_employed=np.asarray([True, False]),
            employer_id=np.asarray([1, -1], dtype=np.int32),
        ),
        firms=GlobalState.empty(n_agents=2, n_firms=3).firms.replace(
            active=np.asarray([True, True, False]),
            firm_id=np.asarray([10, 20, -1], dtype=np.int32),
            cell_id=np.asarray([0, 1, -1], dtype=np.int32),
            firm_type_id=np.asarray([1, 2, 0], dtype=np.int32),
            sector_id=np.asarray([1, 2, 0], dtype=np.int32),
        ),
    )
    executor = ContractsPopulationAwareExecutor()
    firm_events = FirmLifecycleEventBatch.from_records(
        [
            {
                "event_type": FirmLifecycleEventType.ENTRY,
                "firm_id": 30,
                "cell_id": 0,
                "firm_type_id": 3,
                "sector_id": 3,
                "cash": 5000.0,
            },
            {
                "event_type": FirmLifecycleEventType.EXIT,
                "firm_id": 20,
            },
        ]
    )

    next_state, metrics = executor.step(state, firm_events=firm_events)

    assert np.allclose(np.asarray(next_state.cells.firm_count), np.asarray([2.0, 0.0, 0.0]))
    assert bool(np.asarray(next_state.agents.is_employed[0])) is False
    assert int(np.asarray(next_state.agents.employer_id[0])) == -1
    assert int(metrics["population/firm_entries"]) == 1
    assert int(metrics["population/firm_exits"]) == 1


def test_firm_slot_reuse_invalidates_incident_procurement_edges_and_preserves_survivors() -> None:
    procurement_code = multiplex_layer_code(MultiplexGraphLayerId.PROCUREMENT)
    state = _base_multiscale_state(n_agents=1, n_firms=4).replace(
        firms=GlobalState.empty(n_agents=1, n_firms=4).firms.replace(
            active=np.ones((4,), dtype=np.bool_),
            firm_id=np.asarray([10, 20, 30, 40], dtype=np.int32),
            cell_id=np.asarray([0, 1, 2, 3], dtype=np.int32),
            cash=np.full((4,), 100.0, dtype=np.float32),
        ),
        agent_sim_runtime=AgentSimRuntimeState.empty(n_agents=1, n_firms=4).replace(
            procurement_graph=ProcurementGraphState(
                senders=np.asarray([0, 1, 2, 3, 2], dtype=np.int32),
                receivers=np.asarray([2, 0, 3, 0, 0], dtype=np.int32),
                weights=np.ones((5,), dtype=np.float32),
                edge_types=np.full((5,), procurement_code, dtype=np.int32),
                active=np.ones((5,), dtype=np.bool_),
                n_nodes=np.asarray(4, dtype=np.int32),
                last_update_step=np.asarray(-1, dtype=np.int32),
            )
        ),
    )
    events = FirmLifecycleEventBatch.from_records(
        [
            {"event_type": FirmLifecycleEventType.EXIT, "firm_id": 20},
            {
                "event_type": FirmLifecycleEventType.ENTRY,
                "firm_id": 50,
                "cell_id": 1,
                "firm_type_id": 5,
                "cash": 100.0,
            },
            {"event_type": FirmLifecycleEventType.EXIT, "firm_id": 40},
        ]
    )

    next_state, metrics = ContractsPopulationAwareExecutor().apply(
        state,
        firm_events=events,
        project=False,
    )

    assert int(metrics["population/firm_entries"]) == 1
    assert int(metrics["population/firm_exits"]) == 2
    np.testing.assert_array_equal(next_state.firms.active, np.asarray([True, True, True, False]))
    np.testing.assert_array_equal(next_state.firms.firm_id, np.asarray([10, 50, 30, 40]))
    assert next_state.agent_sim_runtime is not None
    graph = next_state.agent_sim_runtime.procurement_graph
    # Edges between unchanged slots 0 and 2 survive; edges touching the
    # replaced slot 1 or departed slot 3 are retired.
    np.testing.assert_array_equal(graph.active, np.asarray([True, False, False, False, True]))

    new_firm_shock, _ = ContractsGraphAwareExecutor().apply(
        next_state,
        procurement_shocks=ProcurementShockBatch.from_records(
            [{"origin_firm_id": 50, "magnitude": 4.0, "decay": 0.5, "max_hops": 1}]
        ),
        project=False,
    )
    survivor_shock, _ = ContractsGraphAwareExecutor().apply(
        next_state,
        procurement_shocks=ProcurementShockBatch.from_records(
            [{"origin_firm_id": 30, "magnitude": 4.0, "decay": 0.5, "max_hops": 1}]
        ),
        project=False,
    )
    assert float(np.asarray(new_firm_shock.firms.cash[0])) == 100.0
    assert float(np.asarray(survivor_shock.firms.cash[0])) == 98.0


def test_population_without_firm_lifecycle_preserves_procurement_graph() -> None:
    procurement_code = multiplex_layer_code(MultiplexGraphLayerId.PROCUREMENT)
    state = _base_multiscale_state(n_agents=1, n_firms=3).replace(
        firms=GlobalState.empty(n_agents=1, n_firms=3).firms.replace(
            active=np.ones((3,), dtype=np.bool_),
            firm_id=np.asarray([10, 20, 30], dtype=np.int32),
        ),
        agent_sim_runtime=AgentSimRuntimeState.empty(n_agents=1, n_firms=3).replace(
            procurement_graph=ProcurementGraphState(
                senders=np.asarray([0, 1], dtype=np.int32),
                receivers=np.asarray([1, 2], dtype=np.int32),
                weights=np.asarray([1.0, 0.5], dtype=np.float32),
                edge_types=np.full((2,), procurement_code, dtype=np.int32),
                active=np.ones((2,), dtype=np.bool_),
                n_nodes=np.asarray(3, dtype=np.int32),
                last_update_step=np.asarray(-1, dtype=np.int32),
            )
        ),
    )

    next_state, _ = ContractsPopulationAwareExecutor().apply(state, project=False)

    assert next_state.agent_sim_runtime is not None
    graph = next_state.agent_sim_runtime.procurement_graph
    np.testing.assert_array_equal(graph.senders, np.asarray([0, 1]))
    np.testing.assert_array_equal(graph.receivers, np.asarray([1, 2]))
    np.testing.assert_array_equal(graph.active, np.asarray([True, True]))


def test_population_executor_updates_household_counts_for_births_and_migration() -> None:
    state = _base_multiscale_state(n_agents=3, n_firms=1).replace(
        agents=GlobalState.empty(n_agents=3, n_firms=1).agents.replace(
            active=np.asarray([True, False, True]),
            age=np.asarray([10, 0, 20], dtype=np.int32),
            household_cell_id=np.asarray([0, -1, 0], dtype=np.int32),
        )
    )
    executor = ContractsPopulationAwareExecutor()
    migration_targets = np.asarray([1, -1, -1], dtype=np.int32)

    next_state, metrics = executor.step(
        state,
        births_by_household_cell=np.asarray([0, 1], dtype=np.int32),
        migration_targets=migration_targets,
    )

    assert np.allclose(
        np.asarray(next_state.household_cells.household_count), np.asarray([1.0, 2.0])
    )
    assert np.allclose(np.asarray(next_state.cells.population), np.asarray([1.0, 2.0, 0.0]))
    assert int(metrics["population/births_applied"]) == 1
    assert int(np.asarray(next_state.agents.age[0])) == 11


def test_population_births_allocate_ids_and_clear_new_and_inactive_registered_rows() -> None:
    state = _base_multiscale_state(n_agents=4, n_firms=1)
    agents = GlobalState.empty(n_agents=4, n_firms=1).agents.replace(
        active=np.asarray([True, True, False, False], dtype=np.bool_),
        household_cell_id=np.asarray([0, 1, -1, -1], dtype=np.int32),
        agent_id=np.asarray([7, 13, 37, 99], dtype=np.int32),
    )
    state = state.replace(
        agents=agents,
        model_agent_boolean_state=ModelAgentBooleanState(
            values=jnp.asarray([[True, False, True, True], [False, True, True, False]]),
            present=jnp.ones((2, 4), dtype=jnp.bool_),
        ),
    )
    executor = ContractsPopulationAwareExecutor()

    first, first_metrics = executor.step(
        state,
        births_by_household_cell=np.asarray([1, 0], dtype=np.int32),
    )
    first_replay, replay_metrics = executor.step(
        state,
        births_by_household_cell=np.asarray([1, 0], dtype=np.int32),
    )
    assert int(first_metrics["population/births_applied"]) == 1
    assert int(replay_metrics["population/births_applied"]) == 1
    np.testing.assert_array_equal(first.agents.agent_id, np.asarray([7, 13, 100, 99]))
    np.testing.assert_array_equal(first.agents.active, np.asarray([True, True, True, False]))
    assert first.model_agent_boolean_state is not None
    assert first_replay.model_agent_boolean_state is not None
    np.testing.assert_array_equal(
        first.model_agent_boolean_state.values,
        np.asarray([[True, False, False, False], [False, True, False, False]]),
    )
    np.testing.assert_array_equal(
        first.model_agent_boolean_state.present,
        np.asarray([[True, True, False, False], [True, True, False, False]]),
    )
    np.testing.assert_array_equal(
        first_replay.agents.agent_id,
        first.agents.agent_id,
    )
    np.testing.assert_array_equal(
        first_replay.model_agent_boolean_state.values,
        first.model_agent_boolean_state.values,
    )
    np.testing.assert_array_equal(
        first_replay.model_agent_boolean_state.present,
        first.model_agent_boolean_state.present,
    )

    second, second_metrics = executor.step(
        first,
        births_by_household_cell=np.asarray([1, 0], dtype=np.int32),
    )
    second_replay, second_replay_metrics = executor.step(
        first,
        births_by_household_cell=np.asarray([1, 0], dtype=np.int32),
    )
    assert int(second_metrics["population/births_applied"]) == 1
    assert int(second_replay_metrics["population/births_applied"]) == 1
    np.testing.assert_array_equal(second.agents.agent_id, np.asarray([7, 13, 100, 101]))
    np.testing.assert_array_equal(second.agents.active, np.ones((4,), dtype=np.bool_))
    assert second.model_agent_boolean_state is not None
    assert second_replay.model_agent_boolean_state is not None
    np.testing.assert_array_equal(
        second.model_agent_boolean_state.values,
        np.asarray([[True, False, False, False], [False, True, False, False]]),
    )
    np.testing.assert_array_equal(
        second.model_agent_boolean_state.present,
        np.asarray([[True, True, False, False], [True, True, False, False]]),
    )
    np.testing.assert_array_equal(
        second_replay.agents.agent_id,
        second.agents.agent_id,
    )
    np.testing.assert_array_equal(
        second_replay.model_agent_boolean_state.values,
        second.model_agent_boolean_state.values,
    )
    np.testing.assert_array_equal(
        second_replay.model_agent_boolean_state.present,
        second.model_agent_boolean_state.present,
    )


def test_population_births_without_ids_leave_identity_unknown_and_registered_state_absent() -> None:
    state = _base_multiscale_state(n_agents=3, n_firms=1)
    agents = GlobalState.empty(n_agents=3, n_firms=1).agents.replace(
        active=np.asarray([True, False, False], dtype=np.bool_),
        household_cell_id=np.asarray([0, -1, -1], dtype=np.int32),
    )
    state = state.replace(
        agents=agents,
        model_agent_boolean_state=ModelAgentBooleanState(
            values=jnp.ones((1, 3), dtype=jnp.bool_),
            present=jnp.ones((1, 3), dtype=jnp.bool_),
        ),
    )

    next_state, metrics = ContractsPopulationAwareExecutor().apply(
        state,
        births_by_household_cell=np.asarray([1, 0], dtype=np.int32),
        project=False,
    )

    assert int(metrics["population/births_applied"]) == 1
    assert next_state.agents.agent_id is None
    assert next_state.model_agent_boolean_state is not None
    np.testing.assert_array_equal(
        next_state.model_agent_boolean_state.values,
        np.asarray([[True, False, False]]),
    )
    np.testing.assert_array_equal(
        next_state.model_agent_boolean_state.present,
        np.asarray([[True, False, False]]),
    )


def test_population_birth_refuses_agent_identity_overflow() -> None:
    state = _base_multiscale_state(n_agents=2, n_firms=1)
    agents = GlobalState.empty(n_agents=2, n_firms=1).agents.replace(
        active=np.asarray([True, False], dtype=np.bool_),
        household_cell_id=np.asarray([0, -1], dtype=np.int32),
        agent_id=np.asarray([7, np.iinfo(np.int32).max], dtype=np.int32),
    )
    state = state.replace(agents=agents)

    with pytest.raises(OverflowError, match="contracts_population_agent_identity_overflow"):
        ContractsPopulationAwareExecutor().apply(
            state,
            births_by_household_cell=np.asarray([1, 0], dtype=np.int32),
            project=False,
        )


def test_graph_executor_propagates_procurement_shock_only_through_procurement_layer() -> None:
    procurement_code = multiplex_layer_code(MultiplexGraphLayerId.PROCUREMENT)
    budget_code = multiplex_layer_code(MultiplexGraphLayerId.BUDGET)
    state = _base_multiscale_state(n_agents=1, n_firms=3).replace(
        firms=GlobalState.empty(n_agents=1, n_firms=3).firms.replace(
            active=np.asarray([True, True, True]),
            firm_id=np.asarray([101, 102, 103], dtype=np.int32),
            cell_id=np.asarray([0, 1, 2], dtype=np.int32),
            cash=np.asarray([100.0, 100.0, 100.0], dtype=np.float32),
            inventory=np.asarray([10.0, 10.0, 10.0], dtype=np.float32),
            productivity=np.asarray([1.0, 1.0, 1.0], dtype=np.float32),
            labor_count=np.asarray([1.0, 1.0, 1.0], dtype=np.float32),
        ),
        agent_sim_runtime=AgentSimRuntimeState.empty(n_agents=1, n_firms=3).replace(
            procurement_graph=ProcurementGraphState(
                senders=np.asarray([0, 1, 0], dtype=np.int32),
                receivers=np.asarray([1, 2, 2], dtype=np.int32),
                weights=np.asarray([1.0, 1.0, 10.0], dtype=np.float32),
                edge_types=np.asarray(
                    [procurement_code, procurement_code, budget_code], dtype=np.int32
                ),
                active=np.asarray([True, True, True]),
                n_nodes=np.asarray(3, dtype=np.int32),
                last_update_step=np.asarray(-1, dtype=np.int32),
            )
        ),
    )
    executor = ContractsGraphAwareExecutor()
    shocks = ProcurementShockBatch.from_records(
        [{"origin_firm_id": 101, "magnitude": 5.0, "decay": 0.5, "max_hops": 2}]
    )

    next_state, metrics = executor.step(state, procurement_shocks=shocks)

    assert np.allclose(
        np.asarray(next_state.firms.cash),
        np.asarray([95.0, 97.5, 98.75], dtype=np.float32),
        atol=1e-5,
    )
    assert float(np.asarray(metrics["graph/total_propagated_shock"])) == 8.75
    assert float(np.asarray(next_state.cells.distress_score[2])) > 0.0


def test_distribution_executor_updates_gini_and_palma_after_transfer() -> None:
    state = _base_multiscale_state(n_agents=4, n_firms=1).replace(
        agents=GlobalState.empty(n_agents=4, n_firms=1).agents.replace(
            active=np.asarray([True, True, True, True]),
            income=np.asarray([10.0, 20.0, 100.0, 200.0], dtype=np.float32),
            household_cell_id=np.asarray([0, 0, 1, 1], dtype=np.int32),
        ),
        firms=GlobalState.empty(n_agents=4, n_firms=1).firms.replace(
            active=np.asarray([True]),
            firm_id=np.asarray([10], dtype=np.int32),
            cell_id=np.asarray([0], dtype=np.int32),
        ),
        cells=CellState.empty(3),
    )
    baseline_gini = float(compute_gini_hard(state.agents.income, state.agents.active))
    baseline_palma = float(compute_palma_ratio(state.agents.income, state.agents.active))
    executor = ContractsDistributionAwareExecutor()
    config = InterventionMechanismConfig.from_params(
        {
            "total_transfer_budget": 60.0,
            "target_percentile": 0.5,
            "transfer_formula": "uniform",
        }
    )

    next_state, metrics = executor.step(state, intervention_config=config)

    assert np.allclose(
        np.asarray(next_state.agents.income),
        np.asarray([40.0, 50.0, 100.0, 200.0], dtype=np.float32),
    )
    assert float(np.asarray(metrics["distribution/gini_income"])) < baseline_gini
    assert float(np.asarray(metrics["distribution/palma_ratio"])) < baseline_palma
    assert np.allclose(
        np.asarray(next_state.household_cells.disposable_income),
        np.asarray([45.0, 150.0], dtype=np.float32),
    )
    assert next_state.household_cells.value_outer_set is not None
    assert next_state.household_cells.value_outer_set.coordinates == (
        "household_cells.disposable_income[0]",
        "household_cells.disposable_income[1]",
    )
    assert next_state.household_cells.value_outer_set.lower == (35.0, 150.0)
    assert next_state.household_cells.value_outer_set.upper == (55.0, 150.0)
    assert next_state.household_cells.value_outer_set.identification_status == "proxy"
    assert np.allclose(
        np.asarray(next_state.household_cells.transfer_intensity),
        np.asarray([30.0, 0.0], dtype=np.float32),
    )


def test_intervention_config_from_compiled_tax_intervention_drives_expected_tax_amounts() -> None:
    compiled = CompiledLexIntervention(
        intervention=InterventionSpec(
            intervention_id="tax_demo",
            kind="tax_rate_change",
            target=SelectorPredicate(
                field="agent_id",
                operator=SelectorOperator.GREATER_EQUAL,
                value=0,
            ),
            schedule=ScheduleSpec(start_step=0, duration_steps=1),
            params={"tax_rate": "0.1", "progressivity": "0.2"},
        ),
        metadata={"target_household_cell_ids": [0]},
    )
    config = InterventionMechanismConfig.from_compiled_intervention(compiled)
    state = _base_multiscale_state(n_agents=3, n_firms=1).replace(
        agents=GlobalState.empty(n_agents=3, n_firms=1).agents.replace(
            active=np.asarray([True, True, True]),
            income=np.asarray([100.0, 200.0, 300.0], dtype=np.float32),
            household_cell_id=np.asarray([0, 0, 1], dtype=np.int32),
        )
    )
    executor = ContractsDistributionAwareExecutor()

    next_state, metrics = executor.step(state, intervention_config=config)

    assert config.base_tax_rate == 0.1
    assert config.tax_progressivity == 0.2
    assert np.allclose(
        np.asarray(next_state.agents.income),
        np.asarray([90.0, 140.0, 300.0], dtype=np.float32),
    )
    assert float(np.asarray(metrics["distribution_aware_tax/total_tax"])) == 70.0


def test_c6b_wiring_runs_full_synthetic_step() -> None:
    procurement_code = multiplex_layer_code(MultiplexGraphLayerId.PROCUREMENT)
    state = _base_multiscale_state().replace(
        agents=GlobalState.empty(n_agents=4, n_firms=3).agents.replace(
            active=np.asarray([True, False, True, True]),
            age=np.asarray([35, 0, 48, 29], dtype=np.int32),
            income=np.asarray([100.0, 0.0, 50.0, 300.0], dtype=np.float32),
            is_employed=np.asarray([True, False, True, True]),
            employer_id=np.asarray([0, -1, 1, 1], dtype=np.int32),
            household_cell_id=np.asarray([0, -1, 1, 1], dtype=np.int32),
        ),
        firms=GlobalState.empty(n_agents=4, n_firms=3).firms.replace(
            active=np.asarray([True, True, False]),
            firm_id=np.asarray([10, 20, -1], dtype=np.int32),
            cell_id=np.asarray([0, 1, -1], dtype=np.int32),
            labor_count=np.asarray([1.0, 2.0, 0.0], dtype=np.float32),
            cash=np.asarray([100.0, 100.0, 0.0], dtype=np.float32),
        ),
        agent_sim_runtime=AgentSimRuntimeState.empty(n_agents=4, n_firms=3).replace(
            procurement_graph=ProcurementGraphState(
                senders=np.asarray([0], dtype=np.int32),
                receivers=np.asarray([1], dtype=np.int32),
                weights=np.asarray([1.0], dtype=np.float32),
                edge_types=np.asarray([procurement_code], dtype=np.int32),
                active=np.asarray([True]),
                n_nodes=np.asarray(3, dtype=np.int32),
                last_update_step=np.asarray(-1, dtype=np.int32),
            )
        ),
    )
    executor = ContractsDistributionAwareExecutor()
    firm_events = FirmLifecycleEventBatch.from_records(
        [
            {
                "event_type": FirmLifecycleEventType.ENTRY,
                "firm_id": 30,
                "cell_id": 0,
                "firm_type_id": 3,
            }
        ]
    )
    procurement_shocks = ProcurementShockBatch.from_records(
        [{"origin_firm_id": 10, "magnitude": 4.0, "decay": 0.5, "max_hops": 1}]
    )
    config = InterventionMechanismConfig.from_params(
        {"total_transfer_budget": 40.0, "target_percentile": 0.5}
    )

    next_state, metrics = executor.step(
        state,
        births_by_household_cell=np.asarray([1, 0], dtype=np.int32),
        migration_targets=np.asarray([1, -1, -1, -1], dtype=np.int32),
        firm_events=firm_events,
        procurement_shocks=procurement_shocks,
        intervention_config=config,
    )

    assert int(np.asarray(next_state.step)) == 1
    assert float(np.asarray(next_state.cells.firm_count[0])) == 2.0
    assert float(np.asarray(next_state.cells.distress_score[1])) > 0.0
    assert "distribution/palma_ratio" in metrics
    assert float(np.asarray(next_state.household_cells.household_count.sum())) == 4.0
