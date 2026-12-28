from __future__ import annotations

from pathlib import Path

import jax
import jax.numpy as jnp
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.agent_sim.actor_critic import ActorCritic
from polisyos.foundry.agent_sim.analysis import BehaviorAnalyzer
from polisyos.foundry.agent_sim.distributions import DistributionConfig
from polisyos.foundry.agent_sim.executor import PureExecutor
from polisyos.foundry.agent_sim.graph_executor import GraphAwareExecutor
from polisyos.foundry.agent_sim.mechanism import Mechanism, MechanismSpec
from polisyos.foundry.agent_sim.mpc import (
    HybridPlanner,
    JointProgramEffectSelectionRef,
    MPCPlanner,
    ProgramEffectComposer,
    build_joint_program_effect_candidate,
    load_joint_program_effect_selection,
    persist_joint_program_effect_selection,
)
from polisyos.foundry.agent_sim.population import (
    LifecycleConfig,
    PopulationConfig,
    batch_create_agents,
)
from polisyos.foundry.agent_sim.population_executor import PopulationAwareExecutor
from polisyos.foundry.agent_sim.state import GlobalState
from polisyos.foundry.agent_sim.temporal import build_temporal_observations
from polisyos.foundry.contracts.fidelity import FidelityLevel
from polisyos.ir.analytics.uncertainty import (
    DistributionFamily,
    MethodOutputBindingIdentity,
    PosteriorSamplesCarrier,
    PropagationMethod,
    UncertaintyCompatibilityError,
    UncertaintyEnvelope,
    UncertaintyJoinHandoff,
    UncertaintyJoinSource,
    UncertaintySource,
    persist_uncertainty_envelope,
    prepare_uncertainty_join,
)
from polisyos.ir.artifacts import InputRef, put_json_artifact
from polisyos.ir.model_layer.canon import CanonSpec


class _NoOpMechanism(Mechanism):
    def __init__(self, name: str = "noop") -> None:
        self._spec = MechanismSpec(
            name=name,
            reads=frozenset(),
            writes=frozenset(),
            parameters={},
            stochastic=False,
        )

    @property
    def spec(self):
        return self._spec

    def apply(self, state, rng_key, fidelity):
        del rng_key, fidelity
        return state, {}


def _joint_candidate_inputs(
    tmp_path: Path,
    right_samples: tuple[float, float],
    *,
    sample_ids: tuple[str, ...] = ("draw-a", "draw-b"),
    missing_samples_for: int | None = None,
    source_rows: tuple[tuple[tuple[str, float], ...], ...] | None = None,
    source_order: tuple[int, ...] = (0, 1),
    source_input_slots: tuple[str, ...] = ("branch_0", "branch_1"),
):
    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path))
    sample_values = ((0.0, 4.0), right_samples)
    rows_by_branch = source_rows or tuple(
        tuple(zip(sample_ids, samples, strict=True)) for samples in sample_values
    )
    sources = []
    for index in source_order:
        rows = rows_by_branch[index]
        samples = tuple(value for _, value in rows)
        draw_ids = tuple(sample_id for sample_id, _ in rows)
        payload = None if index == missing_samples_for else PosteriorSamplesCarrier(samples=samples)
        envelope = UncertaintyEnvelope(
            point_estimate=2.0,
            confidence_interval=(0.0, 4.0),
            source=UncertaintySource.BOOTSTRAP,
            distribution_family=DistributionFamily.BOOTSTRAP,
            propagation_method=PropagationMethod.MONTE_CARLO,
            distribution_payload=payload,
            sample_size=len(samples),
        )
        envelope_ref = persist_uncertainty_envelope(store, envelope, return_selected_profile=True)
        sources.append(
            UncertaintyJoinSource(
                binding=MethodOutputBindingIdentity(
                    producer_node_id=f"branch-{index}",
                    producer_method_fqn=f"test.method.branch_{index}@1.0.0",
                    producer_method_version="1.0.0",
                    producer_abi_digest=f"branch-abi-{index}",
                    producer_output_slot_id="effect",
                    consumer_node_id="joint-consumer",
                    consumer_method_fqn="test.method.joint_effect@1.0.0",
                    consumer_method_version="1.0.0",
                    consumer_abi_digest="joint-effect-abi",
                    consumer_input_slot_id=source_input_slots[index],
                ),
                envelope_ref=envelope_ref,
                envelope_schema_version=envelope.schema_version,
                sample_size=len(samples),
                sample_ids=draw_ids,
                sampling_run_ref="sha256:" + "c" * 64,
            )
        )
    handoff = prepare_uncertainty_join(tuple(sources))
    composer = ProgramEffectComposer(
        consumer_node_id="joint-consumer",
        consumer_method_fqn="test.method.joint_effect@1.0.0",
        consumer_method_version="1.0.0",
        consumer_abi_digest="joint-effect-abi",
        input_slot_ids=("branch_0", "branch_1"),
        compose=lambda branch_values: sum(branch_values),
    )
    return store, handoff, composer


