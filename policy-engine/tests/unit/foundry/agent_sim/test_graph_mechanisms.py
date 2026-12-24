import jax
import jax.numpy as jnp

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
    scatter_messages,
)
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.contracts.fidelity import FidelityLevel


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
    }
    assert bool(jnp.isclose(metrics["neighbor_support_count"], 1.0))
    assert bool(jnp.isclose(metrics["neighbor_support_fraction"], 1.0 / 3.0))
    assert bool(jnp.isnan(metrics["consumption_correlation"]))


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
    baseline, baseline_support = aggregate_messages_with_support(
        values, edges, aggregation="mean", active=active
    )

    permutation = jnp.array([5, 2, 7, 0, 4, 1, 6, 3], dtype=jnp.int32)
    inverse = jnp.argsort(permutation)
    permuted_edges = edges.replace(
        senders=inverse[senders],
        receivers=inverse[receivers],
    )
    permuted, permuted_support = aggregate_messages_with_support(
        values[permutation], permuted_edges, aggregation="mean", active=active[permutation]
    )

    assert bool(jnp.allclose(permuted, baseline[permutation]))
    assert bool(jnp.array_equal(permuted_support, baseline_support[permutation]))


def test_graph_observations_expose_neighbor_support_separately_from_zero_values() -> None:
    observations = build_graph_enhanced_observations(_make_state())

    assert observations.shape[0] == 4
    assert bool(jnp.array_equal(observations[:, -4], jnp.array([0.0, 0.0, 1.0, 0.0])))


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
