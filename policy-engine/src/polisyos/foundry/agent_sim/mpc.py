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
from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.foundry.agent_sim.actor_critic import ActorCritic
from polisyos.foundry.agent_sim.executor import PureExecutor
from polisyos.foundry.agent_sim.rewards import compute_agent_reward
from polisyos.foundry.agent_sim.temporal import build_temporal_observations
from polisyos.ir import (
    ArtifactRefModel,
    CanonSpec,
    PosteriorSamplesCarrier,
    load_uncertainty_envelope,
)
from polisyos.ir.analytics import (
    UncertaintyCompatibilityError,
    UncertaintyJoinHandoff,
    UncertaintyJoinSource,
    prepare_uncertainty_join,
)
from polisyos.ir.artifacts import ArtifactStore, InputRef, get_json_artifact, put_json_artifact

_FLOAT32_MAX_FINITE = math.ldexp(2.0 - math.ldexp(1.0, -23), 127)
_FLOAT32_HALF_MIN_SUBNORMAL = math.ldexp(1.0, -150)


@dataclass(frozen=True)
class ProgramEffectComposer:
    """Declared join-method identity, input-port order, and sample composition."""

    consumer_node_id: str
    consumer_method_fqn: str
    consumer_method_version: str
    consumer_abi_digest: str
    input_slot_ids: tuple[str, ...]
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
        if len(self.input_slot_ids) < 2 or any(not item for item in self.input_slot_ids):
            raise ValueError("program_effect_composer_input_slots_must_be_complete")
        if len(set(self.input_slot_ids)) != len(self.input_slot_ids):
            raise ValueError("program_effect_composer_input_slots_must_be_unique")
        if not callable(self.compose):
            raise TypeError("program_effect_composer_must_be_callable")


def _sources_in_composer_input_order(
    sources: tuple[UncertaintyJoinSource, ...], input_slot_ids: tuple[str, ...]
) -> tuple[UncertaintyJoinSource, ...]:
    """Bind sources to declared consumer ports without relying on tuple order."""
    source_slots = tuple(source.binding.consumer_input_slot_id for source in sources)
    if len(source_slots) != len(set(source_slots)):
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_unique_consumer_input_slots"
        )
    if len(source_slots) != len(input_slot_ids) or set(source_slots) != set(input_slot_ids):
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_consumer_input_slot_binding_mismatch"
        )
    sources_by_slot = {source.binding.consumer_input_slot_id: source for source in sources}
    return tuple(sources_by_slot[slot_id] for slot_id in input_slot_ids)


