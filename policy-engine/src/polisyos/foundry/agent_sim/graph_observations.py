"""Public agent sim graph observations module API."""

from __future__ import annotations

from collections.abc import Mapping

import jax.numpy as jnp

from polisyos.foundry.agent_sim.distributions import _soft_rank_masked
from polisyos.foundry.agent_sim.graphs import aggregate_messages_with_support, compute_pagerank
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.agent_sim.temporal import build_temporal_observations


def build_graph_enhanced_observations(
    state: GlobalState,
    *,
    horizon: int | None = None,
    include_expectations: bool = True,
    observed_masks: Mapping[str, jnp.ndarray] | None = None,
) -> jnp.ndarray:
    """Build graph features, masking each sender variable before aggregation.

    `observed_masks` maps state variable names to per-agent known-value masks;
    `graph.edges` may carry a per-edge record mask. An omitted variable means every
    active node value for that variable is observed.
    """
    agents = state.agents
    edges = state.graph.edges
    n_agents = agents.wealth.shape[0]
    active = agents.active
    observed_masks = observed_masks or {}
    wealth_observed = jnp.asarray(
        observed_masks.get("wealth", jnp.ones_like(active)), dtype=jnp.bool_
    )
    consumption_observed = jnp.asarray(
        observed_masks.get("consumption", jnp.ones_like(active)), dtype=jnp.bool_
    )
    income_observed = jnp.asarray(
        observed_masks.get("income", jnp.ones_like(active)), dtype=jnp.bool_
    )
    if (
        wealth_observed.shape != active.shape
        or consumption_observed.shape != active.shape
        or income_observed.shape != active.shape
    ):
        raise ValueError("graph_observation_mask_shape_mismatch")
    edge_observed = observed_masks.get("graph.edges")
    if edge_observed is not None:
        edge_observed = jnp.asarray(edge_observed, dtype=jnp.bool_)
        if edge_observed.shape != edges.weights.shape:
            raise ValueError("graph_edge_observation_mask_shape_mismatch")

    observed_wealth = active & wealth_observed
    observed_income = active & income_observed
    observed_consumption = active & consumption_observed

    base_obs = build_temporal_observations(
        state,
        horizon=horizon,
        include_expectations=include_expectations,
    )
    base_obs = base_obs.at[:, 0].set(jnp.where(observed_wealth, base_obs[:, 0], 0.0))
    base_obs = base_obs.at[:, 1].set(jnp.where(observed_income, base_obs[:, 1], 0.0))
    base_obs = base_obs.at[:, 2].set(jnp.where(observed_consumption, base_obs[:, 2], 0.0))

    neighbor_wealth_messages, wealth_support = aggregate_messages_with_support(
        agents.wealth[:, None],
        edges,
        aggregation="mean",
        active=active,
        observed=wealth_observed,
        edge_observed=edge_observed,
    )
    neighbor_wealth = neighbor_wealth_messages.squeeze(-1)
    neighbor_consumption_messages, consumption_support = aggregate_messages_with_support(
        agents.consumption[:, None],
        edges,
        aggregation="mean",
        active=active,
        observed=consumption_observed,
        edge_observed=edge_observed,
    )
    neighbor_consumption = neighbor_consumption_messages.squeeze(-1)
    neighbor_supported = wealth_support & consumption_support

    edge_mask = active[edges.senders] & active[edges.receivers]
    if hasattr(edges, "active"):
        edge_mask = edge_mask & edges.active
    if edge_observed is not None:
        edge_mask = edge_mask & edge_observed

    degrees = jnp.bincount(
        edges.senders,
        weights=edge_mask.astype(jnp.float32),
        length=n_agents,
    )
    max_degree = jnp.maximum(jnp.max(degrees), 1.0)
    normalized_degree = degrees / max_degree

    pagerank_edge_mask = active[edges.senders] & active[edges.receivers]
    if hasattr(edges, "active"):
        pagerank_edge_mask = pagerank_edge_mask & edges.active
    if edge_observed is not None:
        pagerank_edge_mask = pagerank_edge_mask & edge_observed
    pagerank_edges = edges.replace(weights=jnp.where(pagerank_edge_mask, edges.weights, 0.0))
    pagerank = compute_pagerank(pagerank_edges, active_nodes=active, n_iterations=20)
    pagerank = jnp.where(active, pagerank, 0.0)
    wealth_rank = _soft_rank_masked(
        jnp.where(observed_wealth, agents.wealth, 0.0), observed_wealth, temperature=1.0
    )

    network_features = jnp.stack(
        [
            neighbor_wealth,
            neighbor_consumption,
            wealth_support.astype(jnp.float32),
            consumption_support.astype(jnp.float32),
            neighbor_supported.astype(jnp.float32),
            normalized_degree,
            pagerank,
            wealth_rank,
            (active & wealth_observed).astype(jnp.float32),
            (active & consumption_observed).astype(jnp.float32),
            (active & income_observed).astype(jnp.float32),
        ],
        axis=-1,
    )
    return jnp.concatenate([base_obs, network_features], axis=-1)
