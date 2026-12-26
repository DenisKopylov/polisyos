import json

import jax
import jax.numpy as jnp
import pytest

from polisyos.common.serialization import to_python_data
from polisyos.foundry.agent_sim.distributions import DistributionConfig
from polisyos.foundry.agent_sim.graph_executor import GraphAwareExecutor
from polisyos.foundry.agent_sim.graph_mechanisms import (
    InformationDiffusionMechanism,
    LaborNetworkMechanism,
    NetworkLendingMechanism,
    SocialInfluenceMechanism,
)
from polisyos.foundry.agent_sim.graph_observations import build_graph_enhanced_observations
from polisyos.foundry.agent_sim.graphs import (
    EdgeList,
    GraphState,
    aggregate_messages_with_support,
    compute_degrees,
    compute_pagerank,
    scatter_messages,
)
from polisyos.foundry.agent_sim.population import LifecycleConfig
from polisyos.foundry.agent_sim.population_executor import PopulationAwareExecutor
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.contracts.fidelity import FidelityLevel


def _assert_strict_json_finite(value: object) -> None:
    json.dumps(to_python_data(value), allow_nan=False)


def _make_state() -> GlobalState:
    edges = EdgeList(
        senders=jnp.array([0, 1], dtype=jnp.int32),
        receivers=jnp.array([2, 2], dtype=jnp.int32),
        weights=jnp.array([1.0, 1.0], dtype=jnp.float32),
        edge_types=jnp.array([0, 0], dtype=jnp.int32),
        n_nodes=4,
        n_edges=2,
        is_directed=True,
    )
    in_degrees, out_degrees = compute_degrees(edges)
    graph = GraphState.empty(4).replace(
        edges=edges,
        in_degrees=in_degrees,
        out_degrees=out_degrees,
    )

    state = GlobalState.empty(n_agents=4, seed=0, max_agents=4)
    agents = state.agents.replace(
        active=jnp.array([True, True, True, False], dtype=jnp.bool_),
        consumption=jnp.array([1.0, 3.0, 9.0, 7.0], dtype=jnp.float32),
        consumption_target=jnp.array([0.0, 0.0, 4.0, 11.0], dtype=jnp.float32),
        information_level=jnp.array([0.2, 0.9, 0.1, 0.7], dtype=jnp.float32),
        wealth=jnp.array([20.0, 70.0, 1.0, 100.0], dtype=jnp.float32),
        income=jnp.array([4.0, 6.0, 2.0, 8.0], dtype=jnp.float32),
        debt=jnp.array([0.0, 1.0, 0.0, 5.0], dtype=jnp.float32),
        employed=jnp.array([True, True, False, False], dtype=jnp.bool_),
    )
    return state.replace(agents=agents, graph=graph)


def test_social_influence_updates_only_active_targets() -> None:
    state = _make_state()
    mechanism = SocialInfluenceMechanism(influence_strength=1.0, aggregation="mean")

    next_state, metrics = mechanism.apply(state, None, FidelityLevel.SURROGATE_FLUID)

    assert bool(jnp.isclose(next_state.agents.consumption_target[2], 2.0))
    assert bool(jnp.isclose(next_state.agents.consumption_target[0], state.agents.consumption[0]))
    assert bool(jnp.isclose(next_state.agents.consumption_target[1], state.agents.consumption[1]))
    assert bool(jnp.isclose(next_state.agents.consumption_target[3], 11.0))
    assert set(metrics) == {
        "mean_neighbor_consumption",
        "consumption_correlation",
        "neighbor_support_count",
        "neighbor_support_fraction",
        "mean_neighbor_consumption_identified",
        "consumption_correlation_identified",
        "neighbor_support_fraction_identified",
    }
    assert bool(jnp.isclose(metrics["neighbor_support_count"], 1.0))
    assert bool(metrics["mean_neighbor_consumption_identified"])
    assert bool(jnp.isclose(metrics["neighbor_support_fraction"], 1.0 / 3.0))
    assert bool(jnp.isclose(metrics["consumption_correlation"], 0.0))
    assert not bool(metrics["consumption_correlation_identified"])


