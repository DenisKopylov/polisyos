"""Public agent sim graph mechanisms module API."""

from __future__ import annotations

from collections.abc import Mapping
from copy import copy
from typing import Any

import chex
import jax
import jax.numpy as jnp
from jaxtyping import Array

from polisyos.foundry.agent_sim.graphs import aggregate_messages_with_support
from polisyos.foundry.agent_sim.mechanism import Mechanism, MechanismSpec
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.contracts.fidelity import FidelityLevel


class _GraphObservedInputs:
    """Carry per-variable observation masks into graph consumers."""

    def _set_observed_masks(self, observed_masks: Mapping[str, Array] | None) -> None:
        self._observed_masks = dict(observed_masks or {})

    def with_observed_masks(self, observed_masks: Mapping[str, Array]) -> _GraphObservedInputs:
        """Return a separate mechanism configured with the supplied variable masks."""
        configured = copy(self)
        configured._observed_masks = {**self._observed_masks, **dict(observed_masks)}
        return configured

    def _edge_observed(self, edges: Any) -> jnp.ndarray | None:
        """Return the recorded-edge mask when the source supplies one."""
        supplied = self._observed_masks.get("graph.edges")
        if supplied is None:
            return None
        observed = jnp.asarray(supplied, dtype=jnp.bool_)
        if observed.shape != edges.weights.shape:
            raise ValueError("graph_edge_observation_mask_shape_mismatch")
        return observed

    def _observed(self, variable: str, active: jnp.ndarray) -> jnp.ndarray:
        """Return one variable's node mask, defaulting only when no mask was supplied."""
        supplied = self._observed_masks.get(variable)
        if supplied is None:
            return jnp.ones_like(active, dtype=jnp.bool_)
        observed = jnp.asarray(supplied, dtype=jnp.bool_)
        if observed.shape != active.shape:
            raise ValueError(f"graph_observation_mask_shape_mismatch:{variable}")
        return observed


class SocialInfluenceMechanism(Mechanism, _GraphObservedInputs):
    """Social influence mechanism public type."""

    @property
    def spec(self) -> MechanismSpec:
        return MechanismSpec(
            name="social_influence",
            reads=frozenset({"agents.consumption", "agents.active", "graph.edges"}),
            writes=frozenset({"agents.consumption_target"}),
            parameters={"influence_strength": float, "aggregation": str},
            stochastic=False,
        )

    def __init__(
        self,
        *,
        influence_strength: float = 0.3,
        aggregation: str = "mean",
        observed_masks: Mapping[str, Array] | None = None,
    ):
        self.influence_strength = influence_strength
        self.aggregation = aggregation
        self._set_observed_masks(observed_masks)

    def apply(
        self,
        state: GlobalState,
        rng_key: chex.PRNGKey | None,
        fidelity: FidelityLevel,
    ) -> tuple[GlobalState, dict[str, Array]]:
        del rng_key, fidelity
        agents = state.agents
        edges = state.graph.edges
        active = agents.active

        consumption_observed = self._observed("consumption", active)
        neighbor_messages, neighbor_supported = aggregate_messages_with_support(
            agents.consumption[:, None],
            edges,
            aggregation=self.aggregation,
            active=active,
            observed=consumption_observed,
            edge_observed=self._edge_observed(edges),
        )
        neighbor_consumption = neighbor_messages.squeeze(-1)

        # An active receiver with no supported neighbor keeps its own baseline;
        # a numeric zero from an empty segment is not an observed peer signal.
        neighbor_for_update = jnp.where(
            neighbor_supported, neighbor_consumption, agents.consumption
        )

        consumption_target = (
            1.0 - self.influence_strength
        ) * agents.consumption + self.influence_strength * neighbor_for_update
        consumption_target = jnp.where(
            active & consumption_observed, consumption_target, agents.consumption_target
        )
        new_agents = agents.replace(consumption_target=consumption_target)

        supported_active = neighbor_supported & active & consumption_observed
        supported_f = supported_active.astype(jnp.float32)
        support_count = jnp.sum(supported_f)
        safe_count = jnp.maximum(support_count, 1.0)
        observed_self = jnp.where(supported_active, agents.consumption, 0.0)
        observed_neighbor = jnp.where(supported_active, neighbor_consumption, 0.0)
        mean_neighbor = jnp.sum(observed_neighbor) / safe_count
        mean_self = jnp.sum(observed_self) / safe_count
        centered_self = jnp.where(supported_active, agents.consumption - mean_self, 0.0)
        centered_neighbor = jnp.where(supported_active, neighbor_consumption - mean_neighbor, 0.0)
        cov = jnp.sum(centered_self * centered_neighbor) / safe_count
        var_self = jnp.sum(centered_self**2) / safe_count
        var_neighbor = jnp.sum(centered_neighbor**2) / safe_count
        correlation_identified = (
            (support_count >= 2.0) & (var_self > 1e-12) & (var_neighbor > 1e-12)
        )
        corr = jnp.where(
            correlation_identified,
            cov / jnp.sqrt(jnp.maximum(var_self * var_neighbor, 1e-12)),
            0.0,
        )
        observed_active_count = jnp.sum((active & consumption_observed).astype(jnp.float32))

        metrics = {
            "mean_neighbor_consumption": mean_neighbor,
            "consumption_correlation": corr,
            "neighbor_support_count": support_count,
            "mean_neighbor_consumption_identified": support_count > 0.0,
            "consumption_correlation_identified": correlation_identified,
            "neighbor_support_fraction": support_count / jnp.maximum(observed_active_count, 1.0),
            "neighbor_support_fraction_identified": observed_active_count > 0.0,
        }
        return state.replace(agents=new_agents), metrics