def _legacy_joint_effect_selection_payload(handoff, candidate, composer, threshold: float) -> dict:
    """Build a schema 1.0 fixture using the original v2 fingerprint formula."""
    import json
    from hashlib import sha256

    fingerprint_payload = {
        "schema": "joint_program_effect_candidate.v2",
        "source_declarations": [source.model_dump(mode="json") for source in handoff.sources],
        "sampling_run_ref": candidate.sampling_run_ref,
        "sample_ids": list(candidate.sample_ids),
        "source_binding_refs": [source.binding.binding_ref for source in handoff.sources],
        "source_envelope_refs": [
            source.envelope_ref.artifact_id.root for source in handoff.sources
        ],
        "source_sample_ids": [list(ids) for ids in candidate.source_sample_ids],
        "source_samples": [list(values) for values in candidate.source_samples],
        "composer_identity": [
            composer.consumer_node_id,
            composer.consumer_method_fqn,
            composer.consumer_method_version,
            composer.consumer_abi_digest,
        ],
        "joint_effect_samples": list(candidate.joint_effect_samples),
        "limitation_codes": list(candidate.limitation_codes),
    }
    candidate_digest = sha256(
        json.dumps(
            fingerprint_payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": "1.0",
        "candidate_ref": f"candidate-joint-effect:sha256:{candidate_digest}",
        "sampling_run_ref": candidate.sampling_run_ref,
        "sample_ids": candidate.sample_ids,
        "sources": tuple(source.model_dump(mode="python") for source in handoff.sources),
        "source_sample_ids": candidate.source_sample_ids,
        "source_samples": candidate.source_samples,
        "composer_identity": (
            composer.consumer_node_id,
            composer.consumer_method_fqn,
            composer.consumer_method_version,
            composer.consumer_abi_digest,
        ),
        "joint_effect_samples": candidate.joint_effect_samples,
        "joint_effect_spread": candidate.joint_effect_spread,
        "limitation_codes": candidate.limitation_codes,
        "selection_rule": "joint_effect_spread_greater_than_threshold.v1",
        "threshold": threshold,
        "criterion_passed": candidate.joint_effect_spread > threshold,
    }


def _persist_legacy_joint_effect_selection(
    store, sources, payload
) -> JointProgramEffectSelectionRef:
    inputs = tuple(
        InputRef(
            artifact_id=source.envelope_ref.artifact_id,
            role=f"branch_{index}",
            manifest_profile_sha256=source.envelope_ref.manifest_profile_sha256,
        )
        for index, source in enumerate(sources)
    )
    selected = put_json_artifact(
        store,
        payload,
        kind="agent_sim.joint_program_effect_selection",
        schema_name="agent_sim.joint_program_effect_selection",
        schema_version="1.0",
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return JointProgramEffectSelectionRef.from_selected_write(selected)


def test_joint_uncertainty_candidate_pairs_source_samples_and_preserves_marginals(
    tmp_path: Path,
) -> None:
    aligned_dir = tmp_path / "aligned"
    opposed_dir = tmp_path / "opposed"
    aligned_dir.mkdir()
    opposed_dir.mkdir()
    aligned_store, aligned_handoff, composer = _joint_candidate_inputs(aligned_dir, (0.0, 4.0))
    opposed_store, opposed_handoff, opposed_composer = _joint_candidate_inputs(
        opposed_dir, (4.0, 0.0)
    )

    aligned = build_joint_program_effect_candidate(aligned_handoff, aligned_store, composer)
    opposed = build_joint_program_effect_candidate(opposed_handoff, opposed_store, opposed_composer)

    assert aligned.status == opposed.status == "limited_candidate"
    assert aligned.source_samples == ((0.0, 4.0), (0.0, 4.0))
    assert opposed.source_samples == ((0.0, 4.0), (4.0, 0.0))
    assert tuple(sorted(aligned.source_samples[1])) == tuple(sorted(opposed.source_samples[1]))
    assert aligned.joint_effect_samples == (0.0, 8.0)
    assert opposed.joint_effect_samples == (4.0, 4.0)
    assert aligned.joint_effect_spread == 8.0
    assert opposed.joint_effect_spread == 0.0
    assert aligned.candidate_ref != opposed.candidate_ref
    assert "sampling_seed_provenance_missing" in aligned.limitation_codes
    assert "joint_uncertainty_record_missing" in aligned.limitation_codes


def test_joint_uncertainty_candidate_rejects_partial_shared_sample_set(tmp_path: Path) -> None:
    rows = (
        (("draw-a", 0.0), ("draw-b", 4.0), ("draw-c", 8.0)),
        (("draw-a", 0.0), ("draw-b", 4.0), ("draw-d", 8.0)),
    )
    store, handoff, composer = _joint_candidate_inputs(
        tmp_path,
        (0.0, 4.0),
        source_rows=rows,
    )
    # The handoff type allows an explicitly shared subset; this consumer must
    # reject it because the source rows do not form the same complete ID set.
    partial_handoff = UncertaintyJoinHandoff(
        status=handoff.status,
        representation=handoff.representation,
        sources=handoff.sources,
        joint_record_ref=handoff.joint_record_ref,
        shared_sample_ids=("draw-a", "draw-b"),
        shared_shock_ids=handoff.shared_shock_ids,
        limitation_codes=handoff.limitation_codes,
    )

    with pytest.raises(
        UncertaintyCompatibilityError,
        match="joint_effect_candidate_requires_exact_shared_sample_manifest",
    ):
        build_joint_program_effect_candidate(partial_handoff, store, composer)
    with pytest.raises(
        UncertaintyCompatibilityError,
        match="joint_effect_candidate_requires_exact_shared_sample_manifest",
    ):
        persist_joint_program_effect_selection(store, partial_handoff, composer, threshold=0.0)


def test_joint_uncertainty_candidate_rejects_duplicate_or_substituted_input_ports(
    tmp_path: Path,
) -> None:
    duplicate_dir = tmp_path / "duplicate"
    duplicate_dir.mkdir()
    duplicate_store, duplicate_handoff, duplicate_composer = _joint_candidate_inputs(
        duplicate_dir,
        (0.0, 4.0),
        source_input_slots=("branch_0", "branch_0"),
    )
    with pytest.raises(
        UncertaintyCompatibilityError,
        match="joint_effect_candidate_requires_unique_consumer_input_slots",
    ):
        build_joint_program_effect_candidate(duplicate_handoff, duplicate_store, duplicate_composer)

    substituted_dir = tmp_path / "substituted"
    substituted_dir.mkdir()
    substituted_store, substituted_handoff, substituted_composer = _joint_candidate_inputs(
        substituted_dir,
        (0.0, 4.0),
        source_input_slots=("branch_0", "branch_x"),
    )
    with pytest.raises(
        UncertaintyCompatibilityError,
        match="joint_effect_candidate_consumer_input_slot_binding_mismatch",
    ):
        build_joint_program_effect_candidate(
            substituted_handoff, substituted_store, substituted_composer
        )


def test_joint_uncertainty_candidate_rejects_source_shocks_without_handoff_shocks(
    tmp_path: Path,
) -> None:
    store, handoff, composer = _joint_candidate_inputs(tmp_path, (0.0, 4.0))
    shock_sources = tuple(
        source.model_copy(update={"shared_shock_ids": ("shock-a",)}) for source in handoff.sources
    )
    incomplete_handoff = UncertaintyJoinHandoff(
        status=handoff.status,
        representation=handoff.representation,
        sources=shock_sources,
        joint_record_ref=handoff.joint_record_ref,
        shared_sample_ids=handoff.shared_sample_ids,
        shared_shock_ids=(),
        limitation_codes=handoff.limitation_codes,
    )

    with pytest.raises(
        UncertaintyCompatibilityError,
        match="joint_effect_candidate_requires_shared_shock_decomposition",
    ):
        build_joint_program_effect_candidate(incomplete_handoff, store, composer)


def test_joint_uncertainty_candidate_aligns_permuted_rows_and_ports_through_persistence(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    rows = (
        (("draw-a", 0.0), ("draw-b", 4.0)),
        (("draw-b", 8.0), ("draw-a", 2.0)),
    )
    store, handoff, composer = _joint_candidate_inputs(
        tmp_path,
        (2.0, 8.0),
        source_rows=rows,
        source_order=(1, 0),
    )
    reversed_id_handoff = UncertaintyJoinHandoff(
        status=handoff.status,
        representation=handoff.representation,
        sources=handoff.sources,
        joint_record_ref=handoff.joint_record_ref,
        shared_sample_ids=tuple(reversed(handoff.shared_sample_ids)),
        shared_shock_ids=handoff.shared_shock_ids,
        limitation_codes=handoff.limitation_codes,
    )
    ordered_composer = replace(composer, compose=lambda values: 2 * values[0] - values[1])

    candidate = build_joint_program_effect_candidate(reversed_id_handoff, store, ordered_composer)
    selection_ref = persist_joint_program_effect_selection(
        store, reversed_id_handoff, ordered_composer, threshold=1.0
    )
    reader = ensure_ir_artifact_store(FileSystemCAS.open_existing_read_only(tmp_path))
    record = load_joint_program_effect_selection(reader, selection_ref, composer=ordered_composer)

    assert tuple(source.binding.consumer_input_slot_id for source in handoff.sources) == (
        "branch_1",
        "branch_0",
    )
    assert reversed_id_handoff.shared_sample_ids == ("draw-b", "draw-a")
    assert candidate.composer_input_slot_ids == ("branch_0", "branch_1")
    # Keep each raw column in its recorded row order. Align only for composition.
    assert candidate.source_sample_ids == (("draw-a", "draw-b"), ("draw-b", "draw-a"))
    assert candidate.source_samples == ((0.0, 4.0), (8.0, 2.0))
    assert candidate.sample_ids == ("draw-a", "draw-b")
    assert record.source_samples == candidate.source_samples
    assert record.source_sample_ids == candidate.source_sample_ids
    assert candidate.joint_effect_samples == (-2.0, 0.0)
    assert candidate.joint_effect_spread == 2.0
    assert tuple(source.binding.consumer_input_slot_id for source in record.sources) == (
        "branch_0",
        "branch_1",
    )
    assert record.joint_effect_samples == candidate.joint_effect_samples
    assert record.joint_effect_spread == candidate.joint_effect_spread


def test_joint_uncertainty_record_reader_rejects_partial_ids(tmp_path: Path) -> None:
    rows = (
        (("draw-a", 0.0), ("draw-b", 4.0), ("draw-c", 8.0)),
        (("draw-a", 1.0), ("draw-b", 3.0), ("draw-c", 5.0)),
    )
    store, handoff, composer = _joint_candidate_inputs(
        tmp_path,
        (1.0, 3.0),
        source_rows=rows,
    )
    selection_ref = persist_joint_program_effect_selection(store, handoff, composer, threshold=0.0)
    record = load_joint_program_effect_selection(store, selection_ref, composer=composer)
    tampered = record.model_dump(mode="python")
    tampered["sample_ids"] = ("draw-a", "draw-b")
    inputs = tuple(
        InputRef(
            artifact_id=source.envelope_ref.artifact_id,
            role=f"consumer_input:{source.binding.consumer_input_slot_id}",
            manifest_profile_sha256=source.envelope_ref.manifest_profile_sha256,
        )
        for source in record.sources
    )
    payload_ref = put_json_artifact(
        store,
        tampered,
        kind=selection_ref.kind,
        schema_name=selection_ref.kind,
        schema_version=record.schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    tampered_ref = JointProgramEffectSelectionRef.from_selected_write(payload_ref)

    with pytest.raises(ValueError, match="joint_program_effect_selection_sample_manifest_mismatch"):
        load_joint_program_effect_selection(store, tampered_ref, composer=composer)


def test_joint_uncertainty_reader_accepts_legacy_v1_with_matching_port_order(
    tmp_path: Path,
) -> None:
    store, handoff, composer = _joint_candidate_inputs(tmp_path, (0.0, 4.0))
    candidate = build_joint_program_effect_candidate(handoff, store, composer)
    legacy_payload = _legacy_joint_effect_selection_payload(
        handoff, candidate, composer, threshold=1.0
    )
    legacy_ref = _persist_legacy_joint_effect_selection(store, handoff.sources, legacy_payload)

    record = load_joint_program_effect_selection(store, legacy_ref, composer=composer)

    assert record.schema_version == "1.0"
    assert record.composer_input_slot_ids is None
    assert record.joint_effect_samples == candidate.joint_effect_samples

    explicit_null = {**legacy_payload, "composer_input_slot_ids": None}
    null_ref = _persist_legacy_joint_effect_selection(store, handoff.sources, explicit_null)
    with pytest.raises(
        ValueError,
        match="joint_program_effect_selection_v1_input_slots_must_be_omitted",
    ):
        load_joint_program_effect_selection(store, null_ref, composer=composer)


def test_joint_uncertainty_reader_rejects_legacy_v1_with_mismatched_port_order(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    store, handoff, composer = _joint_candidate_inputs(
        tmp_path,
        (0.0, 4.0),
        source_order=(1, 0),
    )
    old_composer = replace(composer, input_slot_ids=("branch_1", "branch_0"))
    candidate = build_joint_program_effect_candidate(handoff, store, old_composer)
    legacy_payload = _legacy_joint_effect_selection_payload(
        handoff, candidate, old_composer, threshold=1.0
    )
    legacy_ref = _persist_legacy_joint_effect_selection(store, handoff.sources, legacy_payload)

    with pytest.raises(
        UncertaintyCompatibilityError,
        match="joint_program_effect_selection_legacy_input_slot_order_mismatch",
    ):
        load_joint_program_effect_selection(store, legacy_ref, composer=composer)


def test_joint_uncertainty_candidate_refuses_overflow_from_finite_samples(tmp_path: Path) -> None:
    from dataclasses import replace

    store, handoff, composer = _joint_candidate_inputs(tmp_path, (0.0, 4.0))
    extreme = replace(composer, compose=lambda values: -1e308 if values[0] == 0 else 1e308)
    with pytest.raises(UncertaintyCompatibilityError, match="joint_effect_spread_not_finite"):
        build_joint_program_effect_candidate(handoff, store, extreme)


def test_joint_uncertainty_candidate_refuses_missing_source_samples(tmp_path: Path) -> None:
    store, handoff, composer = _joint_candidate_inputs(tmp_path, (0.0, 4.0), missing_samples_for=1)

    with pytest.raises(
        UncertaintyCompatibilityError,
        match="joint_effect_candidate_requires_posterior_samples",
    ):
        build_joint_program_effect_candidate(handoff, store, composer)


def test_hybrid_planner_consumes_joint_candidate_as_local_signal(
    simple_state,
    tmp_path: Path,
) -> None:
    aligned_dir = tmp_path / "aligned"
    opposed_dir = tmp_path / "opposed"
    aligned_dir.mkdir()
    opposed_dir.mkdir()
    aligned_store, aligned_handoff, composer = _joint_candidate_inputs(aligned_dir, (0.0, 4.0))
    opposed_store, opposed_handoff, opposed_composer = _joint_candidate_inputs(
        opposed_dir, (4.0, 0.0)
    )
    candidate = build_joint_program_effect_candidate(aligned_handoff, aligned_store, composer)
    control_candidate = build_joint_program_effect_candidate(
        opposed_handoff,
        opposed_store,
        opposed_composer,
    )
    obs_dim = build_temporal_observations(simple_state, horizon=2).shape[-1]
    actor_critic = ActorCritic(
        obs_dim=obs_dim,
        action_dim=1,
        hidden_dims=[8],
        key=jax.random.PRNGKey(10),
    )
    mpc_planner = MPCPlanner(
        simulator=PureExecutor([_NoOpMechanism()]),
        horizon=2,
        n_samples=2,
    )
    planner = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=mpc_planner,
        mpc_threshold=1.0,
        joint_candidate_provider=lambda _state, _agent_idx: candidate,
    )
    control_planner = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=mpc_planner,
        mpc_threshold=1.0,
        joint_candidate_provider=lambda _state, _agent_idx: control_candidate,
    )
    decision = planner.get_action_decision(simple_state, 0, jax.random.PRNGKey(11))
    control_decision = control_planner.get_action_decision(simple_state, 0, jax.random.PRNGKey(11))

    assert candidate.status == "limited_candidate"
    assert control_candidate.status == "limited_candidate"
    assert "joint_uncertainty_record_missing" in candidate.limitation_codes
    assert candidate.source_samples[0] == control_candidate.source_samples[0]
    assert tuple(sorted(candidate.source_samples[1])) == tuple(
        sorted(control_candidate.source_samples[1])
    )
    assert sum(candidate.joint_effect_samples) / len(candidate.joint_effect_samples) == sum(
        control_candidate.joint_effect_samples
    ) / len(control_candidate.joint_effect_samples)
    assert sum(candidate.joint_effect_samples) / len(candidate.joint_effect_samples) == 4.0
    assert candidate.joint_effect_spread == 8.0
    assert control_candidate.joint_effect_spread == 0.0
    assert decision.signal is not None
    assert float(decision.signal) == candidate.joint_effect_spread == 8.0
    assert bool(decision.signal_available)
    assert bool(decision.mpc_selected)
    assert control_decision.signal is not None
    assert float(control_decision.signal) == control_candidate.joint_effect_spread == 0.0
    assert bool(control_decision.signal_available)
    assert not bool(control_decision.mpc_selected)
    assert not bool(jnp.allclose(decision.action, control_decision.action))


def test_hybrid_planner_keeps_unknown_joint_candidate_unavailable(simple_state) -> None:
    obs_dim = build_temporal_observations(simple_state, horizon=2).shape[-1]
    actor_critic = ActorCritic(
        obs_dim=obs_dim,
        action_dim=1,
        hidden_dims=[8],
        key=jax.random.PRNGKey(12),
    )
    planner = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=MPCPlanner(simulator=PureExecutor([_NoOpMechanism()]), horizon=2, n_samples=2),
        mpc_threshold=-1.0,
        joint_candidate_provider=lambda _state, _agent_idx: None,
    )
    expected_action, _ = actor_critic(
        build_temporal_observations(simple_state, horizon=2)[:1],
        deterministic=True,
    )

    decision = planner.get_action_decision(simple_state, 0, jax.random.PRNGKey(13))

    assert decision.signal is None
    assert not bool(decision.signal_available)
    assert not bool(decision.mpc_selected)
    assert jnp.array_equal(decision.action, expected_action.squeeze(0))


def test_hybrid_planner_reopens_branch_bound_selection_and_uses_its_threshold(
    simple_state,
    tmp_path: Path,
) -> None:
    aligned_dir = tmp_path / "aligned-record"
    opposed_dir = tmp_path / "opposed-record"
    aligned_dir.mkdir()
    opposed_dir.mkdir()
    aligned_store, aligned_handoff, composer = _joint_candidate_inputs(aligned_dir, (0.0, 4.0))
    opposed_store, opposed_handoff, opposed_composer = _joint_candidate_inputs(
        opposed_dir, (4.0, 0.0)
    )
    threshold = 1.0
    aligned_ref = persist_joint_program_effect_selection(
        aligned_store, aligned_handoff, composer, threshold=threshold
    )
    opposed_ref = persist_joint_program_effect_selection(
        opposed_store, opposed_handoff, opposed_composer, threshold=threshold
    )
    aligned_reader = ensure_ir_artifact_store(FileSystemCAS.open_existing_read_only(aligned_dir))
    opposed_reader = ensure_ir_artifact_store(FileSystemCAS.open_existing_read_only(opposed_dir))
    aligned_record = load_joint_program_effect_selection(
        aligned_reader, aligned_ref, composer=composer
    )
    opposed_record = load_joint_program_effect_selection(
        opposed_reader, opposed_ref, composer=opposed_composer
    )

    assert (
        aligned_record.sources[0].binding.binding_ref
        == aligned_handoff.sources[0].binding.binding_ref
    )
    assert aligned_record.sources[0].envelope_ref == aligned_handoff.sources[0].envelope_ref
    assert aligned_record.sampling_run_ref == aligned_handoff.sources[0].sampling_run_ref
    assert aligned_record.threshold == opposed_record.threshold == threshold
    assert aligned_record.joint_effect_spread == 8.0
    assert opposed_record.joint_effect_spread == 0.0
    assert aligned_record.criterion_passed
    assert not opposed_record.criterion_passed

    obs_dim = build_temporal_observations(simple_state, horizon=2).shape[-1]
    actor_critic = ActorCritic(
        obs_dim=obs_dim,
        action_dim=1,
        hidden_dims=[8],
        key=jax.random.PRNGKey(20),
    )
    mpc_planner = MPCPlanner(
        simulator=PureExecutor([_NoOpMechanism()]),
        horizon=2,
        n_samples=2,
    )
    selected = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=mpc_planner,
        mpc_threshold=threshold,
        joint_selection_record_provider=lambda _state, _agent_idx: aligned_record,
    ).get_action_decision(simple_state, 0, jax.random.PRNGKey(21))
    control = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=mpc_planner,
        mpc_threshold=threshold,
        joint_selection_record_provider=lambda _state, _agent_idx: opposed_record,
    ).get_action_decision(simple_state, 0, jax.random.PRNGKey(21))

    assert float(selected.signal) == aligned_record.joint_effect_spread
    assert bool(selected.mpc_selected) is aligned_record.criterion_passed
    assert bool(control.mpc_selected) is opposed_record.criterion_passed
    assert not jnp.allclose(selected.action, control.action)

    with pytest.raises(ValueError, match="threshold_does_not_match_selection_record"):
        HybridPlanner(
            actor_critic=actor_critic,
            mpc_planner=mpc_planner,
            mpc_threshold=9.0,
            joint_selection_record_provider=lambda _state, _agent_idx: aligned_record,
        ).get_action_decision(simple_state, 0, jax.random.PRNGKey(21))

    from dataclasses import replace
    from math import nextafter

    near_threshold = nextafter(8.0, 0.0)
    near_ref = persist_joint_program_effect_selection(
        aligned_store, aligned_handoff, composer, threshold=near_threshold
    )
    near_record = load_joint_program_effect_selection(aligned_reader, near_ref, composer=composer)
    assert near_record.criterion_passed
    assert float(jnp.float32(near_threshold)) == 8.0
    near_decision = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=mpc_planner,
        mpc_threshold=near_threshold,
        joint_selection_record_provider=lambda _state, _agent_idx: near_record,
    ).get_action_decision(simple_state, 0, jax.random.PRNGKey(21))
    assert bool(near_decision.mpc_selected) is near_record.criterion_passed

    # The immediate handoff and a reopened selection must make the same
    # strict comparison before either value is rounded for the device.
    direct = build_joint_program_effect_candidate(aligned_handoff, aligned_store, composer)
    for threshold, expected in ((near_threshold, True), (8.0, False)):
        immediate = HybridPlanner(
            actor_critic=actor_critic,
            mpc_planner=mpc_planner,
            mpc_threshold=threshold,
            joint_candidate_provider=lambda _state, _agent_idx: direct,
        ).get_action_decision(simple_state, 0, jax.random.PRNGKey(21))
        assert bool(immediate.mpc_selected) is expected
        if expected:
            assert jnp.array_equal(immediate.action, near_decision.action)

    for invalid in (True, float("nan"), 10**400):
        with pytest.raises(UncertaintyCompatibilityError, match="selection_threshold_invalid"):
            HybridPlanner(
                actor_critic=actor_critic,
                mpc_planner=mpc_planner,
                mpc_threshold=invalid,
                joint_candidate_provider=lambda _state, _agent_idx: direct,
            )
        with pytest.raises(UncertaintyCompatibilityError, match="selection_threshold_invalid"):
            persist_joint_program_effect_selection(
                aligned_store, aligned_handoff, composer, threshold=invalid
            )

    for altered in (
        replace(direct, sample_ids=(direct.sample_ids[0], direct.sample_ids[0])),
        replace(direct, joint_effect_spread=0.0),
        replace(direct, joint_effect_samples=direct.joint_effect_samples[:-1]),
        replace(direct, joint_effect_samples=(0.0, float("nan"))),
    ):
        with pytest.raises(ValueError, match="joint_program_effect_selection_"):
            HybridPlanner(
                actor_critic=actor_critic,
                mpc_planner=mpc_planner,
                mpc_threshold=near_threshold,
                joint_candidate_provider=lambda _state, _agent_idx, item=altered: item,
            ).get_action_decision(simple_state, 0, jax.random.PRNGKey(21))

    for spread, threshold in ((1e40, 1e39), (1e-50, 5e-51)):
        extreme_composer = replace(
            composer,
            compose=lambda values, result=spread: result if values[1] == 4.0 else 0.0,
        )
        extreme_candidate = build_joint_program_effect_candidate(
            aligned_handoff, aligned_store, extreme_composer
        )
        with pytest.raises(ValueError, match="signal_outside_float32_range"):
            HybridPlanner(
                actor_critic=actor_critic,
                mpc_planner=mpc_planner,
                mpc_threshold=threshold,
                joint_candidate_provider=lambda _state, _agent_idx, item=extreme_candidate: item,
            ).get_action_decision(simple_state, 0, jax.random.PRNGKey(21))
        extreme_ref = persist_joint_program_effect_selection(
            aligned_store, aligned_handoff, extreme_composer, threshold=threshold
        )
        extreme_record = load_joint_program_effect_selection(
            aligned_reader, extreme_ref, composer=extreme_composer
        )
        assert extreme_record.criterion_passed
        with pytest.raises(ValueError, match="signal_outside_float32_range"):
            HybridPlanner(
                actor_critic=actor_critic,
                mpc_planner=mpc_planner,
                mpc_threshold=threshold,
                joint_selection_record_provider=lambda _state,
                _agent_idx,
                record=extreme_record: record,
            ).get_action_decision(simple_state, 0, jax.random.PRNGKey(21))

    with pytest.raises(UncertaintyCompatibilityError, match="composition_mismatch"):
        load_joint_program_effect_selection(
            aligned_reader,
            aligned_ref,
            composer=replace(composer, compose=lambda values: max(values)),
        )
    # Same payload, different selected sidecar without the branch inputs.
    detached = put_json_artifact(
        aligned_store,
        aligned_record.model_dump(mode="python"),
        kind=aligned_ref.kind,
        schema_name=aligned_ref.kind,
        schema_version=aligned_record.schema_version,
        inputs=(),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    detached_ref = type(aligned_ref).from_selected_write(detached)
    assert detached_ref.artifact_id == aligned_ref.artifact_id
    assert detached_ref.manifest_profile_sha256 != aligned_ref.manifest_profile_sha256
    with pytest.raises(UncertaintyCompatibilityError, match="lineage_mismatch"):
        load_joint_program_effect_selection(aligned_reader, detached_ref, composer=composer)

    tampered = aligned_record.model_dump(mode="python")
    tampered["source_samples"] = ((1.0, 4.0), (0.0, 4.0))
    with pytest.raises(ValueError, match="candidate_binding_mismatch"):
        type(aligned_record).model_validate(tampered, strict=True)


def test_graph_aware_executor_run_is_jit_safe(simple_state) -> None:
    executor = GraphAwareExecutor(
        [_NoOpMechanism()],
        distribution_config=DistributionConfig(update_frequency=1),
        graph_update_frequency=1,
    )

    final_state, metrics = executor.run(simple_state, 1, FidelityLevel.SURROGATE_FLUID)

    assert int(final_state.time_step) == int(simple_state.time_step) + 1
    assert "graph_density" in metrics


@pytest.mark.parametrize("x64", [False, True])
def test_population_aware_executor_run_is_jit_safe(simple_state, x64: bool) -> None:
    executor = PopulationAwareExecutor(
        [_NoOpMechanism()],
        lifecycle_config=LifecycleConfig(),
        distribution_config=DistributionConfig(update_frequency=1),
        lifecycle_frequency=1,
        graph_update_frequency=0,
    )

    with jax.enable_x64(x64):
        final_state, metrics = executor.run(simple_state, 2, FidelityLevel.SURROGATE_FLUID)

    assert int(final_state.time_step) == int(simple_state.time_step) + 2
    assert final_state.next_agent_id.dtype == simple_state.next_agent_id.dtype
    for field in ("free_top", "n_active", "total_births"):
        assert (
            getattr(final_state.population_manager, field).dtype
            == getattr(simple_state.population_manager, field).dtype
        )
    assert "population/n_active" in metrics


def test_mpc_planner_preserves_eager_wrapper_and_supports_jit(simple_state) -> None:
    planner = MPCPlanner(simulator=PureExecutor([_NoOpMechanism()]), horizon=2, n_samples=2)
    candidates = jnp.zeros((3, 1), dtype=jnp.float32)

    eager_idx = planner.plan(simple_state, 0, candidates, jax.random.PRNGKey(0))
    compiled_idx = jax.jit(lambda state, actions, key: planner.plan(state, 0, actions, key))(
        simple_state,
        candidates,
        jax.random.PRNGKey(1),
    )

    assert isinstance(eager_idx, int)
    assert compiled_idx.shape == ()
    assert int(compiled_idx) in {0, 1, 2}


def test_hybrid_planner_uses_tracer_safe_mpc_path(simple_state) -> None:
    obs_dim = build_temporal_observations(simple_state, horizon=2).shape[-1]
    actor_critic = ActorCritic(
        obs_dim=obs_dim, action_dim=1, hidden_dims=[8], key=jax.random.PRNGKey(42)
    )
    planner = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=MPCPlanner(simulator=PureExecutor([_NoOpMechanism()]), horizon=2, n_samples=2),
        mpc_threshold=-1.0,
        mpc_signal_provider=lambda _state, _agent_idx: jnp.asarray(0.0, dtype=jnp.float32),
    )

    action = jax.jit(lambda state, key: planner.get_action(state, 0, key))(
        simple_state,
        jax.random.PRNGKey(7),
    )

    assert action.shape == (1,)


