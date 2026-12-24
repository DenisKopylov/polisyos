"""Public agent sim graph mechanisms module API."""

from __future__ import annotations

import chex
import jax
import jax.numpy as jnp
from jaxtyping import Array

from polisyos.foundry.agent_sim.graphs import aggregate_messages, aggregate_messages_with_support
from polisyos.foundry.agent_sim.mechanism import Mechanism, MechanismSpec
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.contracts.fidelity import FidelityLevel


class SocialInfluenceMechanism(Mechanism):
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

    def __init__(self, *, influence_strength: float = 0.3, aggregation: str = "mean"):
        self.influence_strength = influence_strength
        self.aggregation = aggregation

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

        neighbor_messages, neighbor_supported = aggregate_messages_with_support(
            agents.consumption[:, None],
            edges,
            aggregation=self.aggregation,
            active=active,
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
        consumption_target = jnp.where(active, consumption_target, agents.consumption_target)
        new_agents = agents.replace(consumption_target=consumption_target)

        supported_active = neighbor_supported & active
        supported_f = supported_active.astype(jnp.float32)
        support_count = jnp.sum(supported_f)
        safe_count = jnp.maximum(support_count, 1.0)
        mean_neighbor = jnp.sum(neighbor_consumption * supported_f) / safe_count
        mean_self = jnp.sum(agents.consumption * supported_f) / safe_count
        cov = (
            jnp.sum(
                (agents.consumption - mean_self)
                * (neighbor_consumption - mean_neighbor)
                * supported_f
            )
            / safe_count
        )
        var_self = jnp.sum((agents.consumption - mean_self) ** 2 * supported_f) / safe_count
        var_neighbor = (
            jnp.sum((neighbor_consumption - mean_neighbor) ** 2 * supported_f) / safe_count
        )
        correlation_identified = (
            (support_count >= 2.0) & (var_self > 1e-12) & (var_neighbor > 1e-12)
        )
        corr = jnp.where(
            correlation_identified,
            cov / jnp.sqrt(jnp.maximum(var_self * var_neighbor, 1e-12)),
            jnp.nan,
        )
        active_count = jnp.sum(active.astype(jnp.float32))

        metrics = {
            "mean_neighbor_consumption": mean_neighbor,
            "consumption_correlation": corr,
            "neighbor_support_count": support_count,
            "neighbor_support_fraction": support_count / jnp.maximum(active_count, 1.0),
        }
        return state.replace(agents=new_agents), metrics


class InformationDiffusionMechanism(Mechanism):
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

    def __init__(self, *, diffusion_rate: float = 0.2, decay_rate: float = 0.05):
        self.diffusion_rate = diffusion_rate
        self.decay_rate = decay_rate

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
        neighbor_max = aggregate_messages(
            current_info[:, None],
            edges,
            aggregation="max",
            active=active,
        ).squeeze(-1)
        info_gain = self.diffusion_rate * jnp.maximum(neighbor_max - current_info, 0.0)
        info_decay = self.decay_rate * current_info
        noise = 0.01 * jax.random.normal(rng_key, shape=current_info.shape)
        new_info = jnp.clip(current_info + info_gain - info_decay + noise, 0.0, 1.0)
        new_info = jnp.where(active, new_info, current_info)
        new_agents = agents.replace(information_level=new_info)

        metrics = {
            "mean_info_level": jnp.sum(new_info * active) / jnp.maximum(jnp.sum(active), 1.0),
            "info_spread": jnp.std(jnp.where(active, new_info, 0.0)),
            "fully_informed_frac": jnp.mean((new_info > 0.9) & active),
        }
        return state.replace(agents=new_agents), metrics


class NetworkLendingMechanism(Mechanism):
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

    def __init__(self, *, max_loan_fraction: float = 0.1, interest_rate: float = 0.05):
        self.max_loan_fraction = max_loan_fraction
        self.interest_rate = interest_rate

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

        wants_to_borrow = (agents.wealth < agents.income * 2.0) & active
        can_lend = (agents.wealth > agents.income * 10.0) & active
        edge_mask = jnp.ones(edges.weights.shape[0], dtype=jnp.bool_)
        if hasattr(edges, "active"):
            edge_mask = edge_mask & edges.active
        edge_mask = edge_mask & active[edges.senders] & active[edges.receivers]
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
        new_wealth = jnp.where(active, new_wealth, agents.wealth)
        new_debt = jnp.where(active, new_debt, agents.debt)
        new_agents = agents.replace(wealth=new_wealth, debt=new_debt)

        borrowers = borrower_inflow > 0
        borrower_count = jnp.sum(borrowers)
        metrics = {
            "total_loans": jnp.sum(edge_transfer),
            "n_borrowers": borrower_count,
            "mean_loan_size": jnp.sum(borrower_inflow) / (borrower_count + 1e-8),
        }
        return state.replace(agents=new_agents), metrics


class LaborNetworkMechanism(Mechanism):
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

    def __init__(self, *, referral_probability: float = 0.1):
        self.referral_probability = referral_probability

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

        unemployed = (~agents.employed) & active
        employed_neighbors = aggregate_messages(
            agents.employed.astype(jnp.float32)[:, None],
            edges,
            aggregation="mean",
            active=active,
        ).squeeze(-1)
        referral_prob = self.referral_probability * employed_neighbors
        random_vals = jax.random.uniform(rng_key, shape=agents.employed.shape)
        gets_job = unemployed & (random_vals < referral_prob)

        new_employed = agents.employed | gets_job
        neighbor_income = aggregate_messages(
            (agents.income * agents.employed.astype(jnp.float32))[:, None],
            edges,
            aggregation="mean",
            active=active,
        ).squeeze(-1)
        new_income = jnp.where(gets_job, neighbor_income, agents.income)
        new_employed = jnp.where(active, new_employed, agents.employed)
        new_income = jnp.where(active, new_income, agents.income)

        new_agents = agents.replace(employed=new_employed, income=new_income)
        metrics = {
            "new_jobs": jnp.sum(gets_job),
            "unemployment_rate": 1.0
            - jnp.sum(new_employed.astype(jnp.float32) * active)
            / jnp.maximum(jnp.sum(active), 1.0),
        }
        return state.replace(agents=new_agents), metrics