class InformationDiffusionMechanism(Mechanism, _GraphObservedInputs):
    """Information diffusion mechanism public type."""

    @property
    def spec(self) -> MechanismSpec:
        return MechanismSpec(
            name="information_diffusion",
            reads=frozenset({"agents.information_level", "agents.active", "graph.edges"}),
            writes=frozenset({"agents.information_level"}),
            parameters={"diffusion_rate": float, "decay_rate": float},
            stochastic=True,
        )

    def __init__(
        self,
        *,
        diffusion_rate: float = 0.2,
        decay_rate: float = 0.05,
        observed_masks: Mapping[str, Array] | None = None,
    ):
        self.diffusion_rate = diffusion_rate
        self.decay_rate = decay_rate
        self._set_observed_masks(observed_masks)

    def apply(
        self,
        state: GlobalState,
        rng_key: chex.PRNGKey,
        fidelity: FidelityLevel,
    ) -> tuple[GlobalState, dict[str, Array]]:
        del fidelity
        agents = state.agents
        edges = state.graph.edges
        active = agents.active

        current_info = agents.information_level
        info_observed = self._observed("information_level", active)
        neighbor_messages, _ = aggregate_messages_with_support(
            current_info[:, None],
            edges,
            aggregation="max",
            active=active,
            observed=info_observed,
            edge_observed=self._edge_observed(edges),
        )
        neighbor_max = neighbor_messages.squeeze(-1)
        info_gain = self.diffusion_rate * jnp.maximum(neighbor_max - current_info, 0.0)
        info_decay = self.decay_rate * current_info
        noise = 0.01 * jax.random.normal(rng_key, shape=current_info.shape)
        new_info = jnp.clip(current_info + info_gain - info_decay + noise, 0.0, 1.0)
        new_info = jnp.where(active & info_observed, new_info, current_info)
        new_agents = agents.replace(information_level=new_info)

        metric_mask = active & info_observed
        observation_support_count = jnp.sum(metric_mask.astype(jnp.float32))
        metric_count = jnp.maximum(observation_support_count, 1.0)
        metric_values = jnp.where(metric_mask, new_info, 0.0)
        mean_info = jnp.sum(metric_values) / metric_count
        centered_info = jnp.where(metric_mask, new_info - mean_info, 0.0)
        info_spread = jnp.sqrt(jnp.sum(centered_info**2) / metric_count)
        informed_fraction = (
            jnp.sum(((new_info > 0.9) & metric_mask).astype(jnp.float32)) / metric_count
        )
        metrics = {
            "mean_info_level": mean_info,
            "info_spread": info_spread,
            "fully_informed_frac": informed_fraction,
            "observation_support_count": observation_support_count,
            "observation_metrics_identified": observation_support_count > 0.0,
        }
        return state.replace(agents=new_agents), metrics


