"""Public agent sim mpc module API."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, ClassVar, Literal, NamedTuple

import chex
import jax
import jax.numpy as jnp
from jax import core as jax_core
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    model_validator,
)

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


class SingleDrawInputColumn(BaseModel):
    """One scalar state-slot value selected from one replayed draw."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    subject_id: StrictStr = Field(min_length=1)
    unit_id: StrictStr = Field(min_length=1)
    envelope_ref: ArtifactRefModel
    value: StrictFloat

    @model_validator(mode="after")
    def validate_column(self) -> SingleDrawInputColumn:
        if (
            self.envelope_ref.kind != "ir.uncertainty_envelope"
            or self.envelope_ref.media_type != "application/json"
            or self.envelope_ref.manifest_profile_sha256 is None
            or not math.isfinite(self.value)
        ):
            raise ValueError("single_draw_input_column_identity_invalid")
        return self


class SingleDrawInputWitness(BaseModel):
    """Candidate-only receipt for selected values from one Science draw."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0"] = "1.0"
    candidate_only: Literal[True] = True
    gate_eligible: Literal[False] = False
    scope: Literal["one_draw"] = "one_draw"
    simulation_result_ref: ArtifactRefModel
    draw_ledger_ref: ArtifactRefModel
    draw_index: StrictInt = Field(ge=0)
    columns: tuple[SingleDrawInputColumn, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def validate_witness(self) -> SingleDrawInputWitness:
        if (
            self.simulation_result_ref.kind != "foundry.simulation_result"
            or self.simulation_result_ref.media_type != "application/json"
            or self.simulation_result_ref.manifest_profile_sha256 is None
            or self.draw_ledger_ref.kind != "foundry.monte_carlo_draw_outcome_ledger"
            or self.draw_ledger_ref.media_type != "application/json"
            or self.draw_ledger_ref.manifest_profile_sha256 is None
            or len({row.subject_id for row in self.columns}) != len(self.columns)
        ):
            raise ValueError("single_draw_input_witness_identity_invalid")
        return self


class SingleDrawInputWitnessRef(ArtifactRefModel):
    """Reference to a selected single-draw input witness."""

    kind: Literal["agent_sim.single_draw_input_witness"] = "agent_sim.single_draw_input_witness"
    media_type: Literal["application/json"] = "application/json"


class SingleDrawExecutionBranch(BaseModel):
    """One projection value observed at a real graph producer and consumer."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    subject_id: StrictStr = Field(min_length=1)
    unit_id: StrictStr = Field(min_length=1)
    envelope_ref: ArtifactRefModel
    draw_value: StrictFloat
    model_input_obligation_ref: ArtifactRefModel
    selected_occurrence_ref: ArtifactRefModel
    correspondence_ref: ArtifactRefModel
    producer_node_id: StrictStr = Field(min_length=1)
    producer_method_fqn: StrictStr = Field(min_length=1)
    producer_method_version: StrictStr = Field(min_length=1)
    producer_method_abi_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    producer_input_slot_id: StrictStr = Field(min_length=1)
    producer_input_state_status: Literal["captured", "not_established"]
    producer_input_state_limitation: StrictStr | None = None
    producer_output_slot_id: StrictStr = Field(min_length=1)
    consumer_input_slot_id: StrictStr = Field(min_length=1)
    producer_output_ref: ArtifactRefModel
    producer_output_value: StrictFloat
    producer_output_value_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    consumer_argument_value_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    runtime_dtype: StrictStr = Field(min_length=1)
    runtime_shape: tuple[StrictInt, ...]

    @model_validator(mode="after")
    def validate_producer_state_status(self) -> SingleDrawExecutionBranch:
        if self.producer_input_state_status == "captured":
            if self.producer_input_state_limitation is not None:
                raise ValueError("single_draw_captured_producer_state_has_limitation")
        elif not self.producer_input_state_limitation:
            raise ValueError("single_draw_unestablished_producer_state_requires_limitation")
        return self