def test_hybrid_planner_preserves_unknown_signal_and_uses_base_action(simple_state) -> None:
    obs_dim = build_temporal_observations(simple_state, horizon=2).shape[-1]
    actor_critic = ActorCritic(
        obs_dim=obs_dim, action_dim=1, hidden_dims=[8], key=jax.random.PRNGKey(42)
    )
    planner = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=MPCPlanner(simulator=PureExecutor([_NoOpMechanism()]), horizon=2, n_samples=2),
        mpc_threshold=-1.0,
        mpc_signal_provider=lambda _state, _agent_idx: None,
    )
    obs = build_temporal_observations(simple_state, horizon=2)
    expected_action, _ = actor_critic(obs[:1], deterministic=True)

    decision = planner.get_action_decision(simple_state, 0, jax.random.PRNGKey(8))

    assert decision.signal is None
    assert not bool(decision.signal_available)
    assert not bool(decision.mpc_selected)
    assert jnp.array_equal(decision.action, expected_action.squeeze(0))


@pytest.mark.parametrize("invalid_signal", (float("nan"), float("inf"), float("-inf")))
def test_hybrid_planner_keeps_nonfinite_signal_unavailable_and_uses_base_action(
    simple_state,
    invalid_signal: float,
) -> None:
    obs_dim = build_temporal_observations(simple_state, horizon=2).shape[-1]
    actor_critic = ActorCritic(
        obs_dim=obs_dim,
        action_dim=1,
        hidden_dims=[8],
        key=jax.random.PRNGKey(14),
    )
    planner = HybridPlanner(
        actor_critic=actor_critic,
        mpc_planner=MPCPlanner(simulator=PureExecutor([_NoOpMechanism()]), horizon=2, n_samples=2),
        mpc_threshold=-1.0,
        mpc_signal_provider=lambda _state, _agent_idx: invalid_signal,
    )
    expected_action, _ = actor_critic(
        build_temporal_observations(simple_state, horizon=2)[:1],
        deterministic=True,
    )

    decision = planner.get_action_decision(simple_state, 0, jax.random.PRNGKey(15))

    assert decision.signal is not None
    assert not bool(jnp.isfinite(decision.signal))
    assert not bool(decision.signal_available)
    assert not bool(decision.mpc_selected)
    assert jnp.array_equal(decision.action, expected_action.squeeze(0))