class NetworkLendingMechanism(Mechanism, _GraphObservedInputs):
    """Network lending mechanism public type."""

    @property
    def spec(self) -> MechanismSpec:
        return MechanismSpec(
            name="network_lending",
            reads=frozenset({"agents.wealth", "agents.income", "agents.active", "graph.edges"}),
            writes=frozenset({"agents.wealth", "agents.debt"}),
            parameters={"max_loan_fraction": float, "interest_rate": float},
            stochastic=True,
        )

    def __init__(
        self,
        *,
        max_loan_fraction: float = 0.1,
        interest_rate: float = 0.05,
        observed_masks: Mapping[str, Array] | None = None,
    ):
        self.max_loan_fraction = max_loan_fraction
        self.interest_rate = interest_rate
        self._set_observed_masks(observed_masks)

    def apply(
        self,
        state: GlobalState,
        rng_key: chex.PRNGKey,
        fidelity: FidelityLevel,
    ) -> tuple[GlobalState, dict[str, Array]]:
        del rng_key, fidelity
        agents = state.agents
        edges = state.graph.edges
        active = agents.active

        wealth_observed = self._observed("wealth", active)
        income_observed = self._observed("income", active)
        debt_observed = self._observed("debt", active)
        wants_to_borrow = (
            (agents.wealth < agents.income * 2.0) & active & wealth_observed & income_observed
        )
        can_lend = (
            (agents.wealth > agents.income * 10.0) & active & wealth_observed & income_observed
        )
        edge_mask = jnp.ones(edges.weights.shape[0], dtype=jnp.bool_)
        if hasattr(edges, "active"):
            edge_mask = edge_mask & edges.active
        edge_mask = edge_mask & active[edges.senders] & active[edges.receivers]
        recorded_edges = self._edge_observed(edges)
        if recorded_edges is not None:
            edge_mask = edge_mask & recorded_edges
        edge_mask = edge_mask & wealth_observed[edges.senders] & wealth_observed[edges.receivers]
        edge_mask = edge_mask & income_observed[edges.senders] & income_observed[edges.receivers]
        edge_mask = edge_mask & debt_observed[edges.receivers]
        decision_support_count = jnp.sum(edge_mask.astype(jnp.float32))
        eligible_edges = edge_mask & can_lend[edges.senders] & wants_to_borrow[edges.receivers]

        lender_capacity = jnp.where(
            can_lend,
            self.max_loan_fraction * agents.wealth,
            0.0,
        )
        eligible_weights = jnp.where(eligible_edges, edges.weights, 0.0)
        outgoing_weight = jax.ops.segment_sum(
            eligible_weights,
            edges.senders,
            num_segments=agents.wealth.shape[0],
        )
        edge_share = eligible_weights / (outgoing_weight[edges.senders] + 1e-8)
        edge_transfer = edge_share * lender_capacity[edges.senders]

        borrower_inflow = jax.ops.segment_sum(
            edge_transfer,
            edges.receivers,
            num_segments=agents.wealth.shape[0],
        )
        lender_outflow = jax.ops.segment_sum(
            edge_transfer,
            edges.senders,
            num_segments=agents.wealth.shape[0],
        )

        new_wealth = agents.wealth - lender_outflow + borrower_inflow
        new_debt = agents.debt + borrower_inflow * (1.0 + self.interest_rate)
        new_wealth = jnp.where(active & wealth_observed, new_wealth, agents.wealth)
        new_debt = jnp.where(active & debt_observed, new_debt, agents.debt)
        new_agents = agents.replace(wealth=new_wealth, debt=new_debt)

        borrowers = borrower_inflow > 0
        borrower_count = jnp.sum(borrowers)
        metrics = {
            "total_loans": jnp.sum(edge_transfer),
            "n_borrowers": borrower_count,
            "mean_loan_size": jnp.sum(borrower_inflow) / (borrower_count + 1e-8),
            "loan_decision_support_count": decision_support_count,
            "loan_decisions_identified": decision_support_count > 0.0,
        }
        return state.replace(agents=new_agents), metrics