class SingleDrawExecutionBindingRecord(BaseModel):
    """One draw's actual Foundry graph binding, retained as a limited candidate."""

    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.foundry.SingleDrawExecutionBindingRecord"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_KIND: ClassVar[Literal["agent_sim.single_draw_execution_binding"]] = (
        "agent_sim.single_draw_execution_binding"
    )
    ARTIFACT_MEDIA_TYPE: ClassVar[Literal["application/json"]] = "application/json"

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["1.0"] = "1.0"
    status: Literal["limited_single_draw_execution"] = "limited_single_draw_execution"
    candidate_only: Literal[True] = True
    gate_eligible: Literal[False] = False
    joint_candidate_eligible: Literal[False] = False
    witness_ref: SingleDrawInputWitnessRef
    input_bindings_ref: ArtifactRefModel
    program_graph_ref: ArtifactRefModel
    exec_plan_ref: ArtifactRefModel
    method_execution_bundle_ref: ArtifactRefModel
    consumer_node_id: StrictStr = Field(min_length=1)
    consumer_occurrence_id: StrictStr = Field(min_length=1)
    consumer_invocation_id: StrictStr = Field(min_length=1)
    consumer_method_fqn: StrictStr = Field(min_length=1)
    consumer_method_version: StrictStr = Field(min_length=1)
    consumer_method_abi_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    consumer_input_state_status: Literal["captured", "not_established"]
    consumer_input_state_limitation: StrictStr | None = None
    branches: tuple[SingleDrawExecutionBranch, ...] = Field(min_length=1, max_length=16)
    consumer_output_slot_id: StrictStr = Field(min_length=1)
    consumer_output_ref: ArtifactRefModel
    consumer_output_value: StrictFloat
    consumer_output_value_sha256: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    limitation_codes: tuple[StrictStr, ...] = (
        "single_draw_only",
        "not_a_joint_uncertainty_record",
        "not_eligible_for_mpc_selection",
    )

    @model_validator(mode="after")
    def validate_consumer_state_status(self) -> SingleDrawExecutionBindingRecord:
        if self.consumer_input_state_status == "captured":
            if self.consumer_input_state_limitation is not None:
                raise ValueError("single_draw_captured_consumer_state_has_limitation")
        elif not self.consumer_input_state_limitation:
            raise ValueError("single_draw_unestablished_consumer_state_requires_limitation")
        return self


class SingleDrawExecutionBindingRef(ArtifactRefModel):
    """Reference to one persisted single-draw execution binding."""

    kind: Literal["agent_sim.single_draw_execution_binding"] = (
        "agent_sim.single_draw_execution_binding"
    )
    media_type: Literal["application/json"] = "application/json"


def _single_draw_input_ref(ref: ArtifactRefModel, role: str) -> InputRef:
    return InputRef(
        artifact_id=ref.artifact_id,
        role=role,
        manifest_profile_sha256=ref.manifest_profile_sha256,
    )


def _single_draw_manifest_input_ref(value: object) -> InputRef:
    """Normalize the Core/IR manifest edge into this module's input carrier."""
    payload = value.model_dump(mode="python") if hasattr(value, "model_dump") else value
    return InputRef.model_validate(payload)


def _single_draw_witness_inputs(witness: SingleDrawInputWitness) -> tuple[InputRef, ...]:
    return (
        _single_draw_input_ref(witness.simulation_result_ref, "source.simulation_result"),
        _single_draw_input_ref(witness.draw_ledger_ref, "source.draw_ledger"),
        *(
            _single_draw_input_ref(column.envelope_ref, f"source.envelope:{column.subject_id}")
            for column in witness.columns
        ),
    )