def _joint_program_effect_fingerprint(
    *,
    sampling_run_ref: str,
    sample_ids: tuple[str, ...],
    sources: tuple[UncertaintyJoinSource, ...],
    source_sample_ids: tuple[tuple[str, ...], ...],
    source_samples: tuple[tuple[float, ...], ...],
    composer_identity: tuple[str, str, str, str],
    composer_input_slot_ids: tuple[str, ...] | None,
    joint_effect_samples: tuple[float, ...],
    limitation_codes: tuple[str, ...],
) -> str:
    """Fingerprint the complete limited candidate and its named branch order."""
    fingerprint_payload = {
        "schema": "joint_program_effect_candidate.v2"
        if composer_input_slot_ids is None
        else "joint_program_effect_candidate.v3",
        "source_declarations": [source.model_dump(mode="json") for source in sources],
        "sampling_run_ref": sampling_run_ref,
        "sample_ids": list(sample_ids),
        "source_binding_refs": [source.binding.binding_ref for source in sources],
        "source_envelope_refs": [source.envelope_ref.artifact_id.root for source in sources],
        "source_sample_ids": [list(ids) for ids in source_sample_ids],
        "source_samples": [list(values) for values in source_samples],
        "composer_identity": list(composer_identity),
        "joint_effect_samples": list(joint_effect_samples),
        "limitation_codes": list(limitation_codes),
    }
    if composer_input_slot_ids is not None:
        fingerprint_payload["composer_input_slot_ids"] = list(composer_input_slot_ids)
    fingerprint = sha256(
        json.dumps(
            fingerprint_payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    return f"candidate-joint-effect:sha256:{fingerprint}"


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
    composer_input_slot_ids: tuple[str, ...]
    joint_effect_samples: tuple[float, ...]
    joint_effect_spread: float
    candidate_ref: str
    limitation_codes: tuple[str, ...]


def _joint_selection_threshold(threshold: float) -> float:
    """Use one finite host threshold for both direct and persisted selections."""

    if isinstance(threshold, bool) or not isinstance(threshold, (float, int)):
        raise UncertaintyCompatibilityError("joint_program_effect_selection_threshold_invalid")
    try:
        value = float(threshold)
    except OverflowError as exc:
        raise UncertaintyCompatibilityError(
            "joint_program_effect_selection_threshold_invalid"
        ) from exc
    if not math.isfinite(value):
        raise UncertaintyCompatibilityError("joint_program_effect_selection_threshold_invalid")
    return value


def _checked_effect_spread(
    samples: tuple[float, ...], sample_ids: tuple[str, ...], declared: float
) -> float:
    """Recompute the local criterion from all selected outcomes before branching."""

    if len(samples) < 2 or len(samples) != len(sample_ids) or len(set(sample_ids)) != len(samples):
        raise ValueError("joint_program_effect_selection_joint_draws_mismatch")
    if any(not math.isfinite(value) for value in samples):
        raise ValueError("joint_program_effect_selection_joint_value_not_finite")
    observed = max(samples) - min(samples)
    if not math.isfinite(observed) or observed != declared:
        raise ValueError("joint_program_effect_selection_spread_mismatch")
    return observed


class JointProgramEffectSelectionRecord(BaseModel):
    """Persisted limited branch correspondence and one explicit planner criterion."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0", "1.1"] = "1.1"
    candidate_ref: str = Field(pattern=r"^candidate-joint-effect:sha256:[0-9a-f]{64}$")
    sampling_run_ref: str = Field(min_length=1)
    sample_ids: tuple[str, ...] = Field(min_length=2)
    sources: tuple[UncertaintyJoinSource, ...] = Field(min_length=2)
    composer_input_slot_ids: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    source_sample_ids: tuple[tuple[str, ...], ...] = Field(min_length=2)
    source_samples: tuple[tuple[float, ...], ...] = Field(min_length=2)
    composer_identity: tuple[str, str, str, str]
    joint_effect_samples: tuple[float, ...] = Field(min_length=2)
    joint_effect_spread: float
    limitation_codes: tuple[str, ...] = Field(min_length=1)
    selection_rule: Literal["joint_effect_spread_greater_than_threshold.v1"] = (
        "joint_effect_spread_greater_than_threshold.v1"
    )
    threshold: float
    criterion_passed: bool

    @model_validator(mode="after")
    def _selection_record_binds_branches_and_criterion(self) -> JointProgramEffectSelectionRecord:
        if self.schema_version == "1.0" and "composer_input_slot_ids" in self.model_fields_set:
            raise ValueError("joint_program_effect_selection_v1_input_slots_must_be_omitted")
        if self.schema_version == "1.1" and self.composer_input_slot_ids is None:
            raise ValueError("joint_program_effect_selection_v1_1_input_slots_required")
        if not math.isfinite(self.threshold):
            raise ValueError("joint_program_effect_selection_threshold_not_finite")
        if not math.isfinite(self.joint_effect_spread) or self.joint_effect_spread < 0:
            raise ValueError("joint_program_effect_selection_spread_invalid")
        if len(self.sources) != len(self.source_sample_ids) or len(self.sources) != len(
            self.source_samples
        ):
            raise ValueError("joint_program_effect_selection_branch_count_mismatch")
        if len(set(self.sample_ids)) != len(self.sample_ids) or any(
            not item for item in self.sample_ids
        ):
            raise ValueError("joint_program_effect_selection_sample_ids_invalid")
        if self.schema_version == "1.1":
            if self.composer_input_slot_ids is None or len(self.composer_input_slot_ids) < 2:
                raise ValueError("joint_program_effect_selection_input_slots_invalid")
            if len(set(self.composer_input_slot_ids)) != len(self.composer_input_slot_ids) or any(
                not item for item in self.composer_input_slot_ids
            ):
                raise ValueError("joint_program_effect_selection_input_slots_invalid")
            if tuple(source.binding.consumer_input_slot_id for source in self.sources) != (
                self.composer_input_slot_ids
            ):
                raise ValueError("joint_program_effect_selection_input_slot_binding_mismatch")
        if len({source.binding.binding_ref for source in self.sources}) != len(self.sources):
            raise ValueError("joint_program_effect_selection_binding_duplicate")
        if len({source.sampling_run_ref for source in self.sources}) != 1 or (
            self.sampling_run_ref != self.sources[0].sampling_run_ref
        ):
            raise ValueError("joint_program_effect_selection_sampling_run_mismatch")
        sample_id_set = set(self.sample_ids)
        if any(
            source.sampling_run_ref is None or set(source.sample_ids) != sample_id_set
            for source in self.sources
        ):
            raise ValueError("joint_program_effect_selection_sample_manifest_mismatch")
        if any(
            ids != source.sample_ids or len(ids) != len(values) or len(set(ids)) != len(ids)
            for source, ids, values in zip(
                self.sources, self.source_sample_ids, self.source_samples, strict=True
            )
        ):
            raise ValueError("joint_program_effect_selection_source_draws_mismatch")
        if any(not math.isfinite(value) for values in self.source_samples for value in values):
            raise ValueError("joint_program_effect_selection_source_value_not_finite")
        _checked_effect_spread(self.joint_effect_samples, self.sample_ids, self.joint_effect_spread)
        bound_consumers = {
            (
                source.binding.consumer_node_id,
                source.binding.consumer_method_fqn,
                source.binding.consumer_method_version,
                source.binding.consumer_abi_digest,
            )
            for source in self.sources
        }
        if bound_consumers != {self.composer_identity}:
            raise ValueError("joint_program_effect_selection_composer_binding_mismatch")
        expected_candidate_ref = _joint_program_effect_fingerprint(
            sampling_run_ref=self.sampling_run_ref,
            sample_ids=self.sample_ids,
            sources=self.sources,
            source_sample_ids=self.source_sample_ids,
            source_samples=self.source_samples,
            composer_identity=self.composer_identity,
            composer_input_slot_ids=self.composer_input_slot_ids,
            joint_effect_samples=self.joint_effect_samples,
            limitation_codes=self.limitation_codes,
        )
        if self.candidate_ref != expected_candidate_ref:
            raise ValueError("joint_program_effect_selection_candidate_binding_mismatch")
        if self.criterion_passed is not (self.joint_effect_spread > self.threshold):
            raise ValueError("joint_program_effect_selection_criterion_mismatch")
        return self


class JointProgramEffectSelectionRef(ArtifactRefModel):
    """Reference to one persisted candidate and threshold selection record."""

    kind: Literal["agent_sim.joint_program_effect_selection"] = (
        "agent_sim.joint_program_effect_selection"
    )
    media_type: Literal["application/json"] = "application/json"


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
    sample_ids = tuple(sorted(handoff.shared_sample_ids))
    if len(sample_ids) < 2:
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_multiple_shared_samples"
        )
    if handoff.shared_shock_ids or any(source.shared_shock_ids for source in handoff.sources):
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_shared_shock_decomposition"
        )

    if len(set(sample_ids)) != len(sample_ids) or any(not item for item in sample_ids):
        raise UncertaintyCompatibilityError("joint_effect_candidate_sample_ids_invalid")
    ordered_sources = _sources_in_composer_input_order(handoff.sources, composer.input_slot_ids)
    sample_id_set = set(sample_ids)
    if any(set(source.sample_ids) != sample_id_set for source in ordered_sources):
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_exact_shared_sample_manifest"
        )

    run_refs = {source.sampling_run_ref for source in ordered_sources}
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
        for source in ordered_sources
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
    for source in ordered_sources:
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

    if any(set(sample_ids) != set(column) for column in aligned_columns):
        raise UncertaintyCompatibilityError(
            "joint_effect_candidate_requires_exact_shared_sample_manifest"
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
    binding_refs = tuple(source.binding.binding_ref for source in ordered_sources)
    envelope_refs = tuple(source.envelope_ref.artifact_id.root for source in ordered_sources)
    limitation_codes = (
        "joint_uncertainty_record_missing",
        "sample_manifest_not_independently_verified",
        "sampling_seed_provenance_missing",
        "program_effect_implementation_not_persisted",
        "shared_shock_decomposition_unavailable",
    )
    return JointProgramEffectCandidate(
        status="limited_candidate",
        sampling_run_ref=sampling_run_ref,
        sample_ids=sample_ids,
        source_binding_refs=binding_refs,
        source_envelope_refs=envelope_refs,
        source_sample_ids=tuple(source_ids),
        source_samples=tuple(source_samples),
        composer_input_slot_ids=composer.input_slot_ids,
        joint_effect_samples=effect_values,
        joint_effect_spread=spread,
        candidate_ref=_joint_program_effect_fingerprint(
            sampling_run_ref=sampling_run_ref,
            sample_ids=sample_ids,
            sources=ordered_sources,
            source_sample_ids=tuple(source_ids),
            source_samples=tuple(source_samples),
            composer_identity=composer_identity,
            composer_input_slot_ids=composer.input_slot_ids,
            joint_effect_samples=effect_values,
            limitation_codes=limitation_codes,
        ),
        limitation_codes=limitation_codes,
    )


def _selection_inputs(
    sources: tuple[UncertaintyJoinSource, ...], *, legacy: bool = False
) -> tuple[InputRef, ...]:
    if any(source.envelope_ref.manifest_profile_sha256 is None for source in sources):
        raise UncertaintyCompatibilityError("joint_program_effect_selection_source_unselected")
    return tuple(
        InputRef(
            artifact_id=source.envelope_ref.artifact_id,
            role=f"branch_{index}"
            if legacy
            else f"consumer_input:{source.binding.consumer_input_slot_id}",
            manifest_profile_sha256=source.envelope_ref.manifest_profile_sha256,
        )
        for index, source in enumerate(sources)
    )


def persist_joint_program_effect_selection(
    store: ArtifactStore,
    handoff: UncertaintyJoinHandoff,
    composer: ProgramEffectComposer,
    *,
    threshold: float,
) -> JointProgramEffectSelectionRef:
    """Persist the source-bound candidate and threshold rule for a local planner.

    The saved record keeps the branch order, source envelopes, declared sampling
    run, composer identity, computed sample-wise effects, and the selected rule.
    It remains a limited candidate because source sample IDs, RNG seed, shared
    shocks, and executable composer code are not independently established here.
    """
    threshold_value = _joint_selection_threshold(threshold)
    candidate = build_joint_program_effect_candidate(handoff, store, composer)
    ordered_sources = _sources_in_composer_input_order(handoff.sources, composer.input_slot_ids)
    composer_identity = (
        composer.consumer_node_id,
        composer.consumer_method_fqn,
        composer.consumer_method_version,
        composer.consumer_abi_digest,
    )
    record = JointProgramEffectSelectionRecord(
        candidate_ref=candidate.candidate_ref,
        sampling_run_ref=candidate.sampling_run_ref,
        sample_ids=candidate.sample_ids,
        sources=ordered_sources,
        composer_input_slot_ids=composer.input_slot_ids,
        source_sample_ids=candidate.source_sample_ids,
        source_samples=candidate.source_samples,
        composer_identity=composer_identity,
        joint_effect_samples=candidate.joint_effect_samples,
        joint_effect_spread=candidate.joint_effect_spread,
        limitation_codes=candidate.limitation_codes,
        threshold=threshold_value,
        criterion_passed=candidate.joint_effect_spread > threshold_value,
    )
    payload_ref = put_json_artifact(
        store,
        record.model_dump(mode="python"),
        kind="agent_sim.joint_program_effect_selection",
        schema_name="agent_sim.joint_program_effect_selection",
        schema_version=record.schema_version,
        inputs=_selection_inputs(ordered_sources),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return JointProgramEffectSelectionRef.from_selected_write(payload_ref)


def load_joint_program_effect_selection(
    store: ArtifactStore,
    ref: JointProgramEffectSelectionRef,
    *,
    composer: ProgramEffectComposer,
) -> JointProgramEffectSelectionRecord:
    """Reopen and recheck a persisted limited selection against its source envelopes."""
    if (
        ref.kind != "agent_sim.joint_program_effect_selection"
        or ref.manifest_profile_sha256 is None
    ):
        raise UncertaintyCompatibilityError("joint_program_effect_selection_ref_kind_invalid")
    payload = get_json_artifact(store, ref)
    if not isinstance(payload, dict):
        raise UncertaintyCompatibilityError("joint_program_effect_selection_payload_not_object")
    record = JointProgramEffectSelectionRecord.model_validate_json(
        json.dumps(payload, allow_nan=False), strict=True
    )
    manifest = json.loads(store.get_manifest_bytes(ref))
    if record.schema_version == "1.0":
        legacy_slot_order = tuple(
            source.binding.consumer_input_slot_id for source in record.sources
        )
        if legacy_slot_order != composer.input_slot_ids:
            raise UncertaintyCompatibilityError(
                "joint_program_effect_selection_legacy_input_slot_order_mismatch"
            )
        if record.sample_ids != tuple(sorted(record.sample_ids)):
            raise UncertaintyCompatibilityError(
                "joint_program_effect_selection_legacy_sample_order_not_canonical"
            )
        expected_inputs = _selection_inputs(record.sources, legacy=True)
    else:
        if record.composer_input_slot_ids != composer.input_slot_ids:
            raise UncertaintyCompatibilityError(
                "joint_program_effect_selection_composition_mismatch"
            )
        expected_inputs = _selection_inputs(record.sources)
    rows = tuple(InputRef.model_validate(edge) for edge in manifest.get("inputs", ()))
    if (
        manifest.get("kind") != ref.kind
        or manifest.get("media_type") != ref.media_type
        or manifest.get("schema") != {"name": ref.kind, "version": record.schema_version}
        or tuple(sorted(rows, key=lambda edge: edge.role))
        != tuple(sorted(expected_inputs, key=lambda edge: edge.role))
    ):
        raise UncertaintyCompatibilityError("joint_program_effect_selection_lineage_mismatch")
    # Reproduce the composed values from the selected inputs. The stored
    # fingerprint alone cannot tell whether a caller used the declared function.
    replay = build_joint_program_effect_candidate(
        prepare_uncertainty_join(record.sources), store, composer
    )
    if record.schema_version == "1.0":
        assert record.composer_input_slot_ids is None
        replay_binding = _joint_program_effect_fingerprint(
            sampling_run_ref=record.sampling_run_ref,
            sample_ids=record.sample_ids,
            sources=record.sources,
            source_sample_ids=record.source_sample_ids,
            source_samples=record.source_samples,
            composer_identity=record.composer_identity,
            composer_input_slot_ids=composer.input_slot_ids,
            joint_effect_samples=record.joint_effect_samples,
            limitation_codes=record.limitation_codes,
        )
        if replay_binding != replay.candidate_ref:
            raise UncertaintyCompatibilityError(
                "joint_program_effect_selection_composition_mismatch"
            )
    elif replay.candidate_ref != record.candidate_ref:
        raise UncertaintyCompatibilityError("joint_program_effect_selection_composition_mismatch")
    return record


class HybridActionDecision(NamedTuple):
    """Measured per-agent planning signal and the resulting action choice.

    ``signal`` is ``None`` when the provider supplies no value. A non-finite
    numeric value is retained for diagnostics while ``signal_available`` is
    false and MPC remains unselected. The availability and selection flags are
    arrays so callers can retain them in JAX-compatible traces. For joint inputs,
    the branch compares original host values. The displayed float32 signal may
    round to the threshold even when the exact spread exceeds it. This local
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
    joint_selection_record_provider: (
        Callable[[Any, int], JointProgramEffectSelectionRecord | None] | None
    ) = None

    def __post_init__(self) -> None:
        configured_providers = sum(
            provider is not None
            for provider in (
                self.mpc_signal_provider,
                self.joint_candidate_provider,
                self.joint_selection_record_provider,
            )
        )
        if configured_providers > 1:
            raise ValueError("hybrid_planner_signal_providers_are_mutually_exclusive")
        if (
            self.joint_candidate_provider is not None
            or self.joint_selection_record_provider is not None
        ):
            object.__setattr__(
                self, "mpc_threshold", _joint_selection_threshold(self.mpc_threshold)
            )

    def _resolve_signal(self, state: Any, agent_idx: int) -> float | jax.Array | None:
        """Resolve a local planner signal, preserving unknown candidates as absent."""
        if self.joint_selection_record_provider is not None:
            record = self.joint_selection_record_provider(state, agent_idx)
            if record is None:
                return None
            record = JointProgramEffectSelectionRecord.model_validate(
                record.model_dump(mode="python"), strict=True
            )
            if self.mpc_threshold != record.threshold:
                raise ValueError("hybrid_planner_threshold_does_not_match_selection_record")
            if record.criterion_passed is not (record.joint_effect_spread > self.mpc_threshold):
                raise ValueError("hybrid_planner_selection_record_criterion_mismatch")
            return record.joint_effect_spread
        if self.joint_candidate_provider is not None:
            candidate = self.joint_candidate_provider(state, agent_idx)
            if candidate is None:
                return None
            return _checked_effect_spread(
                candidate.joint_effect_samples, candidate.sample_ids, candidate.joint_effect_spread
            )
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

        joint_signal = (
            self.joint_selection_record_provider is not None
            or self.joint_candidate_provider is not None
        )
        if joint_signal:
            magnitude = abs(raw_signal)
            if magnitude > _FLOAT32_MAX_FINITE or (
                magnitude > 0 and magnitude <= _FLOAT32_HALF_MIN_SUBNORMAL
            ):
                raise ValueError("hybrid_planner_selection_signal_outside_float32_range")

        signal = jnp.asarray(raw_signal, dtype=jnp.float32)
        if signal.shape != ():
            raise ValueError("mpc_signal_provider must return a scalar or None")
        signal_available = jnp.isfinite(signal)
        if joint_signal:
            # A direct candidate and its reopened record share a host-side
            # criterion. Distinct doubles can map to the same device float32.
            should_use_mpc = signal_available & jnp.asarray(raw_signal > self.mpc_threshold)
        else:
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
