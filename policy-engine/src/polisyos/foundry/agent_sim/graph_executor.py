"""Public agent sim graph executor module API."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import jax
import jax.numpy as jnp

from polisyos.foundry.agent_sim.distributions import (
    DistributionConfig,
    maybe_update_distributions,
)
from polisyos.foundry.agent_sim.executor import PureExecutor
from polisyos.foundry.agent_sim.graphs import (
    DynamicGraphUpdater,
    FixedSizeEdgeList,
    compute_graph_metrics,
)
from polisyos.foundry.agent_sim.mechanism import Mechanism
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.contracts.fidelity import FidelityLevel


class GraphAwareExecutor(PureExecutor):
    """Augment execution with scheduled graph rewiring and graph-level diagnostics."""

    def __init__(
        self,
        mechanisms: Iterable[Mechanism],
        *,
        distribution_config: DistributionConfig,
        graph_update_frequency: int = 16,
        graph_update_salt: int = 991,
        graph_updater: DynamicGraphUpdater | None = None,
        prng_config: dict[str, int] | None = None,
        aggregate_every: int | None = None,
        compute_gini: bool = False,
        observed_masks: Mapping[str, jnp.ndarray] | None = None,
    ):
        mechanism_list = list(mechanisms)
        if observed_masks and "graph.edges" in observed_masks and graph_update_frequency > 0:
            raise ValueError("graph_edge_observation_mask_requires_static_graph")
        if observed_masks:
            configured_mechanisms: list[Mechanism] = []
            for mechanism in mechanism_list:
                if "graph.edges" not in mechanism.spec.reads:
                    configured_mechanisms.append(mechanism)
                    continue
                configure_masks = getattr(mechanism, "with_observed_masks", None)
                if not callable(configure_masks):
                    raise ValueError(
                        f"graph_observation_mask_consumer_unsupported:{mechanism.spec.name}"
                    )
                configured_mechanisms.append(configure_masks(observed_masks))
            mechanism_list = configured_mechanisms
        super().__init__(
            mechanism_list,
            prng_config=prng_config,
            aggregate_every=aggregate_every,
            compute_gini=compute_gini,
        )
        self.observed_masks = dict(observed_masks or {})
        self.distribution_config = distribution_config
        self.graph_update_frequency = graph_update_frequency
        self.graph_update_salt = graph_update_salt
        self.graph_updater = graph_updater or DynamicGraphUpdater()

    def step(
        self,
        state: GlobalState,
        fidelity: FidelityLevel = FidelityLevel.SURROGATE_FLUID,
    ) -> tuple[GlobalState, dict[str, Any]]:
        state = maybe_update_distributions(state, self.distribution_config)
        state = self._maybe_update_graph(state)
        state, metrics = super().step(state, fidelity)
        metrics.update(self._compute_graph_metrics(state))
        return state, metrics

    def _compute_graph_metrics(self, state: GlobalState) -> dict[str, jnp.ndarray]:
        """Report graph metrics only from edge records admitted by the observation mask."""
        edges = state.graph.edges
        edge_observed = self.observed_masks.get("graph.edges")
        if edge_observed is None:
            return compute_graph_metrics(edges, state.agents.active)
        edge_observed = jnp.asarray(edge_observed, dtype=jnp.bool_)
        if edge_observed.shape != edges.weights.shape:
            raise ValueError("graph_edge_observation_mask_shape_mismatch")
        if hasattr(edges, "active"):
            edge_active = edges.active & edge_observed
            metric_edges = edges.replace(
                active=edge_active,
                n_active_edges=jnp.sum(edge_active.astype(jnp.int32)),
            )
        else:
            metric_edges = FixedSizeEdgeList(
                senders=edges.senders,
                receivers=edges.receivers,
                weights=edges.weights,
                edge_types=edges.edge_types,
                active=edge_observed,
                n_nodes=edges.n_nodes,
                max_edges=edges.n_edges,
                n_active_edges=jnp.sum(edge_observed.astype(jnp.int32)),
            )
        return compute_graph_metrics(metric_edges, state.agents.active)

    def _maybe_update_graph(self, state: GlobalState) -> GlobalState:
        if self.graph_update_frequency <= 0:
            return state

        should_update = (state.time_step % self.graph_update_frequency) == 0

        def _update(s: GlobalState) -> GlobalState:
            key = jax.random.fold_in(
                s.rng_key, jnp.asarray(self.graph_update_salt, dtype=jnp.uint32)
            )
            key = jax.random.fold_in(key, jnp.asarray(s.time_step, dtype=jnp.uint32))
            graph = s.graph
            if hasattr(s.graph.edges, "active"):
                graph = self.graph_updater.update_graph(s.graph, s.agents, key)
            graph = graph.replace(last_structure_update=s.time_step)
            return s.replace(graph=graph)

        return jax.lax.cond(should_update, _update, lambda s: s, state)


def create_graph_aware_executor(
    mechanisms: Iterable[Mechanism],
    distribution_config: DistributionConfig,
    *,
    graph_update_frequency: int = 16,
    graph_update_salt: int = 991,
    graph_updater: DynamicGraphUpdater | None = None,
    prng_config: dict[str, int] | None = None,
    aggregate_every: int | None = None,
    compute_gini: bool = False,
    observed_masks: Mapping[str, jnp.ndarray] | None = None,
) -> GraphAwareExecutor:
    """Create graph aware executor."""
    return GraphAwareExecutor(
        mechanisms,
        distribution_config=distribution_config,
        graph_update_frequency=graph_update_frequency,
        graph_update_salt=graph_update_salt,
        graph_updater=graph_updater,
        prng_config=prng_config,
        aggregate_every=aggregate_every,
        compute_gini=compute_gini,
        observed_masks=observed_masks,
    )