def persist_single_draw_input_witness(
    store: ArtifactStore,
    witness: SingleDrawInputWitness,
) -> SingleDrawInputWitnessRef:
    """Persist a Science-produced, one-draw input witness with its exact sources.

    The Scientist projection owner must create the witness only after reopening
    and replaying its selected draw ledger. This writer preserves those source
    refs and does not upgrade the witness beyond candidate status.
    """
    from polisyos.core.artifacts import ensure_ir_artifact_store

    payload_ref = put_json_artifact(
        ensure_ir_artifact_store(store),
        witness.model_dump(mode="python"),
        kind="agent_sim.single_draw_input_witness",
        schema_name="agent_sim.single_draw_input_witness",
        schema_version=witness.schema_version,
        inputs=_single_draw_witness_inputs(witness),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return SingleDrawInputWitnessRef.model_validate(payload_ref, strict=True)


def load_single_draw_input_witness(
    store: ArtifactStore,
    ref: SingleDrawInputWitnessRef,
) -> SingleDrawInputWitness:
    """Reopen one selected draw witness and require its exact source manifest."""
    if ref.manifest_profile_sha256 is None:
        raise UncertaintyCompatibilityError("single_draw_input_witness_selected_profile_required")
    payload = get_json_artifact(store, ref)
    if not isinstance(payload, dict):
        raise UncertaintyCompatibilityError("single_draw_input_witness_payload_not_object")
    witness = SingleDrawInputWitness.model_validate_json(
        json.dumps(payload, allow_nan=False), strict=True
    )
    manifest = store.get_manifest(ref)
    actual_inputs = tuple(
        sorted(
            (_single_draw_manifest_input_ref(edge) for edge in manifest.inputs),
            key=lambda item: item.role,
        )
    )
    expected_inputs = tuple(
        sorted(_single_draw_witness_inputs(witness), key=lambda item: item.role)
    )
    if (
        manifest.kind != ref.kind
        or manifest.media_type != ref.media_type
        or manifest.artifact_schema.name != "agent_sim.single_draw_input_witness"
        or manifest.artifact_schema.version != witness.schema_version
        or actual_inputs != expected_inputs
    ):
        raise UncertaintyCompatibilityError("single_draw_input_witness_lineage_mismatch")
    return witness


def _single_draw_same_ref(left: ArtifactRefModel, right: ArtifactRefModel) -> bool:
    return (
        left.artifact_id == right.artifact_id
        and left.kind == right.kind
        and left.media_type == right.media_type
        and left.manifest_profile_sha256 == right.manifest_profile_sha256
    )


def _single_draw_require_manifest_edge(
    store: ArtifactStore,
    owner_ref: ArtifactRefModel,
    *,
    role: str,
    expected_ref: ArtifactRefModel,
    reason: str,
) -> None:
    actual = tuple(
        _single_draw_manifest_input_ref(edge)
        for edge in store.get_manifest(owner_ref).inputs
        if edge.role == role
    )
    expected = (_single_draw_input_ref(expected_ref, role),)
    if actual != expected:
        raise UncertaintyCompatibilityError(reason)


def _single_draw_scalar_output(
    store: ArtifactStore,
    output_ref: Any,
    *,
    occurrence_id: str,
    invocation_id: str,
    node_id: str,
    slot_id: str,
) -> tuple[float, str | None]:
    """Read one captured finite numeric output and reconcile its occurrence."""
    import numpy as np

    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.contracts.foundry import MethodOutputPayload, MethodOutputPayloadV11

    manifest = store.get_manifest(output_ref)
    if manifest.artifact_schema.version == "1.1":
        payload = validate_core_model_json_artifact(MethodOutputPayloadV11, store, output_ref)
        if (
            payload.occurrence_id != occurrence_id
            or payload.invocation_id != invocation_id
            or payload.node_id != node_id
            or payload.output_slot_id != slot_id
        ):
            raise UncertaintyCompatibilityError("single_draw_method_output_occurrence_mismatch")
        value = float(
            np.frombuffer(
                bytes.fromhex(payload.raw_bytes_hex),
                dtype=np.dtype(payload.value_identity.dtype),
            )
            .reshape(())
            .item()
        )
        return value, payload.value_sha256
    if manifest.artifact_schema.version == "1.0":
        payload = validate_core_model_json_artifact(MethodOutputPayload, store, output_ref)
        if (
            payload.occurrence_id != occurrence_id
            or payload.invocation_id != invocation_id
            or payload.node_id != node_id
            or payload.slot_id != slot_id
        ):
            raise UncertaintyCompatibilityError("single_draw_method_output_occurrence_mismatch")
        return float(payload.value), None
    raise UncertaintyCompatibilityError("single_draw_method_output_schema_unsupported")


def _single_draw_input_digest(value: float, *, dtype_name: str, shape: tuple[int, ...]) -> str:
    import numpy as np

    from polisyos.foundry.data_plane.selected_tensors import selected_tensor_value_sha256

    dtype = np.dtype(dtype_name)
    if dtype.kind not in "fiu" or shape != ():
        raise UncertaintyCompatibilityError("single_draw_graph_input_must_be_numeric_scalar")
    tensor = np.asarray(value, dtype=dtype)
    if tensor.shape != shape or not np.isfinite(tensor).all():
        raise UncertaintyCompatibilityError("single_draw_graph_input_dtype_conversion_invalid")
    return selected_tensor_value_sha256(dtype, shape, tensor.tobytes(order="C"))


def _build_single_draw_execution_binding(
    store: ArtifactStore,
    *,
    witness_ref: SingleDrawInputWitnessRef,
    input_bindings_ref: ArtifactRefModel,
    method_execution_bundle_ref: ArtifactRefModel,
    consumer_node_id: str,
    consumer_output_slot_id: str,
) -> SingleDrawExecutionBindingRecord:
    """Reconcile one selected draw through real input values and one graph call."""
    from collections.abc import Mapping

    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.contracts import (
        RESOLVED_INPUT_BINDING_MANIFEST_ROLE,
        DataSnapshot,
        FoundryInputBindings,
        MethodExecutionBundle,
        MethodOutputInputPortSource,
        ProgramGraph,
        RegistrySlotInputPortSource,
        ResolvedInputBindingManifestRef,
        load_model_input_obligation_set,
        load_resolved_input_binding_manifest,
    )
    from polisyos.core.contracts.variable_binding import load_scoped_measurement_occurrence
    from polisyos.foundry.data_plane.bindings import prepare_input_bindings
    from polisyos.foundry.execute.executor import load_state_snapshot

    witness = load_single_draw_input_witness(store, witness_ref)
    bindings = validate_core_model_json_artifact(FoundryInputBindings, store, input_bindings_ref)
    bundle = validate_core_model_json_artifact(
        MethodExecutionBundle, store, method_execution_bundle_ref
    )
    if (
        input_bindings_ref.manifest_profile_sha256 is None
        or method_execution_bundle_ref.manifest_profile_sha256 is None
        or bindings.bound_state_snapshot_ref.manifest_profile_sha256 is None
        or bundle.program_graph_ref.manifest_profile_sha256 is None
        or bundle.exec_plan_ref.manifest_profile_sha256 is None
    ):
        raise UncertaintyCompatibilityError("single_draw_execution_selected_profiles_required")
    resolved_manifest_ref = bindings.resolved_binding_manifest_ref
    if resolved_manifest_ref is None:
        raise UncertaintyCompatibilityError("single_draw_semantic_binding_manifest_required")
    resolved_manifest_ref = ResolvedInputBindingManifestRef.model_validate(
        resolved_manifest_ref, strict=True
    )
    resolved_manifest = load_resolved_input_binding_manifest(store, resolved_manifest_ref)
    if not _single_draw_same_ref(resolved_manifest.data_snapshot_ref, bindings.data_snapshot_ref):
        raise UncertaintyCompatibilityError("single_draw_semantic_snapshot_mismatch")
    _single_draw_require_manifest_edge(
        store,
        input_bindings_ref,
        role=RESOLVED_INPUT_BINDING_MANIFEST_ROLE,
        expected_ref=resolved_manifest_ref,
        reason="single_draw_input_bindings_semantic_manifest_edge_mismatch",
    )
    obligation_set, obligations = load_model_input_obligation_set(
        store, resolved_manifest.model_input_obligation_set_ref
    )
    if not _single_draw_same_ref(
        obligation_set.invocation.program_graph_ref, bundle.program_graph_ref
    ) or not _single_draw_same_ref(obligation_set.invocation.exec_plan_ref, bundle.exec_plan_ref):
        raise UncertaintyCompatibilityError("single_draw_semantic_execution_identity_mismatch")
    selected_inputs: dict[str, tuple[Any, Any]] = {}
    for column in witness.columns:
        selected = []
        for measurement in resolved_manifest.measurements:
            obligation_matches = tuple(
                obligation
                for ref, obligation in zip(obligation_set.obligation_refs, obligations, strict=True)
                if _single_draw_same_ref(ref, measurement.model_input_obligation_ref)
            )
            if (
                len(obligation_matches) == 1
                and obligation_matches[0].port.slot_id == column.subject_id
            ):
                selected.append((measurement, obligation_matches[0]))
        if len(selected) != 1:
            raise UncertaintyCompatibilityError("single_draw_semantic_source_not_unique")
        measurement, obligation = selected[0]
        occurrence = load_scoped_measurement_occurrence(store, measurement.selected_occurrence_ref)
        try:
            occurrence_value = float(occurrence.canonical_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise UncertaintyCompatibilityError("single_draw_semantic_source_not_numeric") from exc
        if not math.isfinite(occurrence_value) or occurrence_value != column.value:
            raise UncertaintyCompatibilityError("single_draw_semantic_source_value_mismatch")
        selected_inputs[column.subject_id] = (measurement, obligation)
    semantic_preparation = prepare_input_bindings(
        store,
        data_snapshot_ref=bindings.data_snapshot_ref,
        registry_bundle_ref=bindings.registry_bundle_ref,
        rules=list(bindings.rules),
        resolved_binding_manifest_ref=resolved_manifest_ref,
    )
    actual_state = load_state_snapshot(store, snapshot_ref=bindings.bound_state_snapshot_ref)
    import numpy as np

    for column in witness.columns:
        obligation = selected_inputs[column.subject_id][1]
        state_path = obligation.port.state_path
        if state_path is None:
            raise UncertaintyCompatibilityError("single_draw_semantic_state_path_missing")
        expected_value: Any = semantic_preparation.materialized_state
        actual_value: Any = actual_state
        for part in state_path.split("."):
            expected_value = (
                expected_value[part]
                if isinstance(expected_value, Mapping)
                else getattr(expected_value, part)
            )
            actual_value = (
                actual_value[part]
                if isinstance(actual_value, Mapping)
                else getattr(actual_value, part)
            )
        expected_array = np.asarray(expected_value)
        actual_array = np.asarray(actual_value)
        if (
            expected_array.dtype != actual_array.dtype
            or expected_array.shape != actual_array.shape
            or expected_array.tobytes(order="C") != actual_array.tobytes(order="C")
        ):
            raise UncertaintyCompatibilityError("single_draw_semantic_materialization_mismatch")
    _single_draw_require_manifest_edge(
        store,
        method_execution_bundle_ref,
        role="program_graph",
        expected_ref=bundle.program_graph_ref,
        reason="single_draw_execution_bundle_graph_edge_mismatch",
    )
    _single_draw_require_manifest_edge(
        store,
        method_execution_bundle_ref,
        role="exec_plan",
        expected_ref=bundle.exec_plan_ref,
        reason="single_draw_execution_bundle_plan_edge_mismatch",
    )
    graph = validate_core_model_json_artifact(ProgramGraph, store, bundle.program_graph_ref)
    graph_nodes = {node.node_id: node for node in graph.nodes}
    consumers = [
        item
        for item in bundle.occurrences
        if item.node_id == consumer_node_id
        and item.node_kind == "method"
        and item.status == "succeeded"
    ]
    if len(consumers) != 1:
        raise UncertaintyCompatibilityError("single_draw_consumer_occurrence_not_unique")
    consumer = consumers[0]
    if consumer.dispatch is None or consumer.dispatch.outcome != "succeeded":
        raise UncertaintyCompatibilityError("single_draw_consumer_dispatch_not_succeeded")
    if consumer.dispatch.input_state_status not in {"captured", "not_established"}:
        raise UncertaintyCompatibilityError("single_draw_consumer_state_status_not_terminal")
    consumer_node = graph_nodes.get(consumer_node_id)
    if (
        consumer_node is None
        or consumer_node.node_kind != "method"
        or consumer_node.method_fqn != consumer.method_fqn
        or consumer_node.method_version != consumer.method_version
        or consumer.method_fqn is None
        or consumer.method_version is None
        or consumer.method_abi_digest is None
    ):
        raise UncertaintyCompatibilityError("single_draw_consumer_graph_identity_mismatch")

    _single_draw_require_manifest_edge(
        store,
        input_bindings_ref,
        role="input.data_snapshot_ref",
        expected_ref=bindings.data_snapshot_ref,
        reason="single_draw_input_bindings_data_snapshot_edge_mismatch",
    )
    _single_draw_require_manifest_edge(
        store,
        input_bindings_ref,
        role="artifact.bound_state_snapshot_ref",
        expected_ref=bindings.bound_state_snapshot_ref,
        reason="single_draw_input_bindings_state_snapshot_edge_mismatch",
    )
    data_snapshot = validate_core_model_json_artifact(
        DataSnapshot, store, bindings.data_snapshot_ref
    )
    _single_draw_require_manifest_edge(
        store,
        bindings.data_snapshot_ref,
        role="data_ref",
        expected_ref=data_snapshot.data_ref,
        reason="single_draw_data_snapshot_state_edge_mismatch",
    )
    _single_draw_require_manifest_edge(
        store,
        bindings.bound_state_snapshot_ref,
        role="input.data_snapshot_ref",
        expected_ref=bindings.data_snapshot_ref,
        reason="single_draw_bound_state_snapshot_lineage_mismatch",
    )

    graph_input_bindings = consumer_node.input_ports or {}
    records = tuple(bundle.method_output_consumptions or ())
    consumer_consumptions = tuple(
        item
        for item in records
        if item.consumer_occurrence_id == consumer.occurrence_id
        and item.consumer_invocation_id == consumer.invocation_id
    )
    if len(consumer_consumptions) != len(witness.columns):
        raise UncertaintyCompatibilityError("single_draw_consumer_branch_count_mismatch")

    branches: list[SingleDrawExecutionBranch] = []
    producer_node_ids: set[str] = set()
    consumer_input_ids: set[str] = set()
    for column in witness.columns:
        producer_matches: list[tuple[Any, str]] = []
        for node in graph.nodes:
            if node.node_kind != "method":
                continue
            for input_slot_id, source in (node.input_ports or {}).items():
                if (
                    type(source) is RegistrySlotInputPortSource
                    and source.slot_id == column.subject_id
                ):
                    producer_matches.append((node, input_slot_id))
        if len(producer_matches) != 1:
            raise UncertaintyCompatibilityError("single_draw_source_method_not_unique")
        producer_node, producer_input_slot_id = producer_matches[0]
        if producer_node.node_id in producer_node_ids:
            raise UncertaintyCompatibilityError("single_draw_producer_node_reused")
        producer_node_ids.add(producer_node.node_id)
        producer_occurrences = [
            item
            for item in bundle.occurrences
            if item.node_id == producer_node.node_id
            and item.invocation_id == consumer.invocation_id
            and item.status == "succeeded"
            and item.node_kind == "method"
        ]
        if len(producer_occurrences) != 1:
            raise UncertaintyCompatibilityError("single_draw_producer_occurrence_not_unique")
        producer = producer_occurrences[0]
        if (
            producer.dispatch is None
            or producer.dispatch.outcome != "succeeded"
            or producer.method_fqn is None
            or producer.method_version is None
            or producer.method_abi_digest is None
        ):
            raise UncertaintyCompatibilityError("single_draw_producer_dispatch_mismatch")
        if producer.dispatch.input_state_status == "captured":
            if producer.dispatch.input_state_ref is None or not _single_draw_same_ref(
                bindings.bound_state_snapshot_ref, producer.dispatch.input_state_ref
            ):
                raise UncertaintyCompatibilityError("single_draw_producer_state_snapshot_mismatch")
        elif (
            producer.dispatch.input_state_status != "not_established"
            or not producer.dispatch.input_state_limitation
            or producer.dispatch.input_state_source_ref is None
            or not _single_draw_same_ref(
                bindings.bound_state_snapshot_ref, producer.dispatch.input_state_source_ref
            )
        ):
            raise UncertaintyCompatibilityError("single_draw_producer_state_source_mismatch")
        input_rows = [
            item
            for item in producer.dispatch.input_slot_values
            if item.slot_id == producer_input_slot_id and item.status == "captured"
        ]
        if len(input_rows) != 1:
            raise UncertaintyCompatibilityError("single_draw_producer_input_not_captured")
        observed_input = input_rows[0]
        if observed_input.value_sha256 != _single_draw_input_digest(
            column.value,
            dtype_name=observed_input.runtime_dtype or "",
            shape=observed_input.runtime_shape or (),
        ):
            raise UncertaintyCompatibilityError("single_draw_source_value_not_consumed")

        consumption_matches = [
            item
            for item in consumer_consumptions
            if item.producer_occurrence_id == producer.occurrence_id
            and item.producer_invocation_id == producer.invocation_id
        ]
        if len(consumption_matches) != 1:
            raise UncertaintyCompatibilityError("single_draw_branch_consumption_not_unique")
        consumption = consumption_matches[0]
        graph_source = graph_input_bindings.get(consumption.consumer_input_slot_id)
        if (
            consumption.producer_node_id != producer.node_id
            or consumption.producer_method_fqn != producer.method_fqn
            or consumption.producer_method_version != producer.method_version
            or consumption.producer_method_abi_digest != producer.method_abi_digest
            or consumption.consumer_node_id != consumer.node_id
            or consumption.consumer_method_fqn != consumer.method_fqn
            or consumption.consumer_method_version != consumer.method_version
            or consumption.consumer_method_abi_digest != consumer.method_abi_digest
            or type(graph_source) is not MethodOutputInputPortSource
            or graph_source.producer_node_id != producer.node_id
            or graph_source.output_slot_id != consumption.producer_output_slot_id
            or consumption.consumer_input_slot_id in consumer_input_ids
        ):
            raise UncertaintyCompatibilityError("single_draw_branch_consumption_binding_mismatch")
        consumer_input_ids.add(consumption.consumer_input_slot_id)
        producer_output_matches = [
            item
            for item in producer.output_slots
            if item.slot_id == consumption.producer_output_slot_id
            and item.status == "captured"
            and item.output_ref is not None
            and _single_draw_same_ref(item.output_ref, consumption.producer_output_ref)
        ]
        consumer_input_matches = [
            item
            for item in consumer.dispatch.input_slot_values
            if item.slot_id == consumption.consumer_input_slot_id and item.status == "captured"
        ]
        if len(producer_output_matches) != 1 or len(consumer_input_matches) != 1:
            raise UncertaintyCompatibilityError("single_draw_branch_capture_not_unique")
        consumer_input = consumer_input_matches[0]
        if (
            consumer_input.value_sha256 != consumption.consumer_argument_value_sha256
            or consumer_input.runtime_dtype != consumption.consumer_argument_identity.dtype
            or consumer_input.runtime_shape != consumption.consumer_argument_identity.shape
        ):
            raise UncertaintyCompatibilityError("single_draw_consumer_argument_capture_mismatch")
        producer_value, producer_value_sha256 = _single_draw_scalar_output(
            store,
            consumption.producer_output_ref,
            occurrence_id=producer.occurrence_id,
            invocation_id=producer.invocation_id,
            node_id=producer.node_id,
            slot_id=consumption.producer_output_slot_id,
        )
        branches.append(
            SingleDrawExecutionBranch(
                subject_id=column.subject_id,
                unit_id=column.unit_id,
                envelope_ref=column.envelope_ref,
                draw_value=column.value,
                model_input_obligation_ref=ArtifactRefModel.model_validate(
                    selected_inputs[column.subject_id][0].model_input_obligation_ref.model_dump(
                        mode="python"
                    )
                ),
                selected_occurrence_ref=ArtifactRefModel.model_validate(
                    selected_inputs[column.subject_id][0].selected_occurrence_ref.model_dump(
                        mode="python"
                    )
                ),
                correspondence_ref=ArtifactRefModel.model_validate(
                    selected_inputs[column.subject_id][0].correspondence_ref.model_dump(
                        mode="python"
                    )
                ),
                producer_node_id=producer.node_id,
                producer_method_fqn=producer.method_fqn,
                producer_method_version=producer.method_version,
                producer_method_abi_digest=producer.method_abi_digest,
                producer_input_slot_id=producer_input_slot_id,
                producer_input_state_status=producer.dispatch.input_state_status,
                producer_input_state_limitation=producer.dispatch.input_state_limitation,
                producer_output_slot_id=consumption.producer_output_slot_id,
                consumer_input_slot_id=consumption.consumer_input_slot_id,
                producer_output_ref=ArtifactRefModel.model_validate(
                    consumption.producer_output_ref.model_dump(mode="python")
                ),
                producer_output_value=producer_value,
                producer_output_value_sha256=producer_value_sha256
                or consumption.producer_value_sha256,
                consumer_argument_value_sha256=consumption.consumer_argument_value_sha256,
                runtime_dtype=observed_input.runtime_dtype or "",
                runtime_shape=observed_input.runtime_shape or (),
            )
        )
    if len({item.consumer_input_slot_id for item in branches}) != len(branches):
        raise UncertaintyCompatibilityError("single_draw_consumer_input_binding_duplicate")

    output_slots = [
        item for item in consumer.output_slots if item.slot_id == consumer_output_slot_id
    ]
    if (
        len(output_slots) != 1
        or output_slots[0].status != "captured"
        or output_slots[0].output_ref is None
    ):
        raise UncertaintyCompatibilityError("single_draw_consumer_output_not_captured")
    output_ref = output_slots[0].output_ref
    output_value, output_value_sha256 = _single_draw_scalar_output(
        store,
        output_ref,
        occurrence_id=consumer.occurrence_id,
        invocation_id=consumer.invocation_id,
        node_id=consumer.node_id,
        slot_id=consumer_output_slot_id,
    )
    return SingleDrawExecutionBindingRecord(
        witness_ref=witness_ref,
        input_bindings_ref=ArtifactRefModel.model_validate(
            input_bindings_ref.model_dump(mode="python")
        ),
        program_graph_ref=ArtifactRefModel.model_validate(
            bundle.program_graph_ref.model_dump(mode="python")
        ),
        exec_plan_ref=ArtifactRefModel.model_validate(
            bundle.exec_plan_ref.model_dump(mode="python")
        ),
        method_execution_bundle_ref=ArtifactRefModel.model_validate(
            method_execution_bundle_ref.model_dump(mode="python")
        ),
        consumer_node_id=consumer.node_id,
        consumer_occurrence_id=consumer.occurrence_id,
        consumer_invocation_id=consumer.invocation_id,
        consumer_method_fqn=consumer.method_fqn,
        consumer_method_version=consumer.method_version,
        consumer_method_abi_digest=consumer.method_abi_digest,
        consumer_input_state_status=consumer.dispatch.input_state_status,
        consumer_input_state_limitation=consumer.dispatch.input_state_limitation,
        branches=tuple(branches),
        consumer_output_slot_id=consumer_output_slot_id,
        consumer_output_ref=ArtifactRefModel.model_validate(output_ref.model_dump(mode="python")),
        consumer_output_value=output_value,
        consumer_output_value_sha256=output_value_sha256,
    )


def persist_single_draw_execution_binding(
    store: ArtifactStore,
    *,
    witness_ref: SingleDrawInputWitnessRef,
    input_bindings_ref: ArtifactRefModel,
    method_execution_bundle_ref: ArtifactRefModel,
    consumer_node_id: str,
    consumer_output_slot_id: str,
) -> SingleDrawExecutionBindingRef:
    """Persist one real graph result bound to one replayed Scientist draw.

    This records exact input-value matches and owner-captured branch transfer
    records for one invocation. It never creates a multi-draw law or MPC signal.
    """
    from polisyos.core.artifacts import ensure_ir_artifact_store

    record = _build_single_draw_execution_binding(
        store,
        witness_ref=witness_ref,
        input_bindings_ref=input_bindings_ref,
        method_execution_bundle_ref=method_execution_bundle_ref,
        consumer_node_id=consumer_node_id,
        consumer_output_slot_id=consumer_output_slot_id,
    )
    witness = load_single_draw_input_witness(store, witness_ref)
    inputs = (
        _single_draw_input_ref(witness_ref, "source.draw_input_witness"),
        _single_draw_input_ref(input_bindings_ref, "source.input_bindings"),
        _single_draw_input_ref(record.program_graph_ref, "source.program_graph"),
        _single_draw_input_ref(record.exec_plan_ref, "source.exec_plan"),
        _single_draw_input_ref(method_execution_bundle_ref, "source.method_execution_bundle"),
        _single_draw_input_ref(record.consumer_output_ref, "source.consumer_output"),
    )
    payload_ref = put_json_artifact(
        ensure_ir_artifact_store(store),
        record.model_dump(mode="python"),
        kind=SingleDrawExecutionBindingRecord.ARTIFACT_KIND,
        schema_name=SingleDrawExecutionBindingRecord.ARTIFACT_SCHEMA_NAME,
        schema_version=record.schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    del witness  # the producer writer has just reopened its selected draw parent
    return SingleDrawExecutionBindingRef.model_validate(payload_ref, strict=True)


def _load_single_draw_execution_binding(
    store: ArtifactStore,
    ref: SingleDrawExecutionBindingRef,
) -> SingleDrawExecutionBindingRecord:
    """Reopen and replay one limited draw-to-graph binding from its owners."""
    if ref.manifest_profile_sha256 is None:
        raise UncertaintyCompatibilityError(
            "single_draw_execution_binding_selected_profile_required"
        )
    payload = get_json_artifact(store, ref)
    if not isinstance(payload, dict):
        raise UncertaintyCompatibilityError("single_draw_execution_binding_payload_not_object")
    saved = SingleDrawExecutionBindingRecord.model_validate_json(
        json.dumps(payload, allow_nan=False), strict=True
    )
    manifest = store.get_manifest(ref)
    expected_inputs = tuple(
        sorted(
            (
                _single_draw_input_ref(saved.witness_ref, "source.draw_input_witness"),
                _single_draw_input_ref(saved.input_bindings_ref, "source.input_bindings"),
                _single_draw_input_ref(saved.program_graph_ref, "source.program_graph"),
                _single_draw_input_ref(saved.exec_plan_ref, "source.exec_plan"),
                _single_draw_input_ref(
                    saved.method_execution_bundle_ref, "source.method_execution_bundle"
                ),
                _single_draw_input_ref(saved.consumer_output_ref, "source.consumer_output"),
            ),
            key=lambda item: item.role,
        )
    )
    actual_inputs = tuple(
        sorted(
            (_single_draw_manifest_input_ref(edge) for edge in manifest.inputs),
            key=lambda item: item.role,
        )
    )
    if (
        manifest.kind != ref.kind
        or manifest.media_type != ref.media_type
        or manifest.artifact_schema.name != SingleDrawExecutionBindingRecord.ARTIFACT_SCHEMA_NAME
        or manifest.artifact_schema.version != saved.schema_version
        or actual_inputs != expected_inputs
    ):
        raise UncertaintyCompatibilityError("single_draw_execution_binding_lineage_mismatch")
    replay = _build_single_draw_execution_binding(
        store,
        witness_ref=saved.witness_ref,
        input_bindings_ref=saved.input_bindings_ref,
        method_execution_bundle_ref=saved.method_execution_bundle_ref,
        consumer_node_id=saved.consumer_node_id,
        consumer_output_slot_id=saved.consumer_output_slot_id,
    )
    if replay != saved:
        raise UncertaintyCompatibilityError("single_draw_execution_binding_replay_mismatch")
    return saved


def replay_single_draw_execution_binding_candidate(
    store: ArtifactStore,
    ref: SingleDrawExecutionBindingRef,
) -> SingleDrawExecutionBindingRecord:
    """Replay the Foundry binding for one candidate draw execution.

    This rechecks the selected artifact lineage and the exact Foundry graph
    execution. It does not revalidate the Scientist draw source; callers that
    need that guarantee must use Scientist's verified read entrypoint.
    """
    return _load_single_draw_execution_binding(store, ref)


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
