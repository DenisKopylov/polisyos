"""Tests for agent_sim population management."""

from __future__ import annotations

import jax
import jax.numpy as jnp
import pytest

from polisyos.foundry.agent_sim.graphs import EdgeList, create_fixed_size_graph
from polisyos.foundry.agent_sim.population import (
    GraphSyncConfig,
    LifecycleConfig,
    PopulationConfig,
    allocate_multiple_slots,
    batch_remove_agents,
    create_population_manager,
    initialize_population,
)
from polisyos.foundry.agent_sim.population_executor import PopulationAwareExecutor
from polisyos.foundry.agent_sim.population_mechanisms import BirthMechanism, MigrationMechanism
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.contracts.fidelity import FidelityLevel


class TestPopulationConfig:
    def test_defaults(self):
        cfg = PopulationConfig()
        assert cfg.retirement_age == 65
        assert cfg.base_fertility_rate == 0.02


class TestCreatePopulationManager:
    def test_initial_state(self):
        pm = create_population_manager(max_agents=100, initial_active=50)
        assert int(pm.n_active) == 50
        assert int(pm.free_top) == 50
        assert int(pm.total_births) == 0
        assert int(pm.total_deaths) == 0
        assert pm.max_agents == 100


class TestInitializePopulation:
    def test_basic(self, rng_key):
        agents, pm, next_id = initialize_population(
            initial_n_agents=10,
            max_agents=20,
            rng_key=rng_key,
            config=PopulationConfig(),
        )
        assert agents.active.shape[0] == 20  # padded to max_agents
        assert int(jnp.sum(agents.active)) == 10
        assert int(pm.n_active) == 10

    def test_raises_if_too_many(self, rng_key):
        with pytest.raises(ValueError, match="initial_n_agents"):
            initialize_population(
                initial_n_agents=100,
                max_agents=50,
                rng_key=rng_key,
                config=PopulationConfig(),
            )


@pytest.mark.parametrize(("requested", "expected"), [(-1, 0), (2, 2), (2**32 + 1, 3)])
def test_batch_allocation_preserves_indices_after_wide_count(requested: int, expected: int) -> None:
    with jax.enable_x64(True):
        manager = create_population_manager(max_agents=10, initial_active=7)
        updated, slots, allocated = allocate_multiple_slots(
            manager, 4, n_requested=jnp.asarray(requested, dtype=jnp.int64)
        )
        assert allocated.dtype == manager.free_top.dtype
        assert int(allocated) == int((slots >= 0).sum()) == expected
        assert int(updated.n_active) == int(updated.free_top) == 7 + expected
        assert int(updated.total_births) == expected


def test_birth_metrics_report_allocated_and_deferred_agents() -> None:
    state = GlobalState.empty(n_agents=3, max_agents=4, seed=3)
    state = state.replace(
        agents=state.agents.replace(fertility_rate=jnp.ones_like(state.agents.fertility_rate))
    )

    next_state, metrics = BirthMechanism(max_births_per_step=2).apply(
        state,
        jax.random.PRNGKey(17),
        FidelityLevel.SURROGATE_FLUID,
    )

    assert int(metrics["n_potential_births"]) == 3
    assert int(metrics["n_births_requested"]) == 2
    assert int(metrics["n_births"]) == 1
    assert int(metrics["n_births_deferred"]) == 1
    assert int(next_state.population_manager.total_births) == int(metrics["n_births"])
    assert (
        int(jnp.sum(next_state.agents.active)) == int(next_state.population_manager.n_active) == 4
    )


def test_birth_reuses_released_capacity_with_replayed_randomness() -> None:
    state = GlobalState.empty(n_agents=3, max_agents=4, seed=5)
    state = state.replace(
        agents=state.agents.replace(fertility_rate=jnp.ones_like(state.agents.fertility_rate))
    )
    mechanism = BirthMechanism(max_births_per_step=2)
    key = jax.random.PRNGKey(29)

    filled_state, first_metrics = mechanism.apply(state, key, FidelityLevel.SURROGATE_FLUID)
    assert int(first_metrics["n_births_requested"]) == 2
    assert int(first_metrics["n_births"]) == 1
    assert int(jnp.sum(filled_state.agents.active)) == 4

    released_state = batch_remove_agents(
        filled_state,
        jnp.array([True, False, False, False], dtype=jnp.bool_),
    )
    released_state = released_state.replace(
        agents=released_state.agents.replace(
            fertility_rate=jnp.ones_like(released_state.agents.fertility_rate)
        )
    )
    assert (
        int(released_state.population_manager.n_active)
        == int(jnp.sum(released_state.agents.active))
        == 3
    )
    repeated_state, repeated_metrics = mechanism.apply(
        released_state,
        key,
        FidelityLevel.SURROGATE_FLUID,
    )
    replay_state, replay_metrics = mechanism.apply(
        released_state,
        key,
        FidelityLevel.SURROGATE_FLUID,
    )

    assert int(repeated_metrics["n_births_requested"]) == 2
    assert int(repeated_metrics["n_births"]) == 1
    assert int(repeated_metrics["n_births_deferred"]) == 1
    assert int(jnp.sum(repeated_state.agents.active)) == 4
    assert int(repeated_state.population_manager.total_births) == 2
    for expected, actual in zip(
        jax.tree_util.tree_leaves(repeated_state),
        jax.tree_util.tree_leaves(replay_state),
        strict=True,
    ):
        assert bool(jnp.array_equal(expected, actual))
    for key in repeated_metrics:
        assert bool(jnp.array_equal(repeated_metrics[key], replay_metrics[key])), key