def test_social_influence_uses_observed_mask_for_sender_and_receiver() -> None:
    state = _make_state()
    state = state.replace(
        graph=state.graph.replace(
            edges=state.graph.edges.replace(weights=jnp.array([0.0, 1.0], dtype=jnp.float32))
        )
    )
    mechanism = SocialInfluenceMechanism(
        influence_strength=1.0,
        observed_masks={"consumption": jnp.array([True, False, True, False])},
    )

    next_state, metrics = mechanism.apply(state, None, FidelityLevel.SURROGATE_FLUID)

    # A recorded zero-weight edge is still observed support and differs from
    # having only a missing sender, which falls back to the receiver baseline.
    assert bool(jnp.isclose(next_state.agents.consumption_target[2], 0.0))
    assert bool(jnp.isclose(metrics["neighbor_support_count"], 1.0))
    missing_sender = SocialInfluenceMechanism(
        influence_strength=1.0,
        observed_masks={"consumption": jnp.array([False, False, True, False])},
    )
    missing_state, missing_metrics = missing_sender.apply(
        state, None, FidelityLevel.SURROGATE_FLUID
    )
    assert bool(jnp.isclose(missing_state.agents.consumption_target[2], 9.0))
    assert bool(jnp.isclose(missing_metrics["neighbor_support_count"], 0.0))
    assert bool(jnp.isclose(missing_metrics["mean_neighbor_consumption"], 0.0))
    assert not bool(missing_metrics["mean_neighbor_consumption_identified"])
    hidden_edge = SocialInfluenceMechanism(
        influence_strength=1.0,
        observed_masks={
            "consumption": jnp.array([True, False, True, False]),
            "graph.edges": jnp.array([False, True]),
        },
    )
    hidden_edge_state, hidden_edge_metrics = hidden_edge.apply(
        state, None, FidelityLevel.SURROGATE_FLUID
    )
    assert bool(jnp.isclose(hidden_edge_state.agents.consumption_target[2], 9.0))
    assert bool(jnp.isclose(hidden_edge_metrics["neighbor_support_count"], 0.0))

    missing_receiver = SocialInfluenceMechanism(
        influence_strength=1.0,
        observed_masks={"consumption": jnp.array([True, False, False, False])},
    )
    receiver_state, receiver_metrics = missing_receiver.apply(
        state, None, FidelityLevel.SURROGATE_FLUID
    )
    assert bool(jnp.isclose(receiver_state.agents.consumption_target[2], 4.0))
    assert bool(jnp.isclose(receiver_metrics["neighbor_support_count"], 0.0))


def test_graph_observations_apply_independent_variable_masks() -> None:
    state = _make_state()
    state = state.replace(
        agents=state.agents.replace(
            wealth=jnp.array([20.0, jnp.nan, 1.0, 100.0], dtype=jnp.float32),
            consumption=jnp.array([jnp.nan, 3.0, 9.0, 7.0], dtype=jnp.float32),
            income=jnp.array([jnp.nan, 6.0, 2.0, 8.0], dtype=jnp.float32),
        )
    )
    observations = build_graph_enhanced_observations(
        state,
        observed_masks={
            "wealth": jnp.array([True, False, True, False]),
            "consumption": jnp.array([False, True, True, False]),
            "income": jnp.array([False, True, True, False]),
        },
    )

    # Receiver 2 sees sender 0 for wealth and sender 1 for consumption.
    assert bool(jnp.isclose(observations[2, -11], 20.0))
    assert bool(jnp.isclose(observations[2, -10], 3.0))
    assert bool(jnp.isclose(observations[2, -9], 1.0))
    assert bool(jnp.isclose(observations[2, -8], 1.0))
    assert bool(jnp.isclose(observations[2, -7], 1.0))
    # Rank is computed only across active observed wealth values; hidden and padded
    # nodes do not become artificial low-wealth peers.
    assert bool(jnp.isclose(observations[1, -4], 0.0))
    assert bool(jnp.isclose(observations[2, -4], 0.0))
    assert bool(jnp.isclose(observations[0, 0], 20.0))
    assert bool(jnp.isclose(observations[0, 1], 0.0))
    assert bool(jnp.isclose(observations[0, 2], 0.0))
    assert bool(jnp.isclose(observations[0, -3], 1.0))
    assert bool(jnp.isclose(observations[0, -2], 0.0))
    assert bool(jnp.isclose(observations[0, -1], 0.0))
    assert bool(jnp.all(jnp.isfinite(observations)))