class LaborNetworkMechanism(Mechanism, _GraphObservedInputs):
    """Labor network mechanism public type."""

    @property
    def spec(self) -> MechanismSpec:
        return MechanismSpec(
            name="labor_network",
            reads=frozenset({"agents.employed", "agents.income", "agents.active", "graph.edges"}),
            writes=frozenset({"agents.employed", "agents.income"}),
            parameters={"referral_probability": float},
            stochastic=True,
        )

    def __init__(
        self,
        *,
        referral_probability: float = 0.1,
        observed_masks: Mapping[str, Array] | None = None,
    ):
        self.referral_probability = referral_probability
        self._set_observed_masks(observed_masks)

    def apply(
        self,
        state: GlobalState,
        rng_key: chex.PRNGKey,
        fidelity: FidelityLevel,
    ) -> tuple[GlobalState, dict[str, Array]]:
        del fidelity
        agents = state.agents
        edges = state.graph.edges
        active = agents.active

        employed_observed = self._observed("employed", active)
        income_observed = self._observed("income", active)
        unemployed = (~agents.employed) & active & employed_observed
        employed_neighbors, employed_support = aggregate_messages_with_support(
            agents.employed.astype(jnp.float32)[:, None],
            edges,
            aggregation="mean",
            active=active,
            observed=employed_observed,
            edge_observed=self._edge_observed(edges),
        )
        employed_neighbors = employed_neighbors.squeeze(-1)
        referral_prob = self.referral_probability * employed_neighbors
        random_vals = jax.random.uniform(rng_key, shape=agents.employed.shape)
        gets_job = unemployed & (random_vals < referral_prob)

        new_employed = agents.employed | gets_job
        employed_income = jnp.where(agents.employed & income_observed, agents.income, 0.0)
        neighbor_income_messages, income_support = aggregate_messages_with_support(
            employed_income[:, None],
            edges,
            aggregation="mean",
            active=active,
            observed=employed_observed & income_observed & agents.employed,
            edge_observed=self._edge_observed(edges),
        )
        neighbor_income = neighbor_income_messages.squeeze(-1)
        gets_job = gets_job & employed_support & income_support
        new_income = jnp.where(gets_job, neighbor_income, agents.income)
        new_employed = jnp.where(active & employed_observed, new_employed, agents.employed)
        new_income = jnp.where(active, new_income, agents.income)

        new_agents = agents.replace(employed=new_employed, income=new_income)
        observed_active = active & employed_observed
        observation_support_count = jnp.sum(observed_active.astype(jnp.float32))
        unemployment_count = jnp.sum((~new_employed & observed_active).astype(jnp.float32))
        unemployment_rate = unemployment_count / jnp.maximum(observation_support_count, 1.0)
        metrics = {
            "new_jobs": jnp.sum(gets_job),
            "unemployment_rate": unemployment_rate,
            "employment_observation_support_count": observation_support_count,
            "unemployment_rate_identified": observation_support_count > 0.0,
        }
        return state.replace(agents=new_agents), metrics
