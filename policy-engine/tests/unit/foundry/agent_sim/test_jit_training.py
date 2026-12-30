import jax
import jax.numpy as jnp
import pytest

from polisyos.foundry.agent_sim.actor_critic import ActorCritic
from polisyos.foundry.agent_sim.jit_training import (
    JITTrainingConfig,
    create_jit_trainer,
    create_jit_trainer_with_metrics,
)
from polisyos.foundry.agent_sim.metrics import MetricDefinition, MetricType
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.agent_sim.temporal import build_temporal_observations
from polisyos.foundry.agent_sim.temporal_executor import create_temporal_executor


def _make_actor_and_state() -> tuple[ActorCritic, GlobalState]:
    state = GlobalState.empty(n_agents=4, simulation_horizon=8, max_agents=4, seed=0)
    observations = build_temporal_observations(
        state,
        horizon=8,
        include_expectations=True,
    )
    actor = ActorCritic(
        jax.random.PRNGKey(0),
        obs_dim=observations.shape[-1],
        action_dim=1,
    )
    return actor, state


def test_create_jit_trainer_returns_finite_loss_history() -> None:
    actor, state = _make_actor_and_state()

    def make_executor(ac: ActorCritic):
        return create_temporal_executor(ac, horizon=8)

    trainer = create_jit_trainer(
        actor,
        make_executor,
        state,
        JITTrainingConfig(
            n_episodes=2,
            steps_per_episode=2,
            ppo_epochs=1,
            horizon=8,
        ),
    )
    trained_actor, metrics = trainer(jax.random.PRNGKey(1))

    assert isinstance(trained_actor, ActorCritic)
    assert metrics["loss_history"].shape == (2,)
    assert bool(jnp.all(jnp.isfinite(metrics["loss_history"])))
    assert bool(jnp.isfinite(metrics["final_loss"]))
    assert bool(jnp.isfinite(metrics["best_loss"]))


def test_create_jit_trainer_with_metrics_collects_scalar_histories() -> None:
    actor, state = _make_actor_and_state()

    def make_executor(ac: ActorCritic):
        return create_temporal_executor(ac, horizon=8)

    trainer = create_jit_trainer_with_metrics(
        actor,
        make_executor,
        state,
        JITTrainingConfig(
            n_episodes=2,
            steps_per_episode=2,
            ppo_epochs=1,
            horizon=8,
            metrics_frequency=1,
        ),
    )
    _, metrics, collector = trainer(jax.random.PRNGKey(2))

    assert metrics["loss_history"].shape == (2,)
    assert int(collector.step_counter) == 2
    assert collector.get_scalar_history("policy_loss").shape[0] == 2
    assert collector.get_scalar_history("mean_reward").shape[0] == 2
    assert bool(jnp.all(jnp.isfinite(collector.get_scalar_history("policy_loss"))))


def test_create_jit_trainer_with_metrics_propagates_callback_failure() -> None:
    """A metric callback error inside compiled collection cannot produce a result."""
    actor, state = _make_actor_and_state()

    def make_executor(ac: ActorCritic):
        return create_temporal_executor(ac, horizon=8)

    def fail_in_compiled_metric(_value: jax.Array) -> None:
        raise RuntimeError("custom_training_metric_callback_failed")

    def failing_metric(_state: GlobalState) -> jax.Array:
        jax.debug.callback(fail_in_compiled_metric, jnp.asarray(1))
        return jnp.asarray(1.0)

    trainer = create_jit_trainer_with_metrics(
        actor,
        make_executor,
        state,
        JITTrainingConfig(
            n_episodes=1,
            steps_per_episode=1,
            ppo_epochs=1,
            horizon=8,
            track_active_wealth=True,
        ),
        custom_metrics=[
            MetricDefinition(
                name="failing_metric",
                metric_type=MetricType.SCALAR,
                compute_fn=failing_metric,
            )
        ],
    )

    with pytest.raises(Exception, match="custom_training_metric_callback_failed"):
        trainer(jax.random.PRNGKey(4))


@pytest.mark.parametrize("x64_enabled", [False, True], ids=["float32", "x64"])
@pytest.mark.parametrize("with_metrics", [False, True], ids=["without-metrics", "with-metrics"])
def test_active_wealth_terminal_branch_matches_actor_output_precision(
    with_metrics: bool, x64_enabled: bool
) -> None:
    """The masked trajectory branch follows the actor's actual output dtypes."""
    with jax.enable_x64(x64_enabled):
        actor, state = _make_actor_and_state()

        def make_executor(ac: ActorCritic):
            return create_temporal_executor(ac, horizon=8)

        factory = create_jit_trainer_with_metrics if with_metrics else create_jit_trainer
        trainer = factory(
            actor,
            make_executor,
            state,
            JITTrainingConfig(
                n_episodes=1,
                steps_per_episode=2,
                ppo_epochs=1,
                horizon=8,
                track_active_wealth=True,
            ),
        )
        result = trainer(jax.random.PRNGKey(3))
        metrics = result[1]

    assert metrics["loss_history"].shape == (1,)
    expected_dtype = jnp.float64 if x64_enabled else jnp.float32
    assert metrics["loss_history"].dtype == expected_dtype
    assert bool(jnp.all(jnp.isfinite(metrics["loss_history"])))