def test_graph_observations_hide_values_for_inactive_agent_slots() -> None:
    observations = build_graph_enhanced_observations(_make_state())

    # The inactive fourth slot has stale but recorded values in the arrays.
    # It must not expose them as current participant observations.
    assert bool(jnp.array_equal(observations[3, :3], jnp.zeros((3,), dtype=jnp.float32)))
    assert bool(
        jnp.array_equal(
            observations[:3, :3],
            jnp.array([[20.0, 4.0, 1.0], [70.0, 6.0, 3.0], [1.0, 2.0, 9.0]], dtype=jnp.float32),
        )
    )


def test_graph_edge_observation_mask_changes_degree_and_pagerank() -> None:
    state = _make_state()
    fully_observed = build_graph_enhanced_observations(state)
    one_edge_unobserved = build_graph_enhanced_observations(
        state, observed_masks={"graph.edges": jnp.array([False, True])}
    )

    assert bool(jnp.isclose(fully_observed[0, -6], 1.0))
    assert bool(jnp.isclose(one_edge_unobserved[0, -6], 0.0))
    assert not bool(jnp.isclose(fully_observed[2, -5], one_edge_unobserved[2, -5]))


def test_graph_observations_exclude_edges_of_inactive_nodes_from_pagerank() -> None:
    state = _make_state()
    observed_edges = jnp.array([True, True])
    later_state = state.replace(
        agents=state.agents.replace(active=jnp.array([False, True, True, False], dtype=jnp.bool_))
    )
    later = build_graph_enhanced_observations(
        later_state, observed_masks={"graph.edges": observed_edges}
    )

    # The active population is renormalized after node 0 leaves. Its stale edge
    # cannot contribute, and the inactive row has no rank.
    assert bool(jnp.isclose(jnp.sum(later[1:3, -5]), 1.0, atol=1e-5))
    assert bool(later[2, -5] > 0.0)
    assert bool(jnp.isclose(later[0, -5], 0.0))


def test_pagerank_is_invariant_to_inactive_padding_slots() -> None:
    compact = EdgeList(
        senders=jnp.array([0, 1], dtype=jnp.int32),
        receivers=jnp.array([1, 0], dtype=jnp.int32),
        weights=jnp.ones((2,), dtype=jnp.float32),
        edge_types=jnp.zeros((2,), dtype=jnp.int32),
        n_nodes=2,
        n_edges=2,
        is_directed=True,
    )
    padded = EdgeList(
        senders=jnp.array([0, 1, 0, 2, 3], dtype=jnp.int32),
        receivers=jnp.array([1, 0, 2, 1, 0], dtype=jnp.int32),
        weights=jnp.ones((5,), dtype=jnp.float32),
        edge_types=jnp.zeros((5,), dtype=jnp.int32),
        n_nodes=4,
        n_edges=5,
        is_directed=True,
    )

    compact_rank = compute_pagerank(compact, n_iterations=100)
    padded_rank = compute_pagerank(
        padded,
        active_nodes=jnp.array([True, True, False, False], dtype=jnp.bool_),
        n_iterations=100,
    )

    assert bool(jnp.allclose(padded_rank[:2], compact_rank, atol=1e-6))
    assert bool(jnp.array_equal(padded_rank[2:], jnp.zeros((2,), dtype=jnp.float32)))
    assert bool(jnp.isclose(jnp.sum(padded_rank), 1.0, atol=1e-6))


