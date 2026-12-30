"""Joint simulation horizon controller over existing Foundry engines.

This module owns the N5 orchestration seam: it maps bound N2 intervention atoms
and a composed WorldModelRecord into individual, pairwise, and joint simulation
runs. It does not promote simulation output into world evidence and does not
implement a parallel simulator beside Foundry engines.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import wraps
from statistics import pstdev
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import uuid4

import numpy as np
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from polisyos.common.numeric_reductions import finite_binary64_mean
from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactReader,
    ArtifactRef,
    InputRef,
    artifact_ref_for_manifest,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    raise_artifact_read_access_error,
)
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.core.contracts import (
    DataSnapshot,
    ExecuteRequest,
    FoundryInputBindingsRef,
    ModelStateResourceLimits,
    ProgramGraphInputInvocation,
    SemanticHorizonStepContext,
    SimulationResult,
    SimulationResultRef,
    StateSnapshot,
    StateSnapshotRef,
)
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry import (
    BoundModelState,
    ModelScalarStateAccessError,
    read_model_scalar_state_slot,
)
from polisyos.foundry.data_plane import load_input_bindings
from polisyos.foundry.execute import (
    apply_state_delta,
    execute_program_graph,
    load_bound_model_state_snapshot,
    load_state_snapshot,
    new_method_execution_capture,
    persist_method_execution_capture,
    put_state_snapshot,
)
from polisyos.foundry.methods.catalog.causal import ensure_causal_methods_registered
from polisyos.foundry.methods.catalog.causal.protocols import NCMQueryData
from polisyos.foundry.methods.catalog.simulation import (
    ensure_simulation_methods_registered,
    validate_coupled_policy_inputs,
)
from polisyos.foundry.methods.exceptions import MethodExecutionAbortError
from polisyos.foundry.methods.selection.registry import MethodRegistry
from polisyos.ir.analytics import ProofKernelInterventionType
from polisyos.ir.analytics.ncm import NCMSpec  # Pydantic validates at runtime.
from polisyos.ir.kernel import SlotKind, SlotScope, SlotValueType
from polisyos.pdc import gy_content_hash, gy_content_hash_operation_rule_identity
from polisyos.runtime.quality.design_axes.coupling_composition import (
    BoundaryCouplingKind,
    CouplingGraph,
    CouplingRegimeClassification,
    classify_coupling,
)
from polisyos.runtime.quality.intervention_atom_binding import (
    InterventionAtomBinding,
)
from polisyos.runtime.quality.world_model_record import (
    WorldModelRecord,
    consume_world_model_record_for_simulation,
    resolve_intervention_atom_world_binding,
    world_model_artifact_views,
)
from polisyos.scientist.orchestration.engine import (
    BudgetExhaustedError,
    ProducerBudgetObservation,
    ProducerBudgetObserver,
    ProducerBudgetSourceError,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.runtime.quality.cycle_substrate import VerifiedNLJobBudgetScope
    from polisyos.runtime.quality.n5_candidate_content import GenericProgramGraphN5ContentRun

JOINT_SIMULATION_HORIZON_V1_SCHEMA_VERSION = "policyos.runtime.joint_simulation_horizon.v1"
JOINT_SIMULATION_HORIZON_STATE_CONSUMPTION_SCHEMA_VERSION = (
    "policyos.runtime.joint_simulation_horizon.v2"
)
JOINT_SIMULATION_HORIZON_REPLICATION_UNCERTAINTY_SCHEMA_VERSION = (
    "policyos.runtime.joint_simulation_horizon.v3"
)
JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION = (
    "policyos.runtime.joint_simulation_horizon.v4"
)
JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION = (
    "policyos.runtime.joint_simulation_horizon.v5"
)
JOINT_SIMULATION_HORIZON_SCHEMA_VERSION = JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION
_JOINT_SIMULATION_HORIZON_SCHEMA_VERSIONS = frozenset(
    {
        JOINT_SIMULATION_HORIZON_V1_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_STATE_CONSUMPTION_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_REPLICATION_UNCERTAINTY_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
    }
)
WORLD_STATE_CONSUMPTION_AUTHORITY_LIMITATIONS = (
    "exec_plan_provenance_not_established",
    "horizon_time_alignment_not_established",
)

EngineKind = Literal[
    "program_graph",
    "ncm_parallel_worlds",
    "coupled_des_abm",
    "system_dynamics",
    "method_registry_estimator",
]
RunLevel = Literal["individual", "pairwise", "joint"]
EngineDecisionKind = Literal["selected", "unsupported", "rejected"]
TemporalCapability = Literal["static", "multi_period", "unsupported"]
ControllerAuthorityScope = Literal["production", "contract_testing"]
EquilibriumSemantics = Literal[
    "none",
    "static_SCM",
    "dynamic_SCM",
    "time_unrolled_SCM",
    "equilibrium_SCM",
    "game_model",
    "agent_based_model",
    "unsupported",
]
CouplingSupportStatus = Literal["supported", "unsupported", "not_applicable"]
EngineOutputShape = Literal[
    "static_point",
    "time_series_trajectory",
    "program_state_trajectory",
    "scalar_final_value",
    "unsupported",
]
SimulationCalibrationStatus = Literal[
    "content_bound_run_receipt",
    "unsupported_coupling_gated",
    "no_run",
]

_SEMANTICS_BY_OUTPUT_SHAPE: dict[EngineOutputShape, frozenset[EquilibriumSemantics]] = {
    "static_point": frozenset({"none", "static_SCM"}),
    "time_series_trajectory": frozenset(
        {"dynamic_SCM", "time_unrolled_SCM", "equilibrium_SCM", "agent_based_model"}
    ),
    "program_state_trajectory": frozenset({"dynamic_SCM", "time_unrolled_SCM", "equilibrium_SCM"}),
    "scalar_final_value": frozenset({"none"}),
    "unsupported": frozenset(),
}
_OUTPUT_SHAPE_VALUES = frozenset(_SEMANTICS_BY_OUTPUT_SHAPE)
_SYSTEM_WIDE_COUPLING_REGIMES = frozenset({"hierarchically_coupled", "entangled"})
_COUPLING_ENGINES_BY_KIND: dict[BoundaryCouplingKind, frozenset[EngineKind]] = {
    "independent": frozenset(
        {
            "program_graph",
            "ncm_parallel_worlds",
            "coupled_des_abm",
            "system_dynamics",
            "method_registry_estimator",
        }
    ),
    "sequential": frozenset({"program_graph", "system_dynamics", "method_registry_estimator"}),
    "shared_resource": frozenset({"coupled_des_abm", "system_dynamics"}),
    "feedback": frozenset({"coupled_des_abm", "system_dynamics"}),
    "unknown": frozenset(),
}


class JointSimulationControllerError(ValueError):
    """Fail-closed error raised before a simulation can claim K_sim output."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        context: Mapping[str, str] | None = None,
    ) -> None:
        self.code = code
        self.context = dict(context or {})
        super().__init__(f"{code}: {message or code}")


class ProgramGraphInputsRequiredError(JointSimulationControllerError):
    """A selected ProgramGraph has unresolved model-owned inputs for N7 routing."""

    def __init__(self, obligation_set_ref: ArtifactRef) -> None:
        if (
            type(obligation_set_ref) is not ArtifactRef
            or obligation_set_ref.kind != "runtime.quality.model_input_obligation_set"
            or obligation_set_ref.media_type != "application/json"
            or obligation_set_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("program_graph_input_obligation_set_ref_invalid")
        self.obligation_set_ref = obligation_set_ref
        super().__init__("program_graph_inputs_required")


class ProgramGraphInputPreflightResult(Protocol):
    """Typed P03 output for the exact selected ProgramGraph invocation."""

    obligation_refs: tuple[ArtifactRef, ...]
    obligation_set_ref: ArtifactRef
    invocation: ProgramGraphInputInvocation


@dataclass(frozen=True)
class _SelectedSemanticProgramGraphInput:
    request: ExecuteRequest
    invocation: ProgramGraphInputInvocation
    obligation_set_ref: ArtifactRef


class ProofReceiptError(ValueError):
    """Raised when a simulation receipt is not content-bound to the run payload."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(f"{code}: {message or code}")


class _StrictModel(BaseModel):
    """Strict immutable base model for N5 public artifacts."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)


class _ArchivedScalarAggregationDiagnostic(_StrictModel):
    """Recorded scalar outcomes replayed from selected sources for inspection."""

    result_ref: ArtifactRef
    receipt_payload_hash: str
    scalar_outcomes: tuple[str, ...]
    limitation: Literal["program_graph_outcome_aggregation_not_established"] = (
        "program_graph_outcome_aggregation_not_established"
    )
    authoritative_for: tuple[()] = ()


class _CoupledSourceTimeTrace(_StrictModel):
    """Candidate-only projection of times emitted by the existing coupled producer."""

    schema_version: Literal["policyos.runtime.coupled_source_time_trace.candidate.v1"] = (
        "policyos.runtime.coupled_source_time_trace.candidate.v1"
    )
    initial_time_source: Literal["CoupledRuntimeState.time"] = "CoupledRuntimeState.time"
    transition_time_source: Literal["coupled/time"] = "coupled/time"
    corroborating_transition_time_source: Literal["queue/time"] = "queue/time"
    initial_coordinate: float
    transition_coordinates: tuple[float, ...]
    unit_status: Literal["not_established"] = "not_established"
    origin_status: Literal["not_established"] = "not_established"
    horizon_relation_status: Literal["not_established"] = "not_established"


_REPLICATION_ENGINE_STATE_CANON_SPEC = CanonSpec(
    forbid_floats=False,
    forbid_nan_inf=True,
)


def _replication_engine_state_canonical_bytes(value: object) -> bytes:
    """Encode one engine state without Python's cross-type equality coercions."""

    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ValueError("replication_engine_state_not_canonical_json")
    try:
        return to_canonical_bytes(value, _REPLICATION_ENGINE_STATE_CANON_SPEC)
    except (TypeError, ValueError) as exc:
        raise ValueError("replication_engine_state_not_canonical_json") from exc


class _MethodSignatureLike(Protocol):
    """Structural slice of registry signatures needed for output-shape resolution."""

    @property
    def output_slot_names(self) -> frozenset[str]:
        """Return declared output slot names."""

    @property
    def input_slot_names(self) -> frozenset[str]:
        """Return declared input slot names."""


class _SystemDynamicsTransitionMethod(Protocol):
    """Typed structural slice for a registered one-transition dynamics method."""

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> Mapping[str, Any]:
        """Apply one state transition and return the registered result mapping."""


class JointSimulationControllerPolicy(_StrictModel):
    """Safe public N5 policy.

    Production exposes no knob to bypass the coupling gate, force support for an
    unbacked engine, or trust a declared equilibrium label. Mutation switches
    live only behind ``JointSimulationHorizonController.for_contract_testing``.
    """


class _RuntimeSettings(_StrictModel):
    """Internal N5 settings, with unsafe switches only for contract probes."""

    authority_scope: ControllerAuthorityScope = "production"
    disable_coupling_gate: bool = False
    trust_declared_equilibrium_semantics: bool = False
    trust_method_tags_for_semantics: bool = False
    force_run_receipt_for_no_trajectories: bool = False
    shrink_world_credal_state: bool = False
    fabricate_interaction_terms: bool = False


class PreparedJointSimulationConfiguration(_StrictModel):
    """Actual owner-prepared controller values, with no deferred defaults.

    All nested policy/settings values are required. This is candidate execution
    input data, not an authority receipt or a native-validator attestation.
    """

    schema_version: Literal["joint_simulation.prepared_configuration.v1"] = (
        "joint_simulation.prepared_configuration.v1"
    )
    policy: JointSimulationControllerPolicy
    runtime_settings: _RuntimeSettings


def prepare_joint_simulation_configuration(
    *,
    policy: JointSimulationControllerPolicy | None = None,
) -> PreparedJointSimulationConfiguration:
    """Prepare the real typed values once through the constructor's owner.

    The actual constructor consumes this frozen object. Changed model defaults,
    validators or factories therefore change prepared values, not an opaque
    identity token. No WMR, context, simulation or artifact is produced here.
    """
    if policy is not None and type(policy) is not JointSimulationControllerPolicy:
        raise TypeError("policy must be a JointSimulationControllerPolicy")
    return PreparedJointSimulationConfiguration(
        policy=policy if policy is not None else JointSimulationControllerPolicy(),
        runtime_settings=_RuntimeSettings(),
    )


def read_joint_simulation_configuration(
    controller: JointSimulationHorizonController,
) -> PreparedJointSimulationConfiguration:
    """Read the actual consumer's whole prepared quantity and live aliases.

    Future fields of the prepared schema remain included by construction. The
    two existing convenience aliases are read from the actual receiver, rather
    than trusting that the descriptor's values were consumed unchanged.
    """
    if type(controller) is not JointSimulationHorizonController:
        raise ValueError("n5_prepared_configuration_not_consumed")
    prepared = controller._prepared_configuration
    if type(prepared) is not PreparedJointSimulationConfiguration:
        raise TypeError("n5_prepared_configuration_untyped")
    if (
        type(controller.policy) is not JointSimulationControllerPolicy
        or type(controller._settings) is not _RuntimeSettings
    ):
        raise ValueError("n5_prepared_configuration_not_consumed")
    return prepared.model_copy(
        update={
            "policy": controller.policy,
            "runtime_settings": controller._settings,
        }
    )


def require_prepared_joint_simulation_configuration(
    controller: JointSimulationHorizonController,
    prepared: PreparedJointSimulationConfiguration,
) -> None:
    """Require the real constructed consumer to use the complete prepared values."""
    from polisyos.runtime.quality.n5_execution_basis import exact_n5_content_bytes

    if type(prepared) is not PreparedJointSimulationConfiguration:
        raise TypeError("n5_prepared_configuration_untyped")
    if type(controller) is not JointSimulationHorizonController:
        raise ValueError("n5_prepared_configuration_not_consumed")
    actual = read_joint_simulation_configuration(controller)
    if exact_n5_content_bytes(actual) != exact_n5_content_bytes(prepared):
        raise ValueError("n5_prepared_configuration_not_consumed")


class HorizonSpec(_StrictModel):
    """Discrete valid-time horizon requested from the selected engine."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)
    step: int = Field(default=1, ge=1)
    valid_time_role: str = "valid_time"
    transaction_time_role: str = "transaction_time"
    scenario_branch_policy: str = "hold_world_record_constant"

    @model_validator(mode="after")
    def _validate_bounds(self) -> HorizonSpec:
        if self.end < self.start:
            raise ValueError("horizon_end_before_start")
        if (self.end - self.start) % self.step:
            raise ValueError("horizon_end_not_on_step_grid")
        return self

    def steps(self) -> tuple[int, ...]:
        """Return inclusive horizon steps."""

        return tuple(range(self.start, self.end + 1, self.step))


class OutcomeAggregation(_StrictModel):
    """A declared scalar projection of one population vector, not authority."""

    method: Literal["mean", "weighted_mean"]
    unit: str = Field(min_length=1)
    weights: tuple[float, ...] | None = None

    @model_validator(mode="after")
    def _weights_match_method(self) -> OutcomeAggregation:
        if self.method == "mean" and self.weights is not None:
            raise ValueError("outcome_aggregation_weights_not_applicable")
        if self.method == "weighted_mean" and self.weights is None:
            raise ValueError("outcome_aggregation_weights_missing")
        if self.weights is not None and any(
            not math.isfinite(weight) or weight < 0 for weight in self.weights
        ):
            raise ValueError("outcome_aggregation_weights_invalid")
        return self


class EnginePlan(_StrictModel):
    """Requested engine contour plus engine-specific eligibility inputs."""

    engine_kind: EngineKind
    objective_ref: str = Field(..., min_length=1)
    declared_equilibrium_semantics: EquilibriumSemantics | None = None
    eligibility_conditions: tuple[str, ...] = ()
    ncm_spec: NCMSpec | None = None
    variable_map: dict[str, str] = Field(default_factory=dict)
    outcome_aggregations: dict[str, OutcomeAggregation] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    coupled_state: dict[str, Any] = Field(default_factory=dict)
    coupled_params: dict[str, Any] = Field(default_factory=dict)
    system_dynamics_state: dict[str, Any] = Field(default_factory=dict)
    system_dynamics_params: dict[str, Any] = Field(default_factory=dict)
    system_dynamics_state_overrides_by_atom: dict[str, dict[str, Any]] = Field(default_factory=dict)
    program_compilation_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    program_semantic_input_bindings_ref: FoundryInputBindingsRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    program_graph_ref: Any | None = Field(default=None, exclude=True)
    exec_plan_ref: Any | None = Field(default=None, exclude=True)
    program_store: Any | None = Field(default=None, exclude=True)
    program_base_state: Any | None = Field(default=None, exclude=True)
    program_base_ref: Any | None = Field(default=None, exclude=True)
    mechanism_registry: Any | None = Field(default=None, exclude=True)
    slot_registry: Any | None = Field(default=None, exclude=True)
    merge_registry: Any | None = Field(default=None, exclude=True)
    selector_field_registry: Any | None = Field(default=None, exclude=True)
    constraint_registry: Any | None = Field(default=None, exclude=True)
    program_graph_acyclic: bool = True
    program_parameter_overrides_by_atom: dict[str, dict[str, dict[str, Any]]] = Field(
        default_factory=dict
    )
    method_fqn: str | None = None

    @model_validator(mode="after")
    def _validate_program_compilation(self) -> EnginePlan:
        bindings_ref = self.program_semantic_input_bindings_ref
        if bindings_ref is not None and (
            self.engine_kind != "program_graph"
            or self.program_compilation_ref is None
            or bindings_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("program_semantic_input_bindings_unselected")
        ref = self.program_compilation_ref
        if ref is None:
            return self
        if self.engine_kind != "program_graph":
            raise ValueError("program_compilation_ref_engine_mismatch")
        if (
            ref.kind != "compiler.compile_report"
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            raise ValueError("program_compilation_ref_unselected")
        return self


class NCMConditionalComparatorProfile(_StrictModel):
    """Select a bounded same-model conditional contrast with declared units."""

    schema_version: Literal["policyos.runtime.ncm_conditional_comparator_profile.v1"] = (
        "policyos.runtime.ncm_conditional_comparator_profile.v1"
    )
    outcome_units: dict[str, str] = Field(min_length=1)

    @field_validator("outcome_units")
    @classmethod
    def _valid_units(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not key.strip() or not unit.strip() for key, unit in value.items()):
            raise ValueError("ncm_comparator_outcome_units_invalid")
        return value


class ProgramGraphPairedComparatorProfileV4(_StrictModel):
    """Request an actual same-seed empty-actuation ProgramGraph comparator.

    Actuation is separate from the selected semantic input invocation. Every
    input and world-model method remains present in both physical units.
    """

    schema_version: Literal["policyos.runtime.program_graph_paired_comparator_profile.v4"] = (
        "policyos.runtime.program_graph_paired_comparator_profile.v4"
    )
    estimand: Literal["same_seed_compiled_intervention_difference.v4"] = (
        "same_seed_compiled_intervention_difference.v4"
    )
    baseline_scope: Literal["empty_compiled_intervention_subset"] = (
        "empty_compiled_intervention_subset"
    )
    input_basis: Literal["same_selected_semantic_inputs"] = "same_selected_semantic_inputs"


class NCMObservedWorldSlotInput(_StrictModel):
    """Candidate NCM evidence read from one selected world's bound state slot.

    The WMR supplies the selected data and state views, a physical path or
    registered scalar-layout identity, the declared target unit, and world
    scope. The caller explicitly supplies the source unit because the selected
    state snapshot does not carry a source-unit assertion for every scalar.
    The equality remains consumer-asserted.
    """

    schema_version: Literal[
        "policyos.runtime.ncm_observed_world_slot_input.v1",
        "policyos.runtime.ncm_observed_world_slot_input.v2",
    ] = "policyos.runtime.ncm_observed_world_slot_input.v1"
    world_model_record_id: str = Field(..., min_length=1, strict=True)
    world_model_record_content_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$", strict=True)
    data_snapshot_ref: ArtifactRef
    input_bindings_ref: ArtifactRef
    bound_state_snapshot_ref: ArtifactRef
    target_slot_id: str = Field(..., min_length=1, strict=True)
    state_path: str | None = Field(default=None, min_length=1, strict=True)
    model_state_layout_ref: ArtifactRef | None = None
    model_state_layout_sha256: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$", strict=True
    )
    model_state_slot_spec_sha256: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$", strict=True
    )
    value: float = Field(..., strict=True, allow_inf_nan=False)
    source_unit: str = Field(..., min_length=1, strict=True)
    target_unit: str = Field(..., min_length=1, strict=True)
    unit_relation_status: Literal["consumer_asserted"] = "consumer_asserted"
    entity_scope: str = Field(..., min_length=1, strict=True)
    temporal_granularity: str = Field(..., min_length=1, strict=True)
    region_or_jurisdiction: str = Field(..., min_length=1, strict=True)
    population_scope: str = Field(..., min_length=1, strict=True)
    valid_time_scope: str = Field(..., min_length=1, strict=True)
    tx_time_scope: str = Field(..., min_length=1, strict=True)
    resolution: str = Field(..., min_length=1, strict=True)
    authority_purpose: Literal["candidate_simulation_input"] = "candidate_simulation_input"
    target_applicability_status: Literal["not_established"] = "not_established"
    target_applicability_limitations: tuple[
        Literal["ncm_target_population_not_declared"],
        Literal["ncm_target_variable_unit_not_declared"],
        Literal["ncm_target_time_scope_not_declared"],
    ] = (
        "ncm_target_population_not_declared",
        "ncm_target_variable_unit_not_declared",
        "ncm_target_time_scope_not_declared",
    )

    @model_validator(mode="after")
    def _selected_refs_and_units(self) -> NCMObservedWorldSlotInput:
        if (
            self.data_snapshot_ref.kind != "fabric.data_snapshot"
            or self.data_snapshot_ref.media_type != "application/json"
            or self.data_snapshot_ref.manifest_profile_sha256 is None
            or self.input_bindings_ref.kind != "foundry.input_bindings"
            or self.input_bindings_ref.media_type != "application/json"
            or self.input_bindings_ref.manifest_profile_sha256 is None
            or self.bound_state_snapshot_ref.kind != "foundry.state_snapshot"
            or self.bound_state_snapshot_ref.media_type != "application/json"
            or self.bound_state_snapshot_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("ncm_observed_world_slot_input_selected_refs_required")
        if self.source_unit != self.target_unit:
            raise ValueError("ncm_observed_world_slot_input_unit_mismatch")
        if self.state_path is not None:
            if any(
                value is not None
                for value in (
                    self.model_state_layout_ref,
                    self.model_state_layout_sha256,
                    self.model_state_slot_spec_sha256,
                )
            ):
                raise ValueError("ncm_observed_world_slot_input_path_has_model_layout")
            if self.schema_version == "policyos.runtime.ncm_observed_world_slot_input.v1":
                return self
        elif (
            self.model_state_layout_ref is None
            or self.model_state_layout_ref.kind != "foundry.model_scalar_state_layout"
            or self.model_state_layout_ref.media_type != "application/json"
            or self.model_state_layout_ref.manifest_profile_sha256 is None
            or self.model_state_layout_sha256 is None
            or self.model_state_slot_spec_sha256 is None
        ):
            raise ValueError("ncm_observed_world_slot_input_registered_layout_missing")
        elif self.schema_version == "policyos.runtime.ncm_observed_world_slot_input.v1":
            raise ValueError("ncm_observed_world_slot_input_v1_model_layout_unsupported")
        return self


class JointSimulationRequest(_StrictModel):
    """Controller input matching the GY-N0 seam contract."""

    _historical_step_seeds: bool = PrivateAttr(default=False)

    world_model_record_ref: str = Field(..., min_length=1)
    world_model_record: WorldModelRecord
    intervention_atoms: tuple[InterventionAtomBinding, ...]
    selected_outcomes: tuple[str, ...] = Field(min_length=1)
    horizon: HorizonSpec
    engine_plan: tuple[EnginePlan, ...] = Field(min_length=1)
    baseline_state: dict[str, float] = Field(default_factory=dict)
    evidence_state: dict[str, float] | None = None
    observed_world_slot_inputs: tuple[NCMObservedWorldSlotInput, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    comparator_refs: tuple[str, ...] = ()
    comparator_profile: NCMConditionalComparatorProfile | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    program_graph_comparator_profile: ProgramGraphPairedComparatorProfileV4 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    coupling_graph: CouplingGraph | None = None
    budget_ref: str | None = None
    seed: int = 0
    replications: int = Field(default=1, ge=1)
    world_credal_state_before: dict[str, Any] = Field(default_factory=dict)
    candidate_intent: Literal["n4_unique_parent_source_members.v1"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    member_basis: Literal["hypothetical_all_unique_n4_source_members"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    source_candidate_relationship: Literal["alternatives"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    composition_status: Literal["not_established"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    composition_limitation_code: (
        Literal["n4_source_candidates_are_alternatives_not_authored_compound_design"] | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    child_to_parent_refinement_status: Literal["not_established"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    child_to_parent_refinement_limitation_code: (
        Literal["child_to_parent_refinement_rule_not_established"] | None
    ) = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("intervention_atoms")
    @classmethod
    def _atoms_required(
        cls,
        value: tuple[InterventionAtomBinding, ...],
    ) -> tuple[InterventionAtomBinding, ...]:
        if not value:
            raise ValueError("intervention_atoms_missing")
        return value

    @model_validator(mode="after")
    def _candidate_diagnostic_scope_is_complete(self) -> JointSimulationRequest:
        fields = (
            self.candidate_intent,
            self.member_basis,
            self.source_candidate_relationship,
            self.composition_status,
            self.composition_limitation_code,
            self.child_to_parent_refinement_status,
            self.child_to_parent_refinement_limitation_code,
        )
        if not any(value is not None for value in fields):
            return self
        if (
            any(value is None for value in fields)
            or self.candidate_intent != "n4_unique_parent_source_members.v1"
            or self.member_basis != "hypothetical_all_unique_n4_source_members"
            or self.source_candidate_relationship != "alternatives"
            or self.composition_status != "not_established"
            or self.composition_limitation_code
            != "n4_source_candidates_are_alternatives_not_authored_compound_design"
            or self.child_to_parent_refinement_status != "not_established"
            or self.child_to_parent_refinement_limitation_code
            != "child_to_parent_refinement_rule_not_established"
            or self.coupling_graph is not None
        ):
            raise ValueError("joint_simulation_candidate_diagnostic_scope_invalid")
        return self

    @model_validator(mode="after")
    def _paired_program_graph_scope(self) -> JointSimulationRequest:
        if self.program_graph_comparator_profile is not None and (
            self.comparator_profile is not None
            or self.evidence_state is not None
            or not any(plan.engine_kind == "program_graph" for plan in self.engine_plan)
        ):
            raise ValueError("program_graph_paired_comparator_scope_invalid")
        return self

    @model_validator(mode="after")
    def _observed_world_slot_input_scope(self) -> JointSimulationRequest:
        if not self.observed_world_slot_inputs:
            return self
        if self.evidence_state is None:
            raise ValueError("ncm_observed_world_slot_input_evidence_missing")
        try:
            views = world_model_artifact_views(self.world_model_record)
        except (TypeError, ValueError) as exc:
            raise ValueError("ncm_observed_world_slot_input_world_unresolved") from exc
        seen_slots: set[str] = set()
        for binding in self.observed_world_slot_inputs:
            slot = self.world_model_record.slot_binding(binding.target_slot_id)
            matching_plans = [
                plan
                for plan in self.engine_plan
                if plan.engine_kind == "ncm_parallel_worlds"
                and binding.target_slot_id in plan.variable_map
            ]
            if binding.target_slot_id in seen_slots:
                raise ValueError("ncm_observed_world_slot_input_duplicate_target")
            seen_slots.add(binding.target_slot_id)
            if (
                binding.world_model_record_id != self.world_model_record.world_model_record_id
                or binding.world_model_record_content_hash != self.world_model_record.content_hash
                or artifact_ref_identity_key(binding.data_snapshot_ref)
                != artifact_ref_identity_key(views.data_snapshot_ref)
                or artifact_ref_identity_key(binding.input_bindings_ref)
                != artifact_ref_identity_key(views.input_bindings_ref)
                or artifact_ref_identity_key(binding.bound_state_snapshot_ref)
                != artifact_ref_identity_key(views.bound_state_snapshot_ref)
                or slot is None
                or binding.state_path != slot.state_path
                or (
                    binding.state_path is None
                    and (
                        binding.model_state_layout_ref is None
                        or binding.model_state_layout_ref.kind
                        != "foundry.model_scalar_state_layout"
                    )
                )
                or binding.target_unit != slot.unit
                or binding.entity_scope != slot.entity_scope
                or binding.temporal_granularity != slot.temporal_granularity
                or binding.region_or_jurisdiction != self.world_model_record.region_or_jurisdiction
                or binding.population_scope != self.world_model_record.population_scope
                or binding.valid_time_scope != self.world_model_record.valid_time_scope
                or binding.tx_time_scope != self.world_model_record.tx_time_scope
                or binding.resolution != self.world_model_record.resolution
                or self.evidence_state.get(binding.target_slot_id) != binding.value
                or len(matching_plans) != 1
                or matching_plans[0].ncm_spec is None
            ):
                raise ValueError("ncm_observed_world_slot_input_binding_mismatch")
            target_variable = matching_plans[0].variable_map[binding.target_slot_id]
            ncm = matching_plans[0].ncm_spec
            if ncm is None or target_variable not in ncm.endogenous_vars:
                raise ValueError("ncm_observed_world_slot_input_target_unresolved")
        return self


def bind_world_model_observation_to_ncm_evidence(
    store: ArtifactReader,
    request: JointSimulationRequest,
    *,
    target_slot_id: str,
    source_unit: str,
    limits: ModelStateResourceLimits | None = None,
) -> JointSimulationRequest:
    """Bind one selected WMR state scalar to an explicitly named NCM evidence slot.

    This opt-in candidate path reads the selected DataSnapshot and Foundry
    bindings named by the WMR, then obtains the slot value from that exact
    bound state snapshot. It never converts units or chooses a target slot.
    The caller supplies the source unit, which remains consumer-asserted
    because DataSnapshot does not declare a unit on every stored scalar.

    Args:
        store: Reader for the CAS containing the selected WMR inputs.
        request: NCM request that names the same composed world.
        target_slot_id: Exact WMR policy slot to read into NCM evidence.
        source_unit: Caller-declared unit for the selected numeric state value.

    Returns:
        A strictly revalidated request containing the selected value and its
        source views, WMR scope, and explicit unit assertion.

    Raises:
        ValueError: If any selected view, scope, unit, target, or value is not
            established by the request and its WMR.
    """
    if type(target_slot_id) is not str or not target_slot_id.strip():
        raise ValueError("ncm_observed_world_slot_input_target_invalid")
    if type(source_unit) is not str or not source_unit.strip():
        raise ValueError("ncm_observed_world_slot_input_source_unit_invalid")
    try:
        selected_request = JointSimulationRequest.model_validate(request.model_dump(mode="python"))
        record = WorldModelRecord.model_validate(
            selected_request.world_model_record.model_dump(mode="json")
        )
        if selected_request.world_model_record_ref not in {
            record.world_model_record_id,
            record.content_hash,
        }:
            raise ValueError("ncm_observed_world_slot_input_world_ref_mismatch")
        views = world_model_artifact_views(record)
    except (TypeError, ValueError) as exc:
        if str(exc).startswith("ncm_observed_world_slot_input_"):
            raise
        raise ValueError("ncm_observed_world_slot_input_world_unresolved") from exc

    selected_refs = (
        (views.data_snapshot_ref, "fabric.data_snapshot"),
        (views.input_bindings_ref, "foundry.input_bindings"),
        (views.bound_state_snapshot_ref, "foundry.state_snapshot"),
        (views.input_binding_report_ref, "foundry.input_binding_report"),
    )
    for ref, expected_kind in selected_refs:
        if (
            ref.kind != expected_kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            raise ValueError("ncm_observed_world_slot_input_selected_views_required")
        try:
            manifest = store.get_manifest(ref)
            if artifact_ref_for_manifest(manifest) != ref or not store.verify(ref).ok:
                raise ValueError("ncm_observed_world_slot_input_selected_view_unverified")
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError("ncm_observed_world_slot_input_selected_view_unverified") from exc

    try:
        snapshot = DataSnapshot.model_validate(
            load_core_json_artifact(store, views.data_snapshot_ref)
        )
        snapshot_manifest = store.get_manifest(views.data_snapshot_ref)
        data_edges = [edge for edge in snapshot_manifest.inputs if edge.role == "data_ref"]
        if data_edges != [input_ref_from_artifact_ref(snapshot.data_ref, role="data_ref")]:
            raise ValueError("ncm_observed_world_slot_input_snapshot_lineage_mismatch")
        input_bindings = load_input_bindings(store, views.input_bindings_ref)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("ncm_observed_world_slot_input_snapshot_unresolved") from exc
    if (
        artifact_ref_identity_key(input_bindings.data_snapshot_ref)
        != artifact_ref_identity_key(views.data_snapshot_ref)
        or artifact_ref_identity_key(input_bindings.registry_bundle_ref)
        != artifact_ref_identity_key(views.registry_bundle_ref)
        or artifact_ref_identity_key(input_bindings.bound_state_snapshot_ref)
        != artifact_ref_identity_key(views.bound_state_snapshot_ref)
    ):
        raise ValueError("ncm_observed_world_slot_input_binding_lineage_mismatch")

    slot = record.slot_binding(target_slot_id)
    if slot is None or not slot.unit:
        raise ValueError("ncm_observed_world_slot_input_slot_unresolved")
    if source_unit != slot.unit:
        raise ValueError("ncm_observed_world_slot_input_unit_mismatch")
    matching_plans = [
        plan
        for plan in selected_request.engine_plan
        if plan.engine_kind == "ncm_parallel_worlds"
        and target_slot_id in plan.variable_map
        and plan.ncm_spec is not None
        and plan.variable_map[target_slot_id] in plan.ncm_spec.endogenous_vars
    ]
    if len(matching_plans) != 1:
        raise ValueError("ncm_observed_world_slot_input_target_unresolved")
    target_plan = matching_plans[0]
    target_variable = target_plan.variable_map[target_slot_id]
    if sum(variable == target_variable for variable in target_plan.variable_map.values()) != 1:
        raise ValueError("ncm_observed_world_slot_input_target_ambiguous")

    model_state_layout_ref: ArtifactRef | None = None
    model_state_layout_sha256: str | None = None
    model_state_slot_spec_sha256: str | None = None
    try:
        snapshot_contract = StateSnapshot.model_validate(
            load_core_json_artifact(store, views.bound_state_snapshot_ref)
        )
        bound_state: BoundModelState | None = None
        if snapshot_contract.schema_version in {
            StateSnapshot.MODEL_SCALAR_STATE_SCHEMA_VERSION,
            StateSnapshot.MODEL_STATE_SCHEMA_VERSION,
        }:
            bound_state = load_bound_model_state_snapshot(
                store,
                snapshot_ref=views.bound_state_snapshot_ref,
                limits=limits,
            )
            state = bound_state.state
        else:
            state = load_state_snapshot(
                store,
                snapshot_ref=views.bound_state_snapshot_ref,
                limits=limits,
            )

        if slot.state_path is not None:
            value: object = state
            for part in slot.state_path.split("."):
                if not part:
                    raise ValueError("ncm_observed_world_slot_input_state_path_invalid")
                value = value[part] if isinstance(value, Mapping) else getattr(value, part)
            scalar = np.asarray(value)
        else:
            if bound_state is not None and bound_state.agent_boolean_layout is not None:
                boolean_layout = bound_state.agent_boolean_layout
                if artifact_ref_identity_key(
                    boolean_layout.registry_bundle_ref
                ) != artifact_ref_identity_key(views.registry_bundle_ref):
                    raise ValueError("ncm_observed_world_slot_input_registered_registry_mismatch")
                try:
                    boolean_layout.slot(target_slot_id)
                except KeyError:
                    pass
                else:
                    raise ValueError("ncm_observed_world_slot_input_registered_boolean_not_scalar")
            if (
                bound_state is None
                or bound_state.layout is None
                or bound_state.layout_ref is None
                or artifact_ref_identity_key(bound_state.layout.registry_bundle_ref)
                != artifact_ref_identity_key(views.registry_bundle_ref)
            ):
                raise ValueError("ncm_observed_world_slot_input_registered_layout_unresolved")
            registries = load_registry_bundle_content(store, views.registry_bundle_ref)
            slot_spec = registries.slot_registry.slots.get(target_slot_id)
            if (
                slot_spec is None
                or slot_spec.state_path is not None
                or slot_spec.scope is not SlotScope.GLOBAL
                or slot_spec.kind is not SlotKind.STOCK
                or slot_spec.value_type is not SlotValueType.DECIMAL
                or slot_spec.dtype != "float32"
                or slot_spec.shape != []
                or slot_spec.unit is None
                or slot_spec.unit.unit_id != slot.unit
            ):
                raise ValueError("ncm_observed_world_slot_input_registered_slot_not_scalar")
            try:
                scalar = np.asarray(
                    read_model_scalar_state_slot(
                        bound_state,
                        slot_id=target_slot_id,
                        selected_registry_bundle_ref=views.registry_bundle_ref,
                        selected_layout_sha256=bound_state.layout.layout_sha256,
                    )
                )
            except (KeyError, ModelScalarStateAccessError) as exc:
                raise ValueError(
                    "ncm_observed_world_slot_input_registered_slot_unresolved"
                ) from exc
            model_state_layout_ref = bound_state.layout_ref
            model_state_layout_sha256 = bound_state.layout.layout_sha256
            model_state_slot_spec_sha256 = bound_state.layout.slot(target_slot_id).slot_spec_sha256
        if scalar.ndim != 0 or scalar.dtype.kind not in {"i", "u", "f"}:
            raise ValueError("ncm_observed_world_slot_input_value_invalid")
        numeric_value = float(scalar.item())
        if not math.isfinite(numeric_value):
            raise ValueError("ncm_observed_world_slot_input_value_invalid")
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        if str(exc).startswith("ncm_observed_world_slot_input_"):
            raise
        raise ValueError("ncm_observed_world_slot_input_value_unresolved") from exc

    current_evidence = (
        selected_request.evidence_state
        if selected_request.evidence_state is not None
        else selected_request.baseline_state
    )
    existing_evidence = dict(current_evidence)
    world_slot_ids = {row.slot_id for row in record.policy_slot_map}
    for variable in tuple(existing_evidence):
        if _engine_variable(variable, target_plan) != target_variable:
            continue
        if variable in world_slot_ids and variable != target_slot_id:
            raise ValueError("ncm_observed_world_slot_input_evidence_alias_conflict")
        del existing_evidence[variable]
    if any(
        row.target_slot_id == target_slot_id for row in selected_request.observed_world_slot_inputs
    ):
        raise ValueError("ncm_observed_world_slot_input_duplicate_target")

    binding = NCMObservedWorldSlotInput(
        schema_version=(
            "policyos.runtime.ncm_observed_world_slot_input.v1"
            if slot.state_path is not None
            else "policyos.runtime.ncm_observed_world_slot_input.v2"
        ),
        world_model_record_id=record.world_model_record_id,
        world_model_record_content_hash=record.content_hash,
        data_snapshot_ref=views.data_snapshot_ref,
        input_bindings_ref=views.input_bindings_ref,
        bound_state_snapshot_ref=views.bound_state_snapshot_ref,
        target_slot_id=target_slot_id,
        state_path=slot.state_path,
        model_state_layout_ref=model_state_layout_ref,
        model_state_layout_sha256=model_state_layout_sha256,
        model_state_slot_spec_sha256=model_state_slot_spec_sha256,
        value=numeric_value,
        source_unit=source_unit,
        target_unit=slot.unit,
        entity_scope=slot.entity_scope,
        temporal_granularity=slot.temporal_granularity,
        region_or_jurisdiction=record.region_or_jurisdiction,
        population_scope=record.population_scope,
        valid_time_scope=record.valid_time_scope,
        tx_time_scope=record.tx_time_scope,
        resolution=record.resolution,
    )
    existing_evidence[target_slot_id] = numeric_value
    prepared = selected_request.model_copy(
        update={
            "evidence_state": existing_evidence,
            "observed_world_slot_inputs": (*selected_request.observed_world_slot_inputs, binding),
        }
    )
    try:
        return JointSimulationRequest.model_validate(prepared.model_dump(mode="python"))
    except (TypeError, ValueError) as exc:
        raise ValueError("ncm_observed_world_slot_input_request_binding_mismatch") from exc


class EngineDecision(_StrictModel):
    """Registry-derived engine eligibility and selection decision."""

    engine_kind: EngineKind
    objective_ref: str
    decision: EngineDecisionKind
    method_fqn: str | None = None
    equilibrium_semantics: EquilibriumSemantics
    temporal_capability: TemporalCapability = "unsupported"
    output_shape: EngineOutputShape = "unsupported"
    reason: str
    blockers: tuple[str, ...] = ()
    eligibility_source: str = "method_registry"


class ReplicationSample(_StrictModel):
    """One seed-bound selected-engine point before replication aggregation."""

    seed: int
    engine_state: dict[str, Any]
    outcomes: dict[str, float]
    effects: dict[str, float]

    @field_validator("seed", mode="before")
    @classmethod
    def _strict_seed(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("replication_sample_seed_invalid")
        return value

    @field_validator("engine_state", mode="before")
    @classmethod
    def _engine_state_mapping(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            raise ValueError("replication_sample_engine_state_invalid")
        try:
            _replication_engine_state_canonical_bytes(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("replication_sample_engine_state_not_canonical_json") from exc
        return value

    @field_validator("outcomes", "effects", mode="before")
    @classmethod
    def _finite_real_samples(cls, value: object) -> object:
        if not isinstance(value, Mapping) or not value:
            raise ValueError("replication_sample_mapping_missing")
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("replication_sample_key_invalid")
            if isinstance(item, bool) or not isinstance(item, int | float):
                raise ValueError("replication_sample_value_not_real")
            if not math.isfinite(float(item)):
                raise ValueError("replication_sample_value_non_finite")
        return value


class ReplicationSamplingSummary(_StrictModel):
    """Recomputable selected-model Monte Carlo sampling summary for one point."""

    status: Literal["estimated", "standard_error_not_estimated"]
    replicate_count: int = Field(ge=1)
    seeds: tuple[int, ...] = Field(min_length=1)
    samples: tuple[ReplicationSample, ...] = Field(min_length=1)
    outcomes_standard_error: dict[str, float | None]
    effects_standard_error: dict[str, float | None]

    @field_validator("replicate_count", mode="before")
    @classmethod
    def _strict_replicate_count(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("replication_count_invalid")
        return value

    @field_validator("seeds", mode="before")
    @classmethod
    def _strict_distinct_seed_values(cls, value: object) -> object:
        if not isinstance(value, list | tuple) or not value:
            raise ValueError("replication_seeds_missing")
        if any(isinstance(seed, bool) or not isinstance(seed, int) for seed in value):
            raise ValueError("replication_seed_not_integer")
        if len(set(value)) != len(value):
            raise ValueError("replication_seed_duplicate")
        return value

    @field_validator("outcomes_standard_error", "effects_standard_error", mode="before")
    @classmethod
    def _finite_nonnegative_standard_errors(cls, value: object) -> object:
        if not isinstance(value, Mapping) or not value:
            raise ValueError("replication_standard_error_mapping_missing")
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("replication_standard_error_key_invalid")
            if item is None:
                continue
            if isinstance(item, bool) or not isinstance(item, int | float):
                raise ValueError("replication_standard_error_not_real")
            if not math.isfinite(float(item)) or float(item) < 0.0:
                raise ValueError("replication_standard_error_invalid")
        return value

    @model_validator(mode="after")
    def _recompute_sampling_error(self) -> ReplicationSamplingSummary:
        if self.replicate_count != len(self.seeds) or len(self.samples) != self.replicate_count:
            raise ValueError("replication_summary_denominator_mismatch")
        if len(set(self.seeds)) != len(self.seeds):
            raise ValueError("replication_seed_duplicate")
        if tuple(sample.seed for sample in self.samples) != self.seeds:
            raise ValueError("replication_sample_seed_binding_mismatch")
        outcome_keys = set(self.samples[0].outcomes)
        effect_keys = set(self.samples[0].effects)
        if any(
            set(sample.outcomes) != outcome_keys or set(sample.effects) != effect_keys
            for sample in self.samples[1:]
        ):
            raise ValueError("replication_sample_key_mismatch")
        if set(self.outcomes_standard_error) != outcome_keys:
            raise ValueError("replication_outcome_error_key_mismatch")
        if set(self.effects_standard_error) != effect_keys:
            raise ValueError("replication_effect_error_key_mismatch")
        expected_status = (
            "standard_error_not_estimated" if self.replicate_count == 1 else "estimated"
        )
        if self.status != expected_status:
            raise ValueError("replication_sampling_status_mismatch")
        for sample_map, errors in (
            ("outcomes", self.outcomes_standard_error),
            ("effects", self.effects_standard_error),
        ):
            for key, reported in errors.items():
                values = [float(getattr(sample, sample_map)[key]) for sample in self.samples]
                expected = _sample_standard_error(values)
                if expected is None:
                    if reported is not None:
                        raise ValueError("replication_single_draw_error_must_be_unestimated")
                elif reported is None or not math.isclose(
                    float(reported), expected, rel_tol=1e-12, abs_tol=1e-12
                ):
                    raise ValueError("replication_standard_error_recomputation_mismatch")
        return self


def _sample_standard_error(values: Sequence[float]) -> float | None:
    """Return the sample standard error, or None when one draw cannot estimate it."""

    if len(values) < 2:
        return None
    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        estimate = float(np.std(np.asarray(values, dtype=float), ddof=1) / math.sqrt(len(values)))
    smallest_stable_scale = math.sqrt(np.finfo(np.float64).tiny)
    spread = max(values) - min(values)
    if (
        math.isfinite(estimate)
        and (estimate != 0.0 or len(set(values)) == 1)
        and (spread == 0.0 or abs(spread) >= smallest_stable_scale)
    ):
        return estimate
    estimate = float(pstdev(values) / math.sqrt(len(values) - 1))
    if not math.isfinite(estimate):
        raise JointSimulationControllerError("simulation_replication_standard_error_non_finite")
    return estimate


def _finite_mean(values: Sequence[float], *, exact: bool = False) -> float:
    """Use the exact-sum owner for v5; retain ordinary historical rounding."""
    if exact:
        return finite_binary64_mean(values)
    with np.errstate(over="ignore", invalid="ignore"):
        estimate = float(np.mean(np.asarray(values, dtype=float)))
    return estimate if math.isfinite(estimate) else finite_binary64_mean(values)


def _validate_trajectory_sampling(trajectory: SimulationTrajectory) -> None:
    """Reconcile every point's typed summary with the complete replicate set."""

    diagnostics = trajectory.diagnostics
    requested = diagnostics.get("requested_replications")
    actual = diagnostics.get("actual_replications")
    seeds = diagnostics.get("replication_seeds")
    if (
        isinstance(requested, bool)
        or not isinstance(requested, int)
        or isinstance(actual, bool)
        or not isinstance(actual, int)
        or not isinstance(seeds, list | tuple)
        or requested < 1
        or requested != actual
        or actual != len(seeds)
        or any(isinstance(seed, bool) or not isinstance(seed, int) for seed in seeds)
        or len(set(seeds)) != len(seeds)
    ):
        raise ValueError("replication_diagnostics_denominator_invalid")
    for point in trajectory.points:
        summary = point.replication_sampling
        if summary is None:
            raise ValueError("replication_sampling_summary_missing")
        if summary.replicate_count != actual or summary.seeds != tuple(seeds):
            raise ValueError("replication_summary_diagnostics_mismatch")
        sidecar_count = point.engine_state.get("replication_count")
        sidecar_seeds = point.engine_state.get("replication_seeds")
        sidecar_states = point.engine_state.get("replication_engine_states")
        if (
            isinstance(sidecar_count, bool)
            or not isinstance(sidecar_count, int)
            or sidecar_count != actual
            or not isinstance(sidecar_seeds, list | tuple)
            or any(isinstance(seed, bool) or not isinstance(seed, int) for seed in sidecar_seeds)
            or tuple(sidecar_seeds) != tuple(seeds)
            or not isinstance(sidecar_states, list)
            or len(sidecar_states) != actual
            or any(not isinstance(state, Mapping) for state in sidecar_states)
        ):
            raise ValueError("replication_engine_state_denominator_mismatch")
        try:
            sidecar_state_bytes = tuple(
                _replication_engine_state_canonical_bytes(state) for state in sidecar_states
            )
            sample_state_bytes = tuple(
                _replication_engine_state_canonical_bytes(sample.engine_state)
                for sample in summary.samples
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("replication_engine_state_not_canonical_json") from exc
        if sidecar_state_bytes != sample_state_bytes:
            raise ValueError("replication_engine_state_binding_mismatch")
        sample_outcome_keys = set(summary.samples[0].outcomes)
        sample_effect_keys = set(summary.samples[0].effects)
        if sample_outcome_keys != set(point.outcomes) or sample_effect_keys != set(point.effect):
            raise ValueError("replication_summary_output_keys_mismatch")
        for metric, aggregated in (
            ("outcomes", point.outcomes),
            ("effects", point.effect),
        ):
            for key, reported in aggregated.items():
                observed = [float(getattr(sample, metric)[key]) for sample in summary.samples]
                exact = diagnostics.get("numeric_reduction_policy") == "finite_binary64_mean.v1"
                mean = _finite_mean(observed, exact=exact)
                matches = (
                    float(reported) == mean
                    if exact
                    else math.isclose(float(reported), mean, rel_tol=1e-12, abs_tol=1e-12)
                )
                if not math.isfinite(float(reported)) or not matches:
                    raise ValueError("replication_mean_recomputation_mismatch")
                if exact:
                    errors = (
                        summary.outcomes_standard_error
                        if metric == "outcomes"
                        else summary.effects_standard_error
                    )
                    if errors[key] != _sample_standard_error(observed):
                        raise ValueError("replication_standard_error_recomputation_mismatch")


def _replication_summary_for_points(
    replicated_points: Sequence[TrajectoryPoint], seeds: Sequence[int]
) -> ReplicationSamplingSummary:
    """Build a recomputable summary from complete, same-shaped engine outputs."""

    if not replicated_points or len(replicated_points) != len(seeds):
        raise JointSimulationControllerError("simulation_replication_denominator_mismatch")
    if len(set(seeds)) != len(seeds):
        raise JointSimulationControllerError("simulation_replication_seed_duplicate")
    outcome_keys = set(replicated_points[0].outcomes)
    effect_keys = set(replicated_points[0].effect)
    for point in replicated_points:
        if set(point.outcomes) != outcome_keys or set(point.effect) != effect_keys:
            raise JointSimulationControllerError("simulation_replication_output_key_mismatch")
        for values in (point.outcomes, point.effect):
            if any(not math.isfinite(float(value)) for value in values.values()):
                raise JointSimulationControllerError("simulation_replication_output_non_finite")
    samples = tuple(
        ReplicationSample(
            seed=seed,
            engine_state=dict(_json_ready(point.engine_state)),
            outcomes={key: float(point.outcomes[key]) for key in point.outcomes},
            effects={key: float(point.effect[key]) for key in point.effect},
        )
        for point, seed in zip(replicated_points, seeds, strict=True)
    )
    return ReplicationSamplingSummary(
        status="standard_error_not_estimated" if len(samples) == 1 else "estimated",
        replicate_count=len(samples),
        seeds=tuple(seeds),
        samples=samples,
        outcomes_standard_error={
            key: _sample_standard_error([float(sample.outcomes[key]) for sample in samples])
            for key in outcome_keys
        },
        effects_standard_error={
            key: _sample_standard_error([float(sample.effects[key]) for sample in samples])
            for key in effect_keys
        },
    )


class TrajectoryPoint(_StrictModel):
    """One horizon point emitted by a real engine run."""

    step: int
    outcomes: dict[str, float]
    effect: dict[str, float]
    replication_sampling: ReplicationSamplingSummary | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    engine_state: dict[str, Any] = Field(default_factory=dict)


class SemanticProgramGraphReplication(_StrictModel):
    """Exact Foundry step results for one physical ProgramGraph replication."""

    replication_seed: StrictInt
    step_result_refs: tuple[SimulationResultRef, ...] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _require_selected_steps(self) -> SemanticProgramGraphReplication:
        if any(ref.manifest_profile_sha256 is None for ref in self.step_result_refs):
            raise ValueError("semantic_program_graph_step_result_unselected")
        return self


class ProgramGraphPairedBaselineSampleV4(_StrictModel):
    """The actual empty-actuation source chain for one paired replication."""

    replication_seed: StrictInt
    physical_spec_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    physical_work_event_id: str = Field(min_length=1)
    actuation_selection_ref: ArtifactRef
    step_result_refs: tuple[SimulationResultRef, ...] = Field(min_length=1, max_length=64)
    outcomes_by_step: tuple[dict[str, float], ...] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _selected_baseline(self) -> ProgramGraphPairedBaselineSampleV4:
        ref = self.actuation_selection_ref
        if (
            ref.kind != "foundry.program_graph_actuation_selection"
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
            or any(ref.manifest_profile_sha256 is None for ref in self.step_result_refs)
            or len(self.step_result_refs) != len(self.outcomes_by_step)
            or any(
                not values or any(not math.isfinite(value) for value in values.values())
                for values in self.outcomes_by_step
            )
        ):
            raise ValueError("program_graph_paired_baseline_source_invalid")
        return self


class ProgramGraphPairedComparatorV4(_StrictModel):
    """Candidate contrast retaining the complete simulated baseline denominator."""

    schema_version: Literal["policyos.runtime.program_graph_paired_comparator.v4"] = (
        "policyos.runtime.program_graph_paired_comparator.v4"
    )
    authority_purpose: Literal["candidate_simulation_contrast_only"] = (
        "candidate_simulation_contrast_only"
    )
    estimand: Literal["same_seed_compiled_intervention_difference.v4"] = (
        "same_seed_compiled_intervention_difference.v4"
    )
    baseline_scope: Literal["empty_compiled_intervention_subset"] = (
        "empty_compiled_intervention_subset"
    )
    selected_outcomes: tuple[str, ...] = Field(min_length=1)
    steps: tuple[int, ...] = Field(min_length=1, max_length=64)
    samples: tuple[ProgramGraphPairedBaselineSampleV4, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _complete_denominator(self) -> ProgramGraphPairedComparatorV4:
        if (
            len(set(self.selected_outcomes)) != len(self.selected_outcomes)
            or tuple(sorted(set(self.steps))) != self.steps
            or self.steps[0] < 0
            or len({item.replication_seed for item in self.samples}) != len(self.samples)
            or any(
                len(item.step_result_refs) != len(self.steps)
                or any(
                    set(values) != set(self.selected_outcomes) for values in item.outcomes_by_step
                )
                for item in self.samples
            )
        ):
            raise ValueError("program_graph_paired_baseline_denominator_invalid")
        return self


@dataclass(frozen=True, slots=True)
class _SemanticProgramGraphPhysicalUnit:
    """One actual Foundry chain, before projecting a role or an effect."""

    replication_seed: int
    step_result_refs: tuple[SimulationResultRef, ...]
    outcomes_by_step: tuple[dict[str, float], ...]
    engine_states: tuple[dict[str, Any], ...]


class SimulationTrajectory(_StrictModel):
    """Individual, pairwise, or joint trajectory for a concrete atom subset."""

    run_level: RunLevel
    atom_ids: tuple[str, ...]
    engine_kind: EngineKind
    method_fqn: str
    objective_ref: str
    points: tuple[TrajectoryPoint, ...]
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    semantic_program_graph_replications: tuple[SemanticProgramGraphReplication, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


@dataclass(frozen=True, slots=True)
class _InteractionCoverage:
    """Request-wide scope census with observed and complete evidence separated."""

    by_scope: Mapping[tuple[str, tuple[str, ...]], SimulationTrajectory]
    complete_scopes: frozenset[tuple[str, tuple[str, ...]]]
    issues: tuple[str, ...]
    expected_steps: tuple[int, ...]


def _higher_order_residuals(
    request: JointSimulationRequest,
    coverage: _InteractionCoverage,
) -> dict[str, dict[int, float]]:
    """Return joint residuals after individual and pairwise effects."""

    return _higher_order_residuals_from_fields(
        atom_ids=tuple(atom.intervention_id for atom in request.intervention_atoms),
        selected_outcomes=request.selected_outcomes,
        coverage=coverage,
    )


def _checked_interaction_orders(
    request: JointSimulationRequest,
    coverage: _InteractionCoverage,
) -> tuple[int, ...]:
    """Return interaction orders fully backed by the executed trajectory set."""
    atom_ids = tuple(atom.intervention_id for atom in request.intervention_atoms)
    complete_scopes = coverage.complete_scopes
    checked: list[int] = []
    complete_individuals = all(
        ("individual", (atom_id,)) in complete_scopes for atom_id in atom_ids
    )
    if complete_individuals:
        checked.append(1)
    pairs = tuple(itertools.combinations(atom_ids, 2))
    complete_pairs = bool(pairs) and all(
        ("pairwise", tuple(pair)) in complete_scopes for pair in pairs
    )
    if complete_individuals and complete_pairs:
        checked.append(2)
    if (
        len(atom_ids) == 3
        and complete_individuals
        and complete_pairs
        and ("joint", atom_ids) in complete_scopes
    ):
        checked.append(3)
    return tuple(checked)


def _interaction_coverage(
    request: JointSimulationRequest,
    trajectories: Sequence[SimulationTrajectory],
) -> _InteractionCoverage:
    """Index valid requested scopes and report incomplete horizons separately."""

    atom_ids = tuple(atom.intervention_id for atom in request.intervention_atoms)
    return _interaction_coverage_for_fields(
        atom_ids=atom_ids,
        selected_outcomes=request.selected_outcomes,
        expected_steps=request.horizon.steps(),
        trajectories=trajectories,
    )


def _interaction_coverage_for_fields(
    *,
    atom_ids: Sequence[str],
    selected_outcomes: Sequence[str],
    expected_steps: Sequence[int],
    trajectories: Sequence[SimulationTrajectory],
) -> _InteractionCoverage:
    """Recompute requested scope coverage from typed trajectory objects."""

    normalized_atoms = tuple(atom_ids)
    steps = tuple(expected_steps)
    expected = {
        (level, tuple(atom_id for atom_id in subset))
        for level, subset in _atom_subsets_from_ids(normalized_atoms)
    }
    observed: dict[tuple[str, tuple[str, ...]], list[SimulationTrajectory]] = {}
    for trajectory in trajectories:
        key = (trajectory.run_level, tuple(trajectory.atom_ids))
        observed.setdefault(key, []).append(trajectory)

    issues: list[str] = []
    if len(set(normalized_atoms)) != len(normalized_atoms):
        issues.append("requested_atom_ids_not_unique")
    index: dict[tuple[str, tuple[str, ...]], SimulationTrajectory] = {}
    complete_scopes: set[tuple[str, tuple[str, ...]]] = set()
    for key in sorted(expected):
        matches = observed.get(key, [])
        if len(matches) != 1:
            issues.append(
                "trajectory_missing:" + key[0] + ":" + ",".join(key[1])
                if not matches
                else "trajectory_duplicate:" + key[0] + ":" + ",".join(key[1])
            )
            continue
        trajectory = matches[0]
        point_steps = tuple(point.step for point in trajectory.points)
        if len(point_steps) != len(set(point_steps)):
            issues.append("horizon_incomplete:" + key[0] + ":" + ",".join(key[1]))
            continue
        horizon_complete = (
            set(point_steps) == set(steps)
            and trajectory.diagnostics.get("row_contract") != "not_established"
        )
        valid_points = True
        for point in trajectory.points:
            for outcome in selected_outcomes:
                if outcome not in point.outcomes or outcome not in point.effect:
                    valid_points = False
                    break
                try:
                    finite = np.isfinite(float(point.outcomes[outcome])) and np.isfinite(
                        float(point.effect[outcome])
                    )
                except (TypeError, ValueError, OverflowError):
                    finite = False
                if not finite:
                    valid_points = False
                    break
            if not valid_points:
                break
        if not valid_points:
            issues.append("selected_outcome_incomplete:" + key[0] + ":" + ",".join(key[1]))
            continue
        index[key] = trajectory
        if horizon_complete:
            complete_scopes.add(key)
        else:
            issues.append("horizon_incomplete:" + key[0] + ":" + ",".join(key[1]))
    for key in observed.keys() - expected:
        issues.append("trajectory_scope_unrequested:" + key[0] + ":" + ",".join(key[1]))
    return _InteractionCoverage(
        by_scope=index,
        complete_scopes=frozenset(complete_scopes),
        issues=tuple(sorted(issues)),
        expected_steps=steps,
    )


def _atom_subsets_from_ids(
    atom_ids: Sequence[str],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Return exactly the individual, pairwise, and all-joint scopes for the request."""

    normalized = tuple(atom_ids)
    return tuple(
        [("individual", (atom_id,)) for atom_id in normalized]
        + [("pairwise", pair) for pair in itertools.combinations(normalized, 2)]
        + [("joint", normalized)]
    )


def _replication_stride(request: JointSimulationRequest) -> int:
    """Separate roots only for engines that add a time coordinate to each seed."""
    if (
        request.replications <= 1
        or request.horizon.start == request.horizon.end
        or request._historical_step_seeds
    ):
        return 1
    kinds = {plan.engine_kind for plan in request.engine_plan}
    per_step = {"program_graph", "system_dynamics"}
    if not kinds.intersection(per_step):
        return 1
    if not kinds.issubset(per_step):
        selection = JointSimulationHorizonController()._select_engine(request)
        if (
            selection.decision.decision != "selected"
            or selection.decision.engine_kind not in per_step
        ):
            return 1
    return request.horizon.end - request.horizon.start + 1


def _replication_seeds(request: JointSimulationRequest) -> tuple[int, ...]:
    """Reserve disjoint step ranges while keeping paired runs on identical streams."""
    stride = _replication_stride(request)
    first = int(request.seed)
    last = first + (request.replications - 1) * stride
    # The graph backend may consume just the low 32 bits of a scalar root.
    # Never silently wrap a multi-step schedule into an overlapping range.
    if stride > 1 and (first < 0 or last + request.horizon.end >= 1 << 32):
        raise JointSimulationControllerError("n5_step_seed_space_exhausted")
    return tuple(first + index * stride for index in range(int(request.replications)))


def _effective_evidence_state(
    request: JointSimulationRequest,
) -> tuple[dict[str, float], Literal["explicit_evidence_state", "legacy_baseline_state_compat"]]:
    """Resolve the exact NCM input and preserve whether compatibility fallback applied."""

    if request.evidence_state is None:
        return request.baseline_state, "legacy_baseline_state_compat"
    return request.evidence_state, "explicit_evidence_state"


def _validate_ncm_comparator_request(request: JointSimulationRequest) -> None:
    """Validate an opt-in profile even if model_copy bypassed model validation."""
    profile = request.comparator_profile
    if profile is None:
        return
    if type(profile) is not NCMConditionalComparatorProfile:
        raise JointSimulationControllerError("ncm_comparator_profile_invalid")
    try:
        NCMConditionalComparatorProfile.model_validate(profile.model_dump(mode="python"))
        valid_evidence = request.evidence_state is not None and all(
            math.isfinite(float(value)) for value in request.evidence_state.values()
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise JointSimulationControllerError("ncm_comparator_profile_invalid") from exc
    if (
        not valid_evidence
        or len(request.horizon.steps()) != 1
        or len(set(request.selected_outcomes)) != len(request.selected_outcomes)
        or set(profile.outcome_units) != set(request.selected_outcomes)
    ):
        raise JointSimulationControllerError("ncm_comparator_request_binding_invalid")


def _ncm_comparator_input(request: JointSimulationRequest, plan: EnginePlan) -> NCMQueryData:
    """Construct the typed no-op query actually consumed by the selected method."""
    if request.evidence_state is None or plan.ncm_spec is None:
        raise JointSimulationControllerError("ncm_comparator_request_binding_invalid")
    return NCMQueryData(
        ncm_spec=plan.ncm_spec,
        evidence=_resolved_ncm_evidence(request.evidence_state, plan),
        interventions=[{}],
        query_vars=[_engine_variable(outcome, plan) for outcome in request.selected_outcomes],
        n_samples=1,
    )


def _resolved_ncm_evidence(evidence: Mapping[str, float], plan: EnginePlan) -> dict[str, float]:
    """Coalesce equal mapped evidence, never choose a conflicting alias by order."""
    resolved: dict[str, float] = {}
    for variable, raw in evidence.items():
        target = _engine_variable(variable, plan)
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise JointSimulationControllerError("ncm_evidence_invalid") from exc
        if not math.isfinite(value):
            raise JointSimulationControllerError("ncm_evidence_invalid")
        if target in resolved and resolved[target] != value:
            raise JointSimulationControllerError("ncm_evidence_alias_conflict")
        resolved[target] = value
    return resolved


def _ncm_comparator_request_projection(
    request: JointSimulationRequest, plan: EnginePlan, decision: EngineDecision
) -> dict[str, Any]:
    """Bind the bounded estimand to the complete selected plan and request scope."""
    profile = request.comparator_profile
    if profile is None or decision.method_fqn is None:
        raise JointSimulationControllerError("ncm_comparator_request_binding_invalid")
    projection = {
        "world_model_record_ref": request.world_model_record_ref,
        "world_model_record_content_hash": request.world_model_record.content_hash,
        "engine_plan": plan.model_dump(mode="json"),
        "method_fqn": decision.method_fqn,
        "horizon": request.horizon.model_dump(mode="json"),
        "intervention_atoms": [atom.model_dump(mode="json") for atom in request.intervention_atoms],
        "selected_outcomes": list(request.selected_outcomes),
        "outcome_units": dict(profile.outcome_units),
        "outcome_units_status": "declared_candidate_not_independently_grounded",
        "evidence_state": dict(request.evidence_state or {}),
        "replication_seeds": list(_replication_seeds(request)),
    }
    if request.observed_world_slot_inputs:
        projection["observed_world_slot_inputs"] = [
            item.model_dump(mode="json") for item in request.observed_world_slot_inputs
        ]
    return projection


def _ncm_numeric_contract_from_binding(binding: Mapping[str, Any]) -> dict[str, Any]:
    """Derive the bounded arithmetic law from the selected symbolic model and atoms."""
    from polisyos.runtime.quality.ncm_numeric_profile import (
        NCMNumericProfileUnsupportedError,
        build_ncm_interaction_numeric_contract,
    )

    def unsupported() -> None:
        raise NCMNumericProfileUnsupportedError("ncm_numeric_model_profile_unsupported")

    plan = EnginePlan.model_validate(binding["engine_plan"])
    outcomes = binding["selected_outcomes"]
    if (
        plan.engine_kind != "ncm_parallel_worlds"
        or plan.ncm_spec is None
        or plan.ncm_spec.scm_spec is not None
        or not plan.ncm_spec.is_acyclic
        or not isinstance(outcomes, list)
        or len(outcomes) != 1
    ):
        unsupported()
    from polisyos.foundry.methods.causal import NCMEngineMethod

    if binding.get("method_fqn") != NCMEngineMethod.signature.fqn:
        unsupported()
    outcome = outcomes[0]
    spec = plan.ncm_spec
    if spec is None:
        unsupported()
    engine_outcome = _engine_variable(outcome, plan)
    equations = {equation.variable: equation for equation in spec.structural_equations}
    equation = equations.get(engine_outcome)
    if equation is None or equation.equation_type != "nonlinear":
        unsupported()
    parents = tuple(equation.parents)
    evidence = _resolved_ncm_evidence(binding["evidence_state"], plan)
    if (
        engine_outcome not in evidence
        or not parents
        or any(parent not in evidence or evidence[parent] != 0.0 for parent in parents)
    ):
        unsupported()
    bounded_equations = [equation]
    noise_variables = [equation.exogenous]
    for parent in parents:
        root = equations.get(parent)
        if (
            root is None
            or root.parents
            or root.equation_type != "linear"
            or root.equation_params.get("intercept", 0.0) != 0.0
            or root.equation_params.get("coefficients", {})
        ):
            unsupported()
        bounded_equations.append(root)
        noise_variables.append(root.exogenous)
    if len(set(noise_variables)) != len(noise_variables):
        unsupported()
    for bounded in bounded_equations:
        matches = [item for item in spec.exogenous_specs if item.variable == bounded.exogenous]
        if (
            len(matches) != 1
            or matches[0].associated_endogenous != bounded.variable
            or matches[0].is_shared
            or matches[0].shared_with
        ):
            unsupported()
    expression = equation.equation_params.get("noise_expression") or equation.equation_params.get(
        "symbolic_expression"
    )
    if not isinstance(expression, str):
        unsupported()
    atoms = tuple(
        InterventionAtomBinding.model_validate(item) for item in binding["intervention_atoms"]
    )
    scopes = [
        (
            role,
            tuple(atom.intervention_id for atom in subset),
            _ncm_intervention(subset, plan),
        )
        for role, subset in _atom_subsets(atoms)
    ]
    contract = build_ncm_interaction_numeric_contract(
        expression=expression,
        outcome_unit=binding["outcome_units"][outcome],
        observed_noise=evidence[engine_outcome],
        parent_names=parents,
        scopes=scopes,
    )
    return {**contract, "outcome": outcome}


def _within_numeric_envelope(value: object, descriptor: Mapping[str, Any]) -> bool:
    """Compare a retained binary64 value to an exact rational and outward bound."""
    if type(value) not in (int, float) or not math.isfinite(value):
        return False
    try:
        ideal = descriptor["ideal"]
        expected = Fraction(ideal["numerator"], ideal["denominator"])
        bound = Fraction.from_float(float(descriptor["absolute_roundoff_bound"]))
        return abs(Fraction.from_float(float(value)) - expected) <= bound
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return False


def _evaluate_ncm_numeric_contract(
    contract: Mapping[str, Any],
    trajectories: Sequence[SimulationTrajectory],
    comparator_samples: Sequence[Mapping[str, Any]],
    interaction_terms: Sequence[InteractionTerm],
    higher_order_residuals: Mapping[str, Mapping[int, float]],
) -> Literal["additive", "non_additive", "unsupported"] | None:
    """Reconcile all actual paired samples and residuals against the pre-run law."""
    outcome = contract["outcome"]
    scopes = contract["scopes"]
    baseline = scopes[0]
    if not comparator_samples or any(
        sample["outcomes"][outcome] != contract["observed_noise"]
        or not _within_numeric_envelope(sample["outcomes"][outcome], baseline["endpoint"])
        for sample in comparator_samples
    ):
        return None
    by_scope = {(item.run_level, item.atom_ids): item for item in trajectories}
    for scope in scopes[1:]:
        trajectory = by_scope.get((scope["role"], tuple(scope["atom_ids"])))
        if trajectory is None or len(trajectory.points) != 1:
            return None
        point = trajectory.points[0]
        sampling = point.replication_sampling
        if sampling is None or not sampling.samples:
            return None
        if any(
            sample.engine_state.get("intervention") != scope["interventions"]
            or not _within_numeric_envelope(sample.outcomes[outcome], scope["endpoint"])
            or not _within_numeric_envelope(sample.effects[outcome], scope["effect"])
            for sample in sampling.samples
        ):
            return None
        # This bounded profile covers deterministic duplicate endpoints only.
        if any(
            sample.outcomes != sampling.samples[0].outcomes
            or sample.effects != sampling.samples[0].effects
            for sample in sampling.samples[1:]
        ) or (
            point.outcomes != sampling.samples[0].outcomes
            or point.effect != sampling.samples[0].effects
        ):
            return None
    terms = {(item.outcome, item.atom_ids): item for item in interaction_terms}
    nonzero = False
    for residual in contract["residuals"]:
        if residual["kind"] == "pairwise":
            term = terms.get((outcome, tuple(residual["atom_ids"])))
            if term is None or len(term.by_step) != 1:
                return None
            observed = next(iter(term.by_step.values()))
        else:
            by_step = higher_order_residuals.get(outcome, {})
            if len(by_step) != 1:
                return None
            observed = next(iter(by_step.values()))
        if not _within_numeric_envelope(observed, residual):
            return None
        ideal = Fraction(residual["ideal"]["numerator"], residual["ideal"]["denominator"])
        bound = float(residual["absolute_roundoff_bound"])
        if ideal:
            if abs(observed) <= bound or (observed > 0) != (ideal > 0):
                return "unsupported"
            nonzero = True
    if nonzero:
        return "non_additive"
    return "unsupported" if len(contract["atom_ids"]) >= 4 else "additive"


def _physical_run_ref(
    request: JointSimulationRequest,
    plan: EnginePlan,
    decision: EngineDecision,
    subset: Sequence[InterventionAtomBinding],
) -> str:
    """Content-bind the physical run specification used by role reuse."""

    evidence_state, evidence_source = _effective_evidence_state(request)
    runtime_refs = {
        name: str(getattr(plan, name))
        for name in ("program_graph_ref", "exec_plan_ref", "program_base_ref")
        if getattr(plan, name) is not None
    }
    payload = {
        "world_model_record_ref": request.world_model_record_ref,
        "world_model_record_content_hash": request.world_model_record.content_hash,
        "engine_kind": decision.engine_kind,
        "method_fqn": decision.method_fqn,
        "objective_ref": plan.objective_ref,
        "horizon": request.horizon.model_dump(mode="json"),
        "selected_outcomes": list(request.selected_outcomes),
        "seed": int(request.seed),
        "replications": int(request.replications),
        "replication_seeds": list(_replication_seeds(request)),
        "evidence_state": _json_ready(evidence_state),
        "evidence_source": evidence_source,
        "plan": _physical_plan_identity(plan),
        "runtime_refs": runtime_refs,
        "atoms": [atom.model_dump(mode="json") for atom in subset],
    }
    if request.observed_world_slot_inputs:
        payload["observed_world_slot_inputs"] = [
            item.model_dump(mode="json") for item in request.observed_world_slot_inputs
        ]
    if request.program_graph_comparator_profile is not None:
        payload["program_graph_comparator_profile"] = (
            request.program_graph_comparator_profile.model_dump(mode="json")
        )
    return gy_content_hash(payload)


def _planned_physical_units(
    request: JointSimulationRequest, plan: EnginePlan, decision: EngineDecision
) -> tuple[tuple[str, int], ...]:
    """Derive the complete unique physical denominator before executing a role."""
    specs = {
        _physical_spec_digest(_physical_run_ref(request, plan, decision, subset))
        for _role, subset in _atom_subsets(request.intervention_atoms)
    }
    if (
        request.comparator_profile is not None
        or request.program_graph_comparator_profile is not None
    ):
        specs.add(_physical_spec_digest(_physical_run_ref(request, plan, decision, ())))
    return tuple(sorted((spec, seed) for spec in specs for seed in _replication_seeds(request)))


@dataclass(frozen=True, slots=True)
class _PairedProgramGraphUnitSelection:
    """Operation-local selection emitted and resolved by the Foundry owner."""

    atom_indices: tuple[int, ...]
    physical_spec_ref: str
    actuation_selection_ref: ArtifactRef
    selected_intervention_ids: tuple[str, ...]
    active_apply_node_ids: tuple[str, ...]
    inactive_apply_node_ids: tuple[str, ...]


def _paired_program_graph_subsets(
    request: JointSimulationRequest,
) -> tuple[tuple[tuple[int, ...], tuple[InterventionAtomBinding, ...]], ...]:
    """Name physical roles by their request positions, not provenance hashes."""
    by_ids: dict[tuple[str, ...], tuple[tuple[int, ...], tuple[InterventionAtomBinding, ...]]] = {
        (): ((), ())
    }
    indices = {atom.intervention_id: index for index, atom in enumerate(request.intervention_atoms)}
    if len(indices) != len(request.intervention_atoms):
        raise JointSimulationControllerError("program_graph_paired_atom_inventory_invalid")
    for _role, subset in _atom_subsets(request.intervention_atoms):
        key = tuple(sorted(atom.intervention_id for atom in subset))
        by_ids.setdefault(key, (tuple(sorted(indices[item] for item in key)), tuple(subset)))
    return tuple(sorted(by_ids.values(), key=lambda item: item[0]))


def _prepare_paired_program_graph_unit_selections(
    request: JointSimulationRequest, plan: EnginePlan, decision: EngineDecision
) -> tuple[_PairedProgramGraphUnitSelection, ...]:
    """Persist exact physical selectors through the single canonical binder."""
    from polisyos.core.artifacts import artifact_ref_identity_key
    from polisyos.foundry.execute import (
        create_program_graph_actuation_selection,
        resolve_program_graph_actuation,
    )

    if (
        type(request.program_graph_comparator_profile) is not ProgramGraphPairedComparatorProfileV4
        or decision.engine_kind != "program_graph"
        or plan.program_graph_ref is None
        or plan.exec_plan_ref is None
        or plan.program_semantic_input_bindings_ref is None
    ):
        raise JointSimulationControllerError("program_graph_paired_input_not_established")
    selections = []
    for indices, subset in _paired_program_graph_subsets(request):
        selected_ids = tuple(sorted(atom.intervention_id for atom in subset))
        ref = create_program_graph_actuation_selection(
            plan.program_store,
            program_ref=plan.program_graph_ref,
            exec_plan_ref=plan.exec_plan_ref,
            selected_intervention_ids=selected_ids,
        )
        resolved = resolve_program_graph_actuation(
            plan.program_store,
            program_ref=plan.program_graph_ref,
            exec_plan_ref=plan.exec_plan_ref,
            actuation_selection_ref=ref,
        )
        if (
            resolved.selection_ref is None
            or artifact_ref_identity_key(resolved.selection_ref) != artifact_ref_identity_key(ref)
            or resolved.selected_intervention_ids != selected_ids
        ):
            raise JointSimulationControllerError(
                "program_graph_paired_actuation_selection_mismatch"
            )
        selections.append(
            _PairedProgramGraphUnitSelection(
                atom_indices=indices,
                physical_spec_ref=_physical_spec_digest(
                    _physical_run_ref(request, plan, decision, subset)
                ),
                actuation_selection_ref=ref,
                selected_intervention_ids=selected_ids,
                active_apply_node_ids=resolved.active_apply_node_ids,
                inactive_apply_node_ids=resolved.inactive_apply_node_ids,
            )
        )
    return tuple(selections)


def _semantic_unit_execute_request(
    selected: _SelectedSemanticProgramGraphInput, actuation_selection_ref: ArtifactRef | None
) -> ExecuteRequest:
    """Keep the semantic invocation fixed while selecting explicit actuation."""
    if actuation_selection_ref is None:
        return selected.request
    return ExecuteRequest.model_validate(
        {
            **selected.request.model_dump(mode="python"),
            "schema_version": "1.1",
            "actuation_selection_ref": actuation_selection_ref,
        }
    )


def _physical_plan_identity(plan: EnginePlan) -> dict[str, Any]:
    """Preserve legacy JSON plans and bind NumPy dtype, shape, and full contents."""

    def contains_numpy(value: object) -> bool:
        if isinstance(value, np.ndarray | np.generic):
            return True
        if isinstance(value, BaseModel):
            return any(
                contains_numpy(getattr(value, name))
                for name, field in type(value).model_fields.items()
                if field.exclude is not True
            )
        if isinstance(value, Mapping):
            return any(contains_numpy(item) for item in value.values())
        if isinstance(value, tuple | list):
            return any(contains_numpy(item) for item in value)
        return False

    seen: set[int] = set()
    arrays: list[np.ndarray] = []

    def reject_aliases(value: object) -> None:
        if isinstance(value, BaseModel):
            for name in type(value).model_fields:
                if type(value).model_fields[name].exclude is not True:
                    reject_aliases(getattr(value, name))
        elif (
            (isinstance(value, Mapping) and type(value) is not dict)
            or (isinstance(value, list) and type(value) is not list)
            or (isinstance(value, tuple) and type(value) is not tuple)
            or (isinstance(value, np.ndarray) and type(value) is not np.ndarray)
        ):
            raise JointSimulationControllerError("n5_plan_container_type_unsupported")
        elif isinstance(value, dict | list | np.ndarray):
            if id(value) in seen:
                raise JointSimulationControllerError("n5_plan_mutable_alias_unsupported")
            seen.add(id(value))
            if isinstance(value, np.ndarray):
                if any(np.may_share_memory(value, prior) for prior in arrays):
                    raise JointSimulationControllerError("n5_plan_mutable_alias_unsupported")
                arrays.append(value)
            else:
                children = value.values() if isinstance(value, dict) else value
                for item in children:
                    reject_aliases(item)
        elif isinstance(value, tuple):
            for item in value:
                reject_aliases(item)

    # Only these live inputs are writable by the state adapters. Inspect them
    # before Pydantic's dump can copy container topology; read-only model
    # metadata may legitimately use other immutable container types.
    for name in (
        "coupled_state",
        "coupled_params",
        "system_dynamics_state",
        "system_dynamics_params",
        "system_dynamics_state_overrides_by_atom",
        "program_parameter_overrides_by_atom",
    ):
        reject_aliases(getattr(plan, name))

    def contains_state_tuple(value: object) -> bool:
        if isinstance(value, tuple):
            return True
        if isinstance(value, Mapping):
            return any(contains_state_tuple(item) for item in value.values())
        if isinstance(value, list):
            return any(contains_state_tuple(item) for item in value)
        return False

    typed_state = any(
        contains_state_tuple(getattr(plan, name))
        for name in (
            "coupled_state",
            "coupled_params",
            "system_dynamics_state",
            "system_dynamics_params",
            "system_dynamics_state_overrides_by_atom",
            "program_parameter_overrides_by_atom",
        )
    )
    if not contains_numpy(plan) and not typed_state:
        return plan.model_dump(mode="json")

    def encode(value: object) -> object:
        if isinstance(value, NCMSpec):
            try:
                return {"type": "ncm_model_json", "value": value.model_dump(mode="json")}
            except (TypeError, ValueError) as exc:
                raise JointSimulationControllerError("n5_plan_ncm_model_not_serializable") from exc
        if isinstance(value, BaseModel):
            return {
                "type": "model",
                "model": f"{type(value).__module__}.{type(value).__qualname__}",
                "fields": [
                    [name, encode(getattr(value, name))]
                    for name, field in type(value).model_fields.items()
                    if field.exclude is not True
                    and not (
                        name == "program_semantic_input_bindings_ref"
                        and getattr(value, name) is None
                    )
                ],
            }
        if isinstance(value, np.ndarray | np.generic):
            array = np.asarray(value)
            if array.dtype.hasobject or array.dtype.kind not in "biuf":
                raise JointSimulationControllerError("n5_plan_array_dtype_unsupported")
            digest = hashlib.sha256()
            for chunk in np.nditer(
                array,
                flags=["external_loop", "buffered", "zerosize_ok"],
                order="C",
                buffersize=8192,
            ):
                digest.update(chunk.tobytes())
            return {
                "type": "numpy_scalar" if isinstance(value, np.generic) else "ndarray",
                "dtype": array.dtype.str,
                "shape": list(array.shape),
                "sha256": digest.hexdigest(),
            }
        if isinstance(value, Mapping):
            if any(type(key) is not str for key in value):
                raise JointSimulationControllerError("n5_plan_mapping_key_unsupported")
            return {
                "type": "mapping",
                "items": [[key, encode(item)] for key, item in sorted(value.items())],
            }
        if isinstance(value, tuple | list):
            return {"type": type(value).__name__, "items": [encode(item) for item in value]}
        if value is None or type(value) in {bool, int, float, str}:
            return {"type": type(value).__name__, "value": value}
        raise JointSimulationControllerError("n5_plan_value_not_serializable")

    return {"encoding": "n5_numpy_plan.v1", "plan": encode(plan)}


def _physical_spec_digest(physical_run_ref: object) -> str:
    """Project a canonical SHA-256 run ref to the v1 work observation digest.

    The Core identifier parser supplies the existing SHA-256 grammar; parsing
    a run ref here does not claim that a CAS artifact exists for this digest.
    """
    if type(physical_run_ref) is not str:
        raise JointSimulationControllerError("n5_physical_run_ref_invalid")
    try:
        parsed = ArtifactID.model_validate(physical_run_ref)
    except (TypeError, ValueError) as exc:
        raise JointSimulationControllerError("n5_physical_run_ref_invalid") from exc
    if str(parsed) != physical_run_ref:
        raise JointSimulationControllerError("n5_physical_run_ref_invalid")
    return parsed.hex


def _physical_invocation_binding(
    invocation_id: str, physical_spec_ref: str, seed: int
) -> tuple[str, str]:
    """Bind a unique call attempt to its exact physical specification and seed."""
    request_digest = hashlib.sha256(
        to_canonical_bytes(
            {
                "schema": "policyos.runtime.n5_physical_attempt.v1",
                "invocation_id": invocation_id,
                "physical_spec_ref": physical_spec_ref,
                "effective_seed": seed,
            }
        )
    ).hexdigest()
    operation_id = hashlib.sha256(
        to_canonical_bytes(
            {"schema": "policyos.runtime.n5_invocation_operation.v1", "request": request_digest}
        )
    ).hexdigest()
    return operation_id, request_digest


def _contains_negative_zero(value: object) -> bool:
    """Detect a value the selected Core .2 writer cannot preserve losslessly."""
    if isinstance(value, BaseModel):
        return _contains_negative_zero(value.model_dump(mode="json"))
    if isinstance(value, float | np.floating):
        return value == 0.0 and bool(np.signbit(value))
    if isinstance(value, np.ndarray):
        return value.dtype.kind == "f" and bool(np.any((value == 0) & np.signbit(value)))
    if isinstance(value, Mapping):
        return any(_contains_negative_zero(item) for item in value.values())
    if isinstance(value, tuple | list):
        return any(_contains_negative_zero(item) for item in value)
    return False


def _aggregate_replicated_trajectory(
    trajectories: Sequence[SimulationTrajectory],
    seeds: Sequence[int],
    physical_run_ref: str,
) -> SimulationTrajectory:
    """Average equal-shaped replicate trajectories while preserving diagnostics."""

    if not trajectories:
        raise JointSimulationControllerError("simulation_replications_missing")
    first = trajectories[0]
    if len(trajectories) != len(seeds) or len(set(seeds)) != len(seeds):
        raise JointSimulationControllerError("simulation_replication_denominator_mismatch")
    if any(
        trajectory.run_level != first.run_level
        or trajectory.atom_ids != first.atom_ids
        or trajectory.engine_kind != first.engine_kind
        or trajectory.method_fqn != first.method_fqn
        or trajectory.objective_ref != first.objective_ref
        or len(trajectory.points) != len(first.points)
        for trajectory in trajectories[1:]
    ):
        raise JointSimulationControllerError("simulation_replication_shape_mismatch")

    points: list[TrajectoryPoint] = []
    for point_index, first_point in enumerate(first.points):
        replicated_points = [trajectory.points[point_index] for trajectory in trajectories]
        if any(point.step != first_point.step for point in replicated_points):
            raise JointSimulationControllerError("simulation_replication_step_mismatch")
        if any(
            set(point.outcomes) != set(first_point.outcomes)
            or set(point.effect) != set(first_point.effect)
            for point in replicated_points[1:]
        ):
            raise JointSimulationControllerError("simulation_replication_output_key_mismatch")
        for point in replicated_points:
            if any(
                not math.isfinite(float(value))
                for values in (point.outcomes, point.effect)
                for value in values.values()
            ):
                raise JointSimulationControllerError("simulation_replication_output_non_finite")
        outcomes = {
            outcome: _finite_mean(
                [point.outcomes[outcome] for point in replicated_points], exact=True
            )
            for outcome in first_point.outcomes
        }
        effects = {
            outcome: _finite_mean(
                [point.effect[outcome] for point in replicated_points], exact=True
            )
            for outcome in first_point.effect
        }
        sampling = _replication_summary_for_points(replicated_points, seeds)
        points.append(
            TrajectoryPoint(
                step=first_point.step,
                outcomes=outcomes,
                effect=effects,
                replication_sampling=sampling,
                engine_state={
                    **dict(_json_ready(first_point.engine_state)),
                    "replication_count": len(replicated_points),
                    "replication_seeds": list(seeds),
                    "replication_engine_states": [
                        _json_ready(point.engine_state) for point in replicated_points
                    ],
                },
            )
        )
    diagnostics = {
        **first.diagnostics,
        "requested_replications": len(seeds),
        "actual_replications": len(trajectories),
        "replication_seeds": list(seeds),
        "physical_run_ref": physical_run_ref,
        "numeric_reduction_policy": "finite_binary64_mean.v1",
    }
    if any("method_execution_sources" in trajectory.diagnostics for trajectory in trajectories):
        diagnostics["replication_method_execution_sources"] = [
            trajectory.diagnostics.get("method_execution_sources", [])
            for trajectory in trajectories
        ]
    semantic_replications = tuple(
        item
        for trajectory in trajectories
        for item in trajectory.semantic_program_graph_replications
    )
    if semantic_replications and tuple(item.replication_seed for item in semantic_replications) != (
        tuple(seeds)
    ):
        raise JointSimulationControllerError("semantic_program_graph_replication_scope_mismatch")
    return first.model_copy(
        update={
            "points": tuple(points),
            "diagnostics": diagnostics,
            "semantic_program_graph_replications": semantic_replications,
        }
    )


class PhysicalSimulationWorkObservation(_StrictModel):
    """One observed physical invocation, separately from money and scientific proof."""

    schema_version: Literal["policyos.runtime.physical_simulation_work.v1"] = (
        "policyos.runtime.physical_simulation_work.v1"
    )
    invocation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    event_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    physical_spec_ref: str = Field(pattern=r"^[a-f0-9]{64}$")
    effective_seed: int = Field(strict=True)
    status: Literal["completed", "failed"]
    started_at: datetime
    completed_at: datetime
    duration_seconds: float = Field(ge=0.0, allow_inf_nan=False)
    work_units: Literal[1] = 1
    work_unit: Literal["physical_simulation_invocation"] = "physical_simulation_invocation"
    observation_basis: Literal["in_process_call_boundary"] = "in_process_call_boundary"
    scientific_authenticity: Literal["not_established"] = "not_established"
    usd_cost: None = None
    usd_cost_status: Literal["not_established"] = "not_established"
    budget_status: Literal["current_owner_checked", "not_established"]
    budget_source_basis_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    error_type: str | None = None
    error_code: str | None = Field(default=None, exclude_if=lambda value: value is None)
    error_context: dict[str, str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    invocation_quota_operation_id: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda value: value is None
    )
    invocation_quota_request_digest: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda value: value is None
    )
    invocation_quota_profile_digest: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda value: value is None
    )
    invocation_quota_purpose: Literal["standard", "diagnostic", "counterevidence"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    invocation_quota_status: Literal["completed", "failed", "unknown"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _work_observation_binding(self) -> PhysicalSimulationWorkObservation:
        if (self.budget_status == "current_owner_checked") != (
            self.budget_source_basis_digest is not None
        ):
            raise ValueError("physical_work_budget_source_mismatch")
        if (self.status == "failed") != (self.error_type is not None):
            raise ValueError("physical_work_error_binding_mismatch")
        if (self.error_code is not None and self.status != "failed") or (
            self.error_context is not None and self.error_code is None
        ):
            raise ValueError("physical_work_error_cause_binding_mismatch")
        quota = (
            self.invocation_quota_operation_id,
            self.invocation_quota_request_digest,
            self.invocation_quota_profile_digest,
            self.invocation_quota_purpose,
            self.invocation_quota_status,
        )
        if any(item is not None for item in quota):
            if any(item is None for item in quota):
                raise ValueError("physical_work_invocation_quota_incomplete")
            operation_id, request_digest = _physical_invocation_binding(
                self.invocation_id, self.physical_spec_ref, self.effective_seed
            )
            if (self.invocation_quota_operation_id, self.invocation_quota_request_digest) != (
                operation_id,
                request_digest,
            ):
                raise ValueError("physical_work_invocation_quota_binding_mismatch")
            if self.invocation_quota_status not in {self.status, "unknown"}:
                raise ValueError("physical_work_invocation_quota_status_mismatch")
        return self


def _safe_work_cause(error: Exception | None) -> tuple[str | None, dict[str, str] | None]:
    """Retain only selected structured controller causes, never exception text."""
    if error is None:
        return None, None

    from polisyos.foundry.coupling import PairedMonteCarloNumericalError
    from polisyos.runtime.http.resilience import _BlockingDependencyWaitTimeoutError

    if type(error) is _BlockingDependencyWaitTimeoutError and error.dependency in {
        "content_addressed_storage",
        "control_store",
    }:
        expected_code = f"{error.dependency}_timeout"
        if error.code != expected_code:
            return None, None
        diagnostic = _BlockingDependencyWaitTimeoutError.diagnostic(error)
        context = {
            "dependency": error.dependency,
            "wait_disposition": str(diagnostic["wait_disposition"]),
            # A deadline is not proof that the worker stopped or produced a
            # usable numerical result, even if it finished before inspection.
            "underlying_work_outcome": "not_established",
        }
        for name in (
            "timeout_seconds",
            "wait_elapsed_seconds",
            "queue_wait_seconds",
            "operation_elapsed_seconds",
        ):
            value = diagnostic[name]
            if type(value) is float:
                context[name] = str(value)
        for name in ("operation", "caller"):
            identity = diagnostic[name]
            if type(identity) is dict:
                context[name] = f"{identity['module']}.{identity['qualname']}"
        return expected_code, context

    if type(error) is PairedMonteCarloNumericalError:
        metric = error.details.get("metric")
        seed = error.details.get("seed")
        stage = error.details.get("stage")
        if (
            isinstance(metric, str)
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]{0,127}", metric)
            and (seed is None or type(seed) is int)
            and stage in {"baseline", "policy", "difference", "mean", "standard_error"}
        ):
            return error.code, {
                "metric": metric,
                "seed": "not_applicable" if seed is None else str(seed),
                "stage": stage,
            }
        return error.code, None
    if type(error) is MethodExecutionAbortError and error.semantic_input_notes:
        code = error.semantic_input_notes[-1]
        if type(code) is str and code in {
            "program_graph_constraint_schedule_not_established",
            "program_graph_constraint_evaluation_not_established",
            "program_graph_composite_constraints_unsupported",
        }:
            return code, None
    if not isinstance(error, JointSimulationControllerError):
        return None, None
    if error.code == "program_graph_hard_constraint_violation":
        step = error.context.get("step")
        report = error.context.get("constraint_report_ref")
        if (
            type(step) is str
            and re.fullmatch(r"-?[0-9]{1,20}", step)
            and type(report) is str
            and re.fullmatch(r"sha256:[a-f0-9]{64}", report)
        ):
            detail = {"step": step, "constraint_report_ref": report}
            bundle = error.context.get("method_execution_bundle_ref")
            if type(bundle) is str and re.fullmatch(r"sha256:[a-f0-9]{64}", bundle):
                detail["method_execution_bundle_ref"] = bundle
                profile = error.context.get("method_execution_bundle_manifest_profile_sha256")
                if type(profile) is str and re.fullmatch(r"sha256:[a-f0-9]{64}", profile):
                    detail["method_execution_bundle_manifest_profile_sha256"] = profile
            return error.code, detail
        return error.code, None
    if error.code == "n5_signed_zero_output_not_persistable":
        return error.code, {"stage": "persistence_projection", "producer_call": "completed"}
    if error.code == "n5_signed_zero_aggregate_not_persistable":
        return error.code, {"stage": "replication_aggregation", "producer_call": "completed"}
    if error.code == "ncm_world_summaries_missing":
        return error.code, {"slot": "counterfactual_result.world_summaries"}
    allowed_prefixes = ("ncm", "coupled", "system_dynamics", "method_registry", "program_graph")
    allowed_suffixes = (
        "result_malformed",
        "result_missing",
        "outcome_missing",
        "outcome_non_numeric",
        "outcome_non_finite",
        "effect_non_finite",
        "outcome_aggregation_not_established",
        "outcome_aggregation_invalid",
        "outcome_aggregation_unit_mismatch",
        "outcome_shape_unsupported",
        "temporal_outcome_series_missing",
        "temporal_output_missing",
        "trajectory_missing",
        "trajectory_malformed",
        "trajectory_exceeds_horizon",
        "trajectory_contract_invalid",
    )
    known_codes = {
        f"{prefix}_{suffix}" for prefix in allowed_prefixes for suffix in allowed_suffixes
    }
    known_codes.add("trajectory_coverage_incomplete")
    if error.code not in known_codes:
        return None, None
    outcome = error.context.get("outcome")
    if outcome is not None and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]{0,127}", outcome):
        return error.code, {"outcome": outcome}
    return error.code, None


class _PhysicalRunOutput(list[SimulationTrajectory]):
    """Invocation-local capture; repeated roles reference one shared event/basis set."""

    def __init__(
        self,
        trajectories: Sequence[SimulationTrajectory],
        observations: Sequence[PhysicalSimulationWorkObservation],
        budget_observations: Sequence[ProducerBudgetObservation],
    ) -> None:
        super().__init__(trajectories)
        self.observations = tuple(observations)
        self.budget_observations = tuple(budget_observations)
        self.comparator_record: dict[str, Any] | None = None
        self.program_graph_comparator: ProgramGraphPairedComparatorV4 | None = None


class _PhysicalWorkInterruptedError(JointSimulationControllerError):
    """Retain actual completed roles and work facts across a bounded interruption."""

    def __init__(
        self,
        code: str,
        trajectories: Sequence[SimulationTrajectory],
        observations: Sequence[PhysicalSimulationWorkObservation],
        budget_observations: Sequence[ProducerBudgetObservation],
        *,
        budget_refusal_basis: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.trajectories = tuple(trajectories)
        self.observations = tuple(observations)
        self.budget_observations = tuple(budget_observations)
        self.budget_refusal_basis = budget_refusal_basis
        self.comparator_record: dict[str, Any] | None = None
        self.program_graph_comparator: ProgramGraphPairedComparatorV4 | None = None
        self.projection_error_code: str | None = None
        self.projection_error_context: dict[str, str] | None = None
        self.completed_physical_value: Any = None
        self.completed_physical_observation: PhysicalSimulationWorkObservation | None = None
        self.method_metric_horizon_failure_capture: MethodMetricHorizonFailureCapture | None = None


class MethodMetricHorizonFailureOccurrence(_StrictModel):
    """Compact selected occurrence status from one persisted failed method invocation."""

    occurrence_id: StrictStr = Field(min_length=1, max_length=512)
    invocation_id: StrictStr = Field(min_length=1, max_length=64)
    node_id: StrictStr = Field(min_length=1, max_length=256)
    status: Literal["succeeded", "failed", "skipped"]

    @model_validator(mode="after")
    def _occurrence_is_bound_to_invocation(self) -> MethodMetricHorizonFailureOccurrence:
        if not self.occurrence_id.startswith(
            self.invocation_id + ":"
        ) or not self.occurrence_id.endswith(":" + self.node_id):
            raise ValueError("method_metric_horizon_failure_occurrence_mismatch")
        return self


class MethodMetricHorizonFailureStepSource(_StrictModel):
    """Exact failed horizon step and persisted prestate source."""

    step: StrictInt = Field(ge=0)
    source_status: Literal["failed"]
    prestate_ref: StateSnapshotRef
    occurrence_ids: tuple[StrictStr, ...] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def _step_source_is_selected(self) -> MethodMetricHorizonFailureStepSource:
        if (
            self.prestate_ref.manifest_profile_sha256 is None
            or len(set(self.occurrence_ids)) != len(self.occurrence_ids)
            or any(not item or len(item) > 512 for item in self.occurrence_ids)
        ):
            raise ValueError("method_metric_horizon_failure_step_source_invalid")
        return self


class MethodMetricHorizonFailureCapture(_StrictModel):
    """Selected persisted method-failure capture carried through bounded N5 interruption."""

    schema_version: Literal["policyos.runtime.method_metric_horizon_failure_capture.v1"] = (
        "policyos.runtime.method_metric_horizon_failure_capture.v1"
    )
    step: StrictInt = Field(ge=0)
    status: Literal["failed"]
    method_metric_binding_set_ref: ArtifactRef
    method_execution_bundle_ref: ArtifactRef
    step_source: MethodMetricHorizonFailureStepSource
    physical_work_event_id: StrictStr = Field(min_length=1, max_length=128)
    invocation_id: StrictStr = Field(pattern=r"^graph-invocation\.[0-9]{6}$")
    occurrences: tuple[MethodMetricHorizonFailureOccurrence, ...] = Field(
        min_length=1, max_length=256
    )

    @model_validator(mode="after")
    def _capture_is_selected_and_failed(self) -> MethodMetricHorizonFailureCapture:
        binding = self.method_metric_binding_set_ref
        bundle = self.method_execution_bundle_ref
        if (
            self.step_source.step != self.step
            or self.step_source.source_status != self.status
            or tuple(item.occurrence_id for item in self.occurrences)
            != self.step_source.occurrence_ids
            or any(item.invocation_id != self.invocation_id for item in self.occurrences)
            or sum(item.status == "failed" for item in self.occurrences) != 1
            or binding.kind != "foundry.method_metric_binding_set"
            or binding.media_type != "application/json"
            or binding.manifest_profile_sha256 is None
            or bundle.kind != "foundry.method_execution_bundle"
            or bundle.media_type != "application/json"
            or bundle.manifest_profile_sha256 is None
            or len({item.occurrence_id for item in self.occurrences}) != len(self.occurrences)
            or not any(
                item.invocation_id == self.invocation_id and item.status == "failed"
                for item in self.occurrences
            )
        ):
            raise ValueError("method_metric_horizon_failure_capture_invalid")
        return self


def _require_nl_physical_budget_scope(
    scope: VerifiedNLJobBudgetScope | None,
    observer: ProducerBudgetObserver | None,
    *,
    require_selected_quota: bool,
) -> Literal["unscoped", "legacy_omitted", "metered_paid_producers_and_bounded_candidate"]:
    """Reopen an issued NL scope; a scope classification is never a reservation."""
    if type(observer) is ProducerBudgetObserver:
        try:
            bound_scope = ProducerBudgetObserver.invocation_guard_binding.fget(observer)
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            raise ProducerBudgetSourceError("n5_physical_budget_scope_not_established") from exc
        if bound_scope is not scope:
            raise ProducerBudgetSourceError("n5_physical_budget_scope_binding_mismatch")
    if scope is None:
        return "unscoped"
    from polisyos.runtime.quality.cycle_substrate import VerifiedNLJobBudgetScope

    if type(scope) is not VerifiedNLJobBudgetScope or not (
        scope._was_issued_by_verified_nl_budget_owner
    ):
        raise ProducerBudgetSourceError("n5_physical_budget_scope_not_established")
    # Issuance already binds the omitted field to the signed original request.
    # Preserve the existing legacy path without imposing a new quota on it.
    if scope.run_budget_scope_present is False:
        return "legacy_omitted"
    try:
        mode = VerifiedNLJobBudgetScope.require_current_physical_budget_scope(scope)
    except (OSError, RuntimeError, TypeError, ValueError, AttributeError) as exc:
        from polisyos.core.artifacts import raise_artifact_read_access_error

        raise_artifact_read_access_error(exc)
        raise ProducerBudgetSourceError("n5_physical_budget_scope_not_established") from exc
    if mode in {"hard_total_usd", "explicit_null"}:
        raise ProducerBudgetSourceError("n5_physical_usd_reservation_not_established")
    if mode != "metered_paid_producers_and_bounded_candidate":
        raise ProducerBudgetSourceError("n5_physical_budget_scope_not_established")
    if type(observer) is not ProducerBudgetObserver:
        raise ProducerBudgetSourceError("n5_invocation_quota_owner_not_established")
    if scope.run_budget_usd is None or observer.configured_limit_usd != scope.run_budget_usd:
        raise ProducerBudgetSourceError("n5_physical_budget_cap_mismatch")
    if getattr(scope._budget_scope_owner, "_llm_producer_settlement_store", None) is not (
        observer._store
    ):
        raise ProducerBudgetSourceError("n5_invocation_quota_settlement_owner_mismatch")
    binding = observer._binding
    if (
        binding.run_id != scope.run_id
        or binding.control_job_id != scope.job_id
        or binding.tenant_id != scope.tenant_id
        or binding.cell_id != scope.cell_id
        or binding.profile_id != scope.effective_execution_profile
    ):
        raise ProducerBudgetSourceError("n5_invocation_quota_run_binding_mismatch")
    if require_selected_quota:
        profile = observer.invocation_quota_profile
        if (
            profile is None
            or profile.run_binding != binding
            or profile.total_units <= profile.protected_units
            or observer.invocation_purpose != "standard"
        ):
            raise ProducerBudgetSourceError("n5_invocation_quota_profile_not_established")
    return mode


def _run_cached_replicates(
    request: JointSimulationRequest,
    plan: EnginePlan,
    decision: EngineDecision,
    run_once: Callable[[RunLevel, tuple[InterventionAtomBinding, ...], int], SimulationTrajectory],
    *,
    producer_budget_observer: ProducerBudgetObserver | None = None,
    physical_n5_budget_scope: VerifiedNLJobBudgetScope | None = None,
    comparator_once: Callable[[int], Mapping[str, float]] | None = None,
    comparator_samples: list[dict[str, Any]] | None = None,
    diagnostic_replay_scope: object | None = None,
) -> _PhysicalRunOutput:
    """Admit each physical seed once; role projections do not create new work.

    The budget read is current at the actual call boundary. The work unit is a
    physical invocation and does not establish a USD price or numerical producer
    authenticity. An interruption retains only fully completed role trajectories.
    """
    if producer_budget_observer is not None and (
        type(producer_budget_observer) is not ProducerBudgetObserver
        or "admit" in vars(producer_budget_observer)
        or "observe" in vars(producer_budget_observer)
        or "reserve_invocation" in vars(producer_budget_observer)
        or "finish_invocation" in vars(producer_budget_observer)
        or "admit_diagnostic_invocation_only" in vars(producer_budget_observer)
    ):
        raise JointSimulationControllerError("n5_budget_observer_not_canonical")
    if diagnostic_replay_scope is not None:
        from polisyos.runtime.quality.n5_candidate_content import CandidateN5ContentRun

        if (
            type(diagnostic_replay_scope) is not CandidateN5ContentRun
            or producer_budget_observer is None
            or not diagnostic_replay_scope.diagnostic_replay_preflight_passed(
                producer_budget_observer
            )
        ):
            raise JointSimulationControllerError("n5_diagnostic_replay_scope_not_established")
    cache: dict[str, SimulationTrajectory] = {}
    output: list[SimulationTrajectory] = []
    observations: list[PhysicalSimulationWorkObservation] = []
    budget_bases: dict[str, ProducerBudgetObservation] = {}
    invocation_id = uuid4().hex
    seeds = _replication_seeds(request)
    if request.program_graph_comparator_profile is not None:
        required_units = len(_planned_physical_units(request, plan, decision))
        try:
            _require_nl_physical_budget_scope(
                physical_n5_budget_scope, producer_budget_observer, require_selected_quota=True
            )
            if type(producer_budget_observer) is not ProducerBudgetObserver:
                raise ProducerBudgetSourceError("n5_invocation_quota_owner_not_established")
            capacity = ProducerBudgetObserver.observe_standard_invocation_capacity(
                producer_budget_observer
            )
            if (
                capacity.status != "available"
                or capacity.predicate_basis != "independently_reconciled"
                or capacity.standard_remaining_units is None
                or capacity.standard_remaining_units < required_units
            ):
                raise ProducerBudgetSourceError("n5_paired_invocation_capacity_not_established")
        except ProducerBudgetSourceError as exc:
            raise _PhysicalWorkInterruptedError(
                str(exc),
                output,
                observations,
                (),
                budget_refusal_basis={
                    "status": "not_established",
                    "required_physical_units": required_units,
                    "work_unit": "physical_simulation_invocation",
                    "price_origin": "unknown",
                },
            ) from exc

    def physical_call(
        seed: int, physical_ref: str, operation: Callable[[], Any]
    ) -> tuple[Any, PhysicalSimulationWorkObservation]:
        budget_observation = None
        try:
            _require_nl_physical_budget_scope(
                physical_n5_budget_scope,
                producer_budget_observer,
                require_selected_quota=True,
            )
        except ProducerBudgetSourceError as exc:
            raise _PhysicalWorkInterruptedError(
                str(exc),
                output,
                observations,
                tuple(budget_bases.values()),
                budget_refusal_basis={
                    "status": "not_established",
                    "work_unit": "physical_simulation_invocation",
                    "price_origin": "unknown",
                },
            ) from exc
        if producer_budget_observer is not None:
            try:
                if diagnostic_replay_scope is not None:
                    producer_budget_observer.admit_diagnostic_invocation_only()
                else:
                    budget_observation = producer_budget_observer.admit()
            except (BudgetExhaustedError, ProducerBudgetSourceError) as exc:
                last_checked = producer_budget_observer.last_checked
                if last_checked is not None:
                    budget_bases[last_checked.source_basis_digest] = last_checked
                exhausted = isinstance(exc, BudgetExhaustedError)
                status = (
                    "configured_limit_only"
                    if producer_budget_observer.configured_limit_usd == 0
                    else "current_owner_checked"
                    if exhausted
                    else "last_checked_not_current"
                )
                raise _PhysicalWorkInterruptedError(
                    "n5_current_budget_exhausted"
                    if exhausted
                    else "n5_current_budget_source_not_established",
                    output,
                    observations,
                    tuple(budget_bases.values()),
                    budget_refusal_basis={
                        "status": status,
                        "configured_limit_usd": str(producer_budget_observer.configured_limit_usd),
                        "last_checked_observation_ref": (
                            last_checked.source_basis_digest if last_checked is not None else None
                        ),
                    },
                ) from exc
            if budget_observation is not None:
                budget_bases[budget_observation.source_basis_digest] = budget_observation
        physical_spec_ref = _physical_spec_digest(physical_ref)
        operation_id, request_digest = _physical_invocation_binding(
            invocation_id, physical_spec_ref, seed
        )
        quota_reservation = None
        if producer_budget_observer is not None:
            try:
                quota_reservation = producer_budget_observer.reserve_invocation(
                    operation_id, request_digest
                )
                profile = producer_budget_observer.invocation_quota_profile
                if (profile is None) != (quota_reservation is None):
                    raise ProducerBudgetSourceError("n5_invocation_quota_reservation_missing")
                if quota_reservation is not None and (
                    quota_reservation.operation_id != operation_id
                    or quota_reservation.request_digest != request_digest
                    or quota_reservation.profile_digest != profile.profile_digest
                    or quota_reservation.purpose != producer_budget_observer.invocation_purpose
                    or quota_reservation.units != 1
                    or quota_reservation.status != "reserved"
                ):
                    raise ProducerBudgetSourceError("n5_invocation_quota_reservation_mismatch")
            except Exception as exc:
                raise _PhysicalWorkInterruptedError(
                    "n5_invocation_quota_exhausted"
                    if isinstance(exc, BudgetExhaustedError)
                    else "n5_invocation_quota_source_not_established",
                    output,
                    observations,
                    tuple(budget_bases.values()),
                    budget_refusal_basis={
                        "work_unit": "physical_simulation_invocation",
                        "purpose": producer_budget_observer.invocation_purpose,
                        "price_origin": "unknown",
                    },
                ) from exc
        if quota_reservation is not None and physical_n5_budget_scope is not None:
            try:
                _require_nl_physical_budget_scope(
                    physical_n5_budget_scope,
                    producer_budget_observer,
                    require_selected_quota=True,
                )
            except ProducerBudgetSourceError as exc:
                # No physical operation has run; keep the reservation as a
                # failed, consumed attempt rather than silently releasing it.
                try:
                    if producer_budget_observer is not None:
                        producer_budget_observer.finish_invocation(
                            operation_id, request_digest, "failed"
                        )
                except (OSError, RuntimeError, TypeError, ValueError) as finish_error:
                    # The durable pending reservation remains fail-closed, but
                    # a real owner denial must remain visible to the caller.
                    raise_artifact_read_access_error(finish_error)
                raise _PhysicalWorkInterruptedError(
                    str(exc), output, observations, tuple(budget_bases.values())
                ) from exc
        started_monotonic = perf_counter()
        started_at = datetime.now(UTC)
        error: Exception | None = None
        value: Any = None
        try:
            value = operation()
            if _contains_negative_zero(value):
                raise JointSimulationControllerError("n5_signed_zero_output_not_persistable")
        except Exception as exc:
            error = exc
        quota_status: Literal["completed", "failed", "unknown"] | None = None
        quota_finish_error: Exception | None = None
        if quota_reservation is not None:
            quota_status = "completed" if error is None else "failed"
            try:
                if producer_budget_observer is None:
                    raise ProducerBudgetSourceError("n5_invocation_quota_observer_missing")
                producer_budget_observer.finish_invocation(
                    operation_id, request_digest, quota_status
                )
            except Exception as exc:
                quota_finish_error = exc
                quota_status = "unknown"
        error_code, error_context = _safe_work_cause(error)
        work = PhysicalSimulationWorkObservation(
            invocation_id=invocation_id,
            event_id=uuid4().hex,
            physical_spec_ref=physical_spec_ref,
            effective_seed=seed,
            status="completed" if error is None else "failed",
            started_at=started_at,
            completed_at=datetime.now(UTC),
            duration_seconds=max(0.0, perf_counter() - started_monotonic),
            budget_status=("current_owner_checked" if budget_observation else "not_established"),
            budget_source_basis_digest=(
                budget_observation.source_basis_digest if budget_observation else None
            ),
            error_type=type(error).__name__ if error is not None else None,
            error_code=error_code,
            error_context=error_context,
            invocation_quota_operation_id=operation_id if quota_reservation is not None else None,
            invocation_quota_request_digest=request_digest
            if quota_reservation is not None
            else None,
            invocation_quota_profile_digest=(
                quota_reservation.profile_digest if quota_reservation is not None else None
            ),
            invocation_quota_purpose=(
                quota_reservation.purpose if quota_reservation is not None else None
            ),
            invocation_quota_status=quota_status,
        )
        observations.append(work)
        if quota_finish_error is not None:
            if error is not None:
                raise_artifact_read_access_error(error)
            raise_artifact_read_access_error(quota_finish_error)
            interrupted = _PhysicalWorkInterruptedError(
                "n5_invocation_quota_outcome_unresolved",
                output,
                observations,
                tuple(budget_bases.values()),
                budget_refusal_basis={
                    "work_unit": "physical_simulation_invocation",
                    "status": "outcome_unknown",
                    "price_origin": "unknown",
                },
            )
            if error is None:
                interrupted.completed_physical_value = value
                interrupted.completed_physical_observation = work
            raise interrupted from (error if error is not None else quota_finish_error)
        if error is not None:
            interrupted = _PhysicalWorkInterruptedError(
                "n5_physical_work_failed", output, observations, tuple(budget_bases.values())
            )
            if type(error) is MethodExecutionAbortError:
                raw_capture = error.method_metric_horizon_capture
                if raw_capture is not None:
                    if type(raw_capture) is not dict:
                        raise JointSimulationControllerError(
                            "method_metric_horizon_failure_capture_invalid"
                        ) from error
                    try:
                        raw_sources = raw_capture["method_execution_sources"]
                        if type(raw_sources) is not list or any(
                            type(source) is not dict for source in raw_sources
                        ):
                            raise ValueError("method_execution_sources_invalid")
                        failed_sources = [
                            source
                            for source in raw_sources
                            if source.get("source_status") == "failed"
                        ]
                        if len(failed_sources) != 1:
                            raise ValueError("failed_method_execution_source_not_unique")
                        selected_source = failed_sources[0]
                        raw_occurrences = raw_capture["occurrences"]
                        if type(raw_occurrences) is not list or any(
                            type(occurrence) is not dict for occurrence in raw_occurrences
                        ):
                            raise ValueError("method_execution_occurrences_invalid")
                        selected_occurrences = [
                            occurrence
                            for occurrence in raw_occurrences
                            if occurrence.get("invocation_id") == raw_capture["invocation_id"]
                        ]
                        selected_occurrence_ids = [
                            occurrence["occurrence_id"] for occurrence in selected_occurrences
                        ]
                        if (
                            selected_source["step"] != raw_capture["step"]
                            or selected_source["source_status"] != "failed"
                            or selected_source["occurrence_ids"] != selected_occurrence_ids
                        ):
                            raise ValueError("method_execution_step_source_mismatch")
                        interrupted.method_metric_horizon_failure_capture = (
                            MethodMetricHorizonFailureCapture.model_validate(
                                {
                                    key: raw_capture[key]
                                    for key in (
                                        "step",
                                        "status",
                                        "method_metric_binding_set_ref",
                                        "method_execution_bundle_ref",
                                        "invocation_id",
                                    )
                                }
                                | {
                                    "schema_version": (
                                        "policyos.runtime.method_metric_horizon_failure_capture.v1"
                                    ),
                                    "physical_work_event_id": work.event_id,
                                    "step_source": selected_source,
                                    "occurrences": selected_occurrences,
                                }
                            )
                        )
                    except (KeyError, TypeError, ValueError) as exc:
                        raise JointSimulationControllerError(
                            "method_metric_horizon_failure_capture_invalid"
                        ) from exc
            raise interrupted from error
        if quota_reservation is not None and physical_n5_budget_scope is not None:
            try:
                _require_nl_physical_budget_scope(
                    physical_n5_budget_scope,
                    producer_budget_observer,
                    require_selected_quota=True,
                )
            except ProducerBudgetSourceError as exc:
                # The numerical call and its consumed reservation remain real
                # audit facts, but a stale worker cannot advance their result.
                interrupted = _PhysicalWorkInterruptedError(
                    "n5_physical_budget_scope_lost_after_work",
                    output,
                    observations,
                    tuple(budget_bases.values()),
                )
                interrupted.completed_physical_value = value
                interrupted.completed_physical_observation = work
                raise interrupted from exc
        return value, work

    if comparator_once is not None:
        if comparator_samples is None:
            raise JointSimulationControllerError("ncm_comparator_capture_missing")
        comparator_ref = _physical_run_ref(request, plan, decision, ())
        for seed in seeds:
            try:
                values, work = physical_call(
                    seed, comparator_ref, lambda seed=seed: comparator_once(seed)
                )
            except _PhysicalWorkInterruptedError as exc:
                if exc.completed_physical_observation is not None and isinstance(
                    exc.completed_physical_value, Mapping
                ):
                    comparator_samples.append(
                        {
                            "seed": seed,
                            "outcomes": dict(exc.completed_physical_value),
                            "physical_work_event_id": exc.completed_physical_observation.event_id,
                        }
                    )
                raise
            comparator_samples.append(
                {"seed": seed, "outcomes": dict(values), "physical_work_event_id": work.event_id}
            )
    for run_level, raw_subset in _atom_subsets(request.intervention_atoms):
        subset = tuple(raw_subset)
        physical_ref = _physical_run_ref(request, plan, decision, subset)
        reused = physical_ref in cache
        if not reused:
            replicated: list[SimulationTrajectory] = []
            physical_observations: list[PhysicalSimulationWorkObservation] = []
            for seed in seeds:
                try:
                    trajectory, work = physical_call(
                        seed,
                        physical_ref,
                        lambda run_level=run_level, subset=subset, seed=seed: run_once(
                            run_level, subset, seed
                        ),
                    )
                except _PhysicalWorkInterruptedError as exc:
                    if exc.completed_physical_observation is not None and isinstance(
                        exc.completed_physical_value, SimulationTrajectory
                    ):
                        replicated.append(exc.completed_physical_value)
                        physical_observations.append(exc.completed_physical_observation)
                        if len(replicated) == len(seeds):
                            try:
                                completed = _aggregate_replicated_trajectory(
                                    replicated, seeds, physical_ref
                                )
                                if _contains_negative_zero(completed):
                                    raise JointSimulationControllerError(
                                        "n5_signed_zero_aggregate_not_persistable"
                                    )
                            except (ValueError, OverflowError) as projection_error:
                                exc.projection_error_code, exc.projection_error_context = (
                                    _safe_work_cause(projection_error)
                                )
                            else:
                                output.append(
                                    completed.model_copy(
                                        update={
                                            "run_level": run_level,
                                            "atom_ids": tuple(
                                                atom.intervention_id for atom in subset
                                            ),
                                            "diagnostics": {
                                                **completed.diagnostics,
                                                "physical_work_event_ids": [
                                                    item.event_id for item in physical_observations
                                                ],
                                                "physical_run_ref": physical_ref,
                                                "physical_run_reused": False,
                                                "role": run_level,
                                            },
                                        }
                                    )
                                )
                                exc.trajectories = tuple(output)
                    raise
                physical_observations.append(work)
                replicated.append(trajectory)
            try:
                aggregate = _aggregate_replicated_trajectory(replicated, seeds, physical_ref)
                if _contains_negative_zero(aggregate):
                    raise JointSimulationControllerError("n5_signed_zero_aggregate_not_persistable")
            except (ValueError, OverflowError) as exc:
                interrupted = _PhysicalWorkInterruptedError(
                    "n5_replication_projection_failed",
                    output,
                    observations,
                    tuple(budget_bases.values()),
                )
                interrupted.projection_error_code, interrupted.projection_error_context = (
                    _safe_work_cause(exc)
                )
                raise interrupted from exc
            cache[physical_ref] = aggregate.model_copy(
                update={
                    "diagnostics": {
                        **aggregate.diagnostics,
                        "physical_work_event_ids": [
                            item.event_id for item in physical_observations
                        ],
                    }
                }
            )
        cached = cache[physical_ref]
        output.append(
            cached.model_copy(
                update={
                    "run_level": run_level,
                    "atom_ids": tuple(atom.intervention_id for atom in subset),
                    "diagnostics": {
                        **cached.diagnostics,
                        "physical_run_ref": physical_ref,
                        "physical_run_reused": reused,
                        "role": run_level,
                    },
                }
            )
        )
    return _PhysicalRunOutput(output, observations, tuple(budget_bases.values()))


class InteractionTerm(_StrictModel):
    """Real paired interaction term computed from actual shared-seed trajectories."""

    atom_ids: tuple[str, str]
    outcome: str
    by_step: dict[int, float]
    replication_sampling_by_step: dict[int, ReplicationSamplingSummary] = Field(
        default_factory=dict
    )
    formula: Literal["joint_effect_minus_sum_individual_effects"] = (
        "joint_effect_minus_sum_individual_effects"
    )

    @model_validator(mode="after")
    def _recompute_paired_interaction_means(self) -> InteractionTerm:
        if set(self.replication_sampling_by_step) - set(self.by_step):
            raise ValueError("interaction_sampling_step_not_in_mean_map")
        for step, summary in self.replication_sampling_by_step.items():
            if set(summary.effects_standard_error) != {"derived_effect"}:
                raise ValueError("interaction_sampling_effect_key_invalid")
            values = [sample.effects["derived_effect"] for sample in summary.samples]
            mean = _finite_mean(values)
            if not math.isclose(mean, self.by_step[step], rel_tol=1e-12, abs_tol=1e-12):
                raise ValueError("interaction_mean_recomputation_mismatch")
        return self


class FeedbackClassification(_StrictModel):
    """Feedback/shared-resource posture from S5 plus numeric interaction evidence."""

    numeric_interaction: Literal["none", "additive", "non_additive", "unsupported"]
    numeric_interaction_basis: Literal[
        "finite_checked_model_point_estimate_only", "not_established"
    ] = "not_established"
    interaction_sampling_status: Literal[
        "estimated", "standard_error_not_estimated", "not_established"
    ] = "not_established"
    higher_order_residuals: dict[str, dict[int, float]] = Field(default_factory=dict)
    checked_interaction_orders: tuple[int, ...] = ()
    coupling_classes: tuple[BoundaryCouplingKind, ...] = ()
    coupling_regime: str | None = None
    coupling_gate_verdict: str | None = None
    coupling_classification_ref: str | None = None
    engine_supported: bool = True
    support_status: CouplingSupportStatus = "not_applicable"
    support_blockers: tuple[str, ...] = ()
    feedback: bool = False
    shared_resource: bool = False
    general_equilibrium: bool = False
    limitations: tuple[str, ...] = ()


class SimulationProofReceipt(_StrictModel):
    """Content-bound K_sim proof/calibration receipt for a real simulation run."""

    schema_version: Literal[
        "policyos.runtime.joint_simulation_horizon.v1",
        "policyos.runtime.joint_simulation_horizon.v2",
        "policyos.runtime.joint_simulation_horizon.v3",
        "policyos.runtime.joint_simulation_horizon.v4",
        "policyos.runtime.joint_simulation_horizon.v5",
    ] = JOINT_SIMULATION_HORIZON_SCHEMA_VERSION
    receipt_id: str = Field(..., pattern=r"^joint_sim_receipt_[a-f0-9]{16}$")
    engine_kind: str = Field(..., min_length=1)
    payload_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    trajectory_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    metrics_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    diagnostics_hash: str = Field(..., pattern=r"^sha256:[0-9a-f]{64}$")
    diagnostics_attached: bool
    trajectory_count: int = Field(ge=0)
    uncertainty_kind: Literal["K_sim"] = "K_sim"
    authoritative_for: tuple[Literal["simulation_numerical_uncertainty"], ...] = ()
    may_not_use_for: tuple[Literal["world_credal_state_shrinkage", "promotion"], ...] = (
        "world_credal_state_shrinkage",
        "promotion",
    )
    calibration_status: SimulationCalibrationStatus = "content_bound_run_receipt"


class WorldStateSlotSelection(_StrictModel):
    """Identify one N5-selected WMR slot and how the persisted state resolved it."""

    slot_id: str = Field(min_length=1, strict=True)
    state_path: str | None = Field(default=None, min_length=1, strict=True)
    model_state_layout_kind: Literal["model_scalar", "model_agent_boolean"] | None = None
    model_state_layout_ref: ArtifactRef | None = None
    model_state_layout_sha256: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$", strict=True
    )
    model_state_slot_spec_sha256: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$", strict=True
    )

    @model_validator(mode="after")
    def _validate_resolution(self) -> WorldStateSlotSelection:
        """Require either a physical path or exact registered-layout coverage."""

        layout_fields = (
            self.model_state_layout_kind,
            self.model_state_layout_ref,
            self.model_state_layout_sha256,
            self.model_state_slot_spec_sha256,
        )
        if self.state_path is not None:
            if any(value is not None for value in layout_fields):
                raise ValueError("n5_world_state_slot_physical_path_has_model_layout")
            return self
        if any(value is None for value in layout_fields):
            raise ValueError("n5_world_state_slot_registered_layout_coverage_missing")
        if self.model_state_layout_kind is None or self.model_state_layout_ref is None:
            raise ValueError("n5_world_state_slot_registered_layout_coverage_missing")
        expected_kind = {
            "model_scalar": "foundry.model_scalar_state_layout",
            "model_agent_boolean": "foundry.model_agent_boolean_state_layout",
        }[self.model_state_layout_kind]
        if (
            self.model_state_layout_ref.kind != expected_kind
            or self.model_state_layout_ref.media_type != "application/json"
            or self.model_state_layout_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("n5_world_state_slot_registered_layout_ref_mismatch")
        return self


class WorldStateConsumptionRecord(_StrictModel):
    """Exact WMR state and controlled plan consumed by one candidate N5 run."""

    world_model_record_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    input_bindings_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    bound_state_snapshot_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    state_blob_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    state_slot_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    selected_slot_paths: tuple[str, ...] = ()
    selected_state_slots: tuple[WorldStateSlotSelection, ...] = ()
    program_graph_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    exec_plan_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    exec_plan_manifest_profile_sha256: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )
    exec_plan_provenance: Literal["not_established"] = "not_established"
    horizon_time_alignment: Literal["not_established"] = "not_established"

    @model_validator(mode="after")
    def _validate_selected_slot_coverage(self) -> WorldStateConsumptionRecord:
        """Keep registered-slot identity alongside the legacy physical-path projection."""

        if not self.selected_slot_paths and not self.selected_state_slots:
            raise ValueError("n5_world_state_consumption_selected_slots_missing")
        slot_ids = tuple(item.slot_id for item in self.selected_state_slots)
        if slot_ids != tuple(sorted(set(slot_ids))):
            raise ValueError("n5_world_state_consumption_slot_coverage_not_canonical")
        if self.selected_state_slots:
            projected_paths = tuple(
                sorted(
                    {
                        item.state_path
                        for item in self.selected_state_slots
                        if item.state_path is not None
                    }
                )
            )
            if self.selected_slot_paths != projected_paths:
                raise ValueError("n5_world_state_consumption_path_projection_mismatch")
        return self

    @property
    def authority_limitations(self) -> tuple[str, str]:
        """Return the two limitations that N8 must retain as candidate facts."""

        return WORLD_STATE_CONSUMPTION_AUTHORITY_LIMITATIONS


class JointSimulationResult(_StrictModel):
    """N5 output artifact consumed by value gating, VOI, audit, and dashboards."""

    schema_version: Literal[
        "policyos.runtime.joint_simulation_horizon.v1",
        "policyos.runtime.joint_simulation_horizon.v2",
        "policyos.runtime.joint_simulation_horizon.v3",
        "policyos.runtime.joint_simulation_horizon.v4",
        "policyos.runtime.joint_simulation_horizon.v5",
    ] = JOINT_SIMULATION_HORIZON_SCHEMA_VERSION
    world_model_record_ref: str
    world_model_record_content_hash: str
    atom_ids: tuple[str, ...]
    selected_outcomes: tuple[str, ...]
    horizon: HorizonSpec
    engine_decisions: tuple[EngineDecision, ...]
    equilibrium_semantics: dict[str, EquilibriumSemantics]
    trajectories: tuple[SimulationTrajectory, ...]
    marginal_effects: dict[str, dict[int, dict[str, float]]]
    interaction_terms: tuple[InteractionTerm, ...]
    feedback_classification: FeedbackClassification
    higher_order_residuals: dict[str, dict[int, float]] = Field(default_factory=dict)
    higher_order_residual_sampling: dict[str, dict[int, ReplicationSamplingSummary]] = Field(
        default_factory=dict
    )
    uncertainty_kind: Literal["K_sim"] = "K_sim"
    world_credal_state_before: dict[str, Any] = Field(default_factory=dict)
    world_credal_state_after: dict[str, Any] = Field(default_factory=dict)
    acquisition_requests: tuple[dict[str, Any], ...] = ()
    refinement_decisions: tuple[dict[str, Any], ...] = ()
    promotion_ready_value_packet: dict[str, Any] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    state_consumption: WorldStateConsumptionRecord | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    receipt: SimulationProofReceipt

    _content_payload: dict[str, Any] = PrivateAttr(default_factory=dict)
    _comparator_refs_verified: bool = PrivateAttr(default=False)
    _verified_semantic_input_limitation_codes: tuple[str, ...] | None = PrivateAttr(default=None)

    @property
    def verified_semantic_input_limitation_codes(self) -> tuple[str, ...] | None:
        """Return owner-recomputed codes, or None before semantic-source replay.

        This ephemeral read observation conveys no authority or currentness.
        An empty tuple means replay established that no such limitations apply.
        """
        return self._verified_semantic_input_limitation_codes

    @property
    def comparator_refs_verified(self) -> bool:
        """Indicate that this object came through a matching selected-ref read.

        This local observation is not an authorization or an attestation.
        """
        return self._comparator_refs_verified

    @property
    def physical_work_observations(self) -> tuple[PhysicalSimulationWorkObservation, ...]:
        """Reconcile persisted work/event references, not a self-reported count."""
        raw = self.diagnostics.get("physical_work_observations")
        capture_status = self.diagnostics.get("physical_work_capture_status")
        units = self.diagnostics.get("physical_work_units")
        if raw is None:
            if (
                capture_status == "observed"
                or (units is not None and (type(units) is not int or units != 0))
                or self.diagnostics.get("producer_budget_observations")
                or any(
                    trajectory.diagnostics.get("physical_work_event_ids")
                    for trajectory in self.trajectories
                )
            ):
                raise ValueError("n5_physical_work_observations_missing")
            return ()
        if type(raw) is not list:
            raise ValueError("n5_physical_work_observations_not_a_sequence")
        observations = tuple(PhysicalSimulationWorkObservation.model_validate(item) for item in raw)
        ids = [item.event_id for item in observations]
        if len(ids) != len(set(ids)):
            raise ValueError("n5_physical_work_observation_duplicate")
        if type(units) is not int or units != len(observations):
            raise ValueError("n5_physical_work_unit_count_mismatch")
        if self.diagnostics.get("physical_work_unit") != "physical_simulation_invocation":
            raise ValueError("n5_physical_work_unit_invalid")
        if self.diagnostics.get("physical_work_usd_cost_status") != "not_established":
            raise ValueError("n5_physical_work_usd_not_established")
        bases = self.diagnostics.get("producer_budget_observations", {})
        if type(bases) is not dict:
            raise ValueError("n5_producer_budget_basis_set_invalid")
        for ref, basis in bases.items():
            parsed_basis = ProducerBudgetObservation.model_validate(basis)
            if ref != parsed_basis.source_basis_digest:
                raise ValueError("n5_producer_budget_basis_ref_mismatch")
        known = {item.event_id: item for item in observations}
        calls: set[tuple[str, str, int]] = set()
        for item in observations:
            call = (item.invocation_id, item.physical_spec_ref, item.effective_seed)
            if call in calls:
                raise ValueError("n5_physical_work_call_duplicate")
            calls.add(call)
            if item.budget_source_basis_digest is not None and (
                item.budget_source_basis_digest not in bases
            ):
                raise ValueError("n5_physical_work_budget_source_missing")
        if capture_status != "observed":
            if (
                observations
                or bases
                or any(
                    trajectory.diagnostics.get("physical_work_event_ids")
                    for trajectory in self.trajectories
                )
            ):
                raise ValueError("n5_unknown_capture_cannot_claim_observations")
            return ()
        root_seeds = self.diagnostics.get("replication_seeds")
        requested = self.diagnostics.get("requested_replications")
        if (
            type(requested) is not int
            or requested < 1
            or not isinstance(root_seeds, list | tuple)
            or len(root_seeds) != requested
            or any(type(seed) is not int for seed in root_seeds)
            or len(set(root_seeds)) != len(root_seeds)
            or any(item.effective_seed not in root_seeds for item in observations)
        ):
            raise ValueError("n5_physical_work_root_seed_basis_invalid")
        for trajectory in self.trajectories:
            physical_ref = trajectory.diagnostics.get("physical_run_ref")
            event_refs = trajectory.diagnostics.get("physical_work_event_ids")
            trajectory_seeds = trajectory.diagnostics.get("replication_seeds")
            if (
                not isinstance(event_refs, list | tuple)
                or any(type(ref) is not str for ref in event_refs)
                or not isinstance(trajectory_seeds, list | tuple)
                or any(type(seed) is not int for seed in trajectory_seeds)
                or tuple(trajectory_seeds) != tuple(root_seeds)
            ):
                raise ValueError("n5_physical_work_replication_binding_mismatch")
            expected_seeds = tuple(root_seeds)
            actual_seeds = []
            for ref in event_refs:
                parsed = known.get(ref)
                if parsed is None or parsed.status != "completed":
                    raise ValueError("n5_physical_work_trajectory_binding_mismatch")
                if parsed.physical_spec_ref != physical_ref:
                    try:
                        physical_digest = _physical_spec_digest(physical_ref)
                    except JointSimulationControllerError as exc:
                        raise ValueError("n5_physical_work_spec_binding_mismatch") from exc
                    if parsed.physical_spec_ref != physical_digest:
                        raise ValueError("n5_physical_work_spec_binding_mismatch")
                actual_seeds.append(parsed.effective_seed)
            if tuple(actual_seeds) != expected_seeds:
                raise ValueError("n5_physical_work_replication_binding_mismatch")
        return observations

    @model_validator(mode="after")
    def _versioned_state_consumption(self) -> JointSimulationResult:
        work_observations = self.physical_work_observations
        raw_failure_capture = self.diagnostics.get("method_metric_horizon_failure_capture")
        if raw_failure_capture is not None:
            failure_capture = MethodMetricHorizonFailureCapture.model_validate(raw_failure_capture)
            if (
                failure_capture.model_dump(mode="json") != raw_failure_capture
                or self.diagnostics.get("physical_work_interruption") != "n5_physical_work_failed"
                or not any(
                    item.event_id == failure_capture.physical_work_event_id
                    and item.status == "failed"
                    and item.error_type == "MethodExecutionAbortError"
                    for item in work_observations
                )
            ):
                raise ValueError("method_metric_horizon_failure_result_mismatch")
        _validate_embedded_comparator_family(self)
        if self.receipt.schema_version != self.schema_version:
            raise ValueError("joint_simulation_receipt_schema_mismatch")
        if self.schema_version == JOINT_SIMULATION_HORIZON_V1_SCHEMA_VERSION:
            if "state_consumption" in self.model_fields_set:
                raise ValueError("joint_simulation_v1_cannot_claim_state_consumption")
        elif self.schema_version == JOINT_SIMULATION_HORIZON_STATE_CONSUMPTION_SCHEMA_VERSION:
            if self.state_consumption is None:
                raise ValueError("joint_simulation_v2_state_consumption_missing")
        elif self.schema_version in {
            JOINT_SIMULATION_HORIZON_REPLICATION_UNCERTAINTY_SCHEMA_VERSION,
            JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION,
            JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
        }:
            requested = self.diagnostics.get("requested_replications")
            seeds = self.diagnostics.get("replication_seeds")
            if (
                isinstance(requested, bool)
                or not isinstance(requested, int)
                or requested < 1
                or not isinstance(seeds, list | tuple)
                or len(seeds) != requested
                or any(isinstance(seed, bool) or not isinstance(seed, int) for seed in seeds)
                or len(set(seeds)) != len(seeds)
            ):
                raise ValueError("replication_request_diagnostics_invalid")
            for trajectory in self.trajectories:
                _validate_trajectory_sampling(trajectory)
                if (
                    trajectory.diagnostics.get("requested_replications") != requested
                    or trajectory.diagnostics.get("actual_replications") != requested
                    or trajectory.diagnostics.get("replication_seeds") != list(seeds)
                    or (
                        self.schema_version
                        == JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION
                        and trajectory.diagnostics.get("numeric_reduction_policy")
                        != "finite_binary64_mean.v1"
                    )
                ):
                    raise ValueError("replication_trajectory_request_mismatch")
            if self.schema_version in {
                JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION,
                JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
            }:
                (
                    expected_terms,
                    expected_residual_means,
                    expected_residual_sampling,
                    sampling_issues,
                    evidence_issues,
                ) = _recompute_result_interaction_sampling(self)
                if [term.model_dump(mode="json") for term in self.interaction_terms] != [
                    term.model_dump(mode="json") for term in expected_terms
                ]:
                    raise ValueError("interaction_sampling_source_recomputation_mismatch")
                if self.higher_order_residuals != expected_residual_means:
                    raise ValueError("higher_order_residual_mean_recomputation_mismatch")
                if self.higher_order_residual_sampling != expected_residual_sampling:
                    raise ValueError("higher_order_sampling_source_recomputation_mismatch")
                if self.feedback_classification.higher_order_residuals != expected_residual_means:
                    raise ValueError("feedback_higher_order_residual_binding_mismatch")
                if (
                    tuple(self.diagnostics.get("interaction_sampling_issues", ()))
                    != sampling_issues
                ):
                    raise ValueError("interaction_sampling_issue_recomputation_mismatch")
                if (
                    tuple(self.diagnostics.get("interaction_evidence_issues", ()))
                    != evidence_issues
                ):
                    raise ValueError("interaction_evidence_issue_recomputation_mismatch")
                expected_status = _interaction_sampling_status(
                    expected_terms,
                    expected_residual_sampling,
                    (*sampling_issues, *evidence_issues),
                    no_interactions_applicable=len(self.atom_ids) < 2,
                )
                if self.feedback_classification.interaction_sampling_status != expected_status:
                    raise ValueError("interaction_sampling_status_recomputation_mismatch")
                if self.feedback_classification.numeric_interaction_basis != (
                    "finite_checked_model_point_estimate_only"
                    if expected_status == "estimated"
                    else "not_established"
                ):
                    raise ValueError("interaction_point_estimate_basis_mismatch")
                expected_numeric = _numeric_interaction_classification(
                    interaction_terms=expected_terms,
                    higher_order_residuals=expected_residual_means,
                    higher_order_residual_sampling=expected_residual_sampling,
                    sampling_status=expected_status,
                    sampling_issues=(*sampling_issues, *evidence_issues),
                    interaction_evidence_issues=evidence_issues,
                    aggregate_order_three_plus=len(self.atom_ids) >= 4,
                    interaction_required=len(self.atom_ids) >= 2,
                    require_qualified_tolerance=(
                        self.schema_version
                        == JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION
                    ),
                    qualified_decision=_qualified_numeric_decision(self),
                )
                if self.feedback_classification.numeric_interaction != expected_numeric:
                    raise ValueError("numeric_interaction_classification_recomputation_mismatch")
                expected_basis = (
                    "finite_checked_model_point_estimate_only"
                    if expected_status == "estimated"
                    else "not_established"
                )
                if self.feedback_classification.numeric_interaction_basis != expected_basis:
                    raise ValueError("interaction_point_estimate_basis_mismatch")
        return self

    def content_bound_payload(self) -> dict[str, Any]:
        """Return the exact payload that the receipt must content-bind."""

        return dict(self._content_payload)

    def trajectory_for(self, run_level: RunLevel, atom_ids: Sequence[str]) -> SimulationTrajectory:
        """Return the trajectory for ``run_level`` and an exact atom-id set."""

        normalized = tuple(atom_ids)
        for trajectory in self.trajectories:
            if trajectory.run_level == run_level and trajectory.atom_ids == normalized:
                return trajectory
        raise KeyError(f"trajectory_not_found:{run_level}:{','.join(normalized)}")


def _validate_embedded_comparator_family(result: JointSimulationResult) -> None:
    """Dispatch typed comparator validation without borrowing another family's status."""
    graph_record = result.diagnostics.get("program_graph_paired_comparator")
    ncm_record = result.diagnostics.get("ncm_conditional_comparator")
    if graph_record is not None and ncm_record is not None:
        raise ValueError("simulation_comparator_family_conflict")
    selected = [item for item in result.engine_decisions if item.decision == "selected"]
    graph_selected = (
        len(selected) == 1
        and selected[0].engine_kind == "program_graph"
        and result.receipt.engine_kind == "program_graph"
    )
    if graph_record is not None or (
        graph_selected and result.diagnostics.get("effect_basis_status") == "established"
    ):
        if _read_program_graph_paired_comparator(result) is None:
            raise ValueError("program_graph_paired_comparator_missing")
        return
    _validate_embedded_ncm_comparator(result)


def _validate_embedded_ncm_comparator(result: JointSimulationResult) -> None:
    """Reconcile a signed paired result, without pretending to know the caller request."""
    raw = result.diagnostics.get("ncm_conditional_comparator")
    if raw is None:
        if result.diagnostics.get("effect_basis_status") == "established":
            raise ValueError("ncm_comparator_record_missing")
        return
    if not isinstance(raw, dict) or set(raw) != {
        "schema_version",
        "estimand",
        "request",
        "input",
        "result",
    }:
        raise ValueError("ncm_comparator_record_invalid")
    expected_status = (
        "not_established" if "physical_work_interruption" in result.diagnostics else "established"
    )
    if (
        raw["schema_version"] != "policyos.runtime.ncm_conditional_comparator.v1"
        or raw["estimand"] != "conditional_model_outcome_difference.v1"
        or result.diagnostics.get("effect_basis") != "paired_conditional_model_difference.v1"
        or result.diagnostics.get("effect_basis_status") != expected_status
        or result.diagnostics.get("comparator_refs_status") != "selected_manifest_required"
        or result.promotion_ready_value_packet.get("effect_basis_status")
        != (expected_status if result.trajectories else "not_applicable_no_trajectory")
        or result.promotion_ready_value_packet.get("comparator_refs_status")
        != "selected_manifest_required"
    ):
        raise ValueError("ncm_comparator_status_invalid")
    binding, query, observed = raw["request"], raw["input"], raw["result"]
    if (
        not isinstance(binding, dict)
        or not isinstance(query, dict)
        or not isinstance(observed, dict)
    ):
        raise ValueError("ncm_comparator_record_invalid")
    selected = [decision for decision in result.engine_decisions if decision.decision == "selected"]
    seeds = result.diagnostics.get("replication_seeds")
    if (
        len(selected) != 1
        or selected[0].engine_kind != "ncm_parallel_worlds"
        or result.receipt.engine_kind != "ncm_parallel_worlds"
        or binding.get("world_model_record_ref") != result.world_model_record_ref
        or binding.get("world_model_record_content_hash") != result.world_model_record_content_hash
        or binding.get("method_fqn") != selected[0].method_fqn
        or binding.get("horizon") != result.horizon.model_dump(mode="json")
        or binding.get("selected_outcomes") != list(result.selected_outcomes)
        or binding.get("replication_seeds") != seeds
        or binding.get("outcome_units_status") != "declared_candidate_not_independently_grounded"
        or not isinstance(binding.get("evidence_state"), dict)
        or not isinstance(binding.get("outcome_units"), dict)
        or set(binding["outcome_units"]) != set(result.selected_outcomes)
        or any(
            type(unit) is not str or not unit.strip() for unit in binding["outcome_units"].values()
        )
    ):
        raise ValueError("ncm_comparator_scope_invalid")
    try:
        plan = EnginePlan.model_validate(binding["engine_plan"])
        atoms = tuple(
            InterventionAtomBinding.model_validate(item) for item in binding["intervention_atoms"]
        )
        if tuple(atom.intervention_id for atom in atoms) != result.atom_ids:
            raise ValueError("ncm_comparator_atom_binding_invalid")
        if (
            plan.engine_kind != "ncm_parallel_worlds"
            or plan.objective_ref != selected[0].objective_ref
        ):
            raise ValueError("ncm_comparator_plan_invalid")
        expected_query = NCMQueryData(
            ncm_spec=plan.ncm_spec,
            evidence=_resolved_ncm_evidence(binding["evidence_state"], plan),
            interventions=[{}],
            query_vars=[_engine_variable(outcome, plan) for outcome in result.selected_outcomes],
            n_samples=1,
        ).model_dump(mode="json")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("ncm_comparator_input_invalid") from exc
    if query != expected_query:
        raise ValueError("ncm_comparator_input_mismatch")
    samples = observed.get("samples")
    if (
        set(observed) != {"samples"}
        or not isinstance(samples, list)
        or not isinstance(seeds, list | tuple)
        or len(samples) != len(seeds)
    ):
        raise ValueError("ncm_comparator_sample_denominator_invalid")
    work = {item.event_id: item for item in result.physical_work_observations}
    policy_events = {
        event_id
        for trajectory in result.trajectories
        for event_id in trajectory.diagnostics.get("physical_work_event_ids", ())
    }
    baseline: dict[int, dict[str, float]] = {}
    spec_refs: set[str] = set()
    for seed, sample in zip(seeds, samples, strict=True):
        if not isinstance(sample, dict) or set(sample) != {
            "seed",
            "outcomes",
            "physical_work_event_id",
        }:
            raise ValueError("ncm_comparator_sample_invalid")
        event = work.get(sample["physical_work_event_id"])
        values = sample["outcomes"]
        if (
            type(seed) is not int
            or sample["seed"] != seed
            or not isinstance(values, dict)
            or set(values) != set(result.selected_outcomes)
            or event is None
            or event.status != "completed"
            or event.effective_seed != seed
            or event.event_id in policy_events
        ):
            raise ValueError("ncm_comparator_work_binding_invalid")
        try:
            if any(
                type(value) not in (int, float) or not math.isfinite(value)
                for value in values.values()
            ):
                raise ValueError("ncm_comparator_sample_non_finite")
            baseline[seed] = {name: float(value) for name, value in values.items()}
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("ncm_comparator_sample_non_finite") from exc
        spec_refs.add(event.physical_spec_ref)
    if len(spec_refs) != 1:
        raise ValueError("ncm_comparator_physical_spec_mismatch")
    for trajectory in result.trajectories:
        for point in trajectory.points:
            sampling = point.replication_sampling
            if sampling is None or tuple(sample.seed for sample in sampling.samples) != tuple(
                seeds
            ):
                raise ValueError("ncm_comparator_paired_samples_missing")
            for sample in sampling.samples:
                if any(
                    sample.effects[outcome]
                    != sample.outcomes[outcome] - baseline[sample.seed][outcome]
                    for outcome in result.selected_outcomes
                ):
                    raise ValueError("ncm_comparator_paired_effect_mismatch")
            for key in result.selected_outcomes:
                exact = (
                    trajectory.diagnostics.get("numeric_reduction_policy")
                    == "finite_binary64_mean.v1"
                )
                if point.outcomes[key] != _finite_mean(
                    [sample.outcomes[key] for sample in sampling.samples], exact=exact
                ) or point.effect[key] != _finite_mean(
                    [sample.effects[key] for sample in sampling.samples], exact=exact
                ):
                    raise ValueError("ncm_comparator_aggregate_mismatch")
                for metric, reported in (
                    ("outcomes", sampling.outcomes_standard_error[key]),
                    ("effects", sampling.effects_standard_error[key]),
                ):
                    expected = _sample_standard_error(
                        [getattr(sample, metric)[key] for sample in sampling.samples]
                    )
                    if reported != expected:
                        raise ValueError("ncm_comparator_standard_error_mismatch")


@dataclass(frozen=True, slots=True)
class _SelectedEngine:
    """Selected engine plan plus all attempted eligibility decisions."""

    decision: EngineDecision
    plan: EnginePlan
    decisions: tuple[EngineDecision, ...]


@dataclass(frozen=True, slots=True)
class _CouplingSupportDecision:
    """Engine support decision for the already-classified S5 coupling graph."""

    classification: CouplingRegimeClassification | None
    support_status: CouplingSupportStatus
    blockers: tuple[str, ...]
    coupling_classes: tuple[BoundaryCouplingKind, ...]
    general_equilibrium: bool
    gate_blocked: bool = False

    @property
    def engine_supported(self) -> bool:
        """Return whether the selected engine can ground the classified coupling."""

        return self.support_status != "unsupported"


def build_content_bound_simulation_receipt(
    *,
    engine_kind: str,
    payload: Mapping[str, Any],
    diagnostics: Mapping[str, Any],
) -> SimulationProofReceipt:
    """Build a deterministic receipt over real trajectory, metrics, and diagnostics."""

    payload_dict = _json_ready(payload)
    schema_version = payload_dict.get("schema_version", JOINT_SIMULATION_HORIZON_SCHEMA_VERSION)
    if schema_version not in _JOINT_SIMULATION_HORIZON_SCHEMA_VERSIONS:
        raise ProofReceiptError("receipt_schema_version_unsupported")
    diagnostics_dict = _json_ready(diagnostics)
    if schema_version == JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION and (
        _contains_negative_zero(payload_dict) or _contains_negative_zero(diagnostics_dict)
    ):
        raise ProofReceiptError("n5_signed_zero_payload_not_persistable")
    trajectory_hash = gy_content_hash(
        payload_dict.get("trajectory", payload_dict.get("trajectories", ()))
    )
    trajectory_count = _trajectory_count(payload_dict)
    if diagnostics_dict.get("engine_run_claimed") is True and trajectory_count == 0:
        raise ProofReceiptError("receipt_engine_run_missing")
    if trajectory_count == 0:
        calibration_status: SimulationCalibrationStatus = (
            "unsupported_coupling_gated"
            if diagnostics_dict.get(
                "coupling_gate_blocked",
                diagnostics_dict.get("coupling_support_status") == "unsupported",
            )
            else "no_run"
        )
        authoritative_for: tuple[Literal["simulation_numerical_uncertainty"], ...] = ()
    else:
        calibration_status = "content_bound_run_receipt"
        authoritative_for = ("simulation_numerical_uncertainty",)
    metrics_hash = gy_content_hash(
        payload_dict.get("metrics", payload_dict.get("engine_decisions", ()))
    )
    diagnostics_hash = gy_content_hash(diagnostics_dict)
    payload_hash = gy_content_hash(
        {
            "payload": payload_dict,
            "diagnostics": diagnostics_dict,
            "trajectory_hash": trajectory_hash,
            "metrics_hash": metrics_hash,
            "diagnostics_hash": diagnostics_hash,
        }
    )
    return SimulationProofReceipt(
        schema_version=schema_version,
        receipt_id=f"joint_sim_receipt_{payload_hash.removeprefix('sha256:')[:16]}",
        engine_kind=engine_kind,
        payload_hash=payload_hash,
        trajectory_hash=trajectory_hash,
        metrics_hash=metrics_hash,
        diagnostics_hash=diagnostics_hash,
        diagnostics_attached=bool(diagnostics_dict),
        trajectory_count=trajectory_count,
        authoritative_for=authoritative_for,
        calibration_status=calibration_status,
    )


def bind_world_state_consumption(
    result: JointSimulationResult,
    consumption: WorldStateConsumptionRecord,
) -> JointSimulationResult:
    """Content-bind the state actually installed into the candidate N5 plan."""

    if result.schema_version not in {
        JOINT_SIMULATION_HORIZON_V1_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_REPLICATION_UNCERTAINTY_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
    }:
        raise ProofReceiptError("state_consumption_requires_unbound_engine_result")
    verify_simulation_receipt(result.receipt, result.content_bound_payload())
    if result.world_model_record_content_hash != consumption.world_model_record_content_hash:
        raise ProofReceiptError("state_consumption_world_mismatch")
    if (
        not any(
            item.engine_kind == "program_graph" and item.decision == "selected"
            for item in result.engine_decisions
        )
        or not result.trajectories
    ):
        raise ProofReceiptError("state_consumption_program_run_missing")
    payload = deepcopy(result.content_bound_payload())
    if result.schema_version == JOINT_SIMULATION_HORIZON_V1_SCHEMA_VERSION:
        payload["schema_version"] = JOINT_SIMULATION_HORIZON_STATE_CONSUMPTION_SCHEMA_VERSION
    elif result.schema_version == JOINT_SIMULATION_HORIZON_REPLICATION_UNCERTAINTY_SCHEMA_VERSION:
        payload["schema_version"] = JOINT_SIMULATION_HORIZON_REPLICATION_UNCERTAINTY_SCHEMA_VERSION
    # Fresh receipts bind the same complete typed projection the live verifier
    # and persisted model expose, including explicit unknown nullable fields.
    # Historical signed payloads are retained by their existing readers.
    payload["state_consumption"] = consumption.model_dump(mode="json")
    packet = dict(payload["promotion_ready_value_packet"])
    packet["authority_blockers"] = list(
        dict.fromkeys((*packet.get("authority_blockers", ()), *consumption.authority_limitations))
    )
    payload["promotion_ready_value_packet"] = packet
    receipt = build_content_bound_simulation_receipt(
        engine_kind=result.receipt.engine_kind,
        payload=payload,
        diagnostics=payload["diagnostics"],
    )
    bound = JointSimulationResult.model_validate(
        {**payload, "receipt": receipt.model_dump(mode="json")}
    )
    bound._content_payload = payload
    verify_simulation_receipt(bound.receipt, bound.content_bound_payload())
    return bound


_RECEIPT_MEMO: ContextVar[dict[object, bytes] | None] = ContextVar(
    "joint_simulation_receipt_operation", default=None
)
_RECEIPT_CAS_BINDING: ContextVar[tuple[bytes, object, str, int, object, object, object] | None] = (
    ContextVar("joint_simulation_receipt_cas_binding", default=None)
)
_RECEIPT_MEMO_MAX_ENTRIES = 8
_RECEIPT_MEMO_MAX_BYTES = 32 * 1024 * 1024
_NATIVE_GY_HASH = gy_content_hash
_NATIVE_GY_RULE_IDENTITY = gy_content_hash_operation_rule_identity()


@contextmanager
def _receipt_verification_operation(*, fresh: bool = False) -> Iterator[None]:
    """Join one operation-local receipt memo and discard it at the outer boundary."""
    if not fresh and _RECEIPT_MEMO.get() is not None:
        yield
        return
    token = _RECEIPT_MEMO.set({})
    binding_token = _RECEIPT_CAS_BINDING.set(None)
    try:
        yield
    finally:
        _RECEIPT_CAS_BINDING.reset(binding_token)
        _RECEIPT_MEMO.reset(token)


def _receipt_verification_scoped[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Limit memo lifetime to one synchronous action or worker operation."""

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with _receipt_verification_operation():
            return function(*args, **kwargs)

    return wrapped


def _receipt_verification_worker_scoped[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Never inherit a POST or earlier worker's receipt memo across a job boundary."""

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with _receipt_verification_operation(fresh=True):
            return function(*args, **kwargs)

    return wrapped


@contextmanager
def _cas_receipt_verification_binding(
    payload_bytes: bytes, identity: object, *, canon: object
) -> Iterator[None]:
    """Bind only freshly verified selected CAS bytes during the current read."""
    from polisyos.core.artifacts import CanonInfo

    token = _RECEIPT_CAS_BINDING.set(None)
    try:
        if (
            _RECEIPT_MEMO.get() is not None
            and type(payload_bytes) is bytes
            and len(payload_bytes) <= _RECEIPT_MEMO_MAX_BYTES
            and type(canon) is CanonInfo
            and canon.name == "polisyos.canon.json"
        ):
            try:
                rules = _receipt_rule_identity()
                decoded = from_canonical_bytes(
                    payload_bytes, max_depth=canon.max_depth, version=canon.version
                )
                if type(decoded) is not dict or "receipt" not in decoded:
                    raise ValueError("receipt_binding_invalid")
                receipt = decoded.pop("receipt")
                frozen_payload = _freeze_receipt_json(decoded)
                frozen_receipt = _freeze_receipt_json(receipt)
                if _receipt_rule_identity() != rules:
                    raise ValueError("receipt_binding_rule_changed")
            except (TypeError, ValueError, RecursionError):
                pass
            else:
                _RECEIPT_CAS_BINDING.set(
                    (
                        payload_bytes,
                        identity,
                        canon.version,
                        canon.max_depth,
                        rules,
                        frozen_payload,
                        frozen_receipt,
                    )
                )
        yield
    finally:
        _RECEIPT_CAS_BINDING.reset(token)


def _freeze_receipt_json(value: object) -> object:
    """Detach and freeze the native JSON tree decoded inside one CAS binding."""
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise ValueError("receipt_binding_invalid_key")
        return types.MappingProxyType(
            {key: _freeze_receipt_json(item) for key, item in value.items()}
        )
    if type(value) is list:
        return tuple(_freeze_receipt_json(item) for item in value)
    if type(value) is float and not math.isfinite(value):
        raise ValueError("receipt_binding_nonfinite")
    if type(value) not in (str, int, float, bool, type(None)):
        raise ValueError("receipt_binding_invalid_value")
    return value


def _same_exact_json(left: object, right: object) -> bool:
    """Compare decoded JSON without bool/int or signed-zero coercion."""
    pending = [(left, right)]
    while pending:
        a, b = pending.pop()
        if type(a) is types.MappingProxyType and type(b) is dict:
            if a.keys() != b.keys():
                return False
            pending.extend((a[key], b[key]) for key in a)
            continue
        if type(a) is tuple and type(b) is list:
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b, strict=True))
            continue
        if type(a) is not type(b):
            return False
        if type(a) is dict:
            if any(type(key) is not str for key in a) or a.keys() != b.keys():
                return False
            pending.extend((a[key], b[key]) for key in a)
        elif type(a) is list:
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b, strict=True))
        elif type(a) is float:
            if not math.isfinite(a) or a.hex() != b.hex():
                return False
        elif type(a) in (str, int, bool, type(None)):
            if a != b:
                return False
        else:
            return False
    return True


def _receipt_rule_identity() -> tuple[object, ...]:
    """Capture the live receipt and GY rule configuration, including exclusions."""
    functions = (
        build_content_bound_simulation_receipt,
        _json_ready,
        _trajectory_count,
        _contains_negative_zero,
        gy_content_hash,
        from_canonical_bytes,
    )
    if any(
        type(fn) is not types.FunctionType
        or fn.__closure__ is not None
        or (fn.__kwdefaults__ is not None and type(fn.__kwdefaults__) is not dict)
        for fn in functions
    ):
        raise ValueError("receipt_rule_identity_not_established")
    gy_identity = gy_content_hash_operation_rule_identity()
    if gy_identity is None:
        raise ValueError("receipt_gy_rule_identity_not_established")
    return (
        tuple(
            (
                fn,
                getattr(fn, "__code__", None),
                getattr(fn, "__defaults__", None),
                tuple(sorted((getattr(fn, "__kwdefaults__", None) or {}).items())),
            )
            for fn in functions
        ),
        gy_identity,
        _JOINT_SIMULATION_HORIZON_SCHEMA_VERSIONS,
        JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION,
        JOINT_SIMULATION_HORIZON_SCHEMA_VERSION,
        tuple(SimulationProofReceipt.model_fields),
        SimulationProofReceipt.__eq__,
        SimulationProofReceipt.__pydantic_validator__,
        SimulationProofReceipt.__pydantic_serializer__,
        json.JSONEncoder,
        json.JSONEncoder.encode,
        json.JSONEncoder.iterencode,
        json.dumps,
        hashlib.sha256,
        np.signbit,
        np.any,
    )


def _receipt_cas_memo_key(
    receipt: SimulationProofReceipt, payload: Mapping[str, Any]
) -> tuple[object, ...] | None:
    memo, binding = _RECEIPT_MEMO.get(), _RECEIPT_CAS_BINDING.get()
    if memo is None or binding is None:
        return None
    raw, identity, version, max_depth, rules, frozen_payload, frozen_receipt = binding
    try:
        if _receipt_rule_identity() != rules:
            return None
        if not _same_exact_json(frozen_payload, payload) or not _same_exact_json(
            frozen_receipt, receipt.model_dump(mode="json")
        ):
            return None
        key = (identity, raw, version, max_depth, rules)
        hash(key)
        return key
    except (TypeError, ValueError, RecursionError):
        return None


def verify_simulation_receipt(
    receipt: SimulationProofReceipt,
    payload: Mapping[str, Any],
) -> None:
    """Recompute and verify a simulation receipt against a real run payload."""

    key = _receipt_cas_memo_key(receipt, payload)
    memo = _RECEIPT_MEMO.get()
    if key is not None and memo is not None and key in memo:
        return
    diagnostics = payload.get("diagnostics", {}) if isinstance(payload, Mapping) else {}
    trajectories = payload.get("trajectories", ()) if isinstance(payload, Mapping) else ()
    trajectory_count = _trajectory_count(payload) if isinstance(payload, Mapping) else 0
    if receipt.calibration_status == "content_bound_run_receipt" and trajectory_count == 0:
        raise ProofReceiptError("receipt_engine_run_missing")
    if receipt.calibration_status != "content_bound_run_receipt" and trajectory_count != 0:
        raise ProofReceiptError("receipt_no_run_has_trajectories")
    if (
        isinstance(diagnostics, Mapping)
        and diagnostics.get("engine_run_claimed") is True
        and (
            not isinstance(trajectories, Sequence)
            or isinstance(trajectories, str | bytes | bytearray)
            or not trajectories
        )
    ):
        raise ProofReceiptError("receipt_engine_run_missing")
    expected = build_content_bound_simulation_receipt(
        engine_kind=receipt.engine_kind,
        payload=payload,
        diagnostics=diagnostics if isinstance(diagnostics, Mapping) else {},
    )
    if receipt != expected:
        raise ProofReceiptError(
            "receipt_content_mismatch",
            f"{receipt.receipt_id} does not bind to the supplied simulation payload",
        )
    if not receipt.diagnostics_attached:
        raise ProofReceiptError("receipt_diagnostics_missing")
    if key is not None and memo is not None:
        raw = _RECEIPT_CAS_BINDING.get()[0]
        while memo and (
            len(memo) >= _RECEIPT_MEMO_MAX_ENTRIES
            or sum(map(len, memo.values())) + len(raw) > _RECEIPT_MEMO_MAX_BYTES
        ):
            memo.pop(next(iter(memo)))
        memo[key] = raw


def _trajectory_count(payload: Mapping[str, Any]) -> int:
    raw = payload.get("trajectories", payload.get("trajectory", ()))
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes | bytearray):
        return len(raw)
    return 0


class JointSimulationHorizonController:
    """Thin N5 controller over registry-selected Foundry joint engines."""

    def __init__(
        self,
        *,
        method_registry: MethodRegistry | None = None,
        policy: JointSimulationControllerPolicy | None = None,
        model_state_limits: ModelStateResourceLimits | None = None,
        producer_budget_observer: ProducerBudgetObserver | None = None,
        physical_n5_budget_scope: VerifiedNLJobBudgetScope | None = None,
        _prepared_configuration: PreparedJointSimulationConfiguration | None = None,
    ) -> None:
        from polisyos.core.contracts import resolve_model_state_resource_limits

        if policy is not None and not isinstance(policy, JointSimulationControllerPolicy):
            raise TypeError("policy must be a JointSimulationControllerPolicy")
        self._registry = (
            method_registry if method_registry is not None else MethodRegistry.get_instance()
        )
        prepared = _prepared_configuration
        if prepared is None:
            prepared = prepare_joint_simulation_configuration(policy=policy)
        elif type(prepared) is not PreparedJointSimulationConfiguration:
            raise TypeError("n5_prepared_configuration_untyped")
        elif policy is not None and policy is not prepared.policy:
            raise ValueError("n5_prepared_policy_conflict")
        self._prepared_configuration = prepared
        self.policy = prepared.policy
        if producer_budget_observer is not None and (
            type(producer_budget_observer) is not ProducerBudgetObserver
        ):
            raise TypeError("n5_budget_observer_not_canonical")
        self._producer_budget_observer = producer_budget_observer
        self._physical_n5_budget_scope = physical_n5_budget_scope
        self._model_state_limits = resolve_model_state_resource_limits(model_state_limits)
        self._settings = prepared.runtime_settings
        self._last_n5_implementation_capture: object | None = None

    @classmethod
    def for_contract_testing(
        cls,
        *,
        method_registry: MethodRegistry | None = None,
        disable_coupling_gate: bool = False,
        trust_declared_equilibrium_semantics: bool = False,
        trust_method_tags_for_semantics: bool = False,
        force_run_receipt_for_no_trajectories: bool = False,
        shrink_world_credal_state: bool = False,
        fabricate_interaction_terms: bool = False,
    ) -> JointSimulationHorizonController:
        """Return a non-authoritative N5 controller for mutation probes."""

        controller = cls(method_registry=method_registry)
        controller._settings = _RuntimeSettings(
            authority_scope="contract_testing",
            disable_coupling_gate=disable_coupling_gate,
            trust_declared_equilibrium_semantics=trust_declared_equilibrium_semantics,
            trust_method_tags_for_semantics=trust_method_tags_for_semantics,
            force_run_receipt_for_no_trajectories=force_run_receipt_for_no_trajectories,
            shrink_world_credal_state=shrink_world_credal_state,
            fabricate_interaction_terms=fabricate_interaction_terms,
        )
        return controller

    def run(
        self,
        request: JointSimulationRequest,
        *,
        _program_graph_input_preflight: Callable[
            [JointSimulationRequest, EnginePlan, EngineDecision],
            ProgramGraphInputPreflightResult | None,
        ]
        | None = None,
    ) -> JointSimulationResult:
        """Run individual, pairwise, and joint horizons or fail closed."""

        if request._historical_step_seeds:
            raise JointSimulationControllerError("archived_step_seeds_are_read_only")
        self._last_n5_implementation_capture = None
        # model_copy(update=...) can bypass the request's public field validator.
        # An empty set cannot become a synthetic joint/comparator execution.
        if not request.intervention_atoms:
            raise JointSimulationControllerError("intervention_atoms_missing")
        _validate_ncm_comparator_request(request)
        self._validate_world_model_record(request)
        world_input = consume_world_model_record_for_simulation(request.world_model_record)
        for atom in request.intervention_atoms:
            resolve_intervention_atom_world_binding(atom, request.world_model_record)

        selected = self._select_engine(request)
        from polisyos.runtime.quality.n5_candidate_content import active_candidate_n5_content_run

        content_run = active_candidate_n5_content_run(self)
        if content_run is not None:
            content_run.require_replay_engine(selected.decision)
        decision = selected.decision
        selected_plan = selected.plan
        decisions = selected.decisions
        if (
            request.comparator_profile is not None
            and decision.decision == "selected"
            and decision.engine_kind != "ncm_parallel_worlds"
        ):
            raise JointSimulationControllerError("ncm_comparator_engine_mismatch")
        numeric_contract: dict[str, Any] | None = None
        if request.comparator_profile is not None and decision.decision == "selected":
            from polisyos.foundry.methods.causal import NCMEngineMethod
            from polisyos.runtime.quality.ncm_numeric_profile import (
                NCMNumericProfileUnsupportedError,
            )

            try:
                if self._registry.get(decision.method_fqn) is not NCMEngineMethod:
                    raise NCMNumericProfileUnsupportedError("numeric_profile_method_not_canonical")
                numeric_contract = _ncm_numeric_contract_from_binding(
                    _ncm_comparator_request_projection(request, selected_plan, decision)
                )
            except (NCMNumericProfileUnsupportedError, KeyError, TypeError, ValueError):
                # Candidate simulation may run; this narrower classification remains unsupported.
                numeric_contract = None
        coupling_support = _resolve_coupling_support(
            request=request,
            engine_kind=decision.engine_kind,
            gate_disabled=self._settings.disable_coupling_gate,
        )
        if decision.decision == "selected" and not coupling_support.engine_supported:
            decision = _unsupported(
                selected_plan,
                "coupling_composition_gate_unsupported",
                coupling_support.blockers,
            )
            decisions = (*decisions[:-1], decision)
        if decision.decision != "selected":
            coupling_support = _aggregate_no_run_coupling_support(
                request=request,
                decisions=decisions,
                gate_disabled=self._settings.disable_coupling_gate,
            )
        elif not (
            (
                decision.engine_kind == "ncm_parallel_worlds"
                and request.comparator_profile is not None
            )
            or (
                decision.engine_kind == "program_graph"
                and request.program_graph_comparator_profile is not None
            )
        ):
            for outcome in request.selected_outcomes:
                _baseline_value(request, outcome)
        semantic_input = None
        if decision.decision == "selected" and decision.engine_kind == "program_graph":
            semantic_input = _require_program_graph_input_preflight(
                request, selected_plan, decision, _program_graph_input_preflight
            )
        equilibrium = {decision.objective_ref: decision.equilibrium_semantics}
        trajectories: tuple[SimulationTrajectory, ...] = ()
        marginal_effects: dict[str, dict[int, dict[str, float]]] = {}
        interaction_terms: tuple[InteractionTerm, ...] = ()
        higher_order_residuals: dict[str, dict[int, float]] = {}
        higher_order_residual_sampling: dict[str, dict[int, ReplicationSamplingSummary]] = {}
        checked_interaction_orders: tuple[int, ...] = ()
        interaction_evidence_issues: tuple[str, ...] = ()
        interaction_sampling_issues: tuple[str, ...] = ()
        diagnostics: dict[str, Any] = {
            "world_model_record_id": request.world_model_record.world_model_record_id,
            "world_model_record_content_hash": request.world_model_record.content_hash,
            "world_input_ref": world_input.world_model_record_id,
            "horizon_loop_iterations": (
                len(request.horizon.steps())
                if decision.temporal_capability == "multi_period"
                else 1
            ),
            "temporal_capability": decision.temporal_capability,
            "unsupported_objectives": [],
            "unsupported_reasons": [],
            "controller_authority_scope": self._settings.authority_scope,
            "coupling_gate_disabled": self._settings.disable_coupling_gate,
            "coupling_support_status": coupling_support.support_status,
            "coupling_support_blockers": list(coupling_support.blockers),
            "coupling_gate_blocked": coupling_support.gate_blocked,
            "comparator_refs": list(request.comparator_refs),
            "comparator_refs_status": "not_established",
            "effect_basis": "outcome_minus_request_baseline_state",
            "effect_basis_status": "not_established",
            "physical_time_basis_status": (
                "not_established"
                if decision.temporal_capability == "multi_period"
                else "not_applicable"
            ),
            "evidence_source": (
                "explicit_evidence_state"
                if request.evidence_state is not None
                else "legacy_baseline_state_compat"
            ),
            "requested_replications": int(request.replications),
            **(
                {"replication_seed_schedule": "disjoint_step_ranges.v2"}
                if _replication_stride(request) > 1
                else {}
            ),
            "replication_seeds": list(_replication_seeds(request)),
            "checked_interaction_orders": [],
            "engine_run_claimed": False,
            "interaction_numerical_tolerance": {"status": "not_established"},
            "invocation_quota_capacity": (
                "protected_profile_configured"
                if self._producer_budget_observer is not None
                and self._producer_budget_observer.invocation_guarantee == "protected_invocations"
                else "no_guarantee"
            ),
            "invocation_quota_verification": "fresh_ledger_read_required",
        }
        if request.observed_world_slot_inputs:
            diagnostics["world_model_observed_input_bindings"] = [
                item.model_dump(mode="json") for item in request.observed_world_slot_inputs
            ]
            diagnostics["world_model_observed_input_authority_purpose"] = (
                "candidate_simulation_input"
            )
        if decision.decision == "selected":
            numeric_limitations = _assignment_numeric_limitations(
                request.intervention_atoms, decision.engine_kind
            )
            if numeric_limitations:
                diagnostics["intervention_numeric_limitations"] = numeric_limitations
            if decision.engine_kind == "program_graph" and (
                request.program_graph_comparator_profile is None
            ):
                diagnostics["intervention_semantics_limitation"] = (
                    "program_parameter_override_atom_semantics_not_established"
                )

        if decision.decision == "selected":
            runner = self._engine_runners().get(decision.engine_kind)
            if runner is None:
                diagnostics["unsupported_objectives"].append(decision.objective_ref)
            else:
                try:
                    produced = (
                        self._run_semantic_program_graph_horizon(
                            request, selected_plan, decision, semantic_input
                        )
                        if semantic_input is not None
                        else runner(request, selected_plan, decision)
                    )
                    trajectories = tuple(produced)
                    if type(produced) is _PhysicalRunOutput:
                        diagnostics["physical_work_capture_status"] = "observed"
                        diagnostics["physical_work_observations"] = [
                            item.model_dump(mode="json") for item in produced.observations
                        ]
                        diagnostics["producer_budget_observations"] = {
                            item.source_basis_digest: item.model_dump(mode="json")
                            for item in produced.budget_observations
                        }
                        if produced.comparator_record is not None:
                            diagnostics["ncm_conditional_comparator"] = produced.comparator_record
                            diagnostics["effect_basis"] = "paired_conditional_model_difference.v1"
                            diagnostics["effect_basis_status"] = "established"
                            diagnostics["comparator_refs_status"] = "selected_manifest_required"
                        if produced.program_graph_comparator is not None:
                            diagnostics["program_graph_paired_comparator"] = (
                                produced.program_graph_comparator.model_dump(mode="json")
                            )
                            diagnostics["effect_basis"] = (
                                "same_seed_compiled_intervention_difference.v4"
                            )
                            diagnostics["effect_basis_status"] = "established"
                            diagnostics["comparator_refs_status"] = "selected_manifest_required"
                except _PhysicalWorkInterruptedError as exc:
                    # A recorded work interruption must not turn an actual
                    # access denial into an ordinary partial numerical result.
                    raise_artifact_read_access_error(exc)
                    trajectories = exc.trajectories
                    diagnostics["physical_work_capture_status"] = "observed"
                    diagnostics["physical_work_interruption"] = exc.code
                    diagnostics["physical_work_observations"] = [
                        item.model_dump(mode="json") for item in exc.observations
                    ]
                    if exc.method_metric_horizon_failure_capture is not None:
                        diagnostics["method_metric_horizon_failure_capture"] = (
                            exc.method_metric_horizon_failure_capture.model_dump(mode="json")
                        )
                    diagnostics["producer_budget_observations"] = {
                        item.source_basis_digest: item.model_dump(mode="json")
                        for item in exc.budget_observations
                    }
                    if exc.comparator_record is not None:
                        diagnostics["ncm_conditional_comparator"] = exc.comparator_record
                        diagnostics["effect_basis"] = "paired_conditional_model_difference.v1"
                        diagnostics["comparator_refs_status"] = "selected_manifest_required"
                    if exc.program_graph_comparator is not None:
                        diagnostics["program_graph_paired_comparator"] = (
                            exc.program_graph_comparator.model_dump(mode="json")
                        )
                        diagnostics["effect_basis"] = (
                            "same_seed_compiled_intervention_difference.v4"
                        )
                        diagnostics["comparator_refs_status"] = "selected_manifest_required"
                    if exc.projection_error_code is not None:
                        diagnostics["projection_error_code"] = exc.projection_error_code
                        if exc.projection_error_context is not None:
                            diagnostics["projection_error_context"] = exc.projection_error_context
                    if exc.budget_refusal_basis is not None:
                        diagnostics["budget_interruption_basis"] = exc.budget_refusal_basis
                diagnostics["engine_run_claimed"] = bool(trajectories)
                if trajectories:
                    self._validate_selected_trajectories(
                        request=request,
                        plan=selected_plan,
                        decision=decision,
                        trajectories=trajectories,
                    )
        else:
            unsupported_decisions = tuple(item for item in decisions if item.decision != "selected")
            diagnostics["unsupported_objectives"].extend(
                item.objective_ref for item in unsupported_decisions
            )
            diagnostics["unsupported_reasons"].extend(
                {
                    "objective_ref": item.objective_ref,
                    "reason": item.reason,
                    "blockers": list(item.blockers),
                }
                for item in unsupported_decisions
            )

        work_events = tuple(
            PhysicalSimulationWorkObservation.model_validate(raw)
            for raw in diagnostics.get("physical_work_observations", ())
        )
        diagnostics.setdefault("physical_work_capture_status", "not_established")
        diagnostics.setdefault("physical_work_observations", [])
        diagnostics.setdefault("producer_budget_observations", {})
        diagnostics["physical_work_units"] = len(work_events)
        diagnostics["physical_work_unit"] = "physical_simulation_invocation"
        diagnostics["physical_work_usd_cost_status"] = "not_established"
        diagnostics["budget_admission_status"] = (
            "current_owner_checked"
            if self._producer_budget_observer is not None
            and "physical_work_interruption" not in diagnostics
            and work_events
            else "not_established"
        )
        if trajectories:
            marginal_effects = _marginal_effects(trajectories)
            coverage = _interaction_coverage(
                request,
                trajectories,
            )
            interaction_evidence_issues = coverage.issues
            pair_sampling_issues: list[str] = []
            replication_seeds = _replication_seeds(request)
            interaction_terms = tuple(
                _interaction_terms(
                    request,
                    coverage,
                    replication_seeds=replication_seeds,
                    sampling_issues=pair_sampling_issues,
                )
            )
            higher_order_residuals = _higher_order_residuals(request, coverage)
            higher_order_residual_sampling, residual_sampling_issues = (
                _higher_order_residual_sampling(
                    request,
                    coverage,
                    replication_seeds=replication_seeds,
                )
            )
            interaction_sampling_issues = tuple(
                sorted(
                    set(
                        pair_sampling_issues
                        + list(residual_sampling_issues)
                        + (["interaction_evidence_incomplete"] if coverage.issues else [])
                    )
                )
            )
            diagnostics["interaction_sampling_issues"] = list(interaction_sampling_issues)
            checked_interaction_orders = _checked_interaction_orders(
                request,
                coverage,
            )
            diagnostics["checked_interaction_orders"] = list(checked_interaction_orders)
            diagnostics["interaction_evidence_issues"] = list(interaction_evidence_issues)
            if self._settings.fabricate_interaction_terms:
                interaction_terms = _contract_testing_fabricated_interactions(interaction_terms)
        else:
            empty_coverage = _interaction_coverage(request, trajectories)
            interaction_evidence_issues = empty_coverage.issues
            interaction_sampling_issues = (
                ("interaction_evidence_incomplete",) if empty_coverage.issues else ()
            )
            diagnostics["interaction_sampling_issues"] = list(interaction_sampling_issues)
            diagnostics["interaction_evidence_issues"] = list(interaction_evidence_issues)

        qualified_numeric: Literal["additive", "non_additive", "unsupported"] | None = None
        comparator = diagnostics.get("ncm_conditional_comparator")
        if (
            numeric_contract is not None
            and isinstance(comparator, dict)
            and "physical_work_interruption" not in diagnostics
        ):
            qualified_numeric = _evaluate_ncm_numeric_contract(
                numeric_contract,
                trajectories,
                comparator["result"]["samples"],
                interaction_terms,
                higher_order_residuals,
            )
            if qualified_numeric is not None:
                diagnostics["interaction_numerical_tolerance"] = {
                    "status": "qualified",
                    "contract": numeric_contract,
                }
        feedback = _feedback_classification(
            request=request,
            interaction_terms=interaction_terms,
            higher_order_residuals=higher_order_residuals,
            checked_interaction_orders=checked_interaction_orders,
            unsupported=decision.decision != "selected",
            coupling_support=coupling_support,
            decision_blockers=tuple(blocker for item in decisions for blocker in item.blockers),
            interaction_evidence_issues=interaction_evidence_issues,
            aggregate_order_three_plus=len(request.intervention_atoms) >= 4,
            higher_order_residual_sampling=higher_order_residual_sampling,
            interaction_sampling_status=_interaction_sampling_status(
                interaction_terms,
                higher_order_residual_sampling,
                (*interaction_sampling_issues, *interaction_evidence_issues),
                no_interactions_applicable=len(request.intervention_atoms) < 2,
            ),
            interaction_sampling_issues=interaction_sampling_issues,
            qualified_numeric_decision=qualified_numeric,
        )
        authority_blockers = ["simulation_only_k_sim_not_world_evidence"]
        if semantic_input is not None:
            diagnostics["semantic_program_graph_bindings_ref"] = (
                semantic_input.request.input_bindings_ref.model_dump(mode="json")
            )
            authority_blockers.append("semantic_program_graph_candidate_only")
        authority_blockers.extend(diagnostics.get("intervention_numeric_limitations", ()))
        if "intervention_semantics_limitation" in diagnostics:
            authority_blockers.append(str(diagnostics["intervention_semantics_limitation"]))
        if "physical_work_interruption" in diagnostics:
            authority_blockers.append(str(diagnostics["physical_work_interruption"]))
        if trajectories and diagnostics["effect_basis_status"] != "established":
            authority_blockers.append("simulation_effect_basis_not_established")
        if trajectories and decision.temporal_capability == "multi_period":
            authority_blockers.append("horizon_time_alignment_not_established")
        if interaction_evidence_issues:
            authority_blockers.append("interaction_evidence_incomplete")
        point_sampling_statuses = {
            point.replication_sampling.status
            for trajectory in trajectories
            for point in trajectory.points
            if point.replication_sampling is not None
        }
        if "standard_error_not_estimated" in point_sampling_statuses:
            authority_blockers.append("standard_error_not_estimated")
        if feedback.interaction_sampling_status == "not_established":
            authority_blockers.append("interaction_sampling_not_established")
        elif feedback.interaction_sampling_status == "standard_error_not_estimated":
            if "standard_error_not_estimated" not in authority_blockers:
                authority_blockers.append("standard_error_not_estimated")
            authority_blockers.append("interaction_sampling_not_established")
        if _sampling_variation_observed(interaction_terms, higher_order_residual_sampling):
            authority_blockers.append("interaction_sampling_variation_observed")
        if feedback.numeric_interaction == "unsupported":
            authority_blockers.append("interaction_numeric_classification_unsupported")
        value_packet = {
            "world_model_record_ref": request.world_model_record_ref,
            "world_model_record_content_hash": request.world_model_record.content_hash,
            "atom_ids": [atom.intervention_id for atom in request.intervention_atoms],
            "grounding_method_refs": [
                item.method_fqn for item in decisions if item.method_fqn is not None
            ],
            "comparator_refs_status": diagnostics["comparator_refs_status"],
            "effect_basis": diagnostics["effect_basis"],
            "effect_basis_status": (
                diagnostics["effect_basis_status"]
                if trajectories
                else "not_applicable_no_trajectory"
            ),
            "physical_time_basis_status": (
                "not_established"
                if decision.temporal_capability == "multi_period"
                else "not_applicable"
            ),
            "authority_blockers": authority_blockers,
            "uncertainty_kind": "K_sim",
        }
        world_credal_state_after = _json_ready(request.world_credal_state_before)
        if self._settings.shrink_world_credal_state:
            world_credal_state_after = _contract_testing_shrunk_credal_state(
                request.world_credal_state_before
            )
        result_without_receipt = {
            "schema_version": JOINT_SIMULATION_HORIZON_SCHEMA_VERSION,
            "world_model_record_ref": request.world_model_record_ref,
            "world_model_record_content_hash": request.world_model_record.content_hash,
            "atom_ids": [atom.intervention_id for atom in request.intervention_atoms],
            "selected_outcomes": list(request.selected_outcomes),
            "horizon": request.horizon.model_dump(mode="json"),
            "engine_decisions": [item.model_dump(mode="json") for item in decisions],
            "equilibrium_semantics": equilibrium,
            "trajectories": [item.model_dump(mode="json") for item in trajectories],
            "marginal_effects": _json_ready(marginal_effects),
            "interaction_terms": [item.model_dump(mode="json") for item in interaction_terms],
            "higher_order_residuals": _json_ready(higher_order_residuals),
            "higher_order_residual_sampling": _json_ready(higher_order_residual_sampling),
            "feedback_classification": feedback.model_dump(mode="json"),
            "uncertainty_kind": "K_sim",
            "world_credal_state_before": _json_ready(request.world_credal_state_before),
            "world_credal_state_after": world_credal_state_after,
            "acquisition_requests": [],
            "refinement_decisions": [],
            "promotion_ready_value_packet": _json_ready(value_packet),
            "diagnostics": _json_ready(diagnostics),
        }
        if _contains_negative_zero(result_without_receipt):
            raise JointSimulationControllerError("n5_signed_zero_payload_not_persistable")
        receipt = build_content_bound_simulation_receipt(
            engine_kind=decision.engine_kind,
            payload=result_without_receipt,
            diagnostics=diagnostics,
        )
        if self._settings.force_run_receipt_for_no_trajectories and not trajectories:
            receipt = receipt.model_copy(
                update={
                    "calibration_status": "content_bound_run_receipt",
                    "authoritative_for": ("simulation_numerical_uncertainty",),
                }
            )
        result = JointSimulationResult(**result_without_receipt, receipt=receipt)
        result._content_payload = result_without_receipt
        verify_simulation_receipt(result.receipt, result.content_bound_payload())
        return result

    def _validate_world_model_record(self, request: JointSimulationRequest) -> None:
        ref = request.world_model_record_ref
        if "pending" in ref.lower():
            raise JointSimulationControllerError(
                "world_model_record_ref_pending",
                "N5 requires the composed WorldModelRecord, not a pending placeholder",
            )
        accepted = {
            request.world_model_record.world_model_record_id,
            request.world_model_record.content_hash,
        }
        if ref not in accepted:
            raise JointSimulationControllerError(
                "world_model_record_ref_unresolved",
                f"{ref} does not resolve to the composed WorldModelRecord",
            )

    def _select_engine(self, request: JointSimulationRequest) -> _SelectedEngine:
        selectors = self._engine_selectors(request.world_model_record)
        decisions: list[EngineDecision] = []
        requested_steps = request.horizon.steps()
        requires_multi_period = len(requested_steps) > 1
        fallback_plan = request.engine_plan[0]
        for plan in request.engine_plan:
            selector = selectors.get(plan.engine_kind, self._select_registry_method_engine)
            decision = selector(plan)
            decision = self._resolve_engine_semantics(plan, decision)
            if decision.decision == "selected":
                coupling_support = _resolve_coupling_support(
                    request=request,
                    engine_kind=decision.engine_kind,
                    gate_disabled=self._settings.disable_coupling_gate,
                )
                if not coupling_support.engine_supported:
                    decision = _unsupported(
                        plan,
                        "coupling_composition_gate_unsupported",
                        coupling_support.blockers,
                    )
            if (
                decision.decision == "selected"
                and requires_multi_period
                and decision.temporal_capability != "multi_period"
            ):
                reason = (
                    "static_engine_cannot_ground_dynamic_horizon"
                    if decision.temporal_capability == "static"
                    else "engine_temporal_capability_unavailable"
                )
                blocker = (
                    "static_engine_temporal_capability"
                    if decision.temporal_capability == "static"
                    else "engine_temporal_capability_unsupported"
                )
                decision = _unsupported(plan, reason, (blocker,))
            if decision.decision == "selected":
                try:
                    _physical_plan_identity(plan)
                    _validate_atom_composition(
                        plan,
                        request.intervention_atoms,
                        steps=request.horizon.steps(),
                    )
                    if plan.engine_kind == "ncm_parallel_worlds":
                        evidence, _ = _effective_evidence_state(request)
                        _resolved_ncm_evidence(evidence, plan)
                except JointSimulationControllerError as exc:
                    decision = _unsupported(plan, exc.code, (exc.code,))
            decisions.append(decision)
            if decision.decision == "selected":
                return _SelectedEngine(decision=decision, plan=plan, decisions=tuple(decisions))
        return _SelectedEngine(
            decision=decisions[0],
            plan=fallback_plan,
            decisions=tuple(decisions),
        )

    def read_archived_step_payload(
        self,
        ref: ArtifactRef,
        *,
        store: ArtifactReader,
        expected_request: JointSimulationRequest,
        expected_receipt_payload_hash: str,
    ) -> dict[str, Any]:
        """Read a pinned v1 payload for inspection without admitting it as a current run."""
        if not expected_receipt_payload_hash or _replication_stride(expected_request) <= 1:
            raise ValueError("archived_step_seed_basis_required")
        historical = expected_request.model_copy()
        historical._historical_step_seeds = True
        recorded = self._load_selected_result(
            ref,
            store=store,
            expected_request=historical,
            expected_receipt_payload_hash=expected_receipt_payload_hash,
        )
        return recorded.content_bound_payload()

    def diagnose_archived_scalar_aggregation(
        self,
        ref: ArtifactRef,
        *,
        store: ArtifactReader,
        expected_request: JointSimulationRequest,
        expected_receipt_payload_hash: str,
    ) -> _ArchivedScalarAggregationDiagnostic:
        """Reconcile a pinned scalar recording with its selected Foundry step sources.

        The diagnostic records which scalar values bypassed a declared population
        aggregation. It carries no simulation receipt or authority for current use.
        """
        from polisyos.runtime.quality.generation_cycle import _decode_joint_simulation_result

        if not expected_receipt_payload_hash:
            raise ValueError("archived_scalar_aggregation_receipt_required")

        scalar_outcomes: set[str] = set()

        def project_archived_outcomes(
            state: object, outcomes: Sequence[str], plan: EnginePlan
        ) -> dict[str, float]:
            projected: dict[str, float] = {}
            for outcome in outcomes:
                try:
                    projected.update(_program_graph_outcomes(state, (outcome,), plan))
                except JointSimulationControllerError as exc:
                    if (
                        outcome not in plan.outcome_aggregations
                        or exc.code != "program_graph_outcome_aggregation_not_established"
                    ):
                        raise
                    value = _state_path_value(state, _engine_variable(outcome, plan))
                    # With no aggregation, only a finite rank-zero source can pass.
                    projected[outcome] = _selected_outcome_value(
                        value, outcome=outcome, engine_kind="program_graph"
                    )
                    scalar_outcomes.add(outcome)
            return projected

        with _decode_joint_simulation_result(
            ref,
            store=store,
            expected_request=expected_request,
            expected_receipt_payload_hash=expected_receipt_payload_hash,
        ) as (result, has_semantic_inputs):
            if not has_semantic_inputs:
                raise ValueError("archived_scalar_aggregation_sources_not_established")
            selected = self._validate_selected_result_structure(
                request=expected_request, result=result
            )
            readings: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
            for view in _semantic_result_read_views(store, selected.plan.program_store):
                scalar_outcomes.clear()
                limitations = _replay_semantic_program_graph_result_sources(
                    view,
                    result,
                    expected_request=expected_request,
                    project_outcomes=project_archived_outcomes,
                )
                if limitations is None or not scalar_outcomes:
                    raise ValueError("archived_scalar_aggregation_not_observed")
                readings.append((limitations, tuple(sorted(scalar_outcomes))))
            first = readings[0]
            if any(reading != first for reading in readings[1:]):
                raise ValueError("selected_semantic_readview_disagreement")
            return _ArchivedScalarAggregationDiagnostic(
                result_ref=ref,
                receipt_payload_hash=result.receipt.payload_hash,
                scalar_outcomes=first[1],
            )

    def _load_selected_result(
        self,
        ref: ArtifactRef,
        *,
        store: ArtifactReader,
        expected_world_model_record_content_hash: str | None = None,
        expected_atom_ids: Sequence[str] | None = None,
        expected_selected_outcomes: Sequence[str] | None = None,
        expected_receipt_payload_hash: str | None = None,
        expected_request: JointSimulationRequest | None = None,
    ) -> JointSimulationResult:
        """Own decoding and fresh semantic proof for one persisted selected result."""
        from polisyos.common.canonical_profile import CanonicalProfileRefusalError
        from polisyos.core.artifacts import ArtifactIntegrityError, ArtifactOwnershipError
        from polisyos.runtime.http.errors import RuntimeDependencyError
        from polisyos.runtime.quality.generation_cycle import (
            GenerationCycleError,
            _decode_joint_simulation_result,
            _joint_simulation_result_integrity_error,
            _JointSimulationBindingMismatchError,
        )

        with _decode_joint_simulation_result(
            ref,
            store=store,
            expected_world_model_record_content_hash=expected_world_model_record_content_hash,
            expected_atom_ids=expected_atom_ids,
            expected_selected_outcomes=expected_selected_outcomes,
            expected_receipt_payload_hash=expected_receipt_payload_hash,
            expected_request=expected_request,
        ) as (result, has_semantic_inputs):
            selected = None
            if expected_request is not None:
                try:
                    selected = self._validate_selected_result_structure(
                        request=expected_request, result=result
                    )
                except (
                    JointSimulationControllerError,
                    ProofReceiptError,
                    TypeError,
                    ValueError,
                ) as exc:
                    raise _JointSimulationBindingMismatchError(
                        "joint_simulation_result_execution_binding_invalid", str(exc)
                    ) from exc
            limitations = None
            if has_semantic_inputs:
                if expected_request is None:
                    raise _JointSimulationBindingMismatchError(
                        "joint_simulation_semantic_expected_request_required"
                    )
                views = (
                    _semantic_result_read_views(store, selected.plan.program_store)
                    if selected is not None
                    else (store,)
                )
                try:
                    for view in views:
                        observed = verify_semantic_program_graph_result_sources(
                            view, result, expected_request=expected_request
                        )
                        if limitations is not None and observed != limitations:
                            raise ValueError("selected_semantic_readview_disagreement")
                        limitations = observed
                except (
                    FileNotFoundError,
                    ArtifactOwnershipError,
                    RuntimeDependencyError,
                    OSError,
                ) as exc:
                    raise GenerationCycleError(
                        "joint_simulation_semantic_sources_unavailable"
                    ) from exc
                except (
                    CanonicalProfileRefusalError,
                    ArtifactIntegrityError,
                    TypeError,
                    ValueError,
                ) as exc:
                    _joint_simulation_result_integrity_error(
                        "semantic_program_graph_result_sources_invalid", exc
                    )
                if (
                    expected_request.program_graph_comparator_profile is not None
                    and limitations is None
                ):
                    raise _JointSimulationBindingMismatchError(
                        "joint_simulation_result_execution_binding_invalid",
                        "selected_program_graph_paired_comparator_not_established",
                    )
            result._verified_semantic_input_limitation_codes = limitations
            return result

    def validate_selected_result(
        self, *, request: JointSimulationRequest, result: JointSimulationResult
    ) -> None:
        """Recompute physical and semantic bindings, including custom-port results."""
        selected = self._validate_selected_result_structure(request=request, result=result)
        try:
            if (
                semantic_program_graph_result_inputs(result)
                or request.program_graph_comparator_profile is not None
            ):
                limitations = verify_semantic_program_graph_result_sources(
                    selected.plan.program_store, result, expected_request=request
                )
                if request.program_graph_comparator_profile is not None and limitations is None:
                    raise ValueError("selected_program_graph_paired_comparator_not_established")
        except (
            ProofReceiptError,
            JointSimulationControllerError,
            TypeError,
            ValueError,
            KeyError,
        ) as exc:
            raise JointSimulationControllerError(
                "selected_plan_execution_binding_missing", str(exc)
            ) from exc

    def _validate_selected_result_structure(
        self, *, request: JointSimulationRequest, result: JointSimulationResult
    ) -> _SelectedEngine:
        """Recompute the selected physical-plan binding for a produced N5 result.

        This is a candidate-only consistency check against the actual request and
        the same engine-selection and physical-ref owners used by ``run``. It
        does not establish scientific truth or authenticate a foreign producer.
        """
        if type(request) is not JointSimulationRequest or type(result) is not JointSimulationResult:
            raise JointSimulationControllerError("selected_plan_execution_binding_missing")
        try:
            _validate_ncm_comparator_request(request)
            # model_copy can bypass Pydantic validation; revisit the same
            # actual work/event owner used by fresh result construction.
            _ = result.physical_work_observations
            actual = result.model_dump(mode="json", exclude={"receipt"})
            payload = result.content_bound_payload()
            if not payload:
                # Freshly decoded nested results have no private payload cache.
                # Reconstruct and verify their complete serialized projection.
                payload = actual
            verify_simulation_receipt(result.receipt, payload)
            try:
                _receipt_rule_identity()
                exactly_equal = (
                    _NATIVE_GY_RULE_IDENTITY is not None
                    and gy_content_hash is _NATIVE_GY_HASH
                    and gy_content_hash_operation_rule_identity() == _NATIVE_GY_RULE_IDENTITY
                    and _same_exact_json(payload, actual)
                )
            except (TypeError, ValueError, RecursionError):
                exactly_equal = False
            if not exactly_equal and gy_content_hash(payload) != gy_content_hash(actual):
                raise ValueError("result_model_receipt_payload_mismatch")
            if (
                result.world_model_record_ref != request.world_model_record_ref
                or result.world_model_record_content_hash != request.world_model_record.content_hash
                or result.atom_ids
                != tuple(atom.intervention_id for atom in request.intervention_atoms)
                or result.selected_outcomes != request.selected_outcomes
                or result.horizon != request.horizon
                or result.diagnostics.get("requested_replications") != request.replications
                or result.diagnostics.get("replication_seeds") != list(_replication_seeds(request))
                or result.diagnostics.get("replication_seed_schedule")
                != ("disjoint_step_ranges.v2" if _replication_stride(request) > 1 else None)
                or not result.trajectories
            ):
                raise ValueError("result_request_binding_mismatch")
            selected = self._select_engine(request)
            if (
                selected.decision.decision != "selected"
                or selected.decisions != result.engine_decisions
                or result.receipt.engine_kind != selected.decision.engine_kind
            ):
                raise ValueError("selected_engine_owner_mismatch")
            if result.schema_version == JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION:
                numeric_limitations = _assignment_numeric_limitations(
                    request.intervention_atoms, selected.decision.engine_kind
                )
                if result.diagnostics.get("intervention_numeric_limitations", []) != (
                    numeric_limitations
                ) or any(
                    item not in result.promotion_ready_value_packet.get("authority_blockers", ())
                    for item in numeric_limitations
                ):
                    raise ValueError("selected_numeric_assignment_limitation_mismatch")
                graph_limitation = (
                    "program_parameter_override_atom_semantics_not_established"
                    if selected.decision.engine_kind == "program_graph"
                    and request.program_graph_comparator_profile is None
                    else None
                )
                if result.diagnostics.get(
                    "intervention_semantics_limitation"
                ) != graph_limitation or (
                    graph_limitation is not None
                    and graph_limitation
                    not in result.promotion_ready_value_packet.get("authority_blockers", ())
                ):
                    raise ValueError("selected_intervention_semantics_limitation_mismatch")
            self._validate_selected_trajectories(
                request=request,
                plan=selected.plan,
                decision=selected.decision,
                trajectories=result.trajectories,
            )
            comparator = result.diagnostics.get("ncm_conditional_comparator")
            if request.comparator_profile is not None:
                _validate_embedded_ncm_comparator(result)
                if (
                    not isinstance(comparator, dict)
                    or comparator.get("request")
                    != _ncm_comparator_request_projection(request, selected.plan, selected.decision)
                    or comparator.get("input")
                    != _ncm_comparator_input(request, selected.plan).model_dump(mode="json")
                ):
                    raise ValueError("selected_comparator_request_mismatch")
                expected_ref = _physical_spec_digest(
                    _physical_run_ref(request, selected.plan, selected.decision, ())
                )
                events = {item.event_id: item for item in result.physical_work_observations}
                if any(
                    events[sample["physical_work_event_id"]].physical_spec_ref != expected_ref
                    for sample in comparator["result"]["samples"]
                ):
                    raise ValueError("selected_comparator_physical_spec_mismatch")
            elif comparator is not None:
                raise ValueError("unexpected_selected_comparator")
            paired_comparator = _read_program_graph_paired_comparator(result)
            if request.program_graph_comparator_profile is not None:
                if paired_comparator is None or selected.decision.engine_kind != "program_graph":
                    raise ValueError("selected_program_graph_paired_comparator_not_established")
            elif paired_comparator is not None:
                raise ValueError("unexpected_selected_program_graph_comparator")
            for trajectory in result.trajectories:
                for point in trajectory.points:
                    if comparator is not None or paired_comparator is not None:
                        # The embedded verifier checked every aligned seed against
                        # the actual model comparator; a scalar baseline is not used.
                        continue
                    for outcome in request.selected_outcomes:
                        expected = _effect_for_outcome(request, outcome, point.outcomes[outcome])
                        if not math.isclose(
                            point.effect[outcome], expected, rel_tol=1e-12, abs_tol=1e-12
                        ):
                            raise ValueError("selected_effect_basis_mismatch")
                    if point.replication_sampling is not None:
                        for sample in point.replication_sampling.samples:
                            for outcome in request.selected_outcomes:
                                expected = _effect_for_outcome(
                                    request, outcome, sample.outcomes[outcome]
                                )
                                if not math.isclose(
                                    sample.effects[outcome], expected, rel_tol=1e-12, abs_tol=1e-12
                                ):
                                    raise ValueError("selected_sample_effect_basis_mismatch")
            return selected
        except (
            ProofReceiptError,
            JointSimulationControllerError,
            TypeError,
            ValueError,
            KeyError,
        ) as exc:
            raise JointSimulationControllerError(
                "selected_plan_execution_binding_missing", str(exc)
            ) from exc

    def _validate_selected_trajectories(
        self,
        *,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
        trajectories: Sequence[SimulationTrajectory],
    ) -> None:
        """Require every emitted trajectory to bind to the executed plan."""

        atoms_by_id = {atom.intervention_id: atom for atom in request.intervention_atoms}
        for trajectory in trajectories:
            if (
                trajectory.engine_kind != decision.engine_kind
                or trajectory.method_fqn != decision.method_fqn
                or trajectory.objective_ref != plan.objective_ref
            ):
                raise JointSimulationControllerError(
                    "selected_trajectory_binding_mismatch",
                    "trajectory identity does not match the selected engine plan",
                )
            try:
                subset = tuple(atoms_by_id[atom_id] for atom_id in trajectory.atom_ids)
            except KeyError as exc:
                raise JointSimulationControllerError(
                    "selected_trajectory_binding_mismatch",
                    f"unknown intervention atom: {exc.args[0]}",
                ) from exc
            physical_run_ref = trajectory.diagnostics.get("physical_run_ref")
            expected_ref = _physical_run_ref(request, plan, decision, subset)
            if physical_run_ref != expected_ref or bool(
                trajectory.semantic_program_graph_replications
            ) != (plan.program_semantic_input_bindings_ref is not None):
                raise JointSimulationControllerError(
                    "selected_plan_execution_binding_missing",
                    "trajectory is not content-bound to the executed selected plan",
                )

    def _engine_selectors(
        self,
        record: WorldModelRecord,
    ) -> Mapping[EngineKind, Any]:
        return {
            "program_graph": self._select_program_graph_engine,
            "ncm_parallel_worlds": self._select_ncm_engine,
            "coupled_des_abm": lambda plan: self._select_coupled_engine(plan, record),
            "system_dynamics": self._select_system_dynamics_engine,
            "method_registry_estimator": self._select_registry_method_engine,
        }

    def _engine_runners(self) -> Mapping[EngineKind, Any]:
        return {
            "program_graph": self._run_program_graph_horizon,
            "ncm_parallel_worlds": self._run_ncm_horizon,
            "coupled_des_abm": self._run_coupled_horizon,
            "system_dynamics": self._run_system_dynamics_horizon,
            "method_registry_estimator": self._run_registry_method_horizon,
        }

    def _resolve_engine_semantics(
        self,
        plan: EnginePlan,
        decision: EngineDecision,
    ) -> EngineDecision:
        if decision.decision != "selected":
            return decision
        declared = plan.declared_equilibrium_semantics
        if declared is None:
            return decision
        if (
            self._settings.authority_scope == "contract_testing"
            and self._settings.trust_declared_equilibrium_semantics
        ):
            return decision.model_copy(update={"equilibrium_semantics": declared})
        supported = _SEMANTICS_BY_OUTPUT_SHAPE.get(decision.output_shape, frozenset())
        if declared in supported:
            return decision.model_copy(update={"equilibrium_semantics": declared})
        return _unsupported(
            plan,
            "equilibrium_semantics_not_backed_by_engine",
            (
                f"declared_semantics_unbacked:{declared}",
                f"output_shape:{decision.output_shape}",
            ),
        )

    def _select_program_graph_engine(self, plan: EnginePlan) -> EngineDecision:
        conditions = {item.strip().casefold() for item in plan.eligibility_conditions}
        if "cyclic" in conditions or not plan.program_graph_acyclic:
            return _unsupported(
                plan,
                "engine_eligibility_failed",
                ("cyclic_program_graph_rejected",),
            )
        required = (
            plan.program_store,
            plan.program_graph_ref,
            plan.exec_plan_ref,
            plan.program_base_state,
            plan.mechanism_registry,
            plan.slot_registry,
            plan.merge_registry,
        )
        if any(item is None for item in required):
            return _unsupported(
                plan,
                "program_graph_runtime_binding_missing",
                ("program_graph_runtime_binding_missing",),
            )
        return EngineDecision(
            engine_kind=plan.engine_kind,
            objective_ref=plan.objective_ref,
            decision="selected",
            method_fqn="foundry.execute.program_graph",
            equilibrium_semantics="dynamic_SCM",
            temporal_capability="multi_period",
            output_shape="program_state_trajectory",
            reason="engine_eligibility_satisfied",
            eligibility_source="program_graph_runtime_contract",
        )

    def _select_ncm_engine(self, plan: EnginePlan) -> EngineDecision:
        ensure_causal_methods_registered(self._registry)
        conditions = {item.strip().casefold() for item in plan.eligibility_conditions}
        if conditions & {"multi_period", "dynamic_horizon", "dynamic_scm"}:
            return _unsupported(
                plan,
                "static_engine_cannot_ground_dynamic_horizon",
                ("static_engine_temporal_capability",),
            )
        if plan.ncm_spec is None:
            return _unsupported(plan, "ncm_spec_missing")
        if not plan.ncm_spec.is_acyclic:
            return _unsupported(plan, "engine_eligibility_failed", ("cyclic_ncm_rejected",))
        method_fqn = self._registry_method_fqn(
            tags={"ncm"},
            input_slot="ncm_query_data",
            output_slot="counterfactual_result",
        )
        if method_fqn is None:
            return _unsupported(plan, "engine_registry_candidate_missing")
        return EngineDecision(
            engine_kind=plan.engine_kind,
            objective_ref=plan.objective_ref,
            decision="selected",
            method_fqn=method_fqn,
            equilibrium_semantics="static_SCM",
            temporal_capability="static",
            output_shape="static_point",
            reason="engine_eligibility_satisfied",
        )

    def _select_coupled_engine(
        self,
        plan: EnginePlan,
        record: WorldModelRecord,
    ) -> EngineDecision:
        ensure_simulation_methods_registered(self._registry)
        method_fqn = self._registry_method_fqn(
            tags={"coupled", "agent-based", "discrete-event"},
            input_slot="initial_income",
            output_slot="result",
        )
        if method_fqn is None:
            return _unsupported(plan, "engine_registry_candidate_missing")
        entry = self._registry.get_entry(method_fqn)
        assumptions = dict(entry.metadata.assumptions) if entry is not None else {}
        supported_domains = _csv_set(assumptions.get("joint_simulation_policy_domains"))
        required_structure = _csv_set(assumptions.get("joint_simulation_required_structure"))
        conditions = {item.strip().casefold() for item in plan.eligibility_conditions}
        if supported_domains and record.policy_domain.casefold() not in supported_domains:
            return _unsupported(plan, "engine_eligibility_failed", ("policy_domain_mismatch",))
        if required_structure and not required_structure.issubset(conditions):
            return _unsupported(plan, "engine_eligibility_failed", ("required_structure_missing",))
        try:
            validate_coupled_policy_inputs(plan.coupled_state)
        except ValueError as exc:
            key = str(exc).split(" ", 1)[0]
            blocker = (
                f"coupled_{key}_invalid"
                if key in {"initial_income", "initial_savings", "is_employed", "risk_aversion"}
                else "coupled_input_invalid"
            )
            return _unsupported(plan, "coupled_input_invalid", (blocker,))
        return EngineDecision(
            engine_kind=plan.engine_kind,
            objective_ref=plan.objective_ref,
            decision="selected",
            method_fqn=method_fqn,
            equilibrium_semantics="agent_based_model",
            temporal_capability="multi_period",
            output_shape="time_series_trajectory",
            reason="engine_eligibility_satisfied",
        )

    def _select_system_dynamics_engine(self, plan: EnginePlan) -> EngineDecision:
        ensure_simulation_methods_registered(self._registry)
        method_fqn = self._registry_method_fqn(
            tags={"system-dynamics", "stock-flow"},
            input_slot="initial_stocks",
            output_slot="result",
        )
        if method_fqn is None:
            return _unsupported(plan, "engine_registry_candidate_missing")
        if "initial_stocks" not in plan.system_dynamics_state:
            return _unsupported(
                plan,
                "system_dynamics_state_missing",
                ("initial_stocks_missing",),
            )
        if "flow_matrix" not in plan.system_dynamics_state:
            return _unsupported(
                plan,
                "system_dynamics_state_missing",
                ("flow_matrix_missing",),
            )
        return EngineDecision(
            engine_kind=plan.engine_kind,
            objective_ref=plan.objective_ref,
            decision="selected",
            method_fqn=method_fqn,
            equilibrium_semantics="dynamic_SCM",
            temporal_capability="multi_period",
            output_shape="time_series_trajectory",
            reason="engine_eligibility_satisfied",
        )

    def _select_registry_method_engine(self, plan: EnginePlan) -> EngineDecision:
        ensure_causal_methods_registered(self._registry)
        ensure_simulation_methods_registered(self._registry)
        if plan.method_fqn is None:
            return _unsupported(plan, "method_registry_fqn_missing")
        entry = self._registry.get_entry(plan.method_fqn)
        if entry is None:
            return _unsupported(
                plan,
                "engine_registry_candidate_missing",
                ("method_fqn_not_registered",),
            )
        if self._settings.trust_method_tags_for_semantics:
            temporal = _entry_temporal_capability_from_tags(
                entry.metadata.assumptions,
                entry.metadata.tags,
            )
            semantics = _entry_equilibrium_semantics_from_tags(
                entry.metadata.assumptions,
                entry.metadata.tags,
                temporal,
            )
            output_shape: EngineOutputShape = "time_series_trajectory"
        else:
            output_shape = _entry_output_shape(entry.metadata.assumptions, entry.signature)
            declared = plan.declared_equilibrium_semantics or _declared_entry_semantics(
                entry.metadata.assumptions
            )
            if declared is not None and declared not in _SEMANTICS_BY_OUTPUT_SHAPE[output_shape]:
                return _unsupported(
                    plan,
                    "method_output_shape_does_not_back_semantics",
                    (
                        f"output_shape:{output_shape}",
                        f"declared_semantics_unbacked:{declared}",
                    ),
                )
            if output_shape == "unsupported":
                return _unsupported(
                    plan,
                    "method_output_shape_does_not_back_semantics",
                    ("method_output_shape_missing",),
                )
            temporal = _temporal_capability_for_output_shape(output_shape)
            semantics = declared or _default_semantics_for_output_shape(output_shape)
        if temporal == "unsupported":
            return _unsupported(
                plan,
                "method_output_shape_does_not_back_semantics",
                (f"output_shape:{output_shape}",),
            )
        conditions = {item.strip().casefold() for item in plan.eligibility_conditions}
        if temporal == "static" and conditions & {
            "multi_period",
            "dynamic_horizon",
            "dynamic_scm",
        }:
            return _unsupported(
                plan,
                "static_engine_cannot_ground_dynamic_horizon",
                ("static_engine_temporal_capability",),
            )
        if temporal == "multi_period" and "result" in entry.signature.output_slot_names:
            required_inputs = set(entry.signature.input_slot_names)
            state_keys = set(plan.system_dynamics_state) | set(plan.coupled_state)
            missing = required_inputs - state_keys
            if missing:
                return _unsupported(
                    plan,
                    "method_registry_state_missing",
                    tuple(f"missing_input_slot:{item}" for item in sorted(missing)),
                )
        return EngineDecision(
            engine_kind=plan.engine_kind,
            objective_ref=plan.objective_ref,
            decision="selected",
            method_fqn=plan.method_fqn,
            equilibrium_semantics=semantics,
            temporal_capability=temporal,
            output_shape=output_shape,
            reason="engine_eligibility_satisfied",
            eligibility_source="method_registry_output_shape_contract",
        )

    def _registry_method_fqn(
        self,
        *,
        tags: set[str],
        input_slot: str,
        output_slot: str,
    ) -> str | None:
        for signature in self._registry.query(tags=tags):
            if (
                input_slot in signature.input_slot_names
                and output_slot in signature.output_slot_names
            ):
                return signature.fqn
        return None

    def _execute_semantic_program_graph_unit(
        self,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
        semantic_input: _SelectedSemanticProgramGraphInput,
        *,
        subset: tuple[InterventionAtomBinding, ...],
        replication_seed: int,
        content_scope: GenericProgramGraphN5ContentRun | None,
        actuation: _PairedProgramGraphUnitSelection | None = None,
    ) -> _SemanticProgramGraphPhysicalUnit:
        """Execute one canonical Foundry chain without inventing an effect."""
        from polisyos.core.artifacts import validate_core_model_json_artifact
        from polisyos.foundry.execute import execute_semantic_horizon_step

        physical = _physical_spec_digest(_physical_run_ref(request, plan, decision, subset))
        observer = (
            content_scope.observer_for_unit(physical, replication_seed, actuation=actuation)
            if content_scope is not None
            else None
        )
        foundry_request = _semantic_unit_execute_request(
            semantic_input, None if actuation is None else actuation.actuation_selection_ref
        )
        refs: list[SimulationResultRef] = []
        values: list[dict[str, float]] = []
        states: list[dict[str, Any]] = []
        for index, _step in enumerate(semantic_input.invocation.steps):
            context = SemanticHorizonStepContext(
                obligation_set_ref=semantic_input.obligation_set_ref,
                steps=semantic_input.invocation.steps,
                step_index=index,
                replication_seed=replication_seed,
                previous_result_ref=refs[-1] if refs else None,
            )
            executed = execute_semantic_horizon_step(
                plan.program_store,
                foundry_request,
                expected_invocation=semantic_input.invocation,
                step=context,
                observer=observer,
            )
            ref = executed.simulation_result_ref
            if not executed.ok or ref is None:
                raise JointSimulationControllerError("semantic_program_graph_foundry_step_refused")
            result = validate_core_model_json_artifact(SimulationResult, plan.program_store, ref)
            if result.state_snapshot_ref is None:
                raise JointSimulationControllerError("semantic_program_graph_poststate_missing")
            state = load_state_snapshot(plan.program_store, snapshot_ref=result.state_snapshot_ref)
            aggregation_basis: dict[str, Any] = {}
            values.append(
                _program_graph_outcomes(state, request.selected_outcomes, plan, aggregation_basis)
            )
            states.append(
                {
                    "simulation_result_ref": ref.model_dump(mode="json"),
                    "semantic_input_notes": list(result.notes),
                    **(
                        {
                            "actuation_selection_ref": actuation.actuation_selection_ref.model_dump(
                                mode="json"
                            )
                        }
                        if actuation is not None
                        else {}
                    ),
                    **(
                        {"outcome_aggregation_basis": aggregation_basis}
                        if aggregation_basis
                        else {}
                    ),
                }
            )
            refs.append(ref)
        return _SemanticProgramGraphPhysicalUnit(
            replication_seed=replication_seed,
            step_result_refs=tuple(refs),
            outcomes_by_step=tuple(values),
            engine_states=tuple(states),
        )

    def _run_semantic_program_graph_horizon(
        self,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
        semantic_input: _SelectedSemanticProgramGraphInput,
    ) -> list[SimulationTrajectory]:
        from polisyos.runtime.quality.n5_candidate_content import (
            GenericProgramGraphN5ContentRun,
            active_candidate_n5_content_run,
        )

        method_fqn = decision.method_fqn
        if method_fqn is None:
            raise JointSimulationControllerError("semantic_program_graph_method_missing")
        paired = request.program_graph_comparator_profile is not None
        content_scope = active_candidate_n5_content_run(self)
        if type(content_scope) is GenericProgramGraphN5ContentRun:
            try:
                # The V4 quantity prepares EVERY selected physical unit here,
                # before the quota owner can reserve even the baseline.
                content_scope.prepare_program_graph(plan, decision, semantic_input)
            except (OSError, RuntimeError, TypeError, ValueError, AttributeError) as exc:
                if paired:
                    raise JointSimulationControllerError(
                        "program_graph_paired_preparation_not_established",
                        context={"reason": str(exc)},
                    ) from exc
                # Retain the historical unpaired candidate behavior.
                content_scope = None
        else:
            content_scope = None
        if paired and content_scope is None:
            raise JointSimulationControllerError("program_graph_paired_observation_not_established")
        actuation_by_physical = (
            {item.physical_spec_ref: item for item in content_scope.paired_unit_selections}
            if paired
            else {}
        )
        if paired and set(actuation_by_physical) != {
            physical for physical, _seed in _planned_physical_units(request, plan, decision)
        }:
            raise JointSimulationControllerError(
                "program_graph_paired_preparation_denominator_invalid"
            )
        baseline_by_seed: dict[int, _SemanticProgramGraphPhysicalUnit] = {}
        comparator_samples: list[dict[str, Any]] = []

        def execute_unit(
            subset: tuple[InterventionAtomBinding, ...], replication_seed: int
        ) -> _SemanticProgramGraphPhysicalUnit:
            physical = _physical_spec_digest(_physical_run_ref(request, plan, decision, subset))
            return self._execute_semantic_program_graph_unit(
                request,
                plan,
                decision,
                semantic_input,
                subset=subset,
                replication_seed=replication_seed,
                content_scope=content_scope,
                actuation=actuation_by_physical.get(physical),
            )

        def comparator_once(replication_seed: int) -> dict[str, float]:
            unit = execute_unit((), replication_seed)
            baseline_by_seed[replication_seed] = unit
            return unit.outcomes_by_step[-1]

        def run_once(
            run_level: RunLevel,
            subset: tuple[InterventionAtomBinding, ...],
            replication_seed: int,
        ) -> SimulationTrajectory:
            unit = execute_unit(subset, replication_seed)
            baseline = baseline_by_seed.get(replication_seed)
            if paired and baseline is None:
                raise JointSimulationControllerError("program_graph_paired_baseline_missing")
            points = tuple(
                TrajectoryPoint(
                    step=step,
                    outcomes=outcomes,
                    effect={
                        outcome: _effect_for_outcome(
                            request,
                            outcome,
                            value,
                            simulated_baseline=(
                                baseline.outcomes_by_step[index][outcome]
                                if baseline is not None
                                else None
                            ),
                        )
                        for outcome, value in outcomes.items()
                    },
                    engine_state=unit.engine_states[index],
                )
                for index, (step, outcomes) in enumerate(
                    zip(semantic_input.invocation.steps, unit.outcomes_by_step, strict=True)
                )
            )
            return SimulationTrajectory(
                run_level=run_level,
                atom_ids=tuple(atom.intervention_id for atom in subset),
                engine_kind=decision.engine_kind,
                method_fqn=method_fqn,
                objective_ref=plan.objective_ref,
                points=points,
                semantic_program_graph_replications=(
                    SemanticProgramGraphReplication(
                        replication_seed=replication_seed, step_result_refs=unit.step_result_refs
                    ),
                ),
            )

        def comparator_record() -> ProgramGraphPairedComparatorV4 | None:
            if not comparator_samples:
                return None
            physical = _physical_spec_digest(_physical_run_ref(request, plan, decision, ()))
            selection = actuation_by_physical[physical]
            return ProgramGraphPairedComparatorV4(
                selected_outcomes=request.selected_outcomes,
                steps=request.horizon.steps(),
                samples=tuple(
                    ProgramGraphPairedBaselineSampleV4(
                        replication_seed=sample["seed"],
                        physical_spec_ref=physical,
                        physical_work_event_id=sample["physical_work_event_id"],
                        actuation_selection_ref=selection.actuation_selection_ref,
                        step_result_refs=baseline_by_seed[sample["seed"]].step_result_refs,
                        outcomes_by_step=baseline_by_seed[sample["seed"]].outcomes_by_step,
                    )
                    for sample in comparator_samples
                ),
            )

        try:
            produced = _run_cached_replicates(
                request,
                plan,
                decision,
                run_once,
                producer_budget_observer=self._producer_budget_observer,
                physical_n5_budget_scope=self._physical_n5_budget_scope,
                comparator_once=comparator_once if paired else None,
                comparator_samples=comparator_samples if paired else None,
            )
        except _PhysicalWorkInterruptedError as exc:
            if paired:
                exc.program_graph_comparator = comparator_record()
            raise
        if paired:
            produced.program_graph_comparator = comparator_record()
            if produced.program_graph_comparator is None:
                raise JointSimulationControllerError("program_graph_paired_baseline_missing")
        return produced

    def _run_program_graph_horizon(
        self,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
    ) -> list[SimulationTrajectory]:
        if decision.method_fqn is None:
            return []
        requested_steps = request.horizon.steps()
        scheduled_atoms_by_step = _scheduled_atoms_by_step(
            request.intervention_atoms,
            requested_steps,
        )

        def run_once(
            run_level: RunLevel,
            subset: tuple[InterventionAtomBinding, ...],
            replication_seed: int,
        ) -> SimulationTrajectory:
            current_state = plan.program_base_state
            last_state_source_ref = plan.program_base_ref
            points: list[TrajectoryPoint] = []
            state_delta_refs: list[str] = []
            metrics_refs: list[str] = []
            method_execution_capture = new_method_execution_capture(
                plan.program_store,
                program_ref=plan.program_graph_ref,
                exec_plan_ref=plan.exec_plan_ref,
            )
            method_execution_steps: list[dict[str, Any]] = []
            for step_index, step in enumerate(requested_steps):
                active_ids = {atom.intervention_id for atom in scheduled_atoms_by_step[step_index]}
                active_atoms = tuple(atom for atom in subset if atom.intervention_id in active_ids)
                prestate_ref = plan.program_base_ref
                if method_execution_capture is not None:
                    prestate_inputs = (
                        [
                            input_ref_from_artifact_ref(
                                last_state_source_ref,
                                role="horizon_prestate_source",
                            )
                        ]
                        if isinstance(last_state_source_ref, ArtifactRef)
                        and last_state_source_ref.manifest_profile_sha256 is not None
                        else []
                    )
                    prestate_ref = put_state_snapshot(
                        plan.program_store,
                        state=current_state,
                        step=step,
                        inputs=prestate_inputs,
                        return_selected_profile=True,
                    )
                first_occurrence_index = (
                    len(method_execution_capture.occurrences)
                    if method_execution_capture is not None
                    else 0
                )
                try:
                    artifacts = execute_program_graph(
                        plan.program_store,
                        program_ref=plan.program_graph_ref,
                        exec_plan_ref=plan.exec_plan_ref,
                        base_state=current_state,
                        mechanism_registry=plan.mechanism_registry,
                        slot_registry=plan.slot_registry,
                        merge_registry=plan.merge_registry,
                        selector_field_registry=plan.selector_field_registry,
                        constraint_registry=plan.constraint_registry,
                        step=step,
                        seed=int(replication_seed) + int(step),
                        base_ref=prestate_ref,
                        parameter_overrides=_program_parameter_overrides(active_atoms, plan),
                        return_selected_profile=method_execution_capture is not None,
                        method_execution_capture=method_execution_capture,
                        method_input_state_source_ref=prestate_ref
                        if method_execution_capture is not None
                        else None,
                        finalize_method_execution_capture=method_execution_capture is None,
                    )
                except MethodExecutionAbortError as exc:
                    # An invalid schedule can refuse before this invocation has
                    # begun. Earlier occurrences cannot witness that refusal.
                    if (
                        method_execution_capture is not None
                        and len(method_execution_capture.occurrences) > first_occurrence_index
                    ):
                        bundle_ref = (
                            exc.method_execution_bundle_ref
                            or persist_method_execution_capture(
                                plan.program_store,
                                method_execution_capture,
                            )
                        )
                        invocation_id = (
                            f"graph-invocation.{method_execution_capture.invocation_count:06d}"
                        )
                        current_invocation_occurrences = [
                            item
                            for item in method_execution_capture.occurrences
                            if item.invocation_id == invocation_id
                        ]
                        method_execution_steps.append(
                            {
                                "step": step,
                                "source_status": "failed",
                                "prestate_ref": prestate_ref.model_dump(mode="json"),
                                "occurrence_ids": [
                                    item.occurrence_id for item in current_invocation_occurrences
                                ],
                            }
                        )
                        exception_occurrences = [
                            {
                                "occurrence_id": item.occurrence_id,
                                "invocation_id": item.invocation_id,
                                "node_id": item.node_id,
                                "status": "skipped" if item.status == "planned" else item.status,
                            }
                            for item in method_execution_capture.occurrences
                        ]
                        binding_set_payload = (
                            method_execution_capture.method_metric_binding_set_ref.model_dump(
                                mode="json"
                            )
                        )
                        exc.method_metric_horizon_capture = {
                            "step": step,
                            "status": "failed",
                            "method_metric_binding_set_ref": binding_set_payload,
                            "method_execution_bundle_ref": bundle_ref.model_dump(mode="json"),
                            "invocation_id": invocation_id,
                            "occurrences": exception_occurrences,
                            "method_execution_sources": method_execution_steps,
                        }
                    raise
                if artifacts.constraint_hard_fail:
                    # A completed invocation can still violate the program. Keep
                    # the actual report available without applying its delta.
                    context = {"step": str(step)}
                    if artifacts.constraint_report_ref is not None:
                        context["constraint_report_ref"] = str(
                            artifacts.constraint_report_ref.artifact_id
                        )
                    if method_execution_capture is not None:
                        completed_ref = persist_method_execution_capture(
                            plan.program_store, method_execution_capture
                        )
                        context["method_execution_bundle_ref"] = str(completed_ref.artifact_id)
                        if completed_ref.manifest_profile_sha256 is not None:
                            context["method_execution_bundle_manifest_profile_sha256"] = (
                                completed_ref.manifest_profile_sha256
                            )
                    raise JointSimulationControllerError(
                        "program_graph_hard_constraint_violation", context=context
                    )
                occurrence_rows = (
                    method_execution_capture.occurrences[first_occurrence_index:]
                    if method_execution_capture is not None
                    else []
                )
                method_execution_steps.append(
                    {
                        "step": step,
                        "prestate_ref": prestate_ref.model_dump(mode="json")
                        if method_execution_capture is not None
                        else None,
                        "state_delta_ref": artifacts.state_delta_ref.model_dump(mode="json"),
                        "metrics_ref": artifacts.metrics_ref.model_dump(mode="json"),
                        "occurrence_ids": [item.occurrence_id for item in occurrence_rows],
                    }
                )
                current_state = apply_state_delta(
                    plan.program_store,
                    base_state=current_state,
                    state_delta_ref=artifacts.state_delta_ref,
                    slot_registry=plan.slot_registry,
                    merge_registry=plan.merge_registry,
                )
                last_state_source_ref = artifacts.state_delta_ref
                state_delta_payload = artifacts.state_delta_ref.model_dump(mode="json")
                metrics_payload = artifacts.metrics_ref.model_dump(mode="json")
                state_delta_refs.append(str(artifacts.state_delta_ref.artifact_id))
                metrics_refs.append(str(artifacts.metrics_ref.artifact_id))
                aggregation_basis: dict[str, Any] = {}
                outcomes = _program_graph_outcomes(
                    current_state,
                    request.selected_outcomes,
                    plan,
                    aggregation_basis,
                )
                points.append(
                    TrajectoryPoint(
                        step=step,
                        outcomes=outcomes,
                        effect={
                            outcome: _effect_for_outcome(request, outcome, outcomes[outcome])
                            for outcome in request.selected_outcomes
                        },
                        engine_state={
                            "state_delta_ref": state_delta_refs[-1],
                            "metrics_ref_produced": True,
                            "state_delta_artifact_ref": state_delta_payload,
                            "metrics_artifact_ref": metrics_payload,
                            "active_intervention_ids": sorted(
                                atom.intervention_id for atom in active_atoms
                            ),
                            **(
                                {"outcome_aggregation_basis": aggregation_basis}
                                if aggregation_basis
                                else {}
                            ),
                        },
                    )
                )
            method_execution_bundle_ref = None
            binding_set_ref = None
            if method_execution_capture is not None:
                method_execution_bundle_ref = persist_method_execution_capture(
                    plan.program_store,
                    method_execution_capture,
                )
                binding_set_ref = method_execution_capture.method_metric_binding_set_ref
                binding_set_payload = binding_set_ref.model_dump(mode="json")
                bundle_payload = method_execution_bundle_ref.model_dump(mode="json")
                occurrences_by_id = {
                    item.occurrence_id: item for item in method_execution_capture.occurrences
                }
                for point, source in zip(points, method_execution_steps, strict=True):
                    occurrence_rows = []
                    for occurrence_id in source["occurrence_ids"]:
                        occurrence = occurrences_by_id[occurrence_id]
                        occurrence_rows.append(
                            {
                                "occurrence_id": occurrence.occurrence_id,
                                "invocation_id": occurrence.invocation_id,
                                "node_id": occurrence.node_id,
                                "status": "skipped"
                                if occurrence.status == "planned"
                                else occurrence.status,
                            }
                        )
                    point.engine_state["method_execution"] = {
                        "status": "captured",
                        "method_metric_binding_set_ref": binding_set_payload,
                        "method_execution_bundle_ref": bundle_payload,
                        "prestate_ref": source["prestate_ref"],
                        "occurrences": occurrence_rows,
                    }
                    source["method_metric_binding_set_ref"] = binding_set_payload
                    source["method_execution_bundle_ref"] = bundle_payload
                    source["occurrences"] = occurrence_rows
            return SimulationTrajectory(
                run_level=run_level,
                atom_ids=tuple(atom.intervention_id for atom in subset),
                engine_kind=decision.engine_kind,
                method_fqn=decision.method_fqn,
                objective_ref=plan.objective_ref,
                points=tuple(points),
                diagnostics={
                    "engine": "execute_program_graph",
                    "horizon_loop": True,
                    "state_delta_refs": state_delta_refs,
                    "metrics_ref_count": len(metrics_refs),
                    "method_execution_sources": method_execution_steps,
                    "method_execution_capture_status": "captured"
                    if method_execution_capture is not None
                    else "not_requested",
                    "requested_step_dispatch_status": "matched",
                    "time_alignment_status": "not_established",
                },
            )

        return _run_cached_replicates(
            request,
            plan,
            decision,
            run_once,
            producer_budget_observer=self._producer_budget_observer,
            physical_n5_budget_scope=self._physical_n5_budget_scope,
        )

    def _run_ncm_horizon(
        self,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
    ) -> list[SimulationTrajectory]:
        if plan.ncm_spec is None or decision.method_fqn is None:
            return []
        method = self._registry.get(decision.method_fqn)
        # Capture and execute the same concrete selected callable. A later
        # registry replacement cannot redirect this already prepared call.
        selected_step = method.pure_step

        from polisyos.runtime.quality.n5_candidate_content import (
            active_candidate_n5_content_run,
        )
        from polisyos.runtime.quality.n5_execution_basis import N5ImplementationCapture

        content_run = active_candidate_n5_content_run(self)
        if content_run is not None:
            content_run.selected_callable = selected_step
            content_run.prepare(plan, decision)
        capture = (
            N5ImplementationCapture(
                method=method,
                selected_step=selected_step,
                request=request,
                controller=self,
                method_fqn=decision.method_fqn,
            )
            if content_run is None
            else None
        )

        def call_selected(data: dict[str, Any], parameters: dict[str, Any]) -> dict[str, Any]:
            from polisyos.foundry.methods.causal import NCMEngineMethod

            try:
                if content_run is not None:
                    return content_run.invoke(selected_step, data, parameters)
                return selected_step(data, parameters)
            except NCMEngineMethod.NonFiniteScalarDrawError as error:
                outcome = error.outcome_variable
                raise JointSimulationControllerError(
                    "ncm_outcome_non_finite",
                    outcome,
                    context={"outcome": outcome},
                ) from error

        comparator_query = (
            _ncm_comparator_input(request, plan) if request.comparator_profile is not None else None
        )
        comparator_by_seed: dict[int, dict[str, float]] = {}
        comparator_samples: list[dict[str, Any]] = []

        def comparator_once(replication_seed: int) -> dict[str, float]:
            if comparator_query is None:
                raise JointSimulationControllerError("ncm_comparator_request_binding_invalid")
            with capture.observe_numerical_call() if capture is not None else nullcontext():
                output = call_selected(
                    {"ncm_query_data": comparator_query}, {"__seed__": int(replication_seed)}
                )
                outcomes = _ncm_outcomes(output, request.selected_outcomes, plan)
            comparator_by_seed[replication_seed] = outcomes
            return outcomes

        def run_once(
            run_level: RunLevel,
            subset: tuple[InterventionAtomBinding, ...],
            replication_seed: int,
        ) -> SimulationTrajectory:
            with capture.observe_numerical_call() if capture is not None else nullcontext():
                intervention = _ncm_intervention(subset, plan)
                evidence_state, _ = _effective_evidence_state(request)
                evidence = _resolved_ncm_evidence(evidence_state, plan)
                step = request.horizon.start
                output = call_selected(
                    {
                        "ncm_query_data": NCMQueryData(
                            ncm_spec=plan.ncm_spec,
                            evidence=evidence,
                            interventions=[intervention],
                            query_vars=[
                                _engine_variable(outcome, plan)
                                for outcome in request.selected_outcomes
                            ],
                            n_samples=1,
                        )
                    },
                    {"__seed__": int(replication_seed)},
                )
                outcomes = _ncm_outcomes(output, request.selected_outcomes, plan)
                effects = {
                    outcome: (
                        outcomes[outcome] - comparator_by_seed[replication_seed][outcome]
                        if comparator_query is not None
                        else _effect_for_outcome(request, outcome, outcomes[outcome])
                    )
                    for outcome in request.selected_outcomes
                }
                for outcome, effect in effects.items():
                    if not math.isfinite(effect):
                        raise JointSimulationControllerError(
                            "ncm_effect_non_finite", outcome, context={"outcome": outcome}
                        )
                point = TrajectoryPoint(
                    step=step,
                    outcomes=outcomes,
                    effect=effects,
                    engine_state={"intervention": dict(intervention)},
                )
                return SimulationTrajectory(
                    run_level=run_level,
                    atom_ids=tuple(atom.intervention_id for atom in subset),
                    engine_kind=decision.engine_kind,
                    method_fqn=decision.method_fqn,
                    objective_ref=plan.objective_ref,
                    points=(point,),
                    diagnostics={
                        "engine": "NCMEngineMethod",
                        "horizon_loop": False,
                        "temporal_capability": "static",
                    },
                )

        def comparator_record() -> dict[str, Any]:
            if comparator_query is None:
                raise JointSimulationControllerError("ncm_comparator_capture_missing")
            return {
                "schema_version": "policyos.runtime.ncm_conditional_comparator.v1",
                "estimand": "conditional_model_outcome_difference.v1",
                "request": _ncm_comparator_request_projection(request, plan, decision),
                "input": comparator_query.model_dump(mode="json"),
                "result": {"samples": list(comparator_samples)},
            }

        try:
            with capture if capture is not None else nullcontext():
                trajectories = _run_cached_replicates(
                    request,
                    plan,
                    decision,
                    run_once,
                    producer_budget_observer=self._producer_budget_observer,
                    physical_n5_budget_scope=self._physical_n5_budget_scope,
                    comparator_once=comparator_once if comparator_query is not None else None,
                    comparator_samples=comparator_samples if comparator_query is not None else None,
                    diagnostic_replay_scope=(
                        content_run
                        if content_run is not None
                        and content_run.diagnostic_replay_preflight_passed(
                            self._producer_budget_observer
                        )
                        else None
                    ),
                )
        except _PhysicalWorkInterruptedError as exc:
            if comparator_query is not None and len(comparator_samples) == request.replications:
                exc.comparator_record = comparator_record()
            raise
        if comparator_query is not None:
            from polisyos.foundry.coupling import (
                PairedMonteCarloNumericalError,
                paired_monte_carlo_effect,
            )

            seeds = _replication_seeds(request)
            checked_trajectories: list[SimulationTrajectory] = []
            for trajectory in trajectories:
                point = trajectory.points[0]
                sampling = point.replication_sampling
                if sampling is None:
                    raise JointSimulationControllerError("ncm_comparator_paired_samples_missing")
                policy_by_seed = {sample.seed: sample.outcomes for sample in sampling.samples}
                try:
                    paired = paired_monte_carlo_effect(
                        lambda seed: comparator_by_seed[seed],
                        lambda seed, policy_by_seed=policy_by_seed: policy_by_seed[seed],
                        seeds=seeds,
                        metric_names=request.selected_outcomes,
                    )
                except PairedMonteCarloNumericalError as exc:
                    if type(trajectories) is not _PhysicalRunOutput:
                        raise JointSimulationControllerError(
                            "ncm_comparator_capture_missing"
                        ) from exc
                    interrupted = _PhysicalWorkInterruptedError(
                        "n5_replication_projection_failed",
                        checked_trajectories,
                        trajectories.observations,
                        trajectories.budget_observations,
                    )
                    interrupted.comparator_record = comparator_record()
                    interrupted.projection_error_code, interrupted.projection_error_context = (
                        _safe_work_cause(exc)
                    )
                    raise interrupted from exc
                if any(
                    dict(sample.effects) != dict(difference)
                    for sample, difference in zip(
                        sampling.samples, paired.paired_differences, strict=True
                    )
                ):
                    raise JointSimulationControllerError("ncm_comparator_paired_samples_mismatch")
                checked_trajectories.append(trajectory)
            if type(trajectories) is not _PhysicalRunOutput:
                raise JointSimulationControllerError("ncm_comparator_capture_missing")
            trajectories.comparator_record = comparator_record()
        if capture is not None:
            capture.bind_trajectories(trajectories)
        self._last_n5_implementation_capture = capture
        return trajectories

    def _run_coupled_horizon(
        self,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
    ) -> list[SimulationTrajectory]:
        if decision.method_fqn is None:
            return []
        method = self._registry.get(decision.method_fqn)

        def run_once(
            run_level: RunLevel,
            subset: tuple[InterventionAtomBinding, ...],
            replication_seed: int,
        ) -> SimulationTrajectory:
            params = _coupled_params_for_subset(plan, subset)
            params["n_steps"] = max(1, len(request.horizon.steps()) - 1)
            params["seed"] = int(replication_seed)
            time_alignment = _method_step_parameter_diagnostics(
                method,
                params,
                request.horizon.step,
                parameter_name="delta_a_max",
            )
            if "initial_queue_length" not in params:
                declared_default = _declared_parameter_default(
                    method,
                    "initial_queue_length",
                )
                if declared_default is not _MISSING_OUTCOME:
                    params["initial_queue_length"] = deepcopy(declared_default)
            initial_queue_length = params.get("initial_queue_length", _MISSING_OUTCOME)
            _selected_outcome_value(
                initial_queue_length,
                outcome="final_queue_length",
                engine_kind="coupled_des_abm",
            )
            output = method.pure_step(plan.coupled_state, params)
            result = _engine_result(output, engine_kind="coupled_des_abm")
            requested_steps = request.horizon.steps()
            raw_queue = result.get("queue_length_trajectory", _MISSING_OUTCOME)
            if raw_queue is _MISSING_OUTCOME and len(requested_steps) > 1:
                raise JointSimulationControllerError(
                    "coupled_outcome_missing",
                    "queue_length_trajectory",
                )
            if isinstance(raw_queue, Mapping | str | bytes | bytearray):
                raise JointSimulationControllerError(
                    "coupled_outcome_non_numeric",
                    "queue_length_trajectory",
                )
            if raw_queue is _MISSING_OUTCOME:
                queue_rows: Sequence[Any] = ()
            else:
                try:
                    queue_length = len(raw_queue)
                except TypeError as exc:
                    raise JointSimulationControllerError(
                        "coupled_outcome_non_numeric",
                        "queue_length_trajectory",
                    ) from exc
                required_transitions = max(0, len(requested_steps) - 1)
                if queue_length > required_transitions:
                    raise JointSimulationControllerError(
                        "coupled_trajectory_exceeds_horizon",
                        f"{queue_length}>{required_transitions}",
                    )
                queue_rows = raw_queue
            source_time_trace, source_time_trace_status, source_time_trace_reason = (
                _coupled_source_time_trace(result, queue_rows)
            )
            covered_count = min(len(requested_steps), 1 + len(queue_rows))
            points: list[TrajectoryPoint] = []
            for index, step in enumerate(requested_steps[:covered_count]):
                outcomes = _coupled_outcomes(
                    result,
                    request.selected_outcomes,
                    index,
                    initial_queue_length=initial_queue_length,
                    horizon_length=len(requested_steps),
                )
                points.append(
                    TrajectoryPoint(
                        step=step,
                        outcomes=outcomes,
                        effect={
                            outcome: _effect_for_outcome(request, outcome, outcomes[outcome])
                            for outcome in request.selected_outcomes
                        },
                        engine_state={
                            "coupled_summary": result.get("summary", {}),
                            "queue_length": outcomes.get("final_queue_length"),
                        },
                    )
                )
            return SimulationTrajectory(
                run_level=run_level,
                atom_ids=tuple(atom.intervention_id for atom in subset),
                engine_kind=decision.engine_kind,
                method_fqn=decision.method_fqn,
                objective_ref=plan.objective_ref,
                points=tuple(points),
                diagnostics={
                    "engine": "CoupledPolicySimulationEstimator",
                    "horizon_loop": True,
                    "temporal_capability": "multi_period",
                    "coverage_status": (
                        "complete" if covered_count == len(requested_steps) else "partial"
                    ),
                    "covered_steps": requested_steps[:covered_count],
                    "requested_steps": requested_steps,
                    "hold_last": False,
                    "source_time_trace": source_time_trace,
                    "source_time_trace_status": source_time_trace_status,
                    "source_time_trace_reason": source_time_trace_reason,
                    **time_alignment,
                },
            )

        return _run_cached_replicates(
            request,
            plan,
            decision,
            run_once,
            producer_budget_observer=self._producer_budget_observer,
            physical_n5_budget_scope=self._physical_n5_budget_scope,
        )

    def _run_system_dynamics_horizon(
        self,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
    ) -> list[SimulationTrajectory]:
        if decision.method_fqn is None:
            return []
        method = self._registry.get(decision.method_fqn)
        requested_steps = request.horizon.steps()
        scheduled_atoms_by_step = _scheduled_atoms_by_transition(
            request.intervention_atoms, requested_steps
        )
        method_entry = self._registry.get_entry(decision.method_fqn)
        step_transition = (
            method_entry.metadata.assumptions.get("joint_simulation_step_transition")
            if method_entry is not None
            else None
        )
        scheduled_sets = tuple(
            tuple(atom.intervention_id for atom in row) for row in scheduled_atoms_by_step
        )
        all_atom_ids = tuple(atom.intervention_id for atom in request.intervention_atoms)
        if scheduled_sets and (len(set(scheduled_sets)) > 1 or scheduled_sets[0] != all_atom_ids):
            if step_transition != "stateful_replay.v1":
                raise JointSimulationControllerError(
                    "system_dynamics_scheduled_transition_unsupported", decision.method_fqn
                )
            return self._run_scheduled_system_dynamics_horizon(
                request, plan, decision, method, scheduled_atoms_by_step
            )

        def run_once(
            run_level: RunLevel,
            subset: tuple[InterventionAtomBinding, ...],
            replication_seed: int,
        ) -> SimulationTrajectory:
            state = _system_dynamics_state_for_subset(plan, subset)
            params = {
                **plan.system_dynamics_params,
                "n_steps": max(1, len(request.horizon.steps()) - 1),
            }
            params.setdefault("dt", float(request.horizon.step))
            params["seed"] = int(replication_seed)
            time_alignment = _method_step_parameter_diagnostics(
                method,
                params,
                request.horizon.step,
                parameter_name="dt",
            )
            output = method.pure_step(state, params)
            result = _engine_result(output, engine_kind="system_dynamics")
            raw_trajectory = result.get("trajectory", _MISSING_OUTCOME)
            if raw_trajectory is _MISSING_OUTCOME:
                raise JointSimulationControllerError(
                    "system_dynamics_trajectory_missing",
                    decision.method_fqn,
                )
            if isinstance(raw_trajectory, Mapping | str | bytes | bytearray):
                raise JointSimulationControllerError(
                    "system_dynamics_trajectory_malformed",
                    decision.method_fqn,
                )
            try:
                trajectory_length = len(raw_trajectory)
            except TypeError as exc:
                raise JointSimulationControllerError(
                    "system_dynamics_trajectory_malformed",
                    decision.method_fqn,
                ) from exc
            requested_steps = request.horizon.steps()
            covered_count = min(trajectory_length, len(requested_steps))
            if covered_count == 0:
                raise JointSimulationControllerError(
                    "trajectory_coverage_incomplete",
                    decision.method_fqn,
                )
            entry = self._registry.get_entry(decision.method_fqn)
            declared_contract = (
                entry.metadata.assumptions.get("joint_simulation_trajectory_row_contract")
                if entry is not None
                else None
            )
            row_profile, row_basis = _trajectory_row_profile(
                method,
                declared_contract,
                state,
                raw_trajectory,
                params,
                len(requested_steps),
                error_prefix="system_dynamics",
            )
            points: list[TrajectoryPoint] = []
            for index, step in enumerate(requested_steps[:covered_count]):
                stock_values = raw_trajectory[index]
                outcomes = _system_dynamics_outcomes(
                    result,
                    stock_values,
                    request.selected_outcomes,
                    plan,
                    horizon_length=len(requested_steps),
                )
                if (
                    row_profile["row_contract"] == "initial_then_transitions.v1"
                    and not np.isfinite(np.asarray(stock_values, dtype=float)).all()
                ):
                    raise JointSimulationControllerError(
                        "system_dynamics_trajectory_contract_invalid"
                    )
                points.append(
                    TrajectoryPoint(
                        step=step,
                        outcomes=outcomes,
                        effect={
                            outcome: _effect_for_outcome(request, outcome, outcomes[outcome])
                            for outcome in request.selected_outcomes
                        },
                        engine_state={
                            "stock_values": _json_ready(stock_values),
                            **row_basis[index],
                        },
                    )
                )
            if row_profile["row_contract"] == "initial_then_transitions.v1" and any(
                not np.isfinite(np.asarray(row, dtype=float)).all()
                for row in raw_trajectory[covered_count:]
            ):
                raise JointSimulationControllerError("system_dynamics_trajectory_contract_invalid")
            return SimulationTrajectory(
                run_level=run_level,
                atom_ids=tuple(atom.intervention_id for atom in subset),
                engine_kind=decision.engine_kind,
                method_fqn=decision.method_fqn,
                objective_ref=plan.objective_ref,
                points=tuple(points),
                diagnostics={
                    "engine": "StockFlowSystemDynamicsEstimator",
                    "horizon_loop": True,
                    "temporal_capability": "multi_period",
                    "coverage_status": (
                        "partial"
                        if covered_count < len(requested_steps)
                        else "not_established"
                        if row_profile["row_contract"] == "not_established"
                        else "complete"
                    ),
                    "row_count_coverage": (
                        "complete" if covered_count == len(requested_steps) else "partial"
                    ),
                    "covered_steps": requested_steps[:covered_count],
                    "requested_steps": requested_steps,
                    "hold_last": False,
                    **row_profile,
                    **_stockflow_final_summary(
                        result,
                        raw_trajectory,
                        params,
                        row_profile,
                        error_prefix="system_dynamics",
                    ),
                    **time_alignment,
                },
            )

        return _run_cached_replicates(
            request,
            plan,
            decision,
            run_once,
            producer_budget_observer=self._producer_budget_observer,
            physical_n5_budget_scope=self._physical_n5_budget_scope,
        )

    def _run_scheduled_system_dynamics_horizon(
        self,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
        method: _SystemDynamicsTransitionMethod,
        scheduled_atoms_by_step: tuple[tuple[InterventionAtomBinding, ...], ...],
    ) -> list[SimulationTrajectory]:
        """Replay one native state transition per declared action-schedule step."""

        requested_steps = request.horizon.steps()

        def run_once(
            run_level: RunLevel,
            subset: tuple[InterventionAtomBinding, ...],
            replication_seed: int,
        ) -> SimulationTrajectory:
            base_state = _system_dynamics_state_for_subset(plan, ())
            current_stocks = np.asarray(base_state["initial_stocks"], dtype=float)
            points: list[TrajectoryPoint] = []
            initial_outcomes = _system_dynamics_outcomes(
                {"trajectory": [current_stocks.tolist()]},
                current_stocks,
                request.selected_outcomes,
                plan,
                horizon_length=len(requested_steps),
            )
            points.append(
                TrajectoryPoint(
                    step=requested_steps[0],
                    outcomes=initial_outcomes,
                    effect={
                        outcome: _effect_for_outcome(request, outcome, value)
                        for outcome, value in initial_outcomes.items()
                    },
                    engine_state={"stock_values": current_stocks.tolist()},
                )
            )
            for index, transition_step in enumerate(requested_steps[:-1]):
                active_ids = {atom.intervention_id for atom in scheduled_atoms_by_step[index]}
                active_atoms = tuple(atom for atom in subset if atom.intervention_id in active_ids)
                state = _system_dynamics_state_for_subset(plan, active_atoms)
                state["initial_stocks"] = current_stocks.tolist()
                params = {
                    **plan.system_dynamics_params,
                    "n_steps": 1,
                    "dt": float(request.horizon.step),
                    "seed": int(replication_seed) + int(transition_step),
                }
                output = method.pure_step(state, params)
                result = _engine_result(output, engine_kind="system_dynamics")
                raw_trajectory = result.get("trajectory", _MISSING_OUTCOME)
                if (
                    isinstance(raw_trajectory, Mapping | str | bytes | bytearray)
                    or raw_trajectory is _MISSING_OUTCOME
                    or len(raw_trajectory) != 2
                ):
                    raise JointSimulationControllerError(
                        "system_dynamics_step_transition_incomplete", decision.method_fqn
                    )
                initial = np.asarray(raw_trajectory[0], dtype=float)
                next_stocks = np.asarray(raw_trajectory[1], dtype=float)
                if (
                    initial.shape != current_stocks.shape
                    or next_stocks.shape != current_stocks.shape
                    or not np.array_equal(initial, current_stocks)
                    or not np.isfinite(next_stocks).all()
                ):
                    raise JointSimulationControllerError(
                        "system_dynamics_step_transition_basis_mismatch", decision.method_fqn
                    )
                outcomes = _system_dynamics_outcomes(
                    result,
                    next_stocks,
                    request.selected_outcomes,
                    plan,
                    horizon_length=len(requested_steps),
                )
                points.append(
                    TrajectoryPoint(
                        step=requested_steps[index + 1],
                        outcomes=outcomes,
                        effect={
                            outcome: _effect_for_outcome(request, outcome, value)
                            for outcome, value in outcomes.items()
                        },
                        engine_state={
                            "stock_values": next_stocks.tolist(),
                            "transition_from_step": transition_step,
                            "active_intervention_ids": sorted(active_ids & set(subset_ids)),
                        },
                    )
                )
                current_stocks = next_stocks
            return SimulationTrajectory(
                run_level=run_level,
                atom_ids=tuple(atom.intervention_id for atom in subset),
                engine_kind=decision.engine_kind,
                method_fqn=decision.method_fqn,
                objective_ref=plan.objective_ref,
                points=tuple(points),
                diagnostics={
                    "engine": "SystemDynamicsStepReplay",
                    "horizon_loop": True,
                    "temporal_capability": "multi_period",
                    "coverage_status": "complete",
                    "requested_steps": requested_steps,
                    "transition_steps": requested_steps[:-1],
                },
            )

        subset_ids = {atom.intervention_id for atom in request.intervention_atoms}
        return _run_cached_replicates(
            request,
            plan,
            decision,
            run_once,
            producer_budget_observer=self._producer_budget_observer,
            physical_n5_budget_scope=self._physical_n5_budget_scope,
        )

    def _run_registry_method_horizon(
        self,
        request: JointSimulationRequest,
        plan: EnginePlan,
        decision: EngineDecision,
    ) -> list[SimulationTrajectory]:
        if decision.method_fqn is None:
            return []
        method = self._registry.get(decision.method_fqn)

        def run_once(
            run_level: RunLevel,
            subset: tuple[InterventionAtomBinding, ...],
            replication_seed: int,
        ) -> SimulationTrajectory:
            state = _method_state_for_subset(plan, subset)
            params = {
                **plan.system_dynamics_params,
                "n_steps": max(1, len(request.horizon.steps()) - 1),
            }
            params.setdefault("dt", float(request.horizon.step))
            params["seed"] = int(replication_seed)
            time_alignment = _method_step_parameter_diagnostics(
                method,
                params,
                request.horizon.step,
                parameter_name="dt",
            )
            output = method.pure_step(state, params)
            result = _engine_result(output, engine_kind="method_registry_estimator")
            raw_trajectory = result.get("trajectory")
            if raw_trajectory is None or isinstance(
                raw_trajectory, Mapping | str | bytes | bytearray
            ):
                raise JointSimulationControllerError(
                    "method_registry_temporal_output_missing",
                    decision.method_fqn,
                )
            try:
                trajectory_length = len(raw_trajectory)
            except TypeError as exc:
                raise JointSimulationControllerError(
                    "trajectory_coverage_incomplete",
                    decision.method_fqn,
                ) from exc
            requested_steps = request.horizon.steps()
            covered_count = min(trajectory_length, len(requested_steps))
            if covered_count == 0:
                raise JointSimulationControllerError(
                    "trajectory_coverage_incomplete",
                    decision.method_fqn,
                )
            entry = self._registry.get_entry(decision.method_fqn)
            declared_contract = (
                entry.metadata.assumptions.get("joint_simulation_trajectory_row_contract")
                if entry is not None
                else None
            )
            row_profile, row_basis = _trajectory_row_profile(
                method,
                declared_contract,
                state,
                raw_trajectory,
                params,
                len(requested_steps),
                error_prefix="method_registry",
            )
            points: list[TrajectoryPoint] = []
            for index, step in enumerate(requested_steps[:covered_count]):
                state_values = raw_trajectory[index]
                outcomes = _system_dynamics_outcomes(
                    result,
                    state_values,
                    request.selected_outcomes,
                    plan,
                    horizon_length=len(requested_steps),
                )
                if (
                    row_profile["row_contract"] == "initial_then_transitions.v1"
                    and not np.isfinite(np.asarray(state_values, dtype=float)).all()
                ):
                    raise JointSimulationControllerError(
                        "method_registry_trajectory_contract_invalid"
                    )
                points.append(
                    TrajectoryPoint(
                        step=step,
                        outcomes=outcomes,
                        effect={
                            outcome: _effect_for_outcome(request, outcome, outcomes[outcome])
                            for outcome in request.selected_outcomes
                        },
                        engine_state={
                            "stock_values": _json_ready(state_values),
                            **row_basis[index],
                        },
                    )
                )
            if row_profile["row_contract"] == "initial_then_transitions.v1" and any(
                not np.isfinite(np.asarray(row, dtype=float)).all()
                for row in raw_trajectory[covered_count:]
            ):
                raise JointSimulationControllerError("method_registry_trajectory_contract_invalid")
            return SimulationTrajectory(
                run_level=run_level,
                atom_ids=tuple(atom.intervention_id for atom in subset),
                engine_kind=decision.engine_kind,
                method_fqn=decision.method_fqn,
                objective_ref=plan.objective_ref,
                points=tuple(points),
                diagnostics={
                    "engine": decision.method_fqn,
                    "horizon_loop": True,
                    "temporal_capability": "multi_period",
                    "coverage_status": (
                        "partial"
                        if covered_count < len(requested_steps)
                        else "not_established"
                        if row_profile["row_contract"] == "not_established"
                        else "complete"
                    ),
                    "row_count_coverage": (
                        "complete" if covered_count == len(requested_steps) else "partial"
                    ),
                    "covered_steps": requested_steps[:covered_count],
                    "requested_steps": requested_steps,
                    "hold_last": False,
                    **row_profile,
                    **_stockflow_final_summary(
                        result,
                        raw_trajectory,
                        params,
                        row_profile,
                        error_prefix="method_registry",
                    ),
                    **time_alignment,
                },
            )

        return _run_cached_replicates(
            request,
            plan,
            decision,
            run_once,
            producer_budget_observer=self._producer_budget_observer,
            physical_n5_budget_scope=self._physical_n5_budget_scope,
        )


def _unsupported(
    plan: EnginePlan,
    reason: str,
    blockers: Sequence[str] | None = None,
) -> EngineDecision:
    return EngineDecision(
        engine_kind=plan.engine_kind,
        objective_ref=plan.objective_ref,
        decision="unsupported",
        equilibrium_semantics="unsupported",
        temporal_capability="unsupported",
        reason=reason,
        blockers=tuple(blockers or (reason,)),
    )


def _resolve_coupling_support(
    *,
    request: JointSimulationRequest,
    engine_kind: EngineKind,
    gate_disabled: bool = False,
) -> _CouplingSupportDecision:
    if request.coupling_graph is None:
        return _CouplingSupportDecision(
            classification=None,
            support_status="not_applicable",
            blockers=(),
            coupling_classes=(),
            general_equilibrium=False,
            gate_blocked=False,
        )
    classification = classify_coupling(request.coupling_graph)
    classes = _coupling_classes(classification)
    general_equilibrium = classification.coupling_regime in _SYSTEM_WIDE_COUPLING_REGIMES
    blockers = _coupling_support_blockers(
        engine_kind=engine_kind,
        classes=classes,
        general_equilibrium=general_equilibrium,
    )
    if blockers and not gate_disabled:
        status: CouplingSupportStatus = "unsupported"
    else:
        status = "supported"
    return _CouplingSupportDecision(
        classification=classification,
        support_status=status,
        blockers=blockers,
        coupling_classes=classes,
        general_equilibrium=general_equilibrium,
        gate_blocked=bool(blockers) and not gate_disabled,
    )


def _aggregate_no_run_coupling_support(
    *,
    request: JointSimulationRequest,
    decisions: Sequence[EngineDecision],
    gate_disabled: bool = False,
) -> _CouplingSupportDecision:
    """Build a fail-closed coupling posture when no candidate was selected."""

    supports = tuple(
        _resolve_coupling_support(
            request=request,
            engine_kind=decision.engine_kind,
            gate_disabled=gate_disabled,
        )
        for decision in decisions
    )
    reference = supports[0] if supports else None
    coupling_blockers = tuple(
        dict.fromkeys(blocker for support in supports for blocker in support.blockers)
    )
    blockers = (*coupling_blockers, "all_engine_candidates_rejected")
    gate_blocked = any(support.gate_blocked for support in supports)
    support_status: CouplingSupportStatus = (
        "unsupported"
        if gate_blocked
        else ("not_applicable" if reference is None else reference.support_status)
    )
    return _CouplingSupportDecision(
        classification=None if reference is None else reference.classification,
        support_status=support_status,
        blockers=blockers,
        coupling_classes=() if reference is None else reference.coupling_classes,
        general_equilibrium=False if reference is None else reference.general_equilibrium,
        gate_blocked=gate_blocked,
    )


def _coupling_classes(
    classification: CouplingRegimeClassification,
) -> tuple[BoundaryCouplingKind, ...]:
    classes = tuple(sorted({row.coupling_kind for row in classification.boundary_classifications}))
    if classes:
        return classes
    if classification.coupling_regime == "modular":
        return ("independent",)
    return ("unknown",)


def _coupling_support_blockers(
    *,
    engine_kind: EngineKind,
    classes: Sequence[BoundaryCouplingKind],
    general_equilibrium: bool,
) -> tuple[str, ...]:
    blockers: list[str] = []
    for coupling_class in classes:
        supported_engines = _COUPLING_ENGINES_BY_KIND.get(coupling_class, frozenset())
        if engine_kind not in supported_engines:
            blockers.append(f"unsupported_coupling_class:{coupling_class}")
    if general_equilibrium:
        blockers.append("general_equilibrium_coupling_not_grounded_by_available_engine")
    return tuple(dict.fromkeys(blockers))


def _entry_output_shape(
    assumptions: Mapping[str, Any],
    signature: _MethodSignatureLike,
) -> EngineOutputShape:
    declared = str(assumptions.get("joint_simulation_output_shape", "")).casefold()
    if declared in _OUTPUT_SHAPE_VALUES:
        return declared  # type: ignore[return-value]
    output_slots = {str(item) for item in getattr(signature, "output_slot_names", frozenset())}
    if "counterfactual_result" in output_slots:
        return "static_point"
    return "unsupported"


def _temporal_capability_for_output_shape(
    output_shape: EngineOutputShape,
) -> TemporalCapability:
    if output_shape == "static_point":
        return "static"
    if output_shape in {"time_series_trajectory", "program_state_trajectory"}:
        return "multi_period"
    return "unsupported"


def _declared_entry_semantics(
    assumptions: Mapping[str, Any],
) -> EquilibriumSemantics | None:
    declared = str(assumptions.get("joint_simulation_equilibrium_semantics", ""))
    if declared in {
        "none",
        "static_SCM",
        "dynamic_SCM",
        "time_unrolled_SCM",
        "equilibrium_SCM",
        "game_model",
        "agent_based_model",
        "unsupported",
    }:
        return declared  # type: ignore[return-value]
    return None


def _default_semantics_for_output_shape(
    output_shape: EngineOutputShape,
) -> EquilibriumSemantics:
    if output_shape == "static_point":
        return "static_SCM"
    if output_shape in {"time_series_trajectory", "program_state_trajectory"}:
        return "dynamic_SCM"
    return "unsupported"


def _entry_temporal_capability_from_tags(
    assumptions: Mapping[str, Any],
    tags: frozenset[str],
) -> TemporalCapability:
    declared = str(assumptions.get("joint_simulation_temporal_capability", "")).casefold()
    normalized_tags = {str(item).casefold() for item in tags}
    if "ncm" in normalized_tags or "static-aging" in normalized_tags:
        return "static"
    if normalized_tags & {
        "system-dynamics",
        "stock-flow",
        "discrete-event",
        "agent-based",
        "dynamic",
        "time-series",
        "coupled",
    }:
        return "multi_period"
    if declared in {"static", "multi_period"}:
        return "unsupported"
    return "unsupported"


def _entry_equilibrium_semantics_from_tags(
    assumptions: Mapping[str, Any],
    tags: frozenset[str],
    temporal: TemporalCapability,
) -> EquilibriumSemantics:
    declared = str(assumptions.get("joint_simulation_equilibrium_semantics", ""))
    normalized_tags = {str(item).casefold() for item in tags}
    if declared in {
        "none",
        "static_SCM",
        "dynamic_SCM",
        "time_unrolled_SCM",
        "equilibrium_SCM",
        "game_model",
        "agent_based_model",
        "unsupported",
    }:
        return declared  # type: ignore[return-value]
    if "ncm" in normalized_tags:
        return "static_SCM"
    if normalized_tags & {"agent-based", "discrete-event", "coupled"}:
        return "agent_based_model"
    if normalized_tags & {"system-dynamics", "stock-flow", "dynamic", "time-series"}:
        return "dynamic_SCM"
    if temporal == "static":
        return "static_SCM"
    if temporal == "multi_period":
        return "dynamic_SCM"
    return "unsupported"


def _atom_subsets(
    atoms: Sequence[InterventionAtomBinding],
) -> list[tuple[RunLevel, tuple[InterventionAtomBinding, ...]]]:
    subsets: list[tuple[RunLevel, tuple[InterventionAtomBinding, ...]]] = []
    for atom in atoms:
        subsets.append(("individual", (atom,)))
    for pair in itertools.combinations(atoms, 2):
        subsets.append(("pairwise", tuple(pair)))
    subsets.append(("joint", tuple(atoms)))
    return subsets


def _validate_atom_composition(
    plan: EnginePlan,
    atoms: Sequence[InterventionAtomBinding],
    *,
    steps: tuple[int, ...] | None = None,
) -> None:
    """Resolve the selected plan's complete write set before any producer runs."""
    if plan.engine_kind == "ncm_parallel_worlds":
        _ncm_intervention(atoms, plan)
    elif plan.engine_kind == "coupled_des_abm":
        _coupled_params_for_subset(plan, atoms)
    elif plan.engine_kind == "system_dynamics":
        _system_dynamics_state_for_subset(plan, atoms)
    elif plan.engine_kind == "program_graph":
        if steps is None:
            _program_parameter_overrides(atoms, plan)
        else:
            for active_atoms in _scheduled_atoms_by_step(atoms, steps):
                _program_parameter_overrides(active_atoms, plan)
    elif plan.engine_kind == "method_registry_estimator":
        _method_state_for_subset(plan, atoms)


def _causal_assignment_writes(
    atoms: Sequence[InterventionAtomBinding],
    plan: EnginePlan,
    *,
    engine_kind: EngineKind,
    dotted_paths: bool,
) -> dict[tuple[str, ...], float]:
    """Resolve simultaneous direct effects without arrival-order semantics."""
    return _resolve_assignment_writes(
        _causal_assignment_write_items(
            atoms, plan, engine_kind=engine_kind, dotted_paths=dotted_paths
        )
    )


def _causal_assignment_write_items(
    atoms: Sequence[InterventionAtomBinding],
    plan: EnginePlan,
    *,
    engine_kind: EngineKind,
    dotted_paths: bool,
) -> list[tuple[tuple[str, ...], Any, str]]:
    """Collect direct assignments before resolving container-specific targets."""
    prefix = _outcome_error_prefix(engine_kind)
    writes: list[tuple[tuple[str, ...], Any, str]] = []
    for atom in atoms:
        if atom.causal_do_expr.intervention_type != ProofKernelInterventionType.NODE:
            raise JointSimulationControllerError(
                "intervention_direct_assignment_unsupported", atom.intervention_id
            )
        try:
            node = atom.to_node_intervention()
        except (TypeError, ValueError) as exc:
            raise JointSimulationControllerError(
                "intervention_assignment_projection_mismatch", atom.intervention_id
            ) from exc
        projected = atom.causal_do_expr.assignments
        if len(node.assignments) != len(projected) or any(
            actual.variable != projection.variable
            or actual.value_expr != projection.value_expr
            or not _same_assignment_value(actual.value, projection.value)
            or (
                type(actual.value) is float
                and type(projection.value) is float
                and actual.value.hex() != projection.value.hex()
            )
            for actual, projection in zip(node.assignments, projected, strict=False)
        ):
            raise JointSimulationControllerError(
                "intervention_assignment_projection_mismatch", atom.intervention_id
            )
        for assignment in atom.causal_do_expr.assignments:
            if assignment.value is None:
                raise JointSimulationControllerError(
                    f"value_expr_intervention_not_supported_by_{prefix}_controller",
                    assignment.variable,
                )
            value, _ = _numeric_assignment_binary64(assignment.value, assignment.variable)
            target = _engine_variable(assignment.variable, plan)
            path = tuple(target.split(".")) if dotted_paths else (target,)
            writes.append((path, value, atom.intervention_id))
    return writes


def _numeric_assignment_binary64(value: object, variable: str) -> tuple[float, bool]:
    """Convert an assignment, refusing nonzero decimal underflow to zero.

    Decimal text remains bound to the atom; the boolean discloses whether its
    actual binary64 input differs. It makes no claim about downstream precision.
    """
    try:
        converted = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as exc:
        raise JointSimulationControllerError(
            "intervention_assignment_non_numeric", variable
        ) from exc
    if not math.isfinite(converted):
        raise JointSimulationControllerError("intervention_assignment_non_finite", variable)
    if type(value) is int:
        return converted, int(converted) != value
    if type(value) is str:
        try:
            source = Decimal(value)
        except InvalidOperation as exc:
            raise JointSimulationControllerError(
                "intervention_assignment_non_numeric", variable
            ) from exc
        if converted == 0.0 and source != 0:
            raise JointSimulationControllerError("intervention_assignment_underflow", variable)
        rounded = Decimal.from_float(converted) != source
    else:
        rounded = False
    if converted == 0.0 and math.copysign(1.0, converted) < 0:
        raise JointSimulationControllerError(
            "intervention_assignment_signed_zero_unsupported", variable
        )
    return converted, rounded


def _assignment_numeric_limitations(
    atoms: Sequence[InterventionAtomBinding], engine_kind: EngineKind
) -> list[str]:
    """Project actual integer and decimal conversion boundaries for supported adapters."""
    if engine_kind not in {
        "ncm_parallel_worlds",
        "coupled_des_abm",
        "system_dynamics",
        "method_registry_estimator",
    }:
        return []
    limitations: list[str] = []
    for atom in atoms:
        for assignment in atom.causal_do_expr.assignments:
            if (
                assignment.value is not None
                and _numeric_assignment_binary64(assignment.value, assignment.variable)[1]
            ):
                limitation = (
                    "integer_source_preserved_binary64_input_backend_precision_not_established"
                    if type(assignment.value) is int
                    else "decimal_source_preserved_binary64_input_backend_precision_not_established"
                )
                if limitation not in limitations:
                    limitations.append(limitation)
    return limitations


def _nested_mapping_writes(
    value: object,
    path: tuple[str, ...],
    source_id: str,
) -> list[tuple[tuple[str, ...], Any, str]]:
    """Flatten nested state overrides to their actual leaf write paths."""
    if isinstance(value, Mapping) and value:
        return [
            write
            for key, item in value.items()
            for write in _nested_mapping_writes(item, (*path, str(key)), source_id)
        ]
    if isinstance(value, np.ndarray) and value.ndim > 0 and value.size:
        return [
            write
            for index, item in enumerate(value)
            for write in _nested_mapping_writes(item, (*path, str(index)), source_id)
        ]
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray) and value:
        return [
            write
            for index, item in enumerate(value)
            for write in _nested_mapping_writes(item, (*path, str(index)), source_id)
        ]
    return [(path, value, source_id)]


def _resolve_assignment_writes(
    writes: Sequence[tuple[tuple[str | int, ...], Any, str]],
) -> dict[tuple[str | int, ...], Any]:
    """Merge identical writes and reject conflicting or overlapping targets."""
    resolved: dict[tuple[str | int, ...], tuple[Any, set[str]]] = {}
    for path, value, source_id in writes:
        for prior_path, (prior_value, prior_sources) in resolved.items():
            exact = prior_path == path
            overlap = (len(prior_path) < len(path) and path[: len(prior_path)] == prior_path) or (
                len(path) < len(prior_path) and prior_path[: len(path)] == path
            )
            if exact and _same_assignment_value(prior_value, value):
                prior_sources.add(source_id)
                break
            if exact or overlap:
                sources = ",".join(sorted((*prior_sources, source_id)))
                target = ".".join(map(str, path))
                raise JointSimulationControllerError(
                    "intervention_assignment_conflict",
                    f"{target} is assigned incompatibly by {sources}",
                )
        else:
            resolved[path] = (deepcopy(value), {source_id})
    return {
        path: value
        for path, (value, _) in sorted(
            resolved.items(),
            key=lambda row: tuple((type(part).__name__, str(part)) for part in row[0]),
        )
    }


def _resolved_state_path(
    state: object, path: tuple[str, ...], *, allow_new_mapping_keys: bool
) -> tuple[str | int, ...]:
    """Resolve map keys and bounded sequence indices once against the source state."""
    current = state
    result: list[str | int] = []
    for part in path:
        if isinstance(current, Mapping):
            result.append(part)
            if part not in current:
                if not allow_new_mapping_keys:
                    raise KeyError(part)
                current = {}
            else:
                current = current[part]
        elif isinstance(current, list | np.ndarray):
            index = int(part)
            length = len(current)
            index = index + length if index < 0 else index
            if index < 0 or index >= length:
                raise IndexError(part)
            result.append(index)
            current = current[index]
        else:
            result.append(part)
            current = getattr(current, part)
    return tuple(result)


def _write_resolved_state_path(state: object, path: tuple[str | int, ...], value: object) -> None:
    """Execute the already checked typed path; never reparse its segments."""
    current = state
    for segment in path[:-1]:
        if isinstance(current, dict):
            if segment not in current:
                current[segment] = {}
            current = current[segment]
        elif isinstance(current, list | np.ndarray):
            current = current[segment]
        else:
            current = getattr(current, str(segment))
    last = path[-1]
    try:
        if isinstance(current, dict | list | np.ndarray):
            current[last] = deepcopy(value)
            actual = current[last]
        else:
            setattr(current, str(last), deepcopy(value))
            actual = getattr(current, str(last))
    except OverflowError as exc:
        raise JointSimulationControllerError("intervention_assignment_lossy") from exc
    try:
        preserved = _preserves_state_assignment(actual, value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise JointSimulationControllerError("intervention_assignment_lossy") from exc
    if not preserved:
        raise JointSimulationControllerError("intervention_assignment_lossy")


def _preserves_state_assignment(actual: object, requested: object) -> bool:
    """Detect fixed-dtype coercion while accepting exactly represented numbers."""
    if isinstance(actual, np.generic):
        actual = actual.item()
    if isinstance(requested, np.generic):
        requested = requested.item()
    if isinstance(actual, np.ndarray) or isinstance(requested, np.ndarray):
        left, right = np.asarray(actual), np.asarray(requested)
        return left.shape == right.shape and all(
            _preserves_state_assignment(left[index], right[index])
            for index in np.ndindex(left.shape)
        )
    if isinstance(actual, bool) or isinstance(requested, bool):
        return type(actual) is type(requested) and actual == requested
    if isinstance(actual, int | float) and isinstance(requested, int | float):
        return bool(math.isfinite(actual) and math.isfinite(requested) and actual == requested)
    return _same_assignment_value(actual, requested)


def _resolved_state_writes(
    state: object,
    writes: Sequence[tuple[tuple[str, ...], Any, str, bool]],
    *,
    error_prefix: str,
) -> dict[tuple[str | int, ...], Any]:
    """Bind every source path before conflict detection or any producer call."""
    bound = []
    for path, value, source_id, allow_new_mapping_keys in writes:
        try:
            resolved = _resolved_state_path(
                state, path, allow_new_mapping_keys=allow_new_mapping_keys
            )
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise JointSimulationControllerError(
                f"{error_prefix}_intervention_binding_missing", ".".join(path)
            ) from exc
        bound.append((resolved, value, source_id))
    return _resolve_assignment_writes(bound)


def _same_assignment_value(left: object, right: object) -> bool:
    """Compare assignment values without Python's cross-type numeric equality."""
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if len(left) != len(right):
            return False
        unmatched = list(right.items())
        for key, value in left.items():
            for index, (other_key, other_value) in enumerate(unmatched):
                if _same_assignment_value(key, other_key):
                    if not _same_assignment_value(value, other_value):
                        return False
                    del unmatched[index]
                    break
            else:
                return False
        return not unmatched
    if isinstance(left, np.ndarray) and isinstance(right, np.ndarray):
        if left.dtype != right.dtype or left.shape != right.shape:
            return False
        if left.dtype.hasobject:
            return all(
                _same_assignment_value(left[index], right[index])
                for index in np.ndindex(left.shape)
            )
        return bool(np.array_equal(left, right))
    if (
        isinstance(left, Sequence)
        and isinstance(right, Sequence)
        and not isinstance(left, str | bytes | bytearray)
        and not isinstance(right, str | bytes | bytearray)
    ):
        return len(left) == len(right) and all(
            _same_assignment_value(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    try:
        result = left == right
        return bool(result) if not isinstance(result, np.ndarray) else bool(result.all())
    except (TypeError, ValueError):
        return False


def _outcome_error_prefix(engine_kind: EngineKind) -> str:
    if engine_kind == "ncm_parallel_worlds":
        return "ncm"
    if engine_kind == "coupled_des_abm":
        return "coupled"
    if engine_kind == "system_dynamics":
        return "system_dynamics"
    if engine_kind == "method_registry_estimator":
        return "method_registry"
    return "program_graph"


def _engine_result(output: object, *, engine_kind: EngineKind) -> Mapping[str, Any]:
    """Require the registered method's typed result envelope before projection."""
    prefix = _outcome_error_prefix(engine_kind)
    if not isinstance(output, Mapping):
        raise JointSimulationControllerError(f"{prefix}_result_malformed")
    result = output.get("result", _MISSING_OUTCOME)
    if result is _MISSING_OUTCOME:
        raise JointSimulationControllerError(f"{prefix}_result_missing")
    if not isinstance(result, Mapping):
        raise JointSimulationControllerError(f"{prefix}_result_malformed")
    return result


def _declared_parameter_default(method: object, parameter_name: str) -> object:
    """Read one method-contract default without inventing an adapter fallback."""
    signature = getattr(method, "signature", None)
    parameters = getattr(signature, "parameters", ())
    if not isinstance(parameters, Sequence) or isinstance(parameters, str | bytes):
        return _MISSING_OUTCOME
    for parameter in parameters:
        if getattr(parameter, "name", None) == parameter_name:
            return getattr(parameter, "default", _MISSING_OUTCOME)
    return _MISSING_OUTCOME


def _method_step_parameter_diagnostics(
    method: object,
    parameters: Mapping[str, Any],
    requested_step: int,
    *,
    parameter_name: str,
) -> dict[str, object]:
    """Report adapter parameter equality without claiming emitted-time alignment.

    This comparison describes only the step supplied to the selected method. It does
    not establish what time any returned trajectory row represents.
    """
    signature = getattr(method, "signature", None)
    declared_parameters = getattr(signature, "parameters", ())
    declares_step = isinstance(declared_parameters, Sequence) and any(
        getattr(parameter, "name", None) == parameter_name for parameter in declared_parameters
    )
    effective_step = parameters.get(
        parameter_name,
        _declared_parameter_default(method, parameter_name),
    )
    parsed_step: float | None = None
    if not isinstance(effective_step, bool):
        try:
            candidate = float(effective_step)
        except (TypeError, ValueError, OverflowError):
            pass
        else:
            if np.isfinite(candidate) and candidate > 0:
                parsed_step = candidate
    aligned: bool | None = None
    if declares_step and parsed_step is not None:
        aligned = bool(
            np.isclose(
                parsed_step,
                float(requested_step),
                rtol=0.0,
                atol=1e-12,
            )
        )
    return {
        "requested_time_step": requested_step,
        "method_time_step_parameter": parameter_name,
        "effective_method_time_step": parsed_step,
        "declared_step_parameter_matches_request": aligned,
        "time_alignment_status": "not_established",
    }


def _trajectory_row_profile(
    method: object,
    declared_contract: object,
    state: Mapping[str, Any],
    trajectory: Sequence[Any],
    parameters: Mapping[str, Any],
    requested_count: int,
    *,
    error_prefix: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Qualify the real stock-flow initial/prefix contract without claiming physical time."""
    from polisyos.foundry.methods import StockFlowSystemDynamicsEstimator

    source_count = len(trajectory)
    retained = min(source_count, requested_count)
    contract = "initial_then_transitions.v1"
    if method is not StockFlowSystemDynamicsEstimator or declared_contract != contract:
        if source_count > requested_count:
            raise JointSimulationControllerError(f"{error_prefix}_trajectory_exceeds_horizon")
        return (
            {
                "source_row_count": source_count,
                "retained_row_count": retained,
                "excluded_source_rows": 0,
                "row_contract": "not_established",
            },
            [{} for _ in range(retained)],
        )
    try:
        initial = np.asarray(state["initial_stocks"], dtype=float)
        rows = [np.asarray(row, dtype=float) for row in trajectory]
        dt = float(parameters["dt"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise JointSimulationControllerError(f"{error_prefix}_trajectory_contract_invalid") from exc
    if (
        initial.ndim != 1
        or not np.isfinite(initial).all()
        or not math.isfinite(dt)
        or any(row.shape != initial.shape for row in rows)
        or (rows and not np.array_equal(rows[0], initial))
    ):
        raise JointSimulationControllerError(f"{error_prefix}_trajectory_contract_invalid")
    # This is the producer's computational coordinate, not a world-time claim.
    effective_dt = max(1e-6, dt)
    row_basis = [
        {
            "row_role": "initial" if index == 0 else "transition",
            "source_coordinate": float(index * effective_dt),
        }
        for index in range(retained)
    ]
    return (
        {
            "source_row_count": source_count,
            "retained_row_count": retained,
            "excluded_source_rows": source_count - retained,
            "row_contract": contract,
            "slice_basis": "declared_prefix",
            "source_coordinate_basis": "stock_flow_computational_dt",
        },
        row_basis,
    )


def _stockflow_final_summary(
    result: Mapping[str, Any],
    trajectory: Sequence[Any],
    parameters: Mapping[str, Any],
    row_profile: Mapping[str, Any],
    *,
    error_prefix: str,
) -> dict[str, Any]:
    """Expose a final summary without attaching it to a shorter emitted prefix."""
    if row_profile.get("row_contract") != "initial_then_transitions.v1":
        return {}
    if "mass_balance" not in result:
        return {}
    value = _finite_source_coordinate(result["mass_balance"])
    if value is None:
        raise JointSimulationControllerError(f"{error_prefix}_trajectory_contract_invalid")
    summary: dict[str, Any] = {
        "role": "producer_final_summary",
        "mass_balance": value,
        "row_binding_status": "not_established",
    }
    expected_last = int(parameters["n_steps"])
    if len(trajectory) == expected_last + 1:
        first = np.asarray(trajectory[0], dtype=float)
        last = np.asarray(trajectory[-1], dtype=float)
        recomputed = float(np.sum(last) - np.sum(first))
        if math.isfinite(recomputed) and value == recomputed:
            summary.update(
                {
                    "row_binding_status": "recomputed_from_producer_rows",
                    "source_row_index": expected_last,
                    "source_coordinate": float(expected_last * max(1e-6, float(parameters["dt"]))),
                }
            )
    return {"final_summary": summary}


def _finite_source_coordinate(value: object) -> float | None:
    """Return a finite coordinate only from a Python or NumPy real scalar."""
    if isinstance(value, bool | np.bool_ | np.ndarray):
        return None
    if not isinstance(value, int | float | np.integer | np.floating):
        return None
    try:
        raw = np.asarray(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if raw.ndim != 0 or raw.dtype.kind not in "iuf":
        return None
    try:
        coordinate = float(raw.item())
    except (TypeError, ValueError, OverflowError):
        return None
    return coordinate if math.isfinite(coordinate) else None


def _coupled_source_time_trace(
    result: Mapping[str, Any],
    queue_rows: Sequence[Any],
) -> tuple[dict[str, object] | None, str, str]:
    """Project actual coupled metrics without inferring units or horizon alignment."""
    raw_initial = result.get("coupled_initial_time", _MISSING_OUTCOME)
    if raw_initial is _MISSING_OUTCOME:
        return None, "not_established", "initial_source_time_missing"
    initial_coordinate = _finite_source_coordinate(raw_initial)
    if initial_coordinate is None:
        return None, "not_established", "initial_source_time_malformed"

    raw_metrics = result.get("metrics", _MISSING_OUTCOME)
    if raw_metrics is _MISSING_OUTCOME:
        return None, "not_established", "source_metrics_missing"
    if not isinstance(raw_metrics, Sequence) or isinstance(raw_metrics, str | bytes | bytearray):
        return None, "not_established", "source_metrics_malformed"
    if len(raw_metrics) != len(queue_rows):
        return None, "not_established", "source_metrics_queue_row_count_mismatch"

    transition_coordinates: list[float] = []
    for index, row in enumerate(raw_metrics):
        if not isinstance(row, Mapping):
            return None, "not_established", f"source_metric_row_malformed:{index}"
        raw_transition = row.get("coupled/time", _MISSING_OUTCOME)
        if raw_transition is _MISSING_OUTCOME:
            return None, "not_established", f"transition_source_time_missing:{index}"
        transition = _finite_source_coordinate(raw_transition)
        if transition is None:
            return None, "not_established", f"transition_source_time_malformed:{index}"
        raw_queue_time = row.get("queue/time", _MISSING_OUTCOME)
        if raw_queue_time is _MISSING_OUTCOME:
            return None, "not_established", f"queue_source_time_missing:{index}"
        queue_time = _finite_source_coordinate(raw_queue_time)
        if queue_time is None:
            return None, "not_established", f"queue_source_time_malformed:{index}"
        if not math.isclose(transition, queue_time, rel_tol=0.0, abs_tol=1e-12):
            return (
                None,
                "not_established",
                f"coupled_queue_source_time_disagreement:{index}",
            )

        metric_queue = _finite_source_coordinate(row.get("queue/queue_length", _MISSING_OUTCOME))
        returned_queue = _finite_source_coordinate(queue_rows[index])
        if metric_queue is None or returned_queue is None:
            return None, "not_established", f"queue_source_value_malformed:{index}"
        if not math.isclose(metric_queue, returned_queue, rel_tol=0.0, abs_tol=1e-12):
            return None, "not_established", f"queue_source_value_disagreement:{index}"
        transition_coordinates.append(transition)

    trace = _CoupledSourceTimeTrace(
        initial_coordinate=initial_coordinate,
        transition_coordinates=tuple(transition_coordinates),
    )
    return (
        trace.model_dump(mode="json"),
        "observed_candidate",
        "physical_unit_origin_and_horizon_relation_not_established",
    )


def _selected_outcome_value(
    value: object,
    *,
    outcome: str,
    engine_kind: EngineKind,
    aggregation: OutcomeAggregation | None = None,
    aggregation_basis: dict[str, Any] | None = None,
) -> float:
    """Project a finite scalar or a declared, bounded population aggregation."""
    prefix = _outcome_error_prefix(engine_kind)
    if value is _MISSING_OUTCOME:
        raise JointSimulationControllerError(
            f"{prefix}_outcome_missing", outcome, context={"outcome": outcome}
        )
    try:
        raw = np.asarray(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise JointSimulationControllerError(
            f"{prefix}_outcome_non_numeric", outcome, context={"outcome": outcome}
        ) from exc
    if raw.size == 0:
        raise JointSimulationControllerError(
            f"{prefix}_outcome_missing", outcome, context={"outcome": outcome}
        )
    if raw.dtype.kind not in "iuf":
        raise JointSimulationControllerError(
            f"{prefix}_outcome_non_numeric", outcome, context={"outcome": outcome}
        )
    try:
        numeric = raw.astype(float)
    except (TypeError, ValueError, OverflowError) as exc:
        raise JointSimulationControllerError(
            f"{prefix}_outcome_non_numeric", outcome, context={"outcome": outcome}
        ) from exc
    if not np.isfinite(numeric).all():
        raise JointSimulationControllerError(
            f"{prefix}_outcome_non_finite", outcome, context={"outcome": outcome}
        )
    if numeric.ndim == 0:
        if aggregation is not None:
            raise JointSimulationControllerError(
                f"{prefix}_outcome_aggregation_not_established",
                outcome,
                context={"outcome": outcome},
            )
        return float(numeric.item())
    if numeric.ndim != 1:
        raise JointSimulationControllerError(
            f"{prefix}_outcome_shape_unsupported", outcome, context={"outcome": outcome}
        )
    if aggregation is None:
        raise JointSimulationControllerError(
            f"{prefix}_outcome_aggregation_not_established", outcome, context={"outcome": outcome}
        )
    if aggregation.method == "weighted_mean":
        weights = np.asarray(aggregation.weights, dtype=float)
        if weights.shape != numeric.shape:
            raise JointSimulationControllerError(
                f"{prefix}_outcome_aggregation_invalid", outcome, context={"outcome": outcome}
            )
        denominator = float(np.sum(weights))
        if not math.isfinite(denominator) or denominator <= 0:
            raise JointSimulationControllerError(
                f"{prefix}_outcome_aggregation_invalid", outcome, context={"outcome": outcome}
            )
        result = math.fsum(
            float(item) * (float(weight) / denominator)
            for item, weight in zip(numeric, weights, strict=True)
        )
    else:
        denominator = float(numeric.size)
        result = _finite_mean(numeric.tolist())
    if not math.isfinite(result):
        raise JointSimulationControllerError(
            f"{prefix}_outcome_non_finite", outcome, context={"outcome": outcome}
        )
    if aggregation_basis is not None:
        aggregation_basis[outcome] = {
            "method": aggregation.method,
            "unit": aggregation.unit,
            "element_count": int(numeric.size),
            "effective_weight_sum": denominator,
        }
    return result


_MISSING_OUTCOME = object()


def _ncm_intervention(
    atoms: Sequence[InterventionAtomBinding],
    plan: EnginePlan,
) -> dict[str, float]:
    writes = _causal_assignment_writes(
        atoms,
        plan,
        engine_kind="ncm_parallel_worlds",
        dotted_paths=False,
    )
    return {path[0]: float(value) for path, value in writes.items()}


def _program_parameter_overrides(
    atoms: Sequence[InterventionAtomBinding],
    plan: EnginePlan,
) -> dict[str, dict[str, Any]] | None:
    writes: list[tuple[tuple[str, ...], Any, str]] = []
    for atom in atoms:
        atom_overrides = plan.program_parameter_overrides_by_atom.get(atom.intervention_id, {})
        for node_id, values in atom_overrides.items():
            if not isinstance(values, Mapping):
                raise JointSimulationControllerError(
                    "program_parameter_override_malformed",
                    str(node_id),
                )
            writes.extend(
                ((str(node_id), str(parameter)), value, atom.intervention_id)
                for parameter, value in values.items()
            )
    resolved = _resolve_assignment_writes(writes)
    overrides: dict[str, dict[str, Any]] = {}
    for path, value in resolved.items():
        node_id, parameter = path
        overrides.setdefault(node_id, {})[parameter] = deepcopy(value)
    return overrides or None


def _coupled_params_for_subset(
    plan: EnginePlan,
    atoms: Sequence[InterventionAtomBinding],
) -> dict[str, Any]:
    params = deepcopy(plan.coupled_params)
    writes = _causal_assignment_writes(
        atoms,
        plan,
        engine_kind="coupled_des_abm",
        dotted_paths=False,
    )
    for path, value in writes.items():
        params[path[0]] = float(value)
    return params


def _coupled_queue_value(
    result: Mapping[str, Any],
    index: int,
    *,
    initial_queue_length: object,
) -> float:
    """Resolve the actual initial state or emitted post-transition queue row."""
    if index == 0:
        return _selected_outcome_value(
            initial_queue_length,
            outcome="final_queue_length",
            engine_kind="coupled_des_abm",
        )
    queue = result.get("queue_length_trajectory", _MISSING_OUTCOME)
    if queue is _MISSING_OUTCOME or isinstance(queue, Mapping | str | bytes | bytearray):
        raise JointSimulationControllerError("coupled_outcome_missing", "final_queue_length")
    try:
        queue_length = len(queue)
    except TypeError as exc:
        raise JointSimulationControllerError(
            "coupled_outcome_non_numeric", "final_queue_length"
        ) from exc
    trajectory_index = index - 1
    if trajectory_index >= queue_length:
        raise JointSimulationControllerError("coupled_outcome_missing", "final_queue_length")
    return _selected_outcome_value(
        queue[trajectory_index],
        outcome="final_queue_length",
        engine_kind="coupled_des_abm",
    )


def _coupled_outcomes(
    result: Mapping[str, Any],
    selected_outcomes: Sequence[str],
    index: int,
    *,
    initial_queue_length: object,
    horizon_length: int,
) -> dict[str, float]:
    outcomes: dict[str, float] = {}
    for outcome in selected_outcomes:
        if outcome == "final_queue_length":
            outcomes[outcome] = _coupled_queue_value(
                result,
                index,
                initial_queue_length=initial_queue_length,
            )
        else:
            if index == 0 or (horizon_length > 1 and index < horizon_length - 1):
                raise JointSimulationControllerError(
                    "coupled_temporal_outcome_series_missing",
                    outcome,
                )
            value = result.get(outcome, _MISSING_OUTCOME)
            outcomes[outcome] = _selected_outcome_value(
                value,
                outcome=outcome,
                engine_kind="coupled_des_abm",
            )
    return outcomes


def _method_state_for_subset(
    plan: EnginePlan,
    atoms: Sequence[InterventionAtomBinding],
) -> dict[str, Any]:
    if plan.system_dynamics_state:
        return _system_dynamics_state_for_subset(plan, atoms)
    if plan.coupled_state:
        state = deepcopy(plan.coupled_state)
        direct = _causal_assignment_write_items(
            atoms,
            plan,
            engine_kind="method_registry_estimator",
            dotted_paths=True,
        )
        writes = _resolved_state_writes(
            plan.coupled_state,
            [(path, value, source, False) for path, value, source in direct],
            error_prefix="method_registry",
        )
        for path, value in writes.items():
            target = ".".join(map(str, path))
            try:
                _write_resolved_state_path(state, path, value)
                written: Any = state
                for segment in path:
                    if isinstance(written, Mapping | list | np.ndarray):
                        written = written[segment]
                    else:
                        written = getattr(written, str(segment))
                if float(written) != float(value):
                    raise ValueError("method_registry_assignment_not_applied")
            except JointSimulationControllerError:
                raise
            except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
                raise JointSimulationControllerError(
                    "method_registry_intervention_binding_missing",
                    target,
                ) from exc
        return state
    raise JointSimulationControllerError(
        "method_registry_state_missing",
        plan.method_fqn or plan.engine_kind,
    )


def _select_program_graph_input_preflight(
    request: JointSimulationRequest,
    plan: EnginePlan,
    decision: EngineDecision,
    preflight_callback: Callable[
        [JointSimulationRequest, EnginePlan, EngineDecision],
        ProgramGraphInputPreflightResult | None,
    ]
    | None,
) -> _SelectedSemanticProgramGraphInput | None:
    """Join immutable selected invocation refs without admitting current method ABI.

    Current execution uses the strict wrapper below. Historical intake can use
    this structural join only together with exact recorded Foundry execution
    source reconciliation; it is never a current-use admission by itself.
    """
    from polisyos.core.artifacts import artifact_ref_identity_key
    from polisyos.core.contracts import ProgramGraphInputInvocation
    from polisyos.foundry.execute import program_graph_declares_model_input_ports
    from polisyos.runtime.quality.model_input_requirements import ProgramGraphInputPreflight

    try:
        preflight = preflight_callback(request, plan, decision) if preflight_callback else None
        requires_preflight = preflight is None and program_graph_declares_model_input_ports(
            plan.program_store, plan.program_graph_ref
        )
    except Exception as exc:
        raise_artifact_read_access_error(exc)
        raise JointSimulationControllerError(
            "program_graph_input_preflight_not_established",
            context={"error_type": type(exc).__name__},
        ) from exc

    if preflight is None:
        if requires_preflight or plan.program_semantic_input_bindings_ref is not None:
            raise JointSimulationControllerError("program_graph_input_preflight_required")
        return None
    if type(preflight) is not ProgramGraphInputPreflight:
        raise JointSimulationControllerError("program_graph_input_preflight_result_untyped")
    invocation = preflight.invocation
    if (
        type(invocation) is not ProgramGraphInputInvocation
        or plan.program_graph_ref is None
        or plan.exec_plan_ref is None
        or artifact_ref_identity_key(invocation.program_graph_ref)
        != artifact_ref_identity_key(plan.program_graph_ref)
        or artifact_ref_identity_key(invocation.exec_plan_ref)
        != artifact_ref_identity_key(plan.exec_plan_ref)
        or invocation.steps != request.horizon.steps()
        or type(preflight.obligation_set_ref) is not ArtifactRef
        or preflight.obligation_set_ref.kind != "runtime.quality.model_input_obligation_set"
        or preflight.obligation_set_ref.media_type != "application/json"
        or preflight.obligation_set_ref.manifest_profile_sha256 is None
    ):
        raise JointSimulationControllerError("program_graph_input_preflight_selection_mismatch")
    bindings_ref = plan.program_semantic_input_bindings_ref
    if bindings_ref is None:
        if preflight.obligation_refs:
            raise ProgramGraphInputsRequiredError(preflight.obligation_set_ref)
        raise JointSimulationControllerError(
            "program_graph_semantic_horizon_intake_not_established"
        )
    if (
        bindings_ref.manifest_profile_sha256 is None
        or plan.program_compilation_ref is None
        or len(request.intervention_atoms) != 1
        or plan.program_parameter_overrides_by_atom
        or invocation.parameter_override_bundle_ref is not None
    ):
        raise JointSimulationControllerError("program_graph_semantic_horizon_profile_unsupported")
    return _SelectedSemanticProgramGraphInput(
        ExecuteRequest(
            exec_plan_ref=invocation.exec_plan_ref,
            input_bindings_ref=bindings_ref,
            registry_bundle_ref=invocation.registry_bundle_ref,
            return_selected_profile=True,
        ),
        invocation,
        preflight.obligation_set_ref,
    )


def _require_program_graph_input_preflight(
    request: JointSimulationRequest,
    plan: EnginePlan,
    decision: EngineDecision,
    preflight_callback: Callable[
        [JointSimulationRequest, EnginePlan, EngineDecision],
        ProgramGraphInputPreflightResult | None,
    ]
    | None,
) -> _SelectedSemanticProgramGraphInput | None:
    """Reconcile selected semantic inputs against the current execution owners."""
    from polisyos.foundry.data_plane import (
        load_input_bindings,
        reconcile_selected_method_input_bindings,
        reconcile_semantic_input_bindings,
    )

    selected = _select_program_graph_input_preflight(request, plan, decision, preflight_callback)
    if selected is None:
        return None
    invocation = selected.invocation
    foundry_request = selected.request
    bindings_ref = foundry_request.input_bindings_ref
    try:
        bindings = load_input_bindings(plan.program_store, bindings_ref)
        context = SemanticHorizonStepContext(
            obligation_set_ref=selected.obligation_set_ref,
            steps=invocation.steps,
            step_index=0,
            replication_seed=_replication_seeds(request)[0],
        )
        if bindings.schema_version == "1.4":
            if len(invocation.steps) != 1:
                raise ValueError("program_graph_method_input_horizon_unsupported")
            reconcile_selected_method_input_bindings(
                plan.program_store,
                input_bindings_ref=bindings_ref,
                execute_request=foundry_request,
                semantic_horizon_step=context,
                expected_invocation=invocation,
            )
        else:
            reconcile_semantic_input_bindings(
                plan.program_store,
                bindings,
                execute_request=foundry_request,
                semantic_horizon_step=context,
                expected_invocation=invocation,
            )
    except Exception as exc:
        raise_artifact_read_access_error(exc)
        raise JointSimulationControllerError(
            "program_graph_semantic_horizon_intake_not_established",
            context={"reason": str(exc)},
        ) from exc
    return selected


SEMANTIC_PROGRAM_GRAPH_STEP_ROLE_PREFIX = "semantic_program_graph_step."
OBSERVED_WORLD_SLOT_ROLE_PREFIX = "world_model_observed_slot."


def _read_program_graph_paired_comparator(
    result: JointSimulationResult,
) -> ProgramGraphPairedComparatorV4 | None:
    """Decode actual baseline sources without implying present-use authority."""
    raw = result.diagnostics.get("program_graph_paired_comparator")
    if raw is None:
        return None
    if type(raw) is not dict:
        raise ValueError("program_graph_paired_comparator_invalid")
    selected = ProgramGraphPairedComparatorV4.model_validate_json(json.dumps(raw, allow_nan=False))
    events = {item.event_id: item for item in result.physical_work_observations}
    seeds = tuple(result.diagnostics.get("replication_seeds", ()))
    actual_seeds = tuple(item.replication_seed for item in selected.samples)
    interrupted = "physical_work_interruption" in result.diagnostics
    decisions = [item for item in result.engine_decisions if item.decision == "selected"]
    expected_status = "not_established" if interrupted else "established"
    if (
        result.diagnostics.get("ncm_conditional_comparator") is not None
        or len(decisions) != 1
        or decisions[0].engine_kind != "program_graph"
        or result.receipt.engine_kind != "program_graph"
        or result.diagnostics.get("effect_basis") != selected.estimand
        or result.diagnostics.get("effect_basis_status") != expected_status
        or result.diagnostics.get("comparator_refs_status") != "selected_manifest_required"
        or result.promotion_ready_value_packet.get("effect_basis") != selected.estimand
        or result.promotion_ready_value_packet.get("effect_basis_status")
        != (expected_status if result.trajectories else "not_applicable_no_trajectory")
        or result.promotion_ready_value_packet.get("comparator_refs_status")
        != "selected_manifest_required"
    ):
        raise ValueError("program_graph_paired_comparator_scope_invalid")
    if (
        result.receipt.engine_kind != "program_graph"
        or selected.steps != result.horizon.steps()
        or selected.selected_outcomes != result.selected_outcomes
        or len(events) != len(result.physical_work_observations)
        or (not interrupted and actual_seeds != seeds)
        or (interrupted and actual_seeds != seeds[: len(actual_seeds)])
        or any(
            item.physical_work_event_id not in events
            or events[item.physical_work_event_id].status != "completed"
            or events[item.physical_work_event_id].physical_spec_ref != item.physical_spec_ref
            or events[item.physical_work_event_id].effective_seed != item.replication_seed
            for item in selected.samples
        )
    ):
        raise ValueError("program_graph_paired_baseline_work_mismatch")
    return selected


def _semantic_program_graph_replications(
    result: JointSimulationResult,
) -> dict[str, tuple[SemanticProgramGraphReplication, ...]]:
    groups: dict[str, tuple[SemanticProgramGraphReplication, ...]] = {}
    comparator = _read_program_graph_paired_comparator(result)
    if result.diagnostics.get("semantic_program_graph_bindings_ref") is None:
        if comparator is not None or any(
            trajectory.semantic_program_graph_replications for trajectory in result.trajectories
        ):
            raise ValueError("semantic_program_graph_bindings_ref_missing")
        return groups
    seeds = tuple(result.diagnostics.get("replication_seeds", ()))
    if (
        result.receipt.engine_kind != "program_graph"
        or "semantic_program_graph_candidate_only"
        not in result.promotion_ready_value_packet.get("authority_blockers", ())
    ):
        raise ValueError("semantic_program_graph_result_scope_invalid")
    if comparator is not None:
        baseline_groups: dict[str, list[SemanticProgramGraphReplication]] = {}
        for sample in comparator.samples:
            baseline_groups.setdefault(sample.physical_spec_ref, []).append(
                SemanticProgramGraphReplication(
                    replication_seed=sample.replication_seed,
                    step_result_refs=sample.step_result_refs,
                )
            )
        if len(baseline_groups) != 1:
            raise ValueError("program_graph_paired_baseline_denominator_invalid")
        groups.update({key: tuple(value) for key, value in baseline_groups.items()})
    for trajectory in result.trajectories:
        physical_ref = _physical_spec_digest(trajectory.diagnostics.get("physical_run_ref"))
        replications = trajectory.semantic_program_graph_replications
        if (
            not replications
            or tuple(item.replication_seed for item in replications) != seeds
            or any(
                len(item.step_result_refs) != len(result.horizon.steps()) for item in replications
            )
            or groups.setdefault(physical_ref, replications) != replications
        ):
            raise ValueError("semantic_program_graph_result_replications_invalid")
    completed = {
        (work.physical_spec_ref, work.effective_seed)
        for work in result.physical_work_observations
        if work.status == "completed"
    }
    if any(
        (physical_ref, replication.replication_seed) not in completed
        for physical_ref, replications in groups.items()
        for replication in replications
    ):
        raise ValueError("semantic_program_graph_physical_work_missing")
    return groups


def semantic_program_graph_result_inputs(result: JointSimulationResult) -> list[InputRef]:
    """Select steps and any producer-observed call states by exact profile."""
    selected = [
        input_ref_from_artifact_ref(
            ref,
            role=f"{SEMANTIC_PROGRAM_GRAPH_STEP_ROLE_PREFIX}{physical_ref}.{seed_index}.{index}",
        )
        for physical_ref, replications in _semantic_program_graph_replications(result).items()
        for seed_index, replication in enumerate(replications)
        for index, ref in enumerate(replication.step_result_refs)
    ]
    raw = result.diagnostics.get("candidate_n5_execution_content_observation")
    if isinstance(raw, dict) and raw.get("schema_version") in {
        "GenericProgramGraphContentObservation@1.0",
        "GenericProgramGraphContentObservation@2.0",
        "GenericProgramGraphContentObservation@3.0",
        "GenericProgramGraphContentObservation@4.0",
    }:
        from polisyos.runtime.quality.n5_candidate_content import (
            _read_generic_program_graph_observation_wire,
        )

        observation = _read_generic_program_graph_observation_wire(raw)
        selected.extend(
            input_ref_from_artifact_ref(
                call.state_ref,
                role=f"{SEMANTIC_PROGRAM_GRAPH_STEP_ROLE_PREFIX}observed_call.{step}.{index}",
            )
            for step, item in enumerate(observation.steps)
            for index, call in enumerate((*item.calls, *getattr(item, "mechanism_calls", ())))
            if getattr(call, "state_ref", None) is not None
        )
    return selected


def observed_world_slot_result_inputs(
    result: JointSimulationResult,
    *,
    expected_request: JointSimulationRequest | None = None,
) -> list[InputRef]:
    """Select the exact WMR artifacts consumed for each observed NCM input.

    The result's content-bound diagnostics carry the typed binding for every
    observation. When the originating request is available, reopen its public
    contract and require the same binding set before producing CAS edges.
    Historical results without observed world inputs keep their existing edge
    shape.
    """
    bindings_value = result.diagnostics.get("world_model_observed_input_bindings")
    purpose = result.diagnostics.get("world_model_observed_input_authority_purpose")
    if bindings_value is None and purpose is None:
        if expected_request is not None and expected_request.observed_world_slot_inputs:
            raise ValueError("ncm_observed_world_slot_result_request_binding_mismatch")
        return []
    if purpose != "candidate_simulation_input" or type(bindings_value) is not list:
        raise ValueError("ncm_observed_world_slot_result_binding_diagnostics_invalid")
    if not bindings_value or result.receipt.engine_kind != "ncm_parallel_worlds":
        raise ValueError("ncm_observed_world_slot_result_engine_or_binding_invalid")
    try:
        bindings = tuple(
            NCMObservedWorldSlotInput.model_validate(value) for value in bindings_value
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("ncm_observed_world_slot_result_binding_diagnostics_invalid") from exc

    target_slot_ids = tuple(binding.target_slot_id for binding in bindings)
    first = bindings[0]
    if (
        len(set(target_slot_ids)) != len(target_slot_ids)
        or result.world_model_record_content_hash != first.world_model_record_content_hash
        or result.world_model_record_ref
        not in {first.world_model_record_id, first.world_model_record_content_hash}
        or result.diagnostics.get("world_model_record_id") != first.world_model_record_id
        or any(
            binding.world_model_record_id != first.world_model_record_id
            or binding.world_model_record_content_hash != first.world_model_record_content_hash
            for binding in bindings
        )
    ):
        raise ValueError("ncm_observed_world_slot_result_binding_mismatch")

    if expected_request is not None:
        try:
            selected_request = JointSimulationRequest.model_validate(
                expected_request.model_dump(mode="python")
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("ncm_observed_world_slot_result_request_binding_mismatch") from exc
        if (
            selected_request.world_model_record.world_model_record_id != first.world_model_record_id
            or selected_request.world_model_record.content_hash
            != result.world_model_record_content_hash
            or selected_request.world_model_record_ref
            not in {first.world_model_record_id, first.world_model_record_content_hash}
            or selected_request.observed_world_slot_inputs != bindings
        ):
            raise ValueError("ncm_observed_world_slot_result_request_binding_mismatch")

    selected: list[InputRef] = []
    for index, binding in enumerate(sorted(bindings, key=lambda item: item.target_slot_id)):
        prefix = f"{OBSERVED_WORLD_SLOT_ROLE_PREFIX}{index:04d}."
        selected.extend(
            input_ref_from_artifact_ref(ref, role=f"{prefix}{role}")
            for role, ref in (
                ("data_snapshot", binding.data_snapshot_ref),
                ("input_bindings", binding.input_bindings_ref),
                ("bound_state_snapshot", binding.bound_state_snapshot_ref),
            )
        )
    return selected


def _semantic_result_read_views(
    store: ArtifactReader, planned: ArtifactReader
) -> tuple[ArtifactReader, ...]:
    from polisyos.foundry.execute import resolve_core_json_profile_store

    # Unknown wrappers remain separate access views even if they expose the same bytes.
    current_view = resolve_core_json_profile_store(store)
    if current_view is not None and resolve_core_json_profile_store(planned) is current_view:
        return (store,)
    return store, planned


def verify_semantic_program_graph_result_sources(
    store: ArtifactStore,
    result: JointSimulationResult,
    *,
    expected_request: JointSimulationRequest | None = None,
) -> tuple[str, ...] | None:
    """Replay selected step chains and return their canonical input limitations."""
    return _replay_semantic_program_graph_result_sources(
        store, result, expected_request=expected_request, project_outcomes=_program_graph_outcomes
    )


def _replay_semantic_program_graph_result_sources(
    store: ArtifactStore,
    result: JointSimulationResult,
    *,
    expected_request: JointSimulationRequest | None,
    project_outcomes: Callable[[object, Sequence[str], EnginePlan], dict[str, float]],
) -> tuple[str, ...] | None:
    from polisyos.core.artifacts import artifact_ref_identity_key
    from polisyos.foundry.execute import (
        admit_semantic_horizon_step_chain,
        resolve_core_json_profile_store,
    )

    groups = _semantic_program_graph_replications(result)
    if not groups:
        return None
    selected_ref = FoundryInputBindingsRef.model_validate(
        result.diagnostics["semantic_program_graph_bindings_ref"]
    )
    if expected_request is None:
        raise ValueError("semantic_program_graph_expected_request_required")
    comparator = _read_program_graph_paired_comparator(result)
    paired = expected_request.program_graph_comparator_profile is not None
    if paired != (comparator is not None):
        raise ValueError("program_graph_paired_comparator_request_mismatch")
    selected = JointSimulationHorizonController()._select_engine(expected_request)
    plan = selected.plan
    if (
        selected.decision.decision != "selected"
        or selected.decision.engine_kind != "program_graph"
        or plan.program_semantic_input_bindings_ref != selected_ref
        or plan.program_graph_ref is None
        or plan.exec_plan_ref is None
    ):
        raise ValueError("semantic_program_graph_result_request_scope_mismatch")
    core_store = resolve_core_json_profile_store(store)
    if core_store is None:
        raise ValueError("semantic_program_graph_result_store_unavailable")
    steps = result.horizon.steps()
    projected: dict[str, dict[tuple[int, int], tuple[dict[str, float], dict[str, float]]]] = {}
    expected_actuation_ids = (
        {
            _physical_spec_digest(
                _physical_run_ref(expected_request, plan, selected.decision, subset)
            ): tuple(sorted(atom.intervention_id for atom in subset))
            for _indices, subset in _paired_program_graph_subsets(expected_request)
        }
        if paired
        else {}
    )
    baseline_physical = (
        _physical_spec_digest(_physical_run_ref(expected_request, plan, selected.decision, ()))
        if paired
        else None
    )
    baseline_samples = (
        {sample.replication_seed: sample for sample in comparator.samples}
        if comparator is not None
        else {}
    )
    if paired and (
        set(groups) - set(expected_actuation_ids)
        or (
            "physical_work_interruption" not in result.diagnostics
            and set(groups) != set(expected_actuation_ids)
        )
    ):
        raise ValueError("program_graph_paired_physical_denominator_mismatch")
    limitation_codes: set[str] = set()
    for physical_ref, replications in groups.items():
        by_sample = projected.setdefault(physical_ref, {})
        for replication in replications:
            chain = admit_semantic_horizon_step_chain(store, replication.step_result_refs)
            for index, admission in enumerate(chain):
                if admission.semantic_input_limitation_codes is None:
                    raise ValueError("semantic_program_graph_input_limitations_not_established")
                limitation_codes.update(admission.semantic_input_limitation_codes)
                basis = admission.basis
                step = None if basis is None else basis.semantic_horizon_step
                if (
                    basis is None
                    or basis.input_bindings_ref != selected_ref
                    or step is None
                    or step.steps != steps
                    or step.step_index != index
                    or step.replication_seed != replication.replication_seed
                ):
                    raise ValueError("semantic_program_graph_result_foundry_scope_mismatch")
                poststate_ref = admission.simulation_result.state_snapshot_ref
                if (
                    poststate_ref is None
                    or artifact_ref_identity_key(basis.program_graph_ref)
                    != artifact_ref_identity_key(plan.program_graph_ref)
                    or artifact_ref_identity_key(basis.exec_plan_ref)
                    != artifact_ref_identity_key(plan.exec_plan_ref)
                ):
                    raise ValueError("semantic_program_graph_result_foundry_scope_mismatch")
                state = load_state_snapshot(core_store, snapshot_ref=poststate_ref)
                outcomes = project_outcomes(state, expected_request.selected_outcomes, plan)
                if paired:
                    from polisyos.foundry.execute import resolve_program_graph_actuation

                    actuation_ref = basis.actuation_selection_ref
                    if actuation_ref is None:
                        raise ValueError("program_graph_paired_actuation_selection_missing")
                    actuation = resolve_program_graph_actuation(
                        core_store,
                        program_ref=plan.program_graph_ref,
                        exec_plan_ref=plan.exec_plan_ref,
                        actuation_selection_ref=actuation_ref,
                    )
                    if actuation.selected_intervention_ids != expected_actuation_ids[physical_ref]:
                        raise ValueError("program_graph_paired_actuation_selection_mismatch")
                    if physical_ref == baseline_physical:
                        sample = baseline_samples.get(replication.replication_seed)
                        if (
                            sample is None
                            or artifact_ref_identity_key(sample.actuation_selection_ref)
                            != artifact_ref_identity_key(actuation_ref)
                            or sample.step_result_refs != replication.step_result_refs
                            or sample.outcomes_by_step[index] != outcomes
                        ):
                            raise ValueError("program_graph_paired_baseline_projection_mismatch")
                by_sample[(step.effective_step, replication.replication_seed)] = (
                    outcomes,
                    {},
                )
    for by_sample in projected.values():
        for key, (outcomes, _effects) in tuple(by_sample.items()):
            baseline = (
                projected[baseline_physical][key][0] if baseline_physical is not None else None
            )
            by_sample[key] = (
                outcomes,
                {
                    outcome: _effect_for_outcome(
                        expected_request,
                        outcome,
                        value,
                        simulated_baseline=None if baseline is None else baseline[outcome],
                    )
                    for outcome, value in outcomes.items()
                },
            )
    for trajectory in result.trajectories:
        physical_ref = _physical_spec_digest(trajectory.diagnostics.get("physical_run_ref"))
        if tuple(point.step for point in trajectory.points) != steps:
            raise ValueError("semantic_program_graph_result_projection_steps_mismatch")
        replications = groups[physical_ref]
        for index, point in enumerate(trajectory.points):
            sampling = point.replication_sampling
            states = point.engine_state.get("replication_engine_states")
            if (
                sampling is None
                or tuple(sample.seed for sample in sampling.samples)
                != tuple(replication.replication_seed for replication in replications)
                or not isinstance(states, list)
                or len(states) != len(replications)
            ):
                raise ValueError("semantic_program_graph_result_projection_mismatch")
            for replica_index, (replication, sample, state) in enumerate(
                zip(replications, sampling.samples, states, strict=True)
            ):
                expected_ref = replication.step_result_refs[index].model_dump(mode="json")
                if (
                    sample.engine_state.get("simulation_result_ref") != expected_ref
                    or not isinstance(state, Mapping)
                    or state.get("simulation_result_ref") != expected_ref
                    or (
                        replica_index == 0
                        and point.engine_state.get("simulation_result_ref") != expected_ref
                    )
                ):
                    raise ValueError("semantic_program_graph_result_projection_locator_mismatch")
                if projected[physical_ref][(point.step, sample.seed)] != (
                    sample.outcomes,
                    sample.effects,
                ):
                    raise ValueError("semantic_program_graph_result_projection_mismatch")
            for field, values in (("outcomes", point.outcomes), ("effects", point.effect)):
                source_index = 0 if field == "outcomes" else 1
                expected_values = {
                    outcome: _finite_mean(
                        [
                            projected[physical_ref][(point.step, sample.seed)][source_index][
                                outcome
                            ]
                            for sample in sampling.samples
                        ],
                        exact=True,
                    )
                    for outcome in expected_request.selected_outcomes
                }
                if values != expected_values:
                    raise ValueError("semantic_program_graph_result_aggregate_mismatch")

    return tuple(sorted(limitation_codes))


def _program_graph_outcomes(
    state: object,
    selected_outcomes: Sequence[str],
    plan: EnginePlan,
    aggregation_basis: dict[str, Any] | None = None,
) -> dict[str, float]:
    outcomes: dict[str, float] = {}
    for outcome in selected_outcomes:
        path = plan.variable_map.get(outcome, outcome)
        try:
            value = _state_path_value(state, path)
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise JointSimulationControllerError(
                "program_graph_outcome_missing",
                path,
            ) from exc
        profile = plan.outcome_aggregations.get(outcome)
        unit_binding: dict[str, str] = {"unit_binding_status": "not_established"}
        slots = getattr(plan.slot_registry, "slots", None)
        if profile is not None and isinstance(slots, Mapping):
            matching = [
                slot for slot in slots.values() if getattr(slot, "state_path", None) == path
            ]
            if len(matching) == 1:
                slot = matching[0]
                actual_unit = getattr(getattr(slot, "unit", None), "unit_id", None)
                if isinstance(actual_unit, str) and actual_unit:
                    if actual_unit != profile.unit:
                        raise JointSimulationControllerError(
                            "program_graph_outcome_aggregation_unit_mismatch",
                            outcome,
                            context={"outcome": outcome},
                        )
                    unit_binding = {
                        "unit_binding_status": "matched_producer_slot",
                        "unit_slot_id": str(slot.slot_id),
                    }
        outcomes[outcome] = _selected_outcome_value(
            value,
            outcome=outcome,
            engine_kind="program_graph",
            aggregation=profile,
            aggregation_basis=aggregation_basis,
        )
        if aggregation_basis is not None and outcome in aggregation_basis:
            aggregation_basis[outcome].update(unit_binding)
    return outcomes


def _state_path_value(state: object, path: str) -> object:
    value = state
    for part in path.split("."):
        if isinstance(value, Mapping):
            value = value[part]
        elif isinstance(value, list | tuple | np.ndarray) or (
            isinstance(getattr(value, "shape", None), tuple) and hasattr(value, "__getitem__")
        ):
            index = int(part)
            shape = getattr(value, "shape", None)
            if isinstance(shape, tuple) and (not shape or index < -shape[0] or index >= shape[0]):
                raise IndexError(index)
            value = value[index]
        else:
            value = getattr(value, part)
    return value


def _engine_variable(variable: str, plan: EnginePlan) -> str:
    return plan.variable_map.get(variable, variable)


def _ncm_outcomes(
    output: object,
    selected_outcomes: Sequence[str],
    plan: EnginePlan,
) -> dict[str, float]:
    if not isinstance(output, Mapping):
        raise JointSimulationControllerError("ncm_result_malformed")
    payload = output.get("counterfactual_result")
    if not isinstance(payload, Mapping):
        raise JointSimulationControllerError("ncm_world_summaries_missing")
    summaries = payload.get("world_summaries")
    if (
        not isinstance(summaries, Sequence)
        or isinstance(summaries, str | bytes | bytearray)
        or not summaries
        or not isinstance(summaries[0], Mapping)
    ):
        raise JointSimulationControllerError("ncm_world_summaries_missing")
    summary = summaries[0]
    outcomes: dict[str, float] = {}
    for outcome in selected_outcomes:
        engine_outcome = _engine_variable(outcome, plan)
        stats = summary.get(engine_outcome)
        if not isinstance(stats, Mapping) or "mean" not in stats:
            raise JointSimulationControllerError(
                "ncm_outcome_missing", engine_outcome, context={"outcome": engine_outcome}
            )
        outcomes[outcome] = _selected_outcome_value(
            stats["mean"],
            outcome=engine_outcome,
            engine_kind="ncm_parallel_worlds",
        )
    return outcomes


def _system_dynamics_state_for_subset(
    plan: EnginePlan,
    atoms: Sequence[InterventionAtomBinding],
) -> dict[str, Any]:
    writes = [
        write
        for atom in atoms
        for key, value in plan.system_dynamics_state_overrides_by_atom.get(
            atom.intervention_id, {}
        ).items()
        for write in _nested_mapping_writes(value, (str(key),), atom.intervention_id)
    ]
    direct_writes = _causal_assignment_write_items(
        atoms,
        plan,
        engine_kind=plan.engine_kind,
        dotted_paths=True,
    )
    combined = [(path, value, source, True) for path, value, source in writes]
    combined.extend((path, value, source, False) for path, value, source in direct_writes)
    resolved = _resolved_state_writes(
        plan.system_dynamics_state, combined, error_prefix="system_dynamics"
    )
    state = deepcopy(plan.system_dynamics_state)
    for path, value in resolved.items():
        try:
            _write_resolved_state_path(state, path, value)
        except JointSimulationControllerError:
            raise
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise JointSimulationControllerError(
                "system_dynamics_intervention_binding_missing",
                ".".join(map(str, path)),
            ) from exc
    return state


def _scheduled_atoms_by_transition(
    atoms: Sequence[InterventionAtomBinding], steps: tuple[int, ...]
) -> tuple[tuple[InterventionAtomBinding, ...], ...]:
    """Resolve selected atom schedules against every requested state transition."""
    if len(steps) < 2:
        return ()
    return _scheduled_atoms_by_step(atoms, steps[:-1])


def _scheduled_atoms_by_step(
    atoms: Sequence[InterventionAtomBinding], steps: tuple[int, ...]
) -> tuple[tuple[InterventionAtomBinding, ...], ...]:
    """Resolve selected atom schedules against each requested execution step."""
    from polisyos.ir.governance import ScheduleSpec, schedule_range

    parsed: list[tuple[InterventionAtomBinding, int, int]] = []
    for atom in atoms:
        try:
            schedule = ScheduleSpec.model_validate(atom.direct_effect_bundle.schedule)
        except (TypeError, ValueError) as exc:
            raise JointSimulationControllerError(
                "intervention_schedule_unestablished", atom.intervention_id
            ) from exc
        start, end = schedule_range(schedule)
        parsed.append((atom, start, end))
    return tuple(
        tuple(atom for atom, start, end in parsed if start <= step <= end) for step in steps
    )


def _system_dynamics_outcomes(
    result: Mapping[str, Any],
    stock_values: object,
    selected_outcomes: Sequence[str],
    plan: EnginePlan,
    *,
    horizon_length: int,
) -> dict[str, float]:
    prefix = _outcome_error_prefix(plan.engine_kind)
    try:
        stocks = np.asarray(stock_values)
    except (TypeError, ValueError, OverflowError) as exc:
        raise JointSimulationControllerError(
            f"{prefix}_outcome_non_numeric",
            "trajectory",
        ) from exc
    if stocks.dtype.kind not in "iuf":
        raise JointSimulationControllerError(
            f"{prefix}_outcome_non_numeric",
            "trajectory",
        )
    if stocks.ndim != 1:
        raise JointSimulationControllerError(
            f"{prefix}_outcome_non_numeric",
            "trajectory",
        )
    outcomes: dict[str, float] = {}
    for outcome in selected_outcomes:
        target = _engine_variable(outcome, plan)
        if target == "mass_balance":
            value = result.get("mass_balance", _MISSING_OUTCOME)
            _selected_outcome_value(
                value,
                outcome=outcome,
                engine_kind=plan.engine_kind,
            )
            raise JointSimulationControllerError(
                f"{prefix}_temporal_outcome_series_missing",
                outcome,
            )
        index = _stock_index(target)
        if index is None:
            value = result.get(target, _MISSING_OUTCOME)
            _selected_outcome_value(
                value,
                outcome=outcome,
                engine_kind=plan.engine_kind,
            )
            raise JointSimulationControllerError(
                f"{prefix}_temporal_outcome_series_missing",
                outcome,
            )
        if index < 0 or index >= stocks.shape[0]:
            raise JointSimulationControllerError(
                f"{prefix}_outcome_missing",
                outcome,
            )
        outcomes[outcome] = _selected_outcome_value(
            stocks[index],
            outcome=outcome,
            engine_kind=plan.engine_kind,
        )
    return outcomes


def _stock_index(target: str) -> int | None:
    if target.isdigit():
        return int(target)
    for prefix in ("stock:", "stock.", "stocks.", "initial_stocks.", "final_stocks."):
        if target.startswith(prefix):
            suffix = target.removeprefix(prefix)
            return int(suffix) if suffix.isdigit() else None
    return None


def _merge_mapping(target: dict[str, Any], source: Mapping[str, Any]) -> None:
    for key, value in source.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _merge_mapping(target[key], value)
        else:
            target[str(key)] = deepcopy(value)


def _assign_path_value(state: dict[str, Any], path: str, value: float) -> None:
    parts = path.split(".")
    current: Any = state
    for part in parts[:-1]:
        if isinstance(current, Mapping):
            if part not in current:
                raise JointSimulationControllerError(
                    "system_dynamics_intervention_binding_missing",
                    path,
                )
            current = current[part]
        elif isinstance(current, list | np.ndarray):
            current = current[int(part)]
        else:
            current = getattr(current, part)
    last = parts[-1]
    if isinstance(current, dict):
        current[last] = value
    elif isinstance(current, list | np.ndarray):
        current[int(last)] = value
    else:
        setattr(current, last, value)


def _marginal_effects(
    trajectories: Sequence[SimulationTrajectory],
) -> dict[str, dict[int, dict[str, float]]]:
    out: dict[str, dict[int, dict[str, float]]] = {}
    for trajectory in trajectories:
        if trajectory.run_level != "individual":
            continue
        atom_id = trajectory.atom_ids[0]
        out[atom_id] = {point.step: dict(point.effect) for point in trajectory.points}
    return out


def _baseline_value(request: JointSimulationRequest, outcome: str) -> float:
    """Resolve an explicit finite comparator value for one selected outcome."""

    if outcome not in request.baseline_state:
        raise JointSimulationControllerError(
            "baseline_state_missing_for_outcome",
            outcome,
        )
    value = float(request.baseline_state[outcome])
    if not np.isfinite(value):
        raise JointSimulationControllerError(
            "baseline_state_nonfinite_for_outcome",
            outcome,
        )
    return value


def _effect_for_outcome(
    request: JointSimulationRequest,
    outcome: str,
    value: float,
    *,
    simulated_baseline: float | None = None,
) -> float:
    """Compute an effect only against the request's explicit comparator."""
    if request.program_graph_comparator_profile is not None:
        if simulated_baseline is None or not math.isfinite(simulated_baseline):
            raise JointSimulationControllerError("program_graph_paired_baseline_missing", outcome)
        return float(value) - float(simulated_baseline)
    if simulated_baseline is not None:
        raise JointSimulationControllerError("program_graph_paired_baseline_unrequested", outcome)
    return float(value) - _baseline_value(request, outcome)


_DERIVED_INTERACTION_SAMPLE_KEY = "derived_effect"


def _scope_samples_by_seed(
    point: TrajectoryPoint,
) -> dict[int, ReplicationSample] | None:
    summary = point.replication_sampling
    if summary is None:
        return None
    return {sample.seed: sample for sample in summary.samples}


def _paired_replication_summary(
    *,
    sample_maps: Mapping[str, Mapping[int, ReplicationSample] | None],
    expected_seeds: Sequence[int],
    outcome: str,
    base_scope: str,
    value_for_seed: Callable[[Mapping[str, ReplicationSample]], float],
) -> ReplicationSamplingSummary | None:
    """Summarize a derived effect only when every selected scope shares all seeds."""

    seeds = tuple(expected_seeds)
    if not seeds or base_scope not in sample_maps:
        return None
    if any(samples is None or set(samples) != set(seeds) for samples in sample_maps.values()):
        return None
    typed_maps = {scope: samples for scope, samples in sample_maps.items() if samples is not None}
    derived_samples: list[ReplicationSample] = []
    for seed in seeds:
        source_samples = {scope: samples[seed] for scope, samples in typed_maps.items()}
        if any(outcome not in sample.outcomes for sample in source_samples.values()):
            return None
        value = float(value_for_seed(source_samples))
        if not math.isfinite(value):
            return None
        base_sample = source_samples[base_scope]
        derived_samples.append(
            ReplicationSample(
                seed=seed,
                engine_state={
                    "source_scope_engine_states": {
                        scope: sample.engine_state for scope, sample in source_samples.items()
                    }
                },
                outcomes={outcome: float(base_sample.outcomes[outcome])},
                effects={_DERIVED_INTERACTION_SAMPLE_KEY: value},
            )
        )
    values = [sample.effects[_DERIVED_INTERACTION_SAMPLE_KEY] for sample in derived_samples]
    outcome_values = [sample.outcomes[outcome] for sample in derived_samples]
    standard_error = _sample_standard_error(values)
    outcome_standard_error = _sample_standard_error(outcome_values)
    return ReplicationSamplingSummary(
        status="standard_error_not_estimated" if len(seeds) == 1 else "estimated",
        replicate_count=len(seeds),
        seeds=seeds,
        samples=tuple(derived_samples),
        outcomes_standard_error={outcome: outcome_standard_error},
        effects_standard_error={_DERIVED_INTERACTION_SAMPLE_KEY: standard_error},
    )


def _interaction_terms(
    request: JointSimulationRequest,
    coverage: _InteractionCoverage,
    *,
    replication_seeds: Sequence[int] | None = None,
    sampling_issues: list[str] | None = None,
) -> list[InteractionTerm]:
    """Build pairwise means and recomputable shared-seed effect samples."""

    return _interaction_terms_from_fields(
        atom_ids=tuple(atom.intervention_id for atom in request.intervention_atoms),
        selected_outcomes=request.selected_outcomes,
        coverage=coverage,
        replication_seeds=replication_seeds,
        sampling_issues=sampling_issues,
    )


def _interaction_terms_from_fields(
    *,
    atom_ids: Sequence[str],
    selected_outcomes: Sequence[str],
    coverage: _InteractionCoverage,
    replication_seeds: Sequence[int] | None,
    sampling_issues: list[str] | None = None,
) -> list[InteractionTerm]:
    normalized_atoms = tuple(atom_ids)
    scope_index = coverage.by_scope
    terms: list[InteractionTerm] = []
    for pair in itertools.combinations(normalized_atoms, 2):
        trajectory = scope_index.get(("pairwise", tuple(pair)))
        left = scope_index.get(("individual", (pair[0],)))
        right = scope_index.get(("individual", (pair[1],)))
        if trajectory is None or left is None or right is None:
            continue
        left_by_step = {point.step: point for point in left.points}
        right_by_step = {point.step: point for point in right.points}
        pair_by_step = {point.step: point for point in trajectory.points}
        for outcome in selected_outcomes:
            by_step: dict[int, float] = {}
            sampling_by_step: dict[int, ReplicationSamplingSummary] = {}
            for step in coverage.expected_steps:
                if (
                    step not in pair_by_step
                    or step not in left_by_step
                    or step not in right_by_step
                ):
                    continue
                by_step[step] = float(
                    pair_by_step[step].effect[outcome]
                    - left_by_step[step].effect[outcome]
                    - right_by_step[step].effect[outcome]
                )
                if replication_seeds is not None:
                    sample_maps = {
                        "pairwise": _scope_samples_by_seed(pair_by_step[step]),
                        "individual_left": _scope_samples_by_seed(left_by_step[step]),
                        "individual_right": _scope_samples_by_seed(right_by_step[step]),
                    }
                    summary = _paired_replication_summary(
                        sample_maps=sample_maps,
                        expected_seeds=replication_seeds,
                        outcome=outcome,
                        base_scope="pairwise",
                        value_for_seed=lambda samples, selected_outcome=outcome: (
                            samples["pairwise"].effects[selected_outcome]
                            - samples["individual_left"].effects[selected_outcome]
                            - samples["individual_right"].effects[selected_outcome]
                        ),
                    )
                    if summary is not None:
                        sampling_by_step[step] = summary
                    elif sampling_issues is not None:
                        sampling_issues.append(
                            f"pairwise_sampling_not_established:{outcome}:{step}:" + ",".join(pair)
                        )
            if by_step:
                terms.append(
                    InteractionTerm(
                        atom_ids=pair,
                        outcome=outcome,
                        by_step=by_step,
                        replication_sampling_by_step=sampling_by_step,
                    )
                )
    return terms


def _higher_order_residuals_from_fields(
    *,
    atom_ids: Sequence[str],
    selected_outcomes: Sequence[str],
    coverage: _InteractionCoverage,
) -> dict[str, dict[int, float]]:
    """Compute aggregate order-three-plus residual means from selected scopes."""

    normalized_atoms = tuple(atom_ids)
    if len(normalized_atoms) < 3 or coverage.issues:
        return {}
    individual = {
        atom_id: coverage.by_scope.get(("individual", (atom_id,))) for atom_id in normalized_atoms
    }
    pairs = tuple(itertools.combinations(normalized_atoms, 2))
    pairwise = {pair: coverage.by_scope.get(("pairwise", pair)) for pair in pairs}
    joint = coverage.by_scope.get(("joint", normalized_atoms))
    if joint is None or any(item is None for item in (*individual.values(), *pairwise.values())):
        return {}
    joint_points = {point.step: point for point in joint.points}
    individual_points = {
        atom_id: {point.step: point for point in trajectory.points}
        for atom_id, trajectory in individual.items()
        if trajectory is not None
    }
    pairwise_points = {
        pair: {point.step: point for point in trajectory.points}
        for pair, trajectory in pairwise.items()
        if trajectory is not None
    }
    residuals: dict[str, dict[int, float]] = {}
    for outcome in selected_outcomes:
        by_step: dict[int, float] = {}
        for step in coverage.expected_steps:
            individual_sum = sum(
                individual_points[atom_id][step].effect[outcome] for atom_id in normalized_atoms
            )
            pair_interaction_sum = sum(
                pairwise_points[pair][step].effect[outcome]
                - sum(individual_points[atom_id][step].effect[outcome] for atom_id in pair)
                for pair in pairs
            )
            by_step[step] = float(
                joint_points[step].effect[outcome] - individual_sum - pair_interaction_sum
            )
        residuals[outcome] = by_step
    return residuals


def _higher_order_residual_sampling(
    request: JointSimulationRequest,
    coverage: _InteractionCoverage,
    *,
    replication_seeds: Sequence[int],
) -> tuple[dict[str, dict[int, ReplicationSamplingSummary]], tuple[str, ...]]:
    """Pair every selected higher-order residual by actual common replicate seed."""

    return _higher_order_residual_sampling_from_fields(
        atom_ids=tuple(atom.intervention_id for atom in request.intervention_atoms),
        selected_outcomes=request.selected_outcomes,
        coverage=coverage,
        replication_seeds=replication_seeds,
    )


def _higher_order_residual_sampling_from_fields(
    *,
    atom_ids: Sequence[str],
    selected_outcomes: Sequence[str],
    coverage: _InteractionCoverage,
    replication_seeds: Sequence[int],
) -> tuple[dict[str, dict[int, ReplicationSamplingSummary]], tuple[str, ...]]:
    """Recompute aggregate order-three-plus replicate vectors from common seeds."""

    normalized_atoms = tuple(atom_ids)
    if len(normalized_atoms) < 3:
        return {}, ()
    if coverage.issues:
        return {}, ("interaction_evidence_incomplete",)
    individual = {
        atom_id: coverage.by_scope.get(("individual", (atom_id,))) for atom_id in normalized_atoms
    }
    pairs = tuple(itertools.combinations(normalized_atoms, 2))
    pairwise = {pair: coverage.by_scope.get(("pairwise", pair)) for pair in pairs}
    joint = coverage.by_scope.get(("joint", normalized_atoms))
    if joint is None or any(item is None for item in (*individual.values(), *pairwise.values())):
        return {}, ("interaction_evidence_incomplete",)
    joint_points = {point.step: point for point in joint.points}
    individual_points = {
        atom_id: {point.step: point for point in trajectory.points}
        for atom_id, trajectory in individual.items()
        if trajectory is not None
    }
    pairwise_points = {
        pair: {point.step: point for point in trajectory.points}
        for pair, trajectory in pairwise.items()
        if trajectory is not None
    }
    output: dict[str, dict[int, ReplicationSamplingSummary]] = {}
    issues: list[str] = []
    for outcome in selected_outcomes:
        by_step: dict[int, ReplicationSamplingSummary] = {}
        for step in coverage.expected_steps:
            scopes: dict[str, dict[int, ReplicationSample] | None] = {
                "joint": _scope_samples_by_seed(joint_points[step])
            }
            for atom_id in normalized_atoms:
                scopes[f"individual:{atom_id}"] = _scope_samples_by_seed(
                    individual_points[atom_id][step]
                )
            for pair in pairs:
                scopes[f"pairwise:{pair[0]},{pair[1]}"] = _scope_samples_by_seed(
                    pairwise_points[pair][step]
                )

            def residual_for_seed(
                samples: Mapping[str, ReplicationSample],
                selected_outcome: str = outcome,
            ) -> float:
                individual_sum = sum(
                    samples[f"individual:{atom_id}"].effects[selected_outcome]
                    for atom_id in normalized_atoms
                )
                pair_interaction_sum = sum(
                    samples[f"pairwise:{pair[0]},{pair[1]}"].effects[selected_outcome]
                    - samples[f"individual:{pair[0]}"].effects[selected_outcome]
                    - samples[f"individual:{pair[1]}"].effects[selected_outcome]
                    for pair in pairs
                )
                return float(
                    samples["joint"].effects[selected_outcome]
                    - individual_sum
                    - pair_interaction_sum
                )

            summary = _paired_replication_summary(
                sample_maps=scopes,
                expected_seeds=replication_seeds,
                outcome=outcome,
                base_scope="joint",
                value_for_seed=residual_for_seed,
            )
            if summary is None:
                issues.append(f"higher_order_sampling_not_established:{outcome}:{step}")
            else:
                by_step[step] = summary
        if by_step:
            output[outcome] = by_step
    return output, tuple(sorted(set(issues)))


def _interaction_sampling_status(
    interaction_terms: (
        Mapping[tuple[tuple[str, ...], str], Mapping[int, ReplicationSamplingSummary]]
        | Sequence[InteractionTerm]
    ),
    residual_sampling: Mapping[str, Mapping[int, ReplicationSamplingSummary]],
    sampling_issues: Sequence[str],
    *,
    no_interactions_applicable: bool = False,
) -> Literal["estimated", "standard_error_not_estimated", "not_established"]:
    summaries: list[ReplicationSamplingSummary] = []
    if isinstance(interaction_terms, Mapping):
        summaries.extend(
            summary for by_step in interaction_terms.values() for summary in by_step.values()
        )
    else:
        summaries.extend(
            summary
            for term in interaction_terms
            for summary in term.replication_sampling_by_step.values()
        )
    summaries.extend(
        summary for by_step in residual_sampling.values() for summary in by_step.values()
    )
    if sampling_issues:
        return "not_established"
    if not summaries:
        return "estimated" if no_interactions_applicable else "not_established"
    if any(
        summary.status == "standard_error_not_estimated"
        or any(value is None for value in summary.effects_standard_error.values())
        for summary in summaries
    ):
        return "standard_error_not_estimated"
    return "estimated"


def _sampling_variation_observed(
    interaction_terms: Sequence[InteractionTerm],
    residual_sampling: Mapping[str, Mapping[int, ReplicationSamplingSummary]],
) -> bool:
    summaries = [
        summary
        for term in interaction_terms
        for summary in term.replication_sampling_by_step.values()
    ] + [summary for by_step in residual_sampling.values() for summary in by_step.values()]
    return any(
        value is not None and float(value) > 0.0
        for summary in summaries
        for value in summary.effects_standard_error.values()
    )


def _recompute_result_interaction_sampling(
    result: JointSimulationResult,
) -> tuple[
    tuple[InteractionTerm, ...],
    dict[str, dict[int, float]],
    dict[str, dict[int, ReplicationSamplingSummary]],
    tuple[str, ...],
    tuple[str, ...],
]:
    """Recompute pair and residual draws from the persisted trajectory objects."""

    coverage = _interaction_coverage_for_fields(
        atom_ids=result.atom_ids,
        selected_outcomes=result.selected_outcomes,
        expected_steps=result.horizon.steps(),
        trajectories=result.trajectories,
    )
    seeds = tuple(int(seed) for seed in result.diagnostics.get("replication_seeds", ()))
    sampling_issues: list[str] = []
    expected_terms = tuple(
        _interaction_terms_from_fields(
            atom_ids=result.atom_ids,
            selected_outcomes=result.selected_outcomes,
            coverage=coverage,
            replication_seeds=seeds,
            sampling_issues=sampling_issues,
        )
    )
    expected_residuals = _higher_order_residuals_from_fields(
        atom_ids=result.atom_ids,
        selected_outcomes=result.selected_outcomes,
        coverage=coverage,
    )
    expected_residual_sampling: dict[str, dict[int, ReplicationSamplingSummary]] = {}
    if len(result.atom_ids) >= 3 and not coverage.issues:
        # Reconstructing the request is unnecessary: this generic helper consumes only the
        # declared atom/outcome/scope set and the common seed denominator.
        expected_residual_sampling, residual_issues = _higher_order_residual_sampling_from_fields(
            atom_ids=result.atom_ids,
            selected_outcomes=result.selected_outcomes,
            coverage=coverage,
            replication_seeds=seeds,
        )
        sampling_issues.extend(residual_issues)
    if coverage.issues:
        sampling_issues.append("interaction_evidence_incomplete")
    return (
        expected_terms,
        expected_residuals,
        expected_residual_sampling,
        tuple(sorted(set(sampling_issues))),
        coverage.issues,
    )


def _qualified_numeric_decision(
    result: JointSimulationResult,
) -> Literal["additive", "non_additive", "unsupported"] | None:
    """Recompute a v5 bounded arithmetic decision from its selected profile."""
    if result.schema_version != JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION:
        return None
    tolerance = result.diagnostics.get("interaction_numerical_tolerance")
    if tolerance == {"status": "not_established"}:
        return None
    if not isinstance(tolerance, dict) or set(tolerance) != {"status", "contract"}:
        raise ValueError("interaction_numeric_tolerance_projection_invalid")
    comparator = result.diagnostics.get("ncm_conditional_comparator")
    if tolerance["status"] != "qualified" or not isinstance(comparator, dict):
        raise ValueError("interaction_numeric_tolerance_binding_invalid")
    try:
        expected = _ncm_numeric_contract_from_binding(comparator["request"])
        if tolerance["contract"] != expected:
            raise ValueError("interaction_numeric_tolerance_contract_mismatch")
        decision = _evaluate_ncm_numeric_contract(
            expected,
            result.trajectories,
            comparator["result"]["samples"],
            result.interaction_terms,
            result.higher_order_residuals,
        )
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("interaction_numeric_tolerance_recomputation_failed") from exc
    if decision is None:
        raise ValueError("interaction_numeric_tolerance_samples_mismatch")
    return decision


def _numeric_interaction_classification(
    *,
    interaction_terms: Sequence[InteractionTerm],
    higher_order_residuals: Mapping[str, Mapping[int, float]],
    higher_order_residual_sampling: Mapping[str, Mapping[int, ReplicationSamplingSummary]],
    sampling_status: Literal["estimated", "standard_error_not_estimated", "not_established"],
    sampling_issues: Sequence[str],
    interaction_evidence_issues: Sequence[str],
    aggregate_order_three_plus: bool,
    interaction_required: bool = True,
    require_qualified_tolerance: bool = False,
    qualified_decision: Literal["additive", "non_additive", "unsupported"] | None = None,
) -> Literal["none", "additive", "non_additive", "unsupported"]:
    """Classify only a finite selected-model estimate with complete paired uncertainty."""

    if not interaction_required and sampling_status == "estimated" and not sampling_issues:
        return "none"
    if (
        sampling_status != "estimated"
        or sampling_issues
        or _sampling_variation_observed(interaction_terms, higher_order_residual_sampling)
    ):
        return "unsupported"
    if require_qualified_tolerance:
        return qualified_decision if qualified_decision is not None else "unsupported"
    any_nonzero = any(
        abs(value) > 1e-12 for term in interaction_terms for value in term.by_step.values()
    ) or any(
        abs(value) > 1e-12
        for by_step in higher_order_residuals.values()
        for value in by_step.values()
    )
    if any_nonzero:
        return "non_additive"
    if interaction_evidence_issues or aggregate_order_three_plus:
        return "unsupported"
    return "additive"


def _feedback_classification(
    *,
    request: JointSimulationRequest,
    interaction_terms: Sequence[InteractionTerm],
    higher_order_residuals: Mapping[str, Mapping[int, float]],
    checked_interaction_orders: Sequence[int],
    unsupported: bool,
    coupling_support: _CouplingSupportDecision,
    decision_blockers: Sequence[str] = (),
    interaction_evidence_issues: Sequence[str] = (),
    aggregate_order_three_plus: bool = False,
    higher_order_residual_sampling: Mapping[str, Mapping[int, ReplicationSamplingSummary]] = {},
    interaction_sampling_status: Literal[
        "estimated", "standard_error_not_estimated", "not_established"
    ] = "not_established",
    interaction_sampling_issues: Sequence[str] = (),
    qualified_numeric_decision: Literal["additive", "non_additive", "unsupported"] | None = None,
) -> FeedbackClassification:
    classification = coupling_support.classification
    coupling_verdict = None
    coupling_ref = None
    feedback = False
    shared = False
    limitations: list[str] = []
    if classification is not None:
        coupling_verdict = classification.composition_disposition
        coupling_ref = classification.classification_ref
        feedback = classification.feedback_intensity in {"weak", "medium", "high"}
        shared = "shared_resource" in coupling_support.coupling_classes
        if feedback:
            limitations.append("requires_system_dynamics")
        if shared:
            limitations.append("requires_capacity_aggregation")
        if coupling_support.general_equilibrium:
            limitations.append("general_equilibrium_limitation")
        limitations.extend(coupling_support.blockers)
    sampling_issues = tuple(
        sorted(set(interaction_sampling_issues) | set(interaction_evidence_issues))
    )
    basis: Literal["finite_checked_model_point_estimate_only", "not_established"] = (
        "finite_checked_model_point_estimate_only"
        if interaction_sampling_status == "estimated" and not sampling_issues
        else "not_established"
    )
    if unsupported:
        refusal_limitations = tuple(
            dict.fromkeys(
                (
                    *limitations,
                    *(str(blocker) for blocker in decision_blockers),
                )
            )
        )
        return FeedbackClassification(
            numeric_interaction="unsupported",
            numeric_interaction_basis="not_established",
            interaction_sampling_status=interaction_sampling_status,
            higher_order_residuals={
                str(outcome): {int(step): float(value) for step, value in by_step.items()}
                for outcome, by_step in higher_order_residuals.items()
            },
            checked_interaction_orders=tuple(int(order) for order in checked_interaction_orders),
            coupling_classes=coupling_support.coupling_classes,
            coupling_regime=classification.coupling_regime if classification is not None else None,
            coupling_gate_verdict=coupling_verdict,
            coupling_classification_ref=coupling_ref,
            engine_supported=coupling_support.engine_supported,
            support_status=coupling_support.support_status,
            support_blockers=coupling_support.blockers,
            feedback=feedback,
            shared_resource=shared,
            general_equilibrium=coupling_support.general_equilibrium,
            limitations=("eligible_joint_engine_missing", *refusal_limitations),
        )
    numeric_interaction = _numeric_interaction_classification(
        interaction_terms=interaction_terms,
        higher_order_residuals=higher_order_residuals,
        higher_order_residual_sampling=higher_order_residual_sampling,
        sampling_status=interaction_sampling_status,
        sampling_issues=sampling_issues,
        interaction_evidence_issues=interaction_evidence_issues,
        aggregate_order_three_plus=aggregate_order_three_plus,
        interaction_required=len(request.intervention_atoms) >= 2,
        require_qualified_tolerance=True,
        qualified_decision=qualified_numeric_decision,
    )
    evidence_limitations: list[str] = []
    if interaction_evidence_issues:
        evidence_limitations.append("interaction_evidence_incomplete")
    if interaction_sampling_issues or interaction_sampling_status != "estimated":
        evidence_limitations.append("interaction_sampling_not_established")
    if _sampling_variation_observed(interaction_terms, higher_order_residual_sampling):
        evidence_limitations.append("interaction_sampling_variation_observed")
    if aggregate_order_three_plus:
        evidence_limitations.append("aggregate_order_3_plus_not_identified")
    return FeedbackClassification(
        numeric_interaction=numeric_interaction,
        numeric_interaction_basis=basis,
        interaction_sampling_status=interaction_sampling_status,
        higher_order_residuals={
            str(outcome): {int(step): float(value) for step, value in by_step.items()}
            for outcome, by_step in higher_order_residuals.items()
        },
        checked_interaction_orders=tuple(int(order) for order in checked_interaction_orders),
        coupling_classes=coupling_support.coupling_classes,
        coupling_regime=classification.coupling_regime if classification is not None else None,
        coupling_gate_verdict=coupling_verdict,
        coupling_classification_ref=coupling_ref,
        engine_supported=coupling_support.engine_supported,
        support_status=coupling_support.support_status,
        support_blockers=coupling_support.blockers,
        feedback=feedback,
        shared_resource=shared,
        general_equilibrium=coupling_support.general_equilibrium,
        limitations=tuple(dict.fromkeys((*limitations, *evidence_limitations))),
    )


def _contract_testing_fabricated_interactions(
    interaction_terms: Sequence[InteractionTerm],
) -> tuple[InteractionTerm, ...]:
    if not interaction_terms:
        return tuple(interaction_terms)
    first = interaction_terms[0]
    by_step = dict(first.by_step)
    if by_step:
        step = sorted(by_step)[0]
        by_step[step] = float(by_step[step]) + 1.0
    fabricated = first.model_copy(update={"by_step": by_step})
    return (fabricated, *tuple(interaction_terms[1:]))


def _contract_testing_shrunk_credal_state(state: Mapping[str, Any]) -> dict[str, Any]:
    if not state:
        return {"__contract_testing_k_sim_shrink__": {"low": 0.45, "high": 0.55}}
    shrunk = _json_ready(state)
    if isinstance(shrunk, dict):
        for key, value in list(shrunk.items()):
            if isinstance(value, Mapping) and {"low", "high"}.issubset(value):
                low = float(value["low"])
                high = float(value["high"])
                center = (low + high) / 2.0
                width = max((high - low) / 4.0, 0.0)
                shrunk[key] = {
                    **dict(value),
                    "low": center - width,
                    "high": center + width,
                    "source": "K_sim_contract_mutation",
                }
                return shrunk
        first_key = next(iter(shrunk))
        shrunk[first_key] = {"source": "K_sim_contract_mutation", "narrowed": True}
    return shrunk if isinstance(shrunk, dict) else {"value": shrunk}


def _csv_set(value: object) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        raw = value.split(",")
    elif isinstance(value, Sequence):
        raw = [str(item) for item in value]
    else:
        raw = [str(value)]
    return {item.strip().casefold() for item in raw if item.strip()}


def _json_ready(value: object) -> Any:  # noqa: ANN401
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_json_ready(item) for item in value]
    return value


__all__ = [
    "JOINT_SIMULATION_HORIZON_NUMERIC_TOLERANCE_SCHEMA_VERSION",
    "JOINT_SIMULATION_HORIZON_PAIRED_INTERACTION_UNCERTAINTY_SCHEMA_VERSION",
    "JOINT_SIMULATION_HORIZON_REPLICATION_UNCERTAINTY_SCHEMA_VERSION",
    "JOINT_SIMULATION_HORIZON_SCHEMA_VERSION",
    "JOINT_SIMULATION_HORIZON_STATE_CONSUMPTION_SCHEMA_VERSION",
    "JOINT_SIMULATION_HORIZON_V1_SCHEMA_VERSION",
    "OBSERVED_WORLD_SLOT_ROLE_PREFIX",
    "EngineDecision",
    "EnginePlan",
    "FeedbackClassification",
    "HorizonSpec",
    "InteractionTerm",
    "JointSimulationControllerError",
    "JointSimulationControllerPolicy",
    "JointSimulationHorizonController",
    "JointSimulationRequest",
    "JointSimulationResult",
    "NCMConditionalComparatorProfile",
    "NCMObservedWorldSlotInput",
    "OutcomeAggregation",
    "ProofReceiptError",
    "ReplicationSample",
    "ReplicationSamplingSummary",
    "SimulationProofReceipt",
    "SimulationTrajectory",
    "TrajectoryPoint",
    "bind_world_model_observation_to_ncm_evidence",
    "build_content_bound_simulation_receipt",
    "observed_world_slot_result_inputs",
    "verify_simulation_receipt",
]
