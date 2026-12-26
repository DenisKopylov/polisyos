"""Public agent sim mechanisms module API."""

from __future__ import annotations

from dataclasses import dataclass

import chex
import jax
import jax.numpy as jnp

from polisyos.foundry.agent_sim.mechanism import Mechanism, MechanismSpec
from polisyos.foundry.agent_sim.policy import SharedPolicy, build_observations
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.contracts.fidelity import FidelityLevel


@dataclass(frozen=True)
class TaxationMechanism(Mechanism):
    """Taxation mechanism public type."""

    progressive_factor: float = 0.1

    @property
    def spec(self) -> MechanismSpec:
        return MechanismSpec(
            name="taxation",
            reads=frozenset({"agents.income", "agents.active", "policy.tax_rate"}),
            writes=frozenset({"agents.income"}),
            parameters={"progressive_factor": float},
            stochastic=False,
        )

    def apply(
        self,
        state: GlobalState,
        rng_key: chex.PRNGKey | None,
        fidelity: FidelityLevel,
    ) -> tuple[GlobalState, dict[str, jnp.ndarray]]:
        del rng_key, fidelity
        agents = state.agents
        base_rate = state.policy.tax_rate
        effective_rate = base_rate + self.progressive_factor * jnp.log1p(agents.income)
        effective_rate = jnp.clip(effective_rate, 0.0, 0.6)

        tax_paid = agents.income * effective_rate
        post_tax_income = agents.income - tax_paid
        post_tax_income = jnp.where(agents.active, post_tax_income, agents.income)

        new_agents = agents.replace(income=post_tax_income)
        active_count = jnp.sum(agents.active)
        safe_count = jnp.maximum(active_count, 1.0)
        metrics = {
            "total_tax_collected": jnp.sum(tax_paid * agents.active),
            "mean_effective_rate": jnp.sum(effective_rate * agents.active) / safe_count,
        }
        return state.replace(agents=new_agents), metrics


def _settle_consumption(
    budget: jax.Array, fraction: jax.Array, minimum: float
) -> tuple[jax.Array, jax.Array, jax.Array]:
    """Apply the desired floor only to available funds and carry any deficit."""
    available = jnp.maximum(budget, 0.0)
    spent = jnp.minimum(available, jnp.maximum(fraction * available, minimum))
    # Do not evaluate a zero denominator inside a differentiated JAX branch.
    realized = spent / jnp.where(available > 0, available, 1.0)
    return spent, budget - spent, realized


@dataclass(frozen=True)
class ConsumptionMechanism(Mechanism):
    """Consumption mechanism public type."""

    policy: SharedPolicy
    min_consumption: float = 0.01

    @property
    def spec(self) -> MechanismSpec:
        return MechanismSpec(
            name="consumption",
            reads=frozenset(
                {
                    "agents.wealth",
                    "agents.income",
                    "agents.active",
                    "agents.risk_aversion",
                    "policy.interest_rate",
                }
            ),
            writes=frozenset({"agents.consumption", "agents.wealth"}),
            parameters={"min_consumption": float},
            stochastic=True,
        )

    def apply(
        self,
        state: GlobalState,
        rng_key: chex.PRNGKey | None,
        fidelity: FidelityLevel,
    ) -> tuple[GlobalState, dict[str, jnp.ndarray]]:
        del fidelity
        agents = state.agents
        obs = build_observations(agents, state.policy, state.time_step)
        logits = self.policy(obs, rng_key)
        consumption_fraction = jax.nn.sigmoid(logits)

        if consumption_fraction.ndim == 2:
            if consumption_fraction.shape[1] == 1:
                consumption_fraction = consumption_fraction[:, 0]
            else:
                consumption_fraction = consumption_fraction[:, 0]

        budget = agents.wealth + agents.income
        consumption, new_wealth, realized = _settle_consumption(
            budget, consumption_fraction, self.min_consumption
        )

        consumption = jnp.where(agents.active, consumption, 0.0)
        new_wealth = jnp.where(agents.active, new_wealth, agents.wealth)

        new_agents = agents.replace(consumption=consumption, wealth=new_wealth)
        active_count = jnp.sum(agents.active)
        safe_count = jnp.maximum(active_count, 1.0)
        savings = jnp.where(agents.active & (budget > 0), 1.0 - realized, 0.0)
        metrics = {
            "mean_consumption": jnp.sum(consumption) / safe_count,
            "mean_saving_rate": jnp.sum(savings) / safe_count,
        }

        return state.replace(agents=new_agents), metrics