def test_pagerank_redistributes_active_dangling_mass_and_masks_inactive_edges() -> None:
    edges = EdgeList(
        senders=jnp.array([0, 2], dtype=jnp.int32),
        receivers=jnp.array([1, 0], dtype=jnp.int32),
        weights=jnp.ones((2,), dtype=jnp.float32),
        edge_types=jnp.zeros((2,), dtype=jnp.int32),
        n_nodes=3,
        n_edges=2,
        is_directed=True,
    )
    rank = compute_pagerank(
        edges,
        active_nodes=jnp.array([True, True, False], dtype=jnp.bool_),
        n_iterations=100,
    )

    assert bool(jnp.allclose(rank, jnp.array([0.3508772, 0.6491228, 0.0]), atol=1e-5))
    assert bool(jnp.isclose(jnp.sum(rank), 1.0, atol=1e-6))


def test_pagerank_zero_graph_is_uniform_on_active_nodes_and_zero_without_them() -> None:
    edges = EdgeList(
        senders=jnp.zeros((0,), dtype=jnp.int32),
        receivers=jnp.zeros((0,), dtype=jnp.int32),
        weights=jnp.zeros((0,), dtype=jnp.float32),
        edge_types=jnp.zeros((0,), dtype=jnp.int32),
        n_nodes=3,
        n_edges=0,
        is_directed=True,
    )

    rank = compute_pagerank(
        edges,
        active_nodes=jnp.array([True, True, False], dtype=jnp.bool_),
        n_iterations=20,
    )
    no_active_nodes = compute_pagerank(
        edges,
        active_nodes=jnp.zeros((3,), dtype=jnp.bool_),
        n_iterations=20,
    )

    assert bool(jnp.allclose(rank, jnp.array([0.5, 0.5, 0.0]), atol=1e-6))
    assert bool(jnp.array_equal(no_active_nodes, jnp.zeros((3,), dtype=jnp.float32)))


def test_graph_executor_metrics_use_only_observed_edges() -> None:
    state = _make_state()
    executor = GraphAwareExecutor(
        [SocialInfluenceMechanism()],
        distribution_config=DistributionConfig(update_frequency=1),
        graph_update_frequency=0,
        observed_masks={"graph.edges": jnp.array([False, True])},
    )

    _, metrics = executor.run(state, 1)

    assert bool(jnp.isclose(metrics["graph_density"][0], 1.0 / 6.0))


def test_graph_executor_rejects_static_edge_masks_with_rewiring() -> None:
    with pytest.raises(ValueError, match="graph_edge_observation_mask_requires_static_graph"):
        GraphAwareExecutor(
            [SocialInfluenceMechanism()],
            distribution_config=DistributionConfig(update_frequency=1),
            observed_masks={"graph.edges": jnp.array([True, True])},
        )


def test_graph_aware_executor_passes_masks_to_graph_mechanisms() -> None:
    state = _make_state()
    executor = GraphAwareExecutor(
        [SocialInfluenceMechanism(influence_strength=1.0)],
        distribution_config=DistributionConfig(update_frequency=1),
        graph_update_frequency=0,
        observed_masks={"consumption": jnp.array([True, False, True, False])},
    )

    next_state, _ = executor.run(state, 1)

    assert bool(jnp.isclose(next_state.agents.consumption_target[2], 1.0))


def test_graph_executor_uses_current_activity_for_each_period() -> None:
    state = _make_state()
    executor = GraphAwareExecutor(
        [SocialInfluenceMechanism(influence_strength=1.0)],
        distribution_config=DistributionConfig(update_frequency=1),
        graph_update_frequency=0,
    )

    after_first, first_metrics = executor.step(state)
    assert bool(jnp.isclose(after_first.agents.consumption_target[2], 2.0))
    assert bool(jnp.isclose(first_metrics["social_influence/neighbor_support_count"], 1.0))

    # Keep the edge records but make sender 0 inactive. The existing active mask
    # in AgentState must remove only that sender from the next period's consumer.
    later_state = after_first.replace(
        agents=after_first.agents.replace(
            active=jnp.array([False, True, True, False], dtype=jnp.bool_),
            consumption=jnp.array([99.0, 3.0, 9.0, 7.0], dtype=jnp.float32),
        )
    )
    after_second, second_metrics = executor.step(later_state)
    assert int(after_second.time_step) == int(after_first.time_step) + 1
    assert bool(jnp.isclose(after_second.agents.consumption_target[2], 3.0))
    assert bool(jnp.isclose(second_metrics["social_influence/neighbor_support_count"], 1.0))