def test_batch_create_agents_vectorized_path_is_jit_safe() -> None:
    state = GlobalState.empty(n_agents=4, max_agents=8, seed=0)
    parent_indices = jnp.full((3,), -1, dtype=jnp.int32)

    created = jax.jit(
        lambda current_state, key: batch_create_agents(
            current_state,
            n_new=3,
            parent_indices=parent_indices,
            rng_key=key,
            config=PopulationConfig(),
            n_requested=jnp.array(3, dtype=jnp.int32),
        )
    )(state, jax.random.PRNGKey(9))

    assert int(jnp.sum(created.agents.active)) == 7
    assert int(created.population_manager.n_active) == 7


def test_mobility_matrix_vectorized_path_is_jit_safe() -> None:
    initial = GlobalState.empty(n_agents=8, seed=0)
    final = initial.replace(
        agents=initial.agents.replace(
            wealth=initial.agents.wealth + jnp.linspace(0.0, 1.0, 8, dtype=jnp.float32)
        )
    )

    matrix = jax.jit(
        lambda before, after: BehaviorAnalyzer.compute_mobility_matrix(
            before,
            after,
            n_quantiles=4,
        )
    )(initial, final)

    assert matrix.shape == (4, 4)
    assert bool(jnp.all(jnp.isfinite(matrix)))
