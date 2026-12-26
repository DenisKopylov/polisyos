"""Public agent sim mpc module API."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Literal, NamedTuple

import chex
import jax
import jax.numpy as jnp
from jax import core as jax_core

from polisyos.foundry.agent_sim.actor_critic import ActorCritic
from polisyos.foundry.agent_sim.executor import PureExecutor
from polisyos.foundry.agent_sim.rewards import compute_agent_reward
from polisyos.foundry.agent_sim.temporal import build_temporal_observations
from polisyos.ir import PosteriorSamplesCarrier, load_uncertainty_envelope
from polisyos.ir.analytics import UncertaintyCompatibilityError, UncertaintyJoinHandoff
from polisyos.ir.artifacts import ArtifactStore


@dataclass(frozen=True)
class ProgramEffectComposer:
    """Declared join-method identity and its per-sample program composition."""

    consumer_node_id: str
    consumer_method_fqn: str
    consumer_method_version: str
    consumer_abi_digest: str
    compose: Callable[[tuple[float, ...]], float] = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if not all(
            (
                self.consumer_node_id,
                self.consumer_method_fqn,
                self.consumer_method_version,
                self.consumer_abi_digest,
            )
        ):
            raise ValueError("program_effect_composer_identity_must_be_complete")
        if not callable(self.compose):
            raise TypeError("program_effect_composer_must_be_callable")


@dataclass(frozen=True)
class JointProgramEffectCandidate:
    """Limited, source-linked paired effects for local planning only.

    ``candidate_ref`` fingerprints these bytes; it is not a persisted artifact or
    an authority-bearing joint-uncertainty record. The limitations retain the
    missing seed, sample-manifest verification, and persisted program semantics.
    """

    status: Literal["limited_candidate"]
    sampling_run_ref: str
    sample_ids: tuple[str, ...]
    source_binding_refs: tuple[str, ...]
    source_envelope_refs: tuple[str, ...]
    source_sample_ids: tuple[tuple[str, ...], ...]
    source_samples: tuple[tuple[float, ...], ...]
    joint_effect_samples: tuple[float, ...]
    joint_effect_spread: float
    candidate_ref: str
    limitation_codes: tuple[str, ...]


def build_joint_program_effect_candidate(
    handoff: UncertaintyJoinHandoff,
    store: ArtifactStore,
    composer: ProgramEffectComposer,
) -> JointProgramEffectCandidate:
    """Build a limited paired-sample candidate from owner-admitted source envelopes.

    The source envelopes are freshly loaded through their owner. Pairing is only
    attempted when every branch names the same explicit sample IDs and sampling
    run, and a declared downstream join composer matches their consumer method
    identity. This does not verify the sample manifest against the source run,
    establish a seed, persist a joint record, or deduplicate shared-shock values.
    """
    if handoff.status != "limited_unknown_dependence" or handoff.joint_record_ref is not None:
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_handoff_without_joint_record"
        )
    sample_ids = handoff.shared_sample_ids
    if len(sample_ids) < 2:
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_multiple_shared_samples"
        )
    if handoff.shared_shock_ids:
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_shared_shock_decomposition"
        )

    run_refs = {source.sampling_run_ref for source in handoff.sources}
    if len(run_refs) != 1 or None in run_refs:
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_one_declared_sampling_run"
        )
    sampling_run_ref = next(iter(run_refs))
    consumer_identities = {
        (
            source.binding.consumer_node_id,
            source.binding.consumer_method_fqn,
            source.binding.consumer_method_version,
            source.binding.consumer_abi_digest,
        )
        for source in handoff.sources
    }
    composer_identity = (
        composer.consumer_node_id,
        composer.consumer_method_fqn,
        composer.consumer_method_version,
        composer.consumer_abi_digest,
    )
    if consumer_identities != {composer_identity}:
        raise UncertaintyCompatibilityError("joint_effect_composer_does_not_match_bound_consumer")

    source_ids: list[tuple[str, ...]] = []
    source_samples: list[tuple[float, ...]] = []
    aligned_columns: list[dict[str, float]] = []
    for source in handoff.sources:
        envelope = load_uncertainty_envelope(store, source.envelope_ref)
        if source.envelope_schema_version != envelope.schema_version:
            raise UncertaintyCompatibilityError(
                "joint_effect_candidate_source_schema_version_mismatch"
            )
        payload = envelope.distribution_payload
        if not isinstance(payload, PosteriorSamplesCarrier):
            raise UncertaintyCompatibilityError("joint_effect_candidate_requires_posterior_samples")
        if payload.sample_axis != "draw" or payload.weights is not None:
            raise UncertaintyCompatibilityError(
                "joint_effect_candidate_requires_unweighted_draw_samples"
            )
        if len(source.sample_ids) != len(payload.samples):
            raise UncertaintyCompatibilityError(
                "joint_effect_candidate_sample_manifest_length_mismatch"
            )
        if source.sample_size is not None and source.sample_size != len(payload.samples):
            raise UncertaintyCompatibilityError(
                "joint_effect_candidate_declared_sample_size_mismatch"
            )
        if envelope.sample_size is not None and envelope.sample_size != len(payload.samples):
            raise UncertaintyCompatibilityError(
                "joint_effect_candidate_envelope_sample_size_mismatch"
            )
        source_ids.append(source.sample_ids)
        source_samples.append(payload.samples)
        aligned_columns.append(dict(zip(source.sample_ids, payload.samples, strict=True)))

    if any(not set(sample_ids).issubset(column) for column in aligned_columns):
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_shared_sample_missing_from_source"
        )
    joint_effect_samples: list[float] = []
    for sample_id in sample_ids:
        branch_values = tuple(column[sample_id] for column in aligned_columns)
        effect = composer.compose(branch_values)
        if isinstance(effect, bool) or not isinstance(effect, (float, int)):
            raise UncertaintyCompatibilityError("joint_effect_composer_must_return_finite_scalar")
        effect_value = float(effect)
        if not math.isfinite(effect_value):
            raise UncertaintyCompatibilityError("joint_effect_composer_must_return_finite_scalar")
        joint_effect_samples.append(effect_value)

    effect_values = tuple(joint_effect_samples)
    spread = max(effect_values) - min(effect_values)
    if not math.isfinite(spread):
        raise UncertaintyCompatibilityError("joint_effect_spread_not_finite")
    binding_refs = tuple(source.binding.binding_ref for source in handoff.sources)
    envelope_refs = tuple(source.envelope_ref.artifact_id.root for source in handoff.sources)
    limitation_codes = (
        "joint_uncertainty_record_missing",
        "sample_manifest_not_independently_verified",
        "sampling_seed_provenance_missing",
        "program_effect_implementation_not_persisted",
        "shared_shock_decomposition_unavailable",
    )
    fingerprint_payload = {
        "schema": "joint_program_effect_candidate.v1",
        "sampling_run_ref": sampling_run_ref,
        "sample_ids": list(sample_ids),
        "source_binding_refs": list(binding_refs),
        "source_envelope_refs": list(envelope_refs),
        "source_sample_ids": [list(ids) for ids in source_ids],
        "source_samples": [list(values) for values in source_samples],
        "composer_identity": list(composer_identity),
        "joint_effect_samples": list(effect_values),
        "limitation_codes": list(limitation_codes),
    }
    fingerprint = sha256(
        json.dumps(
            fingerprint_payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    return JointProgramEffectCandidate(
        status="limited_candidate",
        sampling_run_ref=sampling_run_ref,
        sample_ids=sample_ids,
        source_binding_refs=binding_refs,
        source_envelope_refs=envelope_refs,
        source_sample_ids=tuple(source_ids),
        source_samples=tuple(source_samples),
        joint_effect_samples=effect_values,
        joint_effect_spread=spread,
        candidate_ref=f"candidate-joint-effect:sha256:{fingerprint}",
        limitation_codes=limitation_codes,
    )


class HybridActionDecision(NamedTuple):
    """Measured per-agent planning signal and the resulting action choice.

    ``signal`` is ``None`` when the provider supplies no value. A non-finite
    numeric value is retained for diagnostics while ``signal_available`` is
    false and MPC remains unselected. The availability and selection flags are
    arrays so callers can retain them in JAX-compatible traces. This local
    planning signal is not a world-model uncertainty estimate, calibration
    result, or authorization for a policy.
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
    joint_candidate_provider: Callable[[Any, int], JointProgramEffectCandidate | None] | None = None

    def __post_init__(self) -> None:
        if self.mpc_signal_provider is not None and self.joint_candidate_provider is not None:
            raise ValueError("hybrid_planner_signal_providers_are_mutually_exclusive")

    def _resolve_signal(self, state: Any, agent_idx: int) -> float | jax.Array | None:
        """Resolve a local planner signal, preserving unknown candidates as absent."""
        if self.joint_candidate_provider is not None:
            candidate = self.joint_candidate_provider(state, agent_idx)
            return None if candidate is None else candidate.joint_effect_spread
        if self.mpc_signal_provider is not None:
            return self.mpc_signal_provider(state, agent_idx)
        return None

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
        raw_signal = self._resolve_signal(state, agent_idx)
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