def test_population_executor_passes_masks_to_graph_mechanisms() -> None:
    state = _make_state()
    executor = PopulationAwareExecutor(
        [SocialInfluenceMechanism(influence_strength=1.0)],
        lifecycle_config=LifecycleConfig(),
        lifecycle_frequency=0,
        distribution_config=DistributionConfig(update_frequency=1),
        graph_update_frequency=0,
        observed_masks={"consumption": jnp.array([True, False, True, False])},
    )

    next_state, _ = executor.run(state, 1)

    assert bool(jnp.isclose(next_state.agents.consumption_target[2], 1.0))


def test_graph_mask_reaches_other_graph_variable_consumers() -> None:
    state = _make_state()
    state = state.replace(
        agents=state.agents.replace(
            information_level=jnp.array([0.2, 0.9, 0.1, 0.7], dtype=jnp.float32)
        )
    )
    information_mechanism = InformationDiffusionMechanism(
        diffusion_rate=1.0,
        decay_rate=0.0,
        observed_masks={"information_level": jnp.array([True, False, True, False])},
    )
    masked_info_state, _ = information_mechanism.apply(
        state, jax.random.PRNGKey(0), FidelityLevel.SURROGATE_FLUID
    )
    unmasked_info_state, _ = InformationDiffusionMechanism(
        diffusion_rate=1.0, decay_rate=0.0
    ).apply(state, jax.random.PRNGKey(0), FidelityLevel.SURROGATE_FLUID)
    assert bool(
        masked_info_state.agents.information_level[2]
        < unmasked_info_state.agents.information_level[2]
    )
    _, empty_info_metrics = InformationDiffusionMechanism(
        diffusion_rate=1.0,
        decay_rate=0.0,
        observed_masks={"information_level": jnp.zeros((4,), dtype=jnp.bool_)},
    ).apply(state, jax.random.PRNGKey(0), FidelityLevel.SURROGATE_FLUID)
    assert bool(jnp.isclose(empty_info_metrics["observation_support_count"], 0.0))
    assert bool(jnp.isclose(empty_info_metrics["mean_info_level"], 0.0))
    assert not bool(empty_info_metrics["observation_metrics_identified"])
    _assert_strict_json_finite(empty_info_metrics)

    lending_state, lending_metrics = NetworkLendingMechanism(
        max_loan_fraction=0.2,
        interest_rate=0.1,
        observed_masks={"wealth": jnp.array([True, False, True, False])},
    ).apply(state, jax.random.PRNGKey(0), FidelityLevel.SURROGATE_FLUID)
    assert bool(jnp.isclose(lending_metrics["total_loans"], 0.0))
    assert bool(jnp.isclose(lending_metrics["loan_decision_support_count"], 1.0))
    assert bool(lending_metrics["loan_decisions_identified"])
    assert bool(jnp.isclose(lending_state.agents.wealth[2], state.agents.wealth[2]))

    labor_state, _ = LaborNetworkMechanism(
        referral_probability=1.0,
        observed_masks={"employed": jnp.array([False, True, True, False])},
    ).apply(state, jax.random.PRNGKey(0), FidelityLevel.SURROGATE_FLUID)
    assert bool(labor_state.agents.employed[2])
    assert bool(jnp.isclose(labor_state.agents.income[2], 6.0))