def test_migration_metrics_report_actual_capacity_limited_arrivals() -> None:
    state = GlobalState.empty(n_agents=3, max_agents=4, seed=4)
    state = state.replace(
        agents=state.agents.replace(
            employed=jnp.ones_like(state.agents.employed),
            wealth=jnp.full_like(state.agents.wealth, 100.0),
        )
    )

    next_state, metrics = MigrationMechanism(
        immigration_rate=2.0,
        emigration_rate=0.0,
        emigration_wealth_factor=0.0,
        max_immigrants_per_step=3,
    ).apply(state, jax.random.PRNGKey(23), FidelityLevel.SURROGATE_FLUID)

    assert int(metrics["n_emigrants"]) == 0
    assert int(metrics["n_immigrants_potential"]) == 6
    assert int(metrics["n_immigrants_requested"]) == 3
    assert int(metrics["n_immigrants"]) == 1
    assert int(metrics["n_immigrants_deferred"]) == 2
    assert int(metrics["net_migration"]) == 1
    assert (
        int(jnp.sum(next_state.agents.active)) == int(next_state.population_manager.n_active) == 4
    )


def test_population_executor_reconciles_births_graph_edges_and_segmented_run() -> None:
    state = GlobalState.empty(n_agents=3, max_agents=5, seed=8)
    state = state.replace(
        agents=state.agents.replace(
            age=jnp.full_like(state.agents.age, 30 * 12),
            life_expectancy=jnp.full_like(state.agents.life_expectancy, 100 * 12),
            employed=jnp.ones_like(state.agents.employed),
            wealth=jnp.full_like(state.agents.wealth, 100.0),
        )
    )
    empty_edges = EdgeList(
        senders=jnp.zeros((0,), dtype=jnp.int32),
        receivers=jnp.zeros((0,), dtype=jnp.int32),
        weights=jnp.zeros((0,), dtype=jnp.float32),
        edge_types=jnp.zeros((0,), dtype=jnp.int32),
        n_nodes=5,
        n_edges=0,
    )
    state = state.replace(graph=state.graph.replace(edges=create_fixed_size_graph(empty_edges, 1)))
    lifecycle = LifecycleConfig(
        population_config=PopulationConfig(
            base_fertility_rate=1.0,
            mean_life_expectancy=100,
            std_life_expectancy=0,
            mean_log_wealth=8.0,
            std_log_wealth=0.0,
        ),
        max_births_per_step=2,
        max_immigrants_per_step=1,
        base_mortality_rate=0.0,
        age_mortality_factor=0.0,
        wealth_mortality_factor=0.0,
    )
    executor = PopulationAwareExecutor(
        [],
        lifecycle_config=lifecycle,
        graph_sync_config=GraphSyncConfig(max_new_edges=1),
        graph_update_frequency=0,
    )
    executor.migration_mech = MigrationMechanism(
        immigration_rate=0.0,
        emigration_rate=0.0,
        emigration_wealth_factor=-0.1,
        max_immigrants_per_step=1,
        config=lifecycle.population_config,
    )

    first_state, first_metrics = executor.step(state)

    assert int(first_metrics["birth/n_potential_births"]) == 3
    assert int(first_metrics["birth/n_births_requested"]) == 2
    assert int(first_metrics["birth/n_births"]) == 2
    assert int(first_metrics["birth/n_births_deferred"]) == 0
    assert int(first_metrics["population/n_active"]) == 5
    assert int(first_metrics["population/manager_active_residual"]) == 0
    assert int(first_metrics["population/accounting_residual"]) == 0
    assert int(first_state.graph.edges.n_active_edges) == 1
    newborn_mask = first_state.agents.parent_id >= 0
    connected_mask = (first_state.graph.in_degrees + first_state.graph.out_degrees) > 0
    assert int(jnp.sum(newborn_mask)) == 2
    assert int(jnp.sum(newborn_mask & connected_mask)) == 1

    whole_state, whole_metrics = executor.run(state, 2)
    first_segment, first_segment_metrics = executor.run(state, 1)
    split_state, second_segment_metrics = executor.run(first_segment, 1)

    for expected, actual in zip(
        jax.tree_util.tree_leaves(whole_state),
        jax.tree_util.tree_leaves(split_state),
        strict=True,
    ):
        assert bool(jnp.array_equal(expected, actual))
    for key in whole_metrics:
        split_metric = jnp.concatenate((first_segment_metrics[key], second_segment_metrics[key]))
        assert bool(jnp.array_equal(whole_metrics[key], split_metric)), key
