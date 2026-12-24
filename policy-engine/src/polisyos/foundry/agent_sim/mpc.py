"""Public agent sim mpc module API."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

import chex
import jax
import jax.numpy as jnp
from jax import core as jax_core

from polisyos.foundry.agent_sim.actor_critic import ActorCritic
from polisyos.foundry.agent_sim.executor import PureExecutor
from polisyos.foundry.agent_sim.rewards import compute_agent_reward
from polisyos.foundry.agent_sim.temporal import build_temporal_observations


class HybridActionDecision(NamedTuple):
    """Measured per-agent planning signal and the resulting action choice.

    ``signal`` is ``None`` when the planner has no usable measurement. The
    availability and selection flags are arrays so callers can retain them in
    JAX-compatible traces. This local planning signal is not a world-model
    uncertainty estimate, calibration result, or authorization for a policy.
    """

    action: jax.Array
    signal: jax.Array | None
    signal_available: jax.Array
    mpc_selected: jax.Array


@dataclass(frozen=True)
class MPCPlanner:
    """MPC planner public type."""

    simulator: PureExecutor
    horizon: int = 8
    n_samples: int = 32
    discount_factor: float = 0.99
    utility_type: str = "crra"

    def plan(
        self,
        state,
        agent_idx: int,
        action_candidates: jnp.ndarray,
        rng_key: chex.PRNGKey,
    ) -> int:
        best_idx = self.plan_index(state, agent_idx, action_candidates, rng_key)
        if isinstance(best_idx, jax_core.Tracer):
            return best_idx
        return int(jax.device_get(best_idx))

    def plan_index(
        self,
        state,
        agent_idx: int,
        action_candidates: jnp.ndarray,
        rng_key: chex.PRNGKey,
    ) -> jnp.ndarray:
        n_candidates = action_candidates.shape[0]
        keys = jax.random.split(rng_key, n_candidates)
        rewards = jax.vmap(self._evaluate_action, in_axes=(0, 0, None, None))(
            action_candidates, keys, state, agent_idx
        )
        return jnp.argmax(rewards).astype(jnp.int32)

    def _evaluate_action(
        self,
        action: jnp.ndarray,
        rng_key: chex.PRNGKey,
        state,
        agent_idx: int,
    ) -> jnp.ndarray:
        modified_state = self._apply_action(state, agent_idx, action)

        sample_keys = jax.random.split(rng_key, self.n_samples)

        def rollout_once(sample_key):
            def rollout_step(carry, t):
                cur_state = carry
                next_state, _ = self.simulator.step(cur_state)
                reward = compute_agent_reward(cur_state, next_state, utility_type=self.utility_type)
                discounted = (self.discount_factor**t) * reward[agent_idx]
                return next_state, discounted

            seeded_state = modified_state.replace(rng_key=sample_key)
            _, rewards = jax.lax.scan(
                rollout_step,
                seeded_state,
                jnp.arange(self.horizon),
            )
            return jnp.sum(rewards)

        return jnp.mean(jax.vmap(rollout_once)(sample_keys))

    def _apply_action(self, state, agent_idx: int, action: jnp.ndarray):
        active = state.agents.active[agent_idx]
        fraction = jax.nn.sigmoid(action[0]) if action.ndim > 0 else jax.nn.sigmoid(action)
        budget = state.agents.wealth[agent_idx] + state.agents.income[agent_idx]
        new_consumption = fraction * budget
        new_wealth = jnp.maximum(budget - new_consumption, 0.0)

        def _apply(_):
            consumption = state.agents.consumption.at[agent_idx].set(new_consumption)
            wealth = state.agents.wealth.at[agent_idx].set(new_wealth)
            new_agents = state.agents.replace(consumption=consumption, wealth=wealth)
            return state.replace(agents=new_agents)

        return jax.lax.cond(active, _apply, lambda _: state, operand=None)


@dataclass(frozen=True)
class HybridPlanner:
    """Hybrid planner public type."""

    actor_critic: ActorCritic
    mpc_planner: MPCPlanner
    mpc_threshold: float = 0.1
    mpc_signal_provider: Callable[[Any, int], float | jax.Array | None] | None = None

    def get_action(self, state, agent_idx: int, rng_key: chex.PRNGKey) -> jnp.ndarray:
        """Return an action, using MPC only when a measured signal is available."""

        return self.get_action_decision(state, agent_idx, rng_key).action

    def get_action_decision(
        self, state, agent_idx: int, rng_key: chex.PRNGKey
    ) -> HybridActionDecision:
        """Return the action and typed evidence for the local planner branch.

        Missing measurements select the ActorCritic action and remain explicitly
        unavailable. They are never converted to a zero-valued score.
        """

        obs = build_temporal_observations(state, horizon=self.mpc_planner.horizon)
        action_out, _ = self.actor_critic(obs[agent_idx : agent_idx + 1], deterministic=True)
        base_action = action_out.squeeze(0)
        if self.mpc_signal_provider is None:
            return HybridActionDecision(
                base_action,
                None,
                jnp.asarray(False),
                jnp.asarray(False),
            )

        raw_signal = self.mpc_signal_provider(state, agent_idx)
        if raw_signal is None:
            return HybridActionDecision(
                base_action,
                None,
                jnp.asarray(False),
                jnp.asarray(False),
            )

        signal = jnp.asarray(raw_signal, dtype=jnp.float32)
        if signal.shape != ():
            raise ValueError("mpc_signal_provider must return a scalar or None")
        signal_available = jnp.isfinite(signal)
        should_use_mpc = signal_available & (
            signal > jnp.asarray(self.mpc_threshold, dtype=jnp.float32)
        )

        def _use_mpc(key):
            key1, key2 = jax.random.split(key)
            candidates = base_action[None, :] + 0.1 * jax.random.normal(
                key1, shape=(32, base_action.shape[-1])
            )
            best_idx = self.mpc_planner.plan_index(state, agent_idx, candidates, key2)
            return candidates[best_idx]

        action = jax.lax.cond(should_use_mpc, _use_mpc, lambda _: base_action, rng_key)
        return HybridActionDecision(action, signal, signal_available, should_use_mpc)