def test_graph_aggregation_reports_active_observed_support_separately_from_zero() -> None:
    edges = EdgeList(
        senders=jnp.array([0, 3], dtype=jnp.int32),
        receivers=jnp.array([2, 2], dtype=jnp.int32),
        weights=jnp.array([0.0, 1.0], dtype=jnp.float32),
        edge_types=jnp.array([0, 0], dtype=jnp.int32),
        n_nodes=4,
        n_edges=2,
        is_directed=True,
    )
    values = jnp.array([[5.0], [9.0], [7.0], [11.0]], dtype=jnp.float32)
    active = jnp.array([True, True, True, False])

    messages, support = aggregate_messages_with_support(
        values, edges, aggregation="mean", active=active
    )

    # The only eligible recorded neighbor has a real zero weight. Its numeric
    # contribution is zero, but this is still distinct from an empty segment.
    assert bool(jnp.isclose(messages[2, 0], 0.0))
    assert bool(support[2])
    assert not bool(jnp.any(support[jnp.array([0, 1, 3])]))

    hidden_sender_messages, hidden_sender_support = aggregate_messages_with_support(
        values,
        edges,
        aggregation="mean",
        active=active,
        observed=jnp.array([False, True, True, True]),
    )
    assert bool(jnp.isclose(hidden_sender_messages[2, 0], 0.0))
    assert not bool(hidden_sender_support[2])

    unobserved_edge_messages, unobserved_edge_support = aggregate_messages_with_support(
        values,
        edges,
        aggregation="mean",
        active=active,
        edge_observed=jnp.array([False, True]),
    )
    assert bool(jnp.isclose(unobserved_edge_messages[2, 0], 0.0))
    assert not bool(unobserved_edge_support[2])


def test_masked_nonfinite_neighbors_do_not_change_observed_messages() -> None:
    edges = EdgeList(
        senders=jnp.array([0, 1, 3], dtype=jnp.int32),
        receivers=jnp.array([2, 2, 2], dtype=jnp.int32),
        weights=jnp.array([2.0, 1.0, jnp.nan]),
        edge_types=jnp.zeros(3, dtype=jnp.int32),
        n_nodes=4,
        n_edges=3,
        is_directed=True,
    )
    features = jnp.array([[3.0], [jnp.nan], [0.0], [jnp.inf]])
    observed = jnp.array([True, False, True, True])
    edge_observed = jnp.array([True, True, False])
    active = jnp.array([True, False, True, False])
    for operation, expected in (("sum", 6.0), ("mean", 3.0), ("max", 6.0)):
        result, support = aggregate_messages_with_support(
            features, edges, aggregation=operation, observed=observed, edge_observed=edge_observed
        )
        assert bool(support[2])
        assert bool(jnp.isclose(result[2, 0], expected))
        assert bool(jnp.all(jnp.isfinite(result)))
    for operation in ("add", "max", "update"):
        scattered = scatter_messages(features, edges, active=active, operation=operation)
        assert float(scattered[2, 0]) == 6.0

    # An actually observed invalid value must not silently become a numeric zero.
    visible, _ = aggregate_messages_with_support(
        features, edges, aggregation="sum", edge_observed=edge_observed
    )
    assert bool(jnp.isnan(visible[2, 0]))


def test_graph_support_and_values_are_stable_under_eight_node_permutation() -> None:
    senders = jnp.array([0, 1, 2, 3, 4], dtype=jnp.int32)
    receivers = jnp.array([4, 4, 6, 6, 7], dtype=jnp.int32)
    edges = EdgeList(
        senders=senders,
        receivers=receivers,
        weights=jnp.ones((5,), dtype=jnp.float32),
        edge_types=jnp.zeros((5,), dtype=jnp.int32),
        n_nodes=8,
        n_edges=5,
        is_directed=True,
    )
    values = jnp.arange(1, 9, dtype=jnp.float32)[:, None]
    active = jnp.array([True, True, True, False, True, True, True, True])
    observed = jnp.array([True, False, True, True, True, False, True, True])
    baseline, baseline_support = aggregate_messages_with_support(
        values, edges, aggregation="mean", active=active, observed=observed
    )

    permutation = jnp.array([5, 2, 7, 0, 4, 1, 6, 3], dtype=jnp.int32)
    inverse = jnp.argsort(permutation)
    permuted_edges = edges.replace(
        senders=inverse[senders],
        receivers=inverse[receivers],
    )
    permuted, permuted_support = aggregate_messages_with_support(
        values[permutation],
        permuted_edges,
        aggregation="mean",
        active=active[permutation],
        observed=observed[permutation],
    )

    assert bool(jnp.allclose(permuted, baseline[permutation]))
    assert bool(jnp.array_equal(permuted_support, baseline_support[permutation]))


def test_graph_observations_expose_neighbor_support_separately_from_zero_values() -> None:
    observations = build_graph_enhanced_observations(_make_state())

    assert observations.shape[0] == 4
    assert bool(jnp.array_equal(observations[:, -7], jnp.array([0.0, 0.0, 1.0, 0.0])))


def test_information_diffusion_is_bounded_and_preserves_inactive_agents() -> None:
    state = _make_state()
    mechanism = InformationDiffusionMechanism(diffusion_rate=1.0, decay_rate=0.0)

    next_state, metrics = mechanism.apply(
        state,
        jax.random.PRNGKey(0),
        FidelityLevel.SURROGATE_FLUID,
    )

    assert bool(
        jnp.all(
            (next_state.agents.information_level >= 0.0)
            & (next_state.agents.information_level <= 1.0)
        )
    )
    assert bool(
        jnp.isclose(next_state.agents.information_level[3], state.agents.information_level[3])
    )
    assert all(bool(jnp.isfinite(value)) for value in metrics.values())


def test_network_lending_conserves_active_wealth_and_records_borrower_debt() -> None:
    state = _make_state()
    mechanism = NetworkLendingMechanism(max_loan_fraction=0.2, interest_rate=0.1)

    next_state, metrics = mechanism.apply(
        state,
        jax.random.PRNGKey(0),
        FidelityLevel.SURROGATE_FLUID,
    )

    assert bool(jnp.isclose(next_state.agents.wealth[2], 15.0))
    assert bool(jnp.isclose(next_state.agents.debt[2], 15.4))
    assert bool(jnp.isclose(next_state.agents.wealth[1], 56.0))
    assert bool(jnp.isclose(next_state.agents.wealth[0], state.agents.wealth[0]))
    assert bool(jnp.isclose(next_state.agents.wealth[3], state.agents.wealth[3]))
    assert bool(
        jnp.isclose(
            jnp.sum(next_state.agents.wealth[:3]),
            jnp.sum(state.agents.wealth[:3]),
        )
    )
    assert bool(jnp.isclose(metrics["total_loans"], 14.0))
    assert bool(jnp.isclose(metrics["n_borrowers"], 1.0))


def test_labor_metrics_exclude_hidden_employment_and_keep_empty_support_unknown() -> None:
    state = _make_state()
    only_receiver_observed = LaborNetworkMechanism(
        referral_probability=1.0,
        observed_masks={"employed": jnp.array([False, False, True, False])},
    )
    _, metrics = only_receiver_observed.apply(
        state, jax.random.PRNGKey(0), FidelityLevel.SURROGATE_FLUID
    )
    assert bool(jnp.isclose(metrics["employment_observation_support_count"], 1.0))
    assert bool(jnp.isclose(metrics["unemployment_rate"], 1.0))

    no_employment_observed = LaborNetworkMechanism(
        referral_probability=1.0,
        observed_masks={"employed": jnp.zeros((4,), dtype=jnp.bool_)},
    )
    _, empty_metrics = no_employment_observed.apply(
        state, jax.random.PRNGKey(0), FidelityLevel.SURROGATE_FLUID
    )
    assert bool(jnp.isclose(empty_metrics["employment_observation_support_count"], 0.0))
    assert bool(jnp.isclose(empty_metrics["unemployment_rate"], 0.0))
    assert not bool(empty_metrics["unemployment_rate_identified"])
    _assert_strict_json_finite(empty_metrics)


def test_labor_network_uses_neighbor_referrals() -> None:
    state = _make_state()
    mechanism = LaborNetworkMechanism(referral_probability=1.0)

    next_state, metrics = mechanism.apply(
        state,
        jax.random.PRNGKey(0),
        FidelityLevel.SURROGATE_FLUID,
    )

    assert bool(next_state.agents.employed[2])
    assert bool(jnp.isclose(next_state.agents.income[2], 5.0))
    assert bool(jnp.isclose(next_state.agents.income[3], state.agents.income[3]))
    assert bool(jnp.isclose(metrics["new_jobs"], 1.0))
    assert bool(jnp.isclose(metrics["unemployment_rate"], 0.0))
