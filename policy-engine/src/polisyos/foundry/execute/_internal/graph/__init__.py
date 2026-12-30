"""Program-graph orchestrator — execute_program_graph and direct helpers."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypedDict, TypeVar

import jax
import jax.numpy as jnp
import numpy as np
from pydantic import TypeAdapter, ValidationError

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    CoreArtifactOwnerProfile,
    CoreJsonReadLimits,
    CoreJsonWriterPolicy,
    artifact_ref_for_manifest,
    declare_core_json_writer_policy,
    put_core_json_artifact_bounded,
    require_return_selected_profile_writer,
)
from polisyos.core.artifacts.environment import (
    EnvironmentManifest,
    EnvironmentManifestRef,
    capture_environment,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.ir_adapter import matches_artifact_store_protocol
from polisyos.core.artifacts.manifest import (
    ArtifactManifest,
    ArtifactRef,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.protocol import (
    ArtifactStore,
    CoreJSONArtifactBoundedMemberReader,
    CoreJSONArtifactStore,
)
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonicalResourceLimits, CanonSpec, CanonViolation
from polisyos.core.contracts import (
    MethodInputPortSource,
    ProgramGraphActuationSelectionRef,
    ProgramGraphInputInvocation,
    RegistrySlotInputPortSource,
    selected_method_input_tensor_identity,
)
from polisyos.core.contracts.foundry import (
    METHOD_METRIC_BINDING_LIMIT,
    ConstraintReport,
    ConstraintReportRef,
    ExecPlan,
    ExecPlanRef,
    ExecuteRequest,
    FoundryInputBindingsRef,
    LoweredConstraint,
    LoweredIR,
    MethodArtifactOutputPayload,
    MethodArtifactOutputRef,
    MethodExecutionArtifact,
    MethodExecutionBackendAttempt,
    MethodExecutionBundle,
    MethodExecutionBundleRef,
    MethodExecutionDispatchRecord,
    MethodExecutionInputRole,
    MethodExecutionInputSlot,
    MethodExecutionOccurrence,
    MethodExecutionOutputSlot,
    MethodExecutionParameterValue,
    MethodExecutionReturnedSlot,
    MethodExecutionRuntimeSchedule,
    MethodMetricBinding,
    MethodMetricBindingSet,
    MethodMetricBindingSetRef,
    MethodMetricInputCapturePayload,
    MethodMetricInputCaptureRef,
    MethodMetricInputCaptureSlot,
    MethodOutputConsumptionRecord,
    MethodOutputPayload,
    MethodOutputPayloadV11,
    MethodOutputRef,
    MethodOutputScalarValueIdentity,
    Metrics,
    ParameterOverrideBundleRef,
    PatchOp,
    ProgramGraph,
    ProgramGraphRef,
    ProgramNode,
    RestrictedMethodCallWitness,
    SemanticHorizonStepContext,
    StateDelta,
    StateSnapshot,
    StateSnapshotRef,
)
from polisyos.core.registry import (
    RegistryBundleContent,
    load_registry_bundle_content,
    load_registry_bundle_payload,
)
from polisyos.foundry.agent_sim.agents import AdaptiveAgentMechanism
from polisyos.foundry.compile.randomization import (
    TREASURY_SALTS_PROFILE,
    TreasuryPlan,
    build_treasury_plan,
)
from polisyos.foundry.execute._internal.models import (
    ExecuteArtifacts,
    ExecutionStrictness,
    FailureCard,
    FailureKind,
    FailureSeverity,
    MethodExecutionCapture,
    artifact_id,
    artifact_input_ref,
    get_state_path,
    load_model,
    load_payload,
    load_tensor,
    put_tensor,
)
from polisyos.foundry.execute._internal.ops import (
    apply_ops_for_slot,
    apply_ops_to_state,
    coerce_number,
    evaluate_selector,
)
from polisyos.foundry.execute._internal.patching import apply_patch_map
from polisyos.foundry.execute._internal.precision import (
    MethodPatchArithmeticPrecisionError,
    MethodPatchPrecisionTracker,
)
from polisyos.foundry.execute._internal.snapshots import put_state_snapshot
from polisyos.foundry.execute.observation import (
    PreparedProgramGraphMethodCall,
    ProgramGraphExecutionObserver,
)
from polisyos.foundry.execute.patch_vm import ModelStatePatchContext, merge_patch_records
from polisyos.foundry.methods.backends.circuit_breaker import BackendCircuitOpenError
from polisyos.foundry.methods.backends.dispatch import BackendNotAvailableError
from polisyos.foundry.methods.base import SideEffectProfile, SlotType
from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
    RuntimeMechanismSelectionError,
    UnsupportedRuntimeFidelityError,
    create_mechanism_from_spec,
    read_mechanism_executable_binding,
    validate_lowered_mechanism_payload_profile,
)
from polisyos.foundry.methods.components.io import validate_value_for_slot
from polisyos.foundry.methods.exceptions import (
    BackendAdaptationError,
    ContractViolationError,
    FoundryExecutionError,
    MethodContractError,
    MethodExecutionAbortError,
    ObservationBindingError,
    ProgramNodeValidationError,
    SelectorEvaluationError,
    ShapeMismatchError,
    StatePathTraversalError,
)
from polisyos.foundry.welfare.bounds import (
    load_observed_range_bundle,
    persist_welfare_bound_report,
    safe_compute_mechanism_welfare_bound_report,
)
from polisyos.ir.governance.schedule import ScheduleSpec, schedule_range
from polisyos.ir.governance.selector_expr import SelectorExpr
from polisyos.ir.kernel import (
    METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_ID,
    ConstraintRegistry,
    MechanismTypeRegistry,
    MergeRuleKind,
    MergeRuleRegistry,
    MethodMetricSourceUnit,
    SelectorFieldRegistry,
    SlotRegistry,
    SlotScope,
    UnitsRegistry,
    registered_ex_ante_quantity_kind,
    registered_method_metric_semantics_match,
)

if TYPE_CHECKING:
    from polisyos.foundry.compile.method_dataflow import MethodDataflowResolution
    from polisyos.foundry.data_plane.method_output_values import SelectedMethodOutputValue

logger = logging.getLogger(__name__)

__all__ = [
    "execute_program_graph",
    "prepare_program_graph_mechanism_calls",
    "prepare_program_graph_method_calls",
    "read_program_graph_method_input_sources",
]

_SELECTOR_ADAPTER = TypeAdapter(SelectorExpr)
_MAX_FAILURE_CARDS = 256
_ORDERED_PREDECESSOR_UNAVAILABLE = "ordered_composition_required_predecessor_unavailable"
_METHOD_STATE_WRITES_MISSING = "program_graph_method_state_writes_not_applied"
_CONSTRAINT_SCHEDULE_NOT_ESTABLISHED = "program_graph_constraint_schedule_not_established"
_CONSTRAINT_EVALUATION_NOT_ESTABLISHED = "program_graph_constraint_evaluation_not_established"
_CLASSIFIED_EXECUTOR_FAILURES = (
    BackendAdaptationError,
    BackendCircuitOpenError,
    BackendNotAvailableError,
    ContractViolationError,
    FloatingPointError,
    FoundryExecutionError,
    ImportError,
    ModuleNotFoundError,
    RuntimeError,
    TimeoutError,
    TypeError,
    ValidationError,
    ValueError,
)


class _MethodExecutionIdentity(TypedDict, total=False):
    """Method identity fields retain the source's declared value domains."""

    method_fqn: str
    method_version: str | None
    method_abi_digest: str | None
    method_abi_digest_algorithm: Literal["blake2b"] | None
    method_build_digest: str | None
    method_build_digest_scope: Literal["class_source_only", "unavailable"] | None
    limitation: str | None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _execution_treasury(
    store: CoreJSONArtifactStore,
    program_ref: ArtifactRef | ArtifactID | str,
    exec_plan_ref: ArtifactRef | ArtifactID | str,
    program: ProgramGraph,
    plan: ExecPlan,
) -> TreasuryPlan | None:
    """Admit the explicit salt law only through its selected CAS input lineage."""
    profiles = [note for note in plan.notes if note.startswith("randomization:")]
    if not profiles:
        return None
    if profiles != [TREASURY_SALTS_PROFILE]:
        raise ValueError("unsupported_randomization_profile")
    if plan.program_ref.artifact_id != artifact_id(program_ref):
        raise ValueError("treasury_exec_program_mismatch")
    manifest = store.get_manifest(_artifact_selector(exec_plan_ref))
    if manifest.kind != "foundry.exec_plan":
        raise ValueError("treasury_exec_manifest_kind")

    def one_input(inputs: Any, role: str) -> Any:
        edges = [item for item in inputs if item.role == role]
        if len(edges) != 1:
            raise ValueError(f"treasury_requires_one_{role}_input")
        return edges[0]

    program_edge = one_input(manifest.inputs, "program_graph")
    if program_edge.artifact_id != artifact_id(program_ref):
        raise ValueError("treasury_program_input_mismatch")
    requested_profile = getattr(program_ref, "manifest_profile_sha256", None)
    if requested_profile is not None and requested_profile != program_edge.manifest_profile_sha256:
        raise ValueError("treasury_program_profile_mismatch")
    bound_program_ref = ArtifactRef(
        artifact_id=program_edge.artifact_id,
        manifest_profile_sha256=program_edge.manifest_profile_sha256,
        kind=ProgramGraph.ARTIFACT_KIND,
        media_type=ProgramGraph.ARTIFACT_MEDIA_TYPE,
    )
    program_manifest = store.get_manifest(bound_program_ref)
    if program_manifest.kind != "foundry.program_graph":
        raise ValueError("treasury_program_manifest_kind")
    # Reading the selected input also verifies its content bytes and ownership.
    load_model(store, bound_program_ref, ProgramGraph)
    lowered_edge = one_input(program_manifest.inputs, "lowered_ir")
    if (
        program.lowered_ir_ref is None
        or lowered_edge.artifact_id != program.lowered_ir_ref.artifact_id
    ):
        raise ValueError("treasury_lowered_ir_input_mismatch")

    edge = one_input(manifest.inputs, "treasury_plan")
    ref = ArtifactRef(
        artifact_id=edge.artifact_id,
        manifest_profile_sha256=edge.manifest_profile_sha256,
        kind="foundry.treasury_plan",
        media_type="application/json",
    )
    treasury_manifest = store.get_manifest(ref)
    if treasury_manifest.kind != ref.kind or treasury_manifest.artifact_schema != SchemaInfo(
        name="polisyos.foundry.TreasuryPlan", version="1.0"
    ):
        raise ValueError("treasury_manifest_schema_or_kind")
    treasury_program_edge = one_input(treasury_manifest.inputs, "program_graph")
    if treasury_program_edge != program_edge:
        raise ValueError("treasury_source_program_mismatch")
    treasury = load_model(store, ref, TreasuryPlan)
    expected = build_treasury_plan(program, root_seed=plan.random_seed or 0)
    if (
        treasury.schema_version != "1.0"
        or treasury.root_seed != expected.root_seed
        or treasury.node_salts != expected.node_salts
        or treasury.stream_salts != expected.stream_salts
    ):
        raise ValueError("treasury_seed_or_salts_mismatch")
    return treasury


def _artifact_selector(ref: ArtifactRef | ArtifactID | str) -> ArtifactRef | ArtifactID:
    """Normalize a string selector to the generic CAS protocol's typed ID."""
    return ArtifactID.model_validate(ref) if isinstance(ref, str) else ref


def _selected_typed_ref(
    store: ArtifactStore,
    ref: ArtifactRef | ArtifactID | str,
    ref_type: type[_RefT],
) -> _RefT:
    """Resolve and type the exact current manifest profile for one source ref."""
    manifest = store.get_manifest(_artifact_selector(ref))
    if isinstance(ref, ArtifactRef):
        if manifest.artifact_id != ref.artifact_id or manifest.kind != ref.kind:
            raise ValueError("method_execution_source_ref_identity_mismatch")
        if manifest.media_type != ref.media_type:
            raise ValueError("method_execution_source_ref_media_type_mismatch")
    profile = artifact_ref_for_manifest(manifest)
    if isinstance(ref, ArtifactRef) and (
        ref.manifest_profile_sha256 is not None
        and ref.manifest_profile_sha256 != profile.manifest_profile_sha256
    ):
        raise ValueError("method_execution_source_profile_mismatch")
    return ref_type.model_validate(profile.model_dump(mode="python"))


def _one_manifest_input(manifest: Any, role: str) -> Any:
    edges = [item for item in manifest.inputs if item.role == role]
    if len(edges) != 1:
        raise ValueError(f"method_execution_manifest_requires_one_{role}_edge")
    return edges[0]


def _edge_matches_ref(edge: Any, ref: ArtifactRef) -> bool:
    return (
        edge.artifact_id == ref.artifact_id
        and edge.manifest_profile_sha256 == ref.manifest_profile_sha256
    )


def _ordered_predecessors(
    store: ArtifactStore,
    *,
    program_ref: ArtifactRef | ArtifactID | str,
    exec_plan_ref: ArtifactRef | ArtifactID | str,
    graph: ProgramGraph,
    plan: ExecPlan,
    lowered: LoweredIR | None = None,
) -> dict[str, tuple[str, ...]]:
    """Reconcile the compiled order with the selected Trinity and lowering."""
    from polisyos.core.artifacts import (
        load_core_json_artifact,
        validate_core_model_json_artifact,
    )
    from polisyos.foundry.compile._graph import (
        COMPOSITION_RELATIONS,
        build_exec_order,
        composition_edges,
    )
    from polisyos.foundry.compile.actuation import validate_policy_actuation_payload
    from polisyos.foundry.execute.model_input_requirements import _legacy_trinity_anchor_is_absent
    from polisyos.ir.governance import ORDERED_POLICY_SPEC_SCHEMA_VERSION
    from polisyos.ir.trinity import TrinityBundle

    declared_edges = [edge for edge in graph.edges if edge.relation in COMPOSITION_RELATIONS]
    declares_order = bool(declared_edges) or (
        lowered is not None
        and (
            lowered.composition_rule is not None
            or any(row.execution_prerequisites for row in lowered.mechanisms)
        )
    )
    policy = None
    if graph.ir_ref.kind == TrinityBundle.ARTIFACT_KIND:
        try:
            contents = load_core_json_artifact(store, graph.ir_ref)
        except FileNotFoundError:
            if (
                declares_order
                or graph.ir_ref.manifest_profile_sha256 is not None
                or not matches_artifact_store_protocol(store, CoreJSONArtifactStore)
                or not _legacy_trinity_anchor_is_absent(store, graph.ir_ref)
            ):
                raise
        else:
            raw_policy = contents.get("policy_spec") if isinstance(contents, dict) else None
            if (
                isinstance(raw_policy, dict)
                and raw_policy.get("schema_version") == ORDERED_POLICY_SPEC_SCHEMA_VERSION
            ):
                policy = validate_core_model_json_artifact(
                    TrinityBundle, store, graph.ir_ref
                ).policy_spec
    if policy is None:
        if declares_order:
            raise ValueError("ordered_composition_selected_policy_required")
        return {}

    lower_ref = graph.lowered_ir_ref
    if (
        not graph.ir_ref.manifest_profile_sha256
        or lower_ref is None
        or not lower_ref.manifest_profile_sha256
    ):
        raise ValueError("ordered_composition_selected_manifest_mismatch")
    if lowered is None:
        lowered = validate_core_model_json_artifact(LoweredIR, store, lower_ref)
    selected_graph = _selected_typed_ref(store, program_ref, ProgramGraphRef)
    selected_plan = _selected_typed_ref(store, exec_plan_ref, ExecPlanRef)
    graph_manifest = store.get_manifest(selected_graph)
    plan_manifest = store.get_manifest(selected_plan)
    if (
        lowered.composition_rule != "priority_and_preconditions.v1"
        or not _edge_matches_ref(_one_manifest_input(graph_manifest, "ir"), graph.ir_ref)
        or not _edge_matches_ref(_one_manifest_input(graph_manifest, "lowered_ir"), lower_ref)
        or not _edge_matches_ref(
            _one_manifest_input(store.get_manifest(lower_ref), "ir"), graph.ir_ref
        )
        or not _edge_matches_ref(
            _one_manifest_input(plan_manifest, "program_graph"), selected_graph
        )
        or artifact_ref_identity_key(plan.program_ref) != artifact_ref_identity_key(selected_graph)
        or artifact_ref_identity_key(lowered.ir_ref) != artifact_ref_identity_key(graph.ir_ref)
    ):
        raise ValueError("ordered_composition_selected_manifest_mismatch")

    expected_actions = {
        item.intervention_id: (
            item.kind,
            item.priority,
            item.execution_prerequisites,
            (policy.global_schedule or item.schedule).model_dump(mode="json"),
            item.target.model_dump(mode="json"),
        )
        for item in policy.interventions
        if item.enabled
    }
    observed_actions = {
        row.intervention_ids[0]: (
            row.mechanism_id,
            row.priority,
            row.execution_prerequisites,
            row.effective_schedule,
            row.target_selector,
        )
        for row in lowered.mechanisms
        if len(row.intervention_ids) == 1
    }
    if observed_actions != expected_actions or len(lowered.mechanisms) != len(expected_actions):
        raise ValueError("ordered_composition_lowered_requirements_mismatch")
    expected_edges = composition_edges(graph.nodes, lowered.mechanisms)
    if declared_edges != expected_edges:
        raise ValueError("ordered_composition_dependency_edges_mismatch")
    if plan.order != build_exec_order(graph):
        raise ValueError("ordered_composition_plan_order_mismatch")
    for row in lowered.mechanisms:
        params = row.effective_params_ref
        if (
            params is None
            or not params.manifest_profile_sha256
            or not _edge_matches_ref(
                _one_manifest_input(store.get_manifest(params), "ir"), graph.ir_ref
            )
        ):
            raise ValueError("ordered_composition_selected_mechanism_manifest_mismatch")
        validate_policy_actuation_payload(row, load_core_json_artifact(store, params))
    required: dict[str, list[str]] = {}
    for edge in expected_edges:
        if edge.relation == "execution_precondition":
            required.setdefault(edge.dst, []).append(edge.src)
    return {node: tuple(predecessors) for node, predecessors in required.items()}


def _binding_ref_from_exec_plan_manifest(
    store: ArtifactStore,
    exec_plan_ref: ArtifactRef | ArtifactID | str,
) -> MethodMetricBindingSetRef | None:
    manifest = store.get_manifest(_artifact_selector(exec_plan_ref))
    edges = [item for item in manifest.inputs if item.role == "method_metric_bindings"]
    if not edges:
        return None
    if len(edges) != 1:
        raise ValueError("method_metric_exec_plan_has_duplicate_binding_edges")
    edge = edges[0]
    ref = MethodMetricBindingSetRef(
        artifact_id=edge.artifact_id,
        manifest_profile_sha256=edge.manifest_profile_sha256,
    )
    # The exact profile is carried by the ExecPlan edge; the bounded Core read below
    # validates the binding-set kind, media, and full manifest before decoding its payload.
    return ref


_METHOD_METRIC_BINDING_PAYLOAD_LIMIT_BYTES = 1024 * 1024
_METHOD_METRIC_BINDING_MANIFEST_LIMIT_BYTES = 64 * 1024
_METHOD_METRIC_BINDING_JSON_ELEMENT_LIMIT = 32_768
_METHOD_METRIC_BINDING_JSON_DEPTH_LIMIT = 16


class _BoundedCoreJSONArtifactStore(
    CoreJSONArtifactStore,
    CoreJSONArtifactBoundedMemberReader,
    Protocol,
):
    """Store needed only when execution admits a bounded method-metric binding read."""


def _require_bounded_core_json_store(store: CoreJSONArtifactStore) -> _BoundedCoreJSONArtifactStore:
    """Narrow the optional bounded reader at the method-metric read use site."""
    if not matches_artifact_store_protocol(store, _BoundedCoreJSONArtifactStore):
        raise CanonicalProfileRefusalError("canon_profile_bounded_stream_unavailable")
    return store


def _read_method_metric_binding_set_bounded(
    store: CoreJSONArtifactBoundedMemberReader,
    binding_set_ref: MethodMetricBindingSetRef,
) -> tuple[ArtifactManifest, MethodMetricBindingSet]:
    """Read a selected binding set under Core bounds before Pydantic materialization."""
    from polisyos.core.artifacts import (
        CoreJsonReadLimits,
        read_core_json_artifact_bounded,
        validate_core_model_bounded_read,
    )

    selected_ref = ArtifactRef.model_validate(binding_set_ref.model_dump(mode="python"))
    bounded_read = read_core_json_artifact_bounded(
        store,
        selected_ref,
        limits=CoreJsonReadLimits(
            max_bytes=_METHOD_METRIC_BINDING_PAYLOAD_LIMIT_BYTES,
            max_depth=_METHOD_METRIC_BINDING_JSON_DEPTH_LIMIT,
            max_elements=_METHOD_METRIC_BINDING_JSON_ELEMENT_LIMIT,
            max_manifest_bytes=_METHOD_METRIC_BINDING_MANIFEST_LIMIT_BYTES,
        ),
    )
    decoded_payload = bounded_read.profile_read.value
    if type(decoded_payload) is dict:
        raw_bindings = decoded_payload.get("bindings")
        if type(raw_bindings) is list and len(raw_bindings) > METHOD_METRIC_BINDING_LIMIT:
            raise ValueError("method_metric_binding_inventory_exceeds_capture_limit")
    binding_set = validate_core_model_bounded_read(MethodMetricBindingSet, bounded_read)
    if len(binding_set.bindings) > METHOD_METRIC_BINDING_LIMIT:
        raise ValueError("method_metric_binding_inventory_exceeds_capture_limit")
    return bounded_read.manifest, binding_set


def _validate_method_metric_plan_binding(
    store: _BoundedCoreJSONArtifactStore,
    *,
    plan_ref: ExecPlanRef,
    graph_ref: ProgramGraphRef,
    binding_set_ref: MethodMetricBindingSetRef,
) -> MethodMetricBindingSet:
    """Reconcile selected-profile lineage under bounded binding-payload admission."""

    plan_manifest = store.get_manifest(plan_ref)
    if plan_manifest.kind != ExecPlan.ARTIFACT_KIND or plan_manifest.artifact_schema != SchemaInfo(
        name=ExecPlan.ARTIFACT_SCHEMA_NAME, version=ExecPlan.ARTIFACT_SCHEMA_VERSION
    ):
        raise ValueError("method_metric_exec_plan_schema_or_kind_mismatch")
    binding_edge = _one_manifest_input(plan_manifest, "method_metric_bindings")
    graph_edge = _one_manifest_input(plan_manifest, "program_graph")
    if not _edge_matches_ref(binding_edge, binding_set_ref):
        raise ValueError("method_metric_exec_plan_binding_edge_mismatch")
    if not _edge_matches_ref(graph_edge, graph_ref):
        raise ValueError("method_metric_exec_plan_program_graph_edge_mismatch")

    binding_manifest, binding_set = _read_method_metric_binding_set_bounded(
        store,
        binding_set_ref,
    )
    if (
        binding_manifest.kind != MethodMetricBindingSet.ARTIFACT_KIND
        or binding_manifest.artifact_schema is None
        or binding_manifest.artifact_schema.name != MethodMetricBindingSet.ARTIFACT_SCHEMA_NAME
        or binding_manifest.artifact_schema.version
        not in MethodMetricBindingSet.ARTIFACT_SCHEMA_VERSIONS
        or binding_set.schema_version != binding_manifest.artifact_schema.version
    ):
        raise ValueError("method_metric_binding_set_schema_or_profile_mismatch")
    if binding_set.program_graph_ref != graph_ref:
        raise ValueError("method_metric_binding_set_program_graph_payload_mismatch")
    if not _edge_matches_ref(_one_manifest_input(binding_manifest, "program_graph"), graph_ref):
        raise ValueError("method_metric_binding_set_program_graph_edge_mismatch")
    for role, ref in (
        ("policy", binding_set.policy_ref),
        ("registry_bundle", binding_set.registry_bundle_ref),
        ("metric_registry", binding_set.metric_registry_ref),
        ("units_registry", binding_set.units_registry_ref),
    ):
        exact_ref = _selected_typed_ref(store, ref, ArtifactRef)
        if not _edge_matches_ref(_one_manifest_input(binding_manifest, role), exact_ref):
            raise ValueError(f"method_metric_binding_set_{role}_edge_mismatch")
    return binding_set


def new_method_execution_capture(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef | ArtifactID | str,
    exec_plan_ref: ArtifactRef | ArtifactID | str,
    artifact_output_codec: Literal["legacy", "bounded_v3"] = "legacy",
) -> MethodExecutionCapture | None:
    """Create a graph metric capture only when the selected ExecPlan binds metrics.

    The method-metric binding is admitted through the exact ExecPlan manifest edge;
    the legacy ExecPlan payload remains unchanged.
    """
    if type(artifact_output_codec) is not str or artifact_output_codec not in (
        "legacy",
        "bounded_v3",
    ):
        raise ValueError("method_artifact_output_codec_invalid")
    binding_set_ref = _binding_ref_from_exec_plan_manifest(store, exec_plan_ref)
    if binding_set_ref is None:
        return None
    plan_ref = _selected_typed_ref(store, exec_plan_ref, ExecPlanRef)
    graph_ref = _selected_typed_ref(store, program_ref, ProgramGraphRef)
    bounded_store = _require_bounded_core_json_store(store)
    binding_set = _validate_method_metric_plan_binding(
        bounded_store,
        plan_ref=plan_ref,
        graph_ref=graph_ref,
        binding_set_ref=binding_set_ref,
    )
    return MethodExecutionCapture(
        program_graph_ref=graph_ref,
        exec_plan_ref=plan_ref,
        method_metric_binding_set_ref=binding_set_ref,
        method_metric_bindings=tuple(binding_set.bindings),
        artifact_output_codec=artifact_output_codec,
    )


def _resolve_planned_method_identities(
    order: list[str], node_map: dict[str, Any]
) -> tuple[dict[str, type[Any]], dict[str, _MethodExecutionIdentity]]:
    """Load exact planned method classes and retain honest source identity limits."""
    from polisyos.foundry.methods import get_registry, resolve_selected_method

    registry = get_registry()
    classes: dict[str, type[Any]] = {}
    identities: dict[str, _MethodExecutionIdentity] = {}
    for node_id in dict.fromkeys(order):
        node = node_map.get(node_id)
        if node is None or node.node_kind != "method" or not node.method_fqn:
            continue
        identity: _MethodExecutionIdentity = {
            "method_fqn": node.method_fqn,
            "method_version": node.method_version,
            "method_abi_digest": None,
            "method_abi_digest_algorithm": None,
            "method_build_digest": None,
            "method_build_digest_scope": "unavailable",
            "limitation": "method_identity_unavailable",
        }
        try:
            method_class = resolve_selected_method(
                node.method_fqn, version=node.method_version, registry=registry
            )
            signature = method_class.signature
            if node.method_version is not None and signature.version != node.method_version:
                raise ValueError("loaded_method_version_differs_from_selected_version")
            if (
                len(signature.input_slots) > 32
                or len(signature.output_slots) > _MAX_METHOD_RETURNED_SLOTS
                or len(signature.parameters) > _MAX_METHOD_PARAMETER_COUNT
                or any(len(slot.name) > 256 for slot in signature.input_slots)
                or any(len(slot.name) > 256 for slot in signature.output_slots)
                or any(len(parameter.name) > 256 for parameter in signature.parameters)
            ):
                raise ValueError("loaded_method_signature_inventory_exceeds_capture_limit")
            identity.update(
                {
                    "method_version": signature.version,
                    "method_abi_digest": signature.abi_digest(),
                    "method_abi_digest_algorithm": "blake2b",
                    "limitation": None,
                }
            )
            classes[node_id] = method_class
            try:
                source = inspect.getsource(method_class).encode("utf-8")
            except (OSError, TypeError, UnicodeError):
                identity["method_build_digest_scope"] = "unavailable"
                identity["limitation"] = "method_class_source_unavailable"
            else:
                identity["method_build_digest"] = "sha256:" + hashlib.sha256(source).hexdigest()
                identity["method_build_digest_scope"] = "class_source_only"
        except Exception as exc:
            identity["limitation"] = f"method_identity_unavailable:{type(exc).__name__}"
        identities[node_id] = identity
    return classes, identities


def _method_occurrence_id(invocation_id: str, plan_index: int, node_id: str) -> str:
    """Identify one plan position without collapsing repeated node invocations."""
    return f"{invocation_id}:{plan_index}:{node_id}"


_UNSUPPORTED_BOUNDED_JSON = object()


def _bounded_json_value(
    value: Any,
    *,
    max_bytes: int,
    max_elements: int = 256,
    max_depth: int = 8,
) -> Any:
    """Normalize a small JSON value while bounding cardinality before traversal."""
    budget = [0, 0]
    active: set[int] = set()

    def visit(item: Any, depth: int) -> Any:
        if depth > max_depth:
            return _UNSUPPORTED_BOUNDED_JSON
        budget[0] += 1
        if budget[0] > max_elements:
            return _UNSUPPORTED_BOUNDED_JSON
        if item is None or type(item) is bool:
            return item
        if type(item) is int:
            if item.bit_length() > 4096:
                return _UNSUPPORTED_BOUNDED_JSON
            budget[1] += max(1, (item.bit_length() + 7) // 8)
            return item if budget[1] <= max_bytes else _UNSUPPORTED_BOUNDED_JSON
        if type(item) is float:
            if not math.isfinite(item):
                return _UNSUPPORTED_BOUNDED_JSON
            budget[1] += 8
            return item if budget[1] <= max_bytes else _UNSUPPORTED_BOUNDED_JSON
        if type(item) is str:
            if len(item) > max_bytes - budget[1]:
                return _UNSUPPORTED_BOUNDED_JSON
            size = len(item.encode("utf-8"))
            if size > max_bytes - budget[1]:
                return _UNSUPPORTED_BOUNDED_JSON
            budget[1] += size
            return item
        if type(item) in {list, tuple}:
            if len(item) > max_elements - budget[0]:
                return _UNSUPPORTED_BOUNDED_JSON
            identity = id(item)
            if identity in active:
                return _UNSUPPORTED_BOUNDED_JSON
            active.add(identity)
            list_values: list[Any] = []
            for child in item:
                value = visit(child, depth + 1)
                if value is _UNSUPPORTED_BOUNDED_JSON:
                    active.remove(identity)
                    return _UNSUPPORTED_BOUNDED_JSON
                list_values.append(value)
            active.remove(identity)
            return list_values
        from pydantic import BaseModel

        if isinstance(item, BaseModel):
            identity = id(item)
            if identity in active:
                return _UNSUPPORTED_BOUNDED_JSON
            try:
                model_values = object.__getattribute__(item, "__dict__")
            except (AttributeError, TypeError):
                return _UNSUPPORTED_BOUNDED_JSON
            if type(model_values) is not dict:
                return _UNSUPPORTED_BOUNDED_JSON
            active.add(identity)
            result = visit(model_values, depth + 1)
            active.remove(identity)
            return result
        if type(item) is dict:
            if len(item) > max_elements - budget[0]:
                return _UNSUPPORTED_BOUNDED_JSON
            identity = id(item)
            if identity in active:
                return _UNSUPPORTED_BOUNDED_JSON
            keys = tuple(item.keys())
            if any(
                type(key) is not str or not key or len(key) > max_bytes - budget[1] for key in keys
            ):
                return _UNSUPPORTED_BOUNDED_JSON
            active.add(identity)
            values: dict[str, Any] = {}
            for key in sorted(keys):
                key_bytes = len(key.encode("utf-8"))
                if key_bytes > max_bytes - budget[1]:
                    active.remove(identity)
                    return _UNSUPPORTED_BOUNDED_JSON
                budget[1] += key_bytes
                child = visit(item[key], depth + 1)
                if child is _UNSUPPORTED_BOUNDED_JSON:
                    active.remove(identity)
                    return _UNSUPPORTED_BOUNDED_JSON
                values[key] = child
            active.remove(identity)
            return values
        return _UNSUPPORTED_BOUNDED_JSON

    return visit(value, 0)


def _captured_parameter_value(
    name: str,
    *,
    source: Literal[
        "requested",
        "signature_default",
        "signature_default_unresolved",
        "requested_unresolved",
    ],
    value: Any,
) -> MethodExecutionParameterValue:
    """Freeze a bounded JSON parameter value or state why its codec is unknown."""
    frozen_value = _bounded_json_value(
        value,
        max_bytes=_MAX_METHOD_PARAMETER_VALUE_BYTES,
        max_elements=128,
        max_depth=8,
    )
    if frozen_value is _UNSUPPORTED_BOUNDED_JSON:
        return MethodExecutionParameterValue(
            name=name[:256] or "__unmodeled_parameter__",
            source=source,
            status="unsupported_codec",
            limitation="method_parameter_value_not_bounded_json",
        )
    try:
        encoded = json.dumps(
            frozen_value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError, OverflowError, RecursionError):
        return MethodExecutionParameterValue(
            name=name[:256] or "__unmodeled_parameter__",
            source=source,
            status="unsupported_codec",
            limitation="method_parameter_value_not_bounded_json",
        )
    if len(encoded.encode("utf-8")) > _MAX_METHOD_PARAMETER_VALUE_BYTES:
        return MethodExecutionParameterValue(
            name=name[:256] or "__unmodeled_parameter__",
            source=source,
            status="unsupported_codec",
            limitation="method_parameter_value_exceeds_capture_limit",
        )
    return MethodExecutionParameterValue(
        name=name,
        source=source,
        status="captured",
        value=frozen_value,
        value_sha256=hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
    )


def _method_parameter_values(
    node: Any | None,
    method_class: type[Any] | None,
) -> tuple[tuple[MethodExecutionParameterValue, ...], str | None, int | None, int | None]:
    """Capture requested params and exact signature defaults used by the runner."""
    if node is None or method_class is None:
        return (), "loaded_method_signature_unavailable", None, _MAX_METHOD_PARAMETER_COUNT
    requested = node.method_params if isinstance(node.method_params, Mapping) else {}
    signature = method_class.signature
    signature_params = signature.parameters
    observed_count = max(len(requested), len(signature_params))
    if (
        len(requested) > _MAX_METHOD_PARAMETER_COUNT
        or len(signature_params) > _MAX_METHOD_PARAMETER_COUNT
    ):
        return (
            (),
            "method_parameter_inventory_exceeds_capture_limit",
            observed_count,
            _MAX_METHOD_PARAMETER_COUNT,
        )
    parameter_specs = {item.name: item for item in signature_params}
    values: list[MethodExecutionParameterValue] = []
    names = sorted(set(requested) | set(parameter_specs))
    if len(names) > _MAX_METHOD_PARAMETER_COUNT:
        return (
            (),
            "method_parameter_inventory_exceeds_capture_limit",
            len(names),
            _MAX_METHOD_PARAMETER_COUNT,
        )
    for raw_name in names:
        if type(raw_name) is not str or not raw_name or len(raw_name) > 256:
            return (
                (),
                "method_parameter_name_inventory_not_established",
                len(names),
                _MAX_METHOD_PARAMETER_COUNT,
            )
        name = raw_name
        if name in requested:
            source: Literal[
                "requested",
                "signature_default",
                "signature_default_unresolved",
                "requested_unresolved",
            ] = "requested" if name in parameter_specs else "requested_unresolved"
            values.append(_captured_parameter_value(name, source=source, value=requested[name]))
            continue
        parameter = parameter_specs[name]
        values.append(
            _captured_parameter_value(
                name,
                source="signature_default",
                value=parameter.default,
            )
        )
    if any(value.status != "captured" for value in values):
        return (
            tuple(values),
            "method_effective_parameter_values_not_established",
            len(names),
            _MAX_METHOD_PARAMETER_COUNT,
        )
    return tuple(values), None, len(values), _MAX_METHOD_PARAMETER_COUNT


_MAX_METHOD_PRESTATE_HASH_BYTES = 4 * 1024 * 1024
_MAX_METHOD_METRIC_INPUT_CAPTURE_BYTES = 4 * 1024 * 1024
_MAX_METHOD_CAPTURE_ARRAY_ELEMENTS = 1_000_000
_MAX_METHOD_EXECUTION_OCCURRENCES = 128
_MAX_METHOD_RETURNED_SLOTS = METHOD_METRIC_BINDING_LIMIT
_MAX_METHOD_ARTIFACTS = 32
_MAX_METHOD_CAPTURE_BUNDLE_BYTES = 16 * 1024 * 1024
_MAX_METHOD_PARAMETER_COUNT = 32
_MAX_METHOD_PARAMETER_VALUE_BYTES = 1024
_MAX_METHOD_CAPTURE_SIDECAR_BYTES = 4 * 1024 * 1024
_MAX_METHOD_OUTPUT_PAYLOAD_BYTES = 64 * 1024
_MAX_METHOD_ARTIFACT_PAYLOAD_BYTES = 64 * 1024
_MAX_METHOD_ARTIFACT_PAYLOAD_ELEMENTS = 1024
_MAX_METHOD_CAPTURE_LIMITATIONS = 32
_MAX_METHOD_CAPTURE_MANIFEST_EDGES = 9000
_MAX_METHOD_CAPTURE_SIDECAR_REFS = 8192
_MAX_METHOD_CAPTURE_INPUT_BYTES = 32 * 1024 * 1024
# This output owner adopts its own explicit bounded manifest policy, rather
# than silently borrowing the independent metric-input manifest limit.
_METHOD_ARTIFACT_OUTPUT_MANIFEST_BYTES = 4096
_METHOD_ARTIFACT_OUTPUT_LOGICAL_DEPTH = 8
_METHOD_ARTIFACT_OUTPUT_MAX_INTEGER_BITS = 4096


@lru_cache(maxsize=1)
def _method_artifact_output_writer_policy() -> CoreJsonWriterPolicy[MethodArtifactOutputPayload]:
    """Declare the actual sidecar producer's primitive resource domain, not readiness."""
    schema = SchemaInfo(
        name=MethodArtifactOutputPayload.ARTIFACT_SCHEMA_NAME,
        version=MethodArtifactOutputPayload.ARTIFACT_SCHEMA_VERSION,
    )
    owner = CoreArtifactOwnerProfile(
        kind=MethodArtifactOutputPayload.ARTIFACT_KIND,
        media_type=MethodArtifactOutputPayload.ARTIFACT_MEDIA_TYPE,
        schema_variants=(schema,),
        payload_schema_version_by_manifest=(((schema.name, schema.version), "1.0"),),
    )
    # N logical payload nodes become at most 7N-2 wire nodes. The fixed DTO
    # root, all field names and non-payload scalar values add 2*field_count.
    wire_nodes = (
        7 * _MAX_METHOD_ARTIFACT_PAYLOAD_ELEMENTS
        - 2
        + 2 * len(MethodArtifactOutputPayload.model_fields)
    )
    wire_depth = 1 + 3 * (_METHOD_ARTIFACT_OUTPUT_LOGICAL_DEPTH + 1)
    limits = CanonicalResourceLimits(
        "foundry.method_artifact_output.canon3/1",
        _MAX_METHOD_ARTIFACT_PAYLOAD_BYTES,
        wire_depth,
        wire_nodes,
    )
    return declare_core_json_writer_policy(
        owner=owner,
        model=MethodArtifactOutputPayload,
        producer_component="foundry.execute.method_artifact_output",
        spec=CanonSpec(
            version="0.3.0",
            forbid_floats=False,
            max_depth=_METHOD_ARTIFACT_OUTPUT_LOGICAL_DEPTH + 1,
        ),
        limits=limits,
        read_limits=CoreJsonReadLimits(
            limits.max_wire_bytes,
            limits.max_wire_depth,
            limits.max_elements,
            _METHOD_ARTIFACT_OUTPUT_MANIFEST_BYTES,
        ),
        input_contracts=(
            ("program_graph", "foundry.program_graph", "application/json"),
            ("exec_plan", "foundry.exec_plan", "application/json"),
            ("method_metric_binding_set", "foundry.method_metric_binding_set", "application/json"),
        ),
        value_limits=(
            "payload",
            _MAX_METHOD_ARTIFACT_PAYLOAD_ELEMENTS,
            _METHOD_ARTIFACT_OUTPUT_LOGICAL_DEPTH,
            _METHOD_ARTIFACT_OUTPUT_MAX_INTEGER_BITS,
        ),
    )


_METHOD_PRESTATE_IDENTITY_ALGORITHM = "policyos.method_dispatch_input_map.sha256.v1"
_METHOD_PRESTATE_IDENTITY_DOMAIN = b"policyos.method_dispatch_input_map.sha256.v1\0"
_RefT = TypeVar("_RefT", bound=ArtifactRef)


@dataclass(frozen=True)
class _ClosedWorldMethodInputs:
    """Owner-replayed selected values for one declared graph execution."""

    registry: RegistryBundleContent
    values: Mapping[str, np.ndarray]
    records: Mapping[str, Any]
    notes: tuple[str, ...] = ()
    source_resolution: MethodDataflowResolution | None = None


@dataclass(frozen=True)
class _ProgramGraphMethodExecution:
    """Actual method-only DAG dispatch results and the attempted execution waves."""

    results_by_node: Mapping[str, Any]
    errors_by_node: Mapping[str, Exception]
    blocked_node_ids: frozenset[str]
    failed_wave_node_ids: frozenset[str]
    waves: tuple[tuple[str, ...], ...]
    dispatch_timings_by_node: Mapping[str, Any]


def _program_graph_has_isolated_method_subgraph(
    graph: ProgramGraph, *, order: tuple[str, ...]
) -> bool:
    """Admit only pure method subgraphs isolated before canonical terminal graph ops."""
    graph_node_ids = {node.node_id for node in graph.nodes}
    if (
        not graph.nodes
        or len(order) != len(graph.nodes)
        or len(order) != len(set(order))
        or set(order) != graph_node_ids
    ):
        return False
    method_node_ids = {node.node_id for node in graph.nodes if node.node_kind == "method"}
    if not method_node_ids:
        return False
    non_method_nodes = tuple(node for node in graph.nodes if node.node_kind != "method")
    terminal_ops: dict[str, list[ProgramNode]] = {}
    for node in non_method_nodes:
        if (
            node.node_kind != "op"
            or node.op is None
            or node.op.op_kind
            not in {
                "merge_state",
                "check_constraints",
            }
        ):
            return False
        terminal_ops.setdefault(node.op.op_kind, []).append(node)
    if non_method_nodes and (
        set(terminal_ops) != {"merge_state", "check_constraints"}
        or any(len(nodes) != 1 for nodes in terminal_ops.values())
    ):
        return False
    merge_ids = [node.node_id for node in terminal_ops.get("merge_state", [])]
    check_ids = [node.node_id for node in terminal_ops.get("check_constraints", [])]
    expected_non_method_edges: set[tuple[str, str, str]] = set()
    if non_method_nodes:
        merge_id = merge_ids[0]
        check_id = check_ids[0]
        order_index = {node_id: index for index, node_id in enumerate(order)}
        if (
            any(order_index[node_id] >= order_index[merge_id] for node_id in method_node_ids)
            or order_index[merge_id] >= order_index[check_id]
        ):
            return False
        expected_non_method_edges.update(
            (node_id, merge_id, "depends_on") for node_id in method_node_ids
        )
        expected_non_method_edges.add((merge_id, check_id, "depends_on"))
    actual_non_method_edges = {
        (edge.src, edge.dst, edge.relation)
        for edge in graph.edges
        if edge.src not in method_node_ids or edge.dst not in method_node_ids
    }
    return actual_non_method_edges == expected_non_method_edges


class _ProgramGraphMethodDependencyBlockedError(ModuleNotFoundError):
    """Explain why a downstream method was not dispatched after a failed input."""

    code = "method_dag_required_input_unavailable"

    def __init__(self, node: ProgramNode, failed_node_ids: tuple[str, ...]) -> None:
        self.node_id = node.node_id
        self.method_fqn = node.method_fqn
        self.failed_node_ids = failed_node_ids
        super().__init__(f"{self.code}:{node.node_id}:{','.join(failed_node_ids)}")

    @property
    def details(self) -> dict[str, object]:
        return {
            "code": self.code,
            "failure_scope": "dependent_method_node",
            "blocked_node_id": self.node_id,
            "failed_node_ids": list(self.failed_node_ids),
        }


def _program_graph_method_initial_input_state(
    graph: ProgramGraph,
    *,
    state: Any,
    method_classes: Mapping[str, type[Any]],
    slot_registry: SlotRegistry,
    closed_world: _ClosedWorldMethodInputs | None,
    model_state_context: ModelStatePatchContext | None,
) -> Mapping[str, Any] | None:
    """Build only explicit registry-slot inputs for a pure method DAG.

    Method-output inputs are deliberately omitted here; the composed executor
    can satisfy those only through a checked output-to-input binding.
    """
    if (
        closed_world is None
        or closed_world.source_resolution is None
        or graph.schema_version != "0.3"
    ):
        return None
    initial: dict[str, Any] = {}
    source_maps = closed_world.source_resolution.input_sources
    for node in graph.nodes:
        if node.node_kind != "method":
            continue
        method_class = method_classes.get(node.node_id)
        if method_class is None:
            return None
        inputs = source_maps.get(node.node_id)
        if inputs is None or set(inputs) != {
            slot.name for slot in method_class.signature.input_slots
        }:
            return None
        for input_name, source in inputs.items():
            if source.source_kind == "method_output":
                continue
            if source.source_kind != "registry_slot":
                return None
            slot_id = source.slot_id
            slot = slot_registry.slots.get(slot_id)
            if slot is None:
                return None
            if slot.state_path is not None:
                if slot_id in closed_world.values or model_state_context is not None:
                    return None
                try:
                    value = get_state_path(state, slot.state_path)
                except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                    return None
                if isinstance(value, np.ndarray):
                    value = _immutable_method_array(value)
            else:
                if slot_id not in closed_world.values or slot_id not in closed_world.records:
                    return None
                value = _immutable_method_array(closed_world.values[slot_id])
                expected = selected_method_input_tensor_identity(closed_world.records[slot_id])
                identity = _bounded_value_identity(value)
                if identity != (expected[0], expected[1], np.dtype(expected[2]).str):
                    return None
            try:
                _validate_closed_world_method_input_value(
                    value,
                    node=node,
                    method_class=method_class,
                    slot=method_class.signature.get_input_slot(input_name),
                )
            except (ProgramNodeValidationError, TypeError, ValueError):
                return None
            previous = initial.get(input_name)
            if previous is not None:
                previous_identity = _bounded_value_identity(previous)
                value_identity = _bounded_value_identity(value)
                if previous_identity is None or previous_identity != value_identity:
                    return None
            else:
                initial[input_name] = value
    return MappingProxyType(initial)


def _execute_program_graph_method_dag(
    graph: ProgramGraph,
    *,
    order: tuple[str, ...],
    method_classes: Mapping[str, type[Any]],
    initial_state: Mapping[str, Any],
    seed_by_node: Mapping[str, int],
    allow_parallel: bool,
) -> _ProgramGraphMethodExecution | None:
    """Adapt exact compiled method ports to the existing composer and executor.

    The adapter admits a fully mapped pure method subgraph whose only external
    dependents are the canonical terminal state merge and constraint check.
    Other profiles remain on the established Foundry execution loop.
    """
    method_nodes_by_id = {node.node_id: node for node in graph.nodes if node.node_kind == "method"}
    if (
        not allow_parallel
        or not method_nodes_by_id
        or len(order) != len(method_nodes_by_id)
        or set(order) != set(method_nodes_by_id)
    ):
        return None
    ordered_nodes = tuple(method_nodes_by_id.get(node_id) for node_id in order)
    if any(node is None for node in ordered_nodes):
        return None

    from polisyos.foundry.methods import get_registry
    from polisyos.foundry.methods.backends.async_chain_executor import AsyncChainExecutionError
    from polisyos.foundry.methods.backends.chain_executor import (
        LevelAwareExecutor,
        execute_heterogeneous_chain,
    )
    from polisyos.foundry.methods.base import MethodKind, SideEffectProfile
    from polisyos.foundry.methods.components.composer import MethodComposer

    registry = get_registry()
    composer = MethodComposer(registry=registry)
    composer_nodes: dict[str, Any] = {}
    for node in ordered_nodes:
        assert node is not None
        method_class = method_classes.get(node.node_id)
        if method_class is None or node.method_fqn is None or node.input_ports is None:
            return None
        try:
            registered = registry.get(node.method_fqn, version=node.method_version)
        except Exception:
            return None
        signature = method_class.signature
        if (
            registered is not method_class
            or signature.fqn != node.method_fqn
            or signature.version != node.method_version
            or signature.kind is not MethodKind.PURE
            or getattr(method_class.metadata, "side_effect_profile", None)
            is not SideEffectProfile.NONE
            or set(node.input_ports) != {slot.name for slot in signature.input_slots}
        ):
            return None
        composer_nodes[node.node_id] = composer.add(node.method_fqn, **dict(node.method_params))

    method_output_pairs: set[tuple[str, str]] = set()
    mappings_by_pair: dict[tuple[str, str], dict[str, str]] = {}
    node_by_id = {node.node_id: node for node in ordered_nodes if node is not None}
    for node in ordered_nodes:
        assert node is not None
        for input_name, source in (node.input_ports or {}).items():
            if source.source_kind != "method_output":
                if input_name not in initial_state:
                    return None
                continue
            producer = node_by_id.get(source.producer_node_id)
            producer_class = method_classes.get(source.producer_node_id)
            if (
                producer is None
                or producer_class is None
                or producer_class.signature.get_output_slot(source.output_slot_id) is None
            ):
                raise ValueError("method_graph_output_binding_source_not_in_selected_graph")
            pair = (source.producer_node_id, node.node_id)
            method_output_pairs.add(pair)
            source_map = mappings_by_pair.setdefault(pair, {})
            if (
                source.output_slot_id in source_map
                and source_map[source.output_slot_id] != input_name
            ):
                # MethodComposer currently models one source slot per target
                # slot. A valid graph may reuse one producer output in several
                # consumer slots, so decline this optimization and keep the
                # sequential graph path instead of refusing the execution.
                return None
            source_map[source.output_slot_id] = input_name

    method_node_ids = set(node_by_id)
    graph_pairs: set[tuple[str, str]] = set()
    for edge in graph.edges:
        if edge.src not in method_node_ids or edge.dst not in method_node_ids:
            continue
        if edge.relation != "depends_on":
            return None
        graph_pairs.add((edge.src, edge.dst))
    if graph_pairs != method_output_pairs:
        return None
    for (source_id, target_id), mapping in mappings_by_pair.items():
        composer.connect(
            composer_nodes[source_id],
            composer_nodes[target_id],
            slot_mapping=mapping,
        )
    chain = composer.build(validate_semantics=False)
    expected_composer_edges = {
        (composer_nodes[source_id].id, composer_nodes[target_id].id)
        for source_id, target_id in method_output_pairs
    }
    if set(chain.dag.edges) != expected_composer_edges:
        return None
    raw_levels = chain.dag.compute_parallel_levels()
    if not any(len(level) > 1 for level in raw_levels):
        return None
    graph_id_by_composer_id = {value.id: key for key, value in composer_nodes.items()}
    order_index = {node_id: index for index, node_id in enumerate(order)}
    waves = tuple(
        tuple(
            sorted(
                (graph_id_by_composer_id[node_id] for node_id in level),
                key=order_index.__getitem__,
            )
        )
        for level in raw_levels
    )
    if set(seed_by_node) != method_node_ids:
        raise ValueError("method_graph_seed_inventory_mismatch")
    node_seeds = {composer_nodes[node_id].id: seed_by_node[node_id] for node_id in method_node_ids}
    initial_state_by_node = {
        composer_nodes[node.node_id].id: {
            input_name: initial_state[input_name]
            for input_name, source in (node.input_ports or {}).items()
            if source.source_kind == "registry_slot"
        }
        for node in ordered_nodes
        if node is not None
    }
    try:
        result = execute_heterogeneous_chain(
            chain,
            state=initial_state,
            seed=next(iter(node_seeds.values()), 0),
            node_seeds=node_seeds,
            initial_state_by_node=initial_state_by_node,
            registry=registry,
            executor_mode="async",
        )
    except AsyncChainExecutionError as error:
        if error.partial_result is None:
            raise
        results = {
            graph_id_by_composer_id[node_id]: method_result
            for node_id, method_result in error.partial_result.node_results
        }
        errors = {
            graph_id_by_composer_id[row.node_id]: row.error
            for row in error.node_errors
            if row.node_id in graph_id_by_composer_id and isinstance(row.error, Exception)
        }
        blocked = frozenset(
            graph_id_by_composer_id[node_id]
            for node_id in error.blocked_node_ids
            if node_id in graph_id_by_composer_id
        )
        attempted_levels = raw_levels[: (error.failed_level_index or 0) + 1]
        attempted_waves = tuple(
            tuple(
                sorted(
                    (graph_id_by_composer_id[node_id] for node_id in level),
                    key=order_index.__getitem__,
                )
            )
            for level in attempted_levels
        )
        timings = {
            graph_id_by_composer_id[node_id]: timing
            for node_id, timing in error.partial_result.node_dispatch_timings.items()
            if node_id in graph_id_by_composer_id
        }
        return _ProgramGraphMethodExecution(
            results_by_node=MappingProxyType(results),
            errors_by_node=MappingProxyType(errors),
            blocked_node_ids=blocked,
            failed_wave_node_ids=frozenset(attempted_waves[-1]) if attempted_waves else frozenset(),
            waves=attempted_waves,
            dispatch_timings_by_node=MappingProxyType(timings),
        )
    results = {
        graph_id_by_composer_id[node_id]: method_result
        for node_id, method_result in result.node_results
    }
    if set(results) != method_node_ids:
        raise ValueError("method_graph_executor_result_inventory_mismatch")
    timings = {
        graph_id_by_composer_id[node_id]: timing
        for node_id, timing in result.node_dispatch_timings.items()
        if node_id in graph_id_by_composer_id
    }
    return _ProgramGraphMethodExecution(
        results_by_node=MappingProxyType(results),
        errors_by_node=MappingProxyType({}),
        blocked_node_ids=frozenset(),
        failed_wave_node_ids=frozenset(),
        waves=waves,
        dispatch_timings_by_node=MappingProxyType(timings),
    )


def _stored_method_input_port_sources(node: ProgramNode) -> Mapping[str, MethodInputPortSource]:
    """Read the immutable tagged source map without reconstructing a live ABI."""
    ports = node.input_ports
    if ports is None:
        sources = {
            name: RegistrySlotInputPortSource(source_kind="registry_slot", slot_id=name)
            for name in node.inputs
        }
        if len(sources) != len(node.inputs):
            raise ValueError("method_input_abi_join_not_exact")
    else:
        sources = dict(ports)
        projection = sorted(
            {source.slot_id for source in sources.values() if source.source_kind == "registry_slot"}
        )
        if node.inputs != projection:
            raise ValueError("method_input_registry_projection_not_exact")
    return MappingProxyType(sources)


def _registry_method_input_sources(
    node: ProgramNode, *, method_class: type[Any] | None = None
) -> Mapping[str, str]:
    """Resolve explicit ABI aliases; a method-output edge is not a registry slot."""
    ports = _stored_method_input_port_sources(node)
    if any(source.source_kind != "registry_slot" for source in ports.values()):
        raise ProgramNodeValidationError(
            "Method-output input is outside the prospective numerical profile",
            node_id=node.node_id,
            method_fqn=node.method_fqn,
            code="unsupported_method_output_input_observation_profile",
        )
    sources = {name: source.slot_id for name, source in ports.items()}
    if method_class is not None and set(sources) != {
        slot.name for slot in method_class.signature.input_slots
    }:
        raise ValueError("method_input_abi_join_not_exact")
    return MappingProxyType(sources)


def _validate_program_graph_method_input_profile(graph: ProgramGraph) -> None:
    """Refuse unsupported mapped carriers before dispatch or ambient fallback."""
    mapped = graph.schema_version == "0.3"
    for node in graph.nodes:
        ports = getattr(node, "input_ports", None)
        if node.node_kind == "method" and mapped:
            if ports is None:
                raise ValueError("method_input_map_required")
            _stored_method_input_port_sources(node)
        elif ports is not None:
            raise ValueError("method_input_map_profile_mismatch")


def read_program_graph_method_input_sources(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef,
    node_id: str,
    signature_input_slot_ids: tuple[str, ...],
) -> Mapping[str, str]:
    """Read stored ABI aliases without consulting the current method registry.

    The caller must independently bind ``program_ref`` and the recorded ABI
    input inventory to the selected actual execution. This reader establishes
    the immutable graph's mapping, not execution or provider completeness.

    Args:
        store: Exact stored ProgramGraph reader.
        program_ref: Selected graph identity bound by the stored execution.
        node_id: Actual stored method occurrence's graph node ID.
        signature_input_slot_ids: Local ABI names from that stored occurrence.

    Returns:
        Immutable ABI-local name to selected global registry slot mapping.

    Raises:
        ValueError: If the exact stored graph/input inventory does not match.
    """
    if (
        not isinstance(program_ref, ArtifactRef)
        or program_ref.kind != ProgramGraph.ARTIFACT_KIND
        or program_ref.media_type != ProgramGraph.ARTIFACT_MEDIA_TYPE
        or program_ref.manifest_profile_sha256 is None
        or type(node_id) is not str
        or not node_id
        or type(signature_input_slot_ids) is not tuple
        or len(signature_input_slot_ids) > 32
        or any(type(name) is not str or not name for name in signature_input_slot_ids)
        or len(set(signature_input_slot_ids)) != len(signature_input_slot_ids)
    ):
        raise ValueError("stored_method_input_source_inventory_invalid")
    graph = load_model(store, program_ref, ProgramGraph)
    _validate_program_graph_method_input_profile(graph)
    matches = [node for node in graph.nodes if node.node_id == node_id]
    if len(matches) != 1 or matches[0].node_kind != "method":
        raise ValueError("stored_method_input_source_node_mismatch")
    sources = _registry_method_input_sources(matches[0])
    if set(sources) != set(signature_input_slot_ids):
        raise ValueError("stored_method_input_source_abi_mismatch")
    return sources


def _prepare_method_call_observation(
    *,
    dispatcher: Any,
    node: ProgramNode,
    method_class: type[Any],
    state: Mapping[str, Any],
    step: int,
    plan_index: int,
    root_seed: int,
    step_key: jax.Array,
) -> tuple[PreparedProgramGraphMethodCall, Any]:
    """Use the same held backend preparation for prediction and actual calls."""
    prepared = dispatcher.prepare_call(
        method_class=method_class,
        signature=method_class.signature,
        state=state,
        params=node.method_params,
        seed=_seed_from_key(step_key),
    )
    numerical = prepared.numerical_call
    providers = {
        "runner_execute": prepared.runner_execute,
        "pure_step": numerical.pure_step,
        "default_rng": numerical.default_rng,
        "representation_call": numerical.representation_call,
        "restricted_selector": numerical.restricted_selector,
        "output_dematerializer": numerical.output_dematerializer,
    }
    if numerical.postprocessor is not None:
        providers["postprocessor"] = numerical.postprocessor
    if callable(numerical.output_projection):
        providers["custom_output_projection"] = numerical.output_projection
    row = PreparedProgramGraphMethodCall(
        plan_index=plan_index,
        node_id=node.node_id,
        step=step,
        method_fqn=numerical.signature.fqn,
        method_version=numerical.signature.version,
        method_abi_digest=numerical.signature.abi_digest(),
        input_slot_sources=_registry_method_input_sources(node, method_class=method_class),
        input_values=state,
        resolved_parameters=numerical.declared_params,
        root_seed=root_seed,
        seed=numerical.seed,
        key_words=_method_key_words(step_key),
        rng_state=numerical.rng_state,
        selected_call=numerical.pure_step,
        provider_callables=MappingProxyType(providers),
    )
    return row, prepared


def _validate_model_state_execution_context(
    store: CoreJSONArtifactStore,
    *,
    base_state: Any,
    base_ref: ArtifactRef | None,
    registry_bundle_ref: ArtifactRef | None,
    slot_registry: SlotRegistry,
    merge_registry: MergeRuleRegistry,
    model_state_context: ModelStatePatchContext | None,
) -> ModelStatePatchContext | None:
    """Keep the selected layout attached to the actual numerical state owner."""
    if model_state_context is None:
        if (
            getattr(base_state, "model_scalar_state", None) is not None
            or getattr(base_state, "model_agent_boolean_state", None) is not None
        ):
            raise ValueError("model_scalar_state_execution_context_required")
        if base_ref is not None and base_ref.manifest_profile_sha256 is not None:
            manifest = store.get_manifest(base_ref)
            schema = manifest.artifact_schema
            model_state_versions = {
                StateSnapshot.SCHEMA_MANIFEST_VERSION_BY_PAYLOAD_VERSION[version]
                for version in (
                    StateSnapshot.MODEL_SCALAR_STATE_SCHEMA_VERSION,
                    StateSnapshot.MODEL_STATE_SCHEMA_VERSION,
                )
            }
            if (
                schema.name == "polisyos.core.StateSnapshot"
                and schema.version in model_state_versions
            ):
                raise ValueError("model_scalar_state_execution_context_required")
        return None
    if type(model_state_context) is not ModelStatePatchContext:
        raise ValueError("model_scalar_state_execution_context_required")
    if base_ref is None or artifact_ref_identity_key(base_ref) != artifact_ref_identity_key(
        model_state_context.base_ref
    ):
        raise ValueError("model_scalar_state_execution_base_ref_mismatch")
    if registry_bundle_ref is None or artifact_ref_identity_key(
        registry_bundle_ref
    ) != artifact_ref_identity_key(model_state_context.registry_bundle_ref):
        raise ValueError("model_scalar_state_execution_registry_mismatch")
    model_state_context.require_opening_state()
    model_state_context.validate_inputs(
        slot_registry=slot_registry,
        merge_registry=merge_registry,
        base_state=base_state,
        store=store,
    )
    return model_state_context


def _model_state_contains_slot(
    model_state_context: ModelStatePatchContext | None, slot_id: str
) -> bool:
    """Resolve membership from the selected layout, never an array index guess."""
    return model_state_context is not None and model_state_context.has_registered_model_slot(
        slot_id
    )


def _read_model_state_slot(
    model_state_context: ModelStatePatchContext, slot_id: str
) -> np.ndarray | Any:
    """Read a selected registered slot, preserving absent Boolean rows as unknown."""
    if model_state_context.is_agent_boolean_slot(slot_id):
        values, present = model_state_context.read_agent_boolean_slot(slot_id)
        if not bool(np.all(present)):
            raise ValueError("model_agent_boolean_state_input_not_present")
        return values
    return model_state_context.read_slot(slot_id)


def _resolve_closed_world_method_inputs(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef | ArtifactID | str,
    exec_plan_ref: ArtifactRef | ArtifactID | str,
    program_graph: ProgramGraph,
    exec_plan: ExecPlan,
    registry_bundle_ref: ArtifactRef | None,
    input_bindings_ref: ArtifactRef | None,
    parameter_override_bundle_ref: ArtifactRef | None,
    step: int,
    expected_invocation: ProgramGraphInputInvocation | None,
    semantic_horizon_step: SemanticHorizonStepContext | None,
    model_state_context: ModelStatePatchContext | None = None,
) -> _ClosedWorldMethodInputs | None:
    """Resolve opt-in from the actual model, never from a caller's flag/map.

    Raw legacy graphs keep their established behavior. A model declaring ports
    must carry the selected compiler lineage and the persisted input owner;
    runtime registry objects supplied alongside it do not establish that basis.
    """
    from polisyos.foundry.data_plane.bindings import load_input_bindings
    from polisyos.foundry.execute.model_input_requirements import (
        program_graph_declares_model_input_ports,
        resolve_program_graph_input_declaration,
    )
    from polisyos.foundry.methods import get_registry, resolve_selected_method
    from polisyos.foundry.methods.types.checker import validate_registered_method_input

    if not program_graph_declares_model_input_ports(store, program_ref):
        if program_graph.schema_version == "0.3":
            raise ValueError("mapped_method_input_declared_model_required")
        if input_bindings_ref is not None and (
            load_input_bindings(store, input_bindings_ref).schema_version in {"1.4", "1.5"}
        ):
            raise ValueError("method_input_declared_model_required")
        return None
    if registry_bundle_ref is None:
        raise ValueError("model_input_registry_bundle_required")
    if input_bindings_ref is None:
        raise ValueError("model_input_bindings_required")
    graph_ref = _selected_typed_ref(store, program_ref, ProgramGraphRef)
    plan_ref = _selected_typed_ref(store, exec_plan_ref, ExecPlanRef)
    selected = resolve_program_graph_input_declaration(
        store,
        program_graph_ref=graph_ref,
        exec_plan_ref=plan_ref,
        registry_bundle_ref=registry_bundle_ref,
        loaded_plan=exec_plan,
    )
    if selected is None:
        raise ValueError("model_input_declaration_disappeared")
    registry_content = load_registry_bundle_content(store, registry_bundle_ref)
    bindings = load_input_bindings(store, input_bindings_ref)
    if model_state_context is not None and artifact_ref_identity_key(
        bindings.bound_state_snapshot_ref
    ) != artifact_ref_identity_key(model_state_context.base_ref):
        raise ValueError("model_scalar_state_execution_binding_base_mismatch")
    if bindings.resolved_binding_manifest_ref is None:
        raise ValueError("foundry_input_bindings_semantic_manifest_required")
    if (
        bindings.registry_bundle_ref.artifact_id != registry_bundle_ref.artifact_id
        or bindings.registry_bundle_ref.manifest_profile_sha256
        != registry_bundle_ref.manifest_profile_sha256
    ):
        raise ValueError("foundry_input_bindings_semantic_registry_mismatch")

    records = tuple(getattr(bindings, "selected_method_inputs", None) or ())
    values: Mapping[str, np.ndarray] = MappingProxyType({})
    notes: tuple[str, ...] = ()
    if bindings.schema_version in {"1.4", "1.5"}:
        from polisyos.foundry.data_plane.bindings import (
            reconcile_selected_method_input_bindings,
        )

        resolved = reconcile_selected_method_input_bindings(
            store,
            input_bindings_ref=input_bindings_ref,
            execute_request=ExecuteRequest(
                exec_plan_ref=plan_ref,
                input_bindings_ref=FoundryInputBindingsRef.model_validate(
                    input_bindings_ref.model_dump(mode="python")
                ),
                registry_bundle_ref=registry_bundle_ref,
                parameter_override_bundle_ref=(
                    None
                    if parameter_override_bundle_ref is None
                    else ParameterOverrideBundleRef.model_validate(
                        parameter_override_bundle_ref.model_dump(mode="python")
                    )
                ),
                return_selected_profile=True,
            ),
            effective_step=step,
            expected_invocation=expected_invocation,
            semantic_horizon_step=semantic_horizon_step,
        )
        records = resolved.records
        values = resolved.values
        notes = resolved.notes
    records_by_slot = {record.slot_id: record for record in records}
    if len(records_by_slot) != len(records) or set(values) != set(records_by_slot):
        raise ValueError("method_input_selected_inventory_mismatch")
    declared_ports = {
        port.slot_id: port
        for port in selected.declaration.ports
        if getattr(port, "carrier", "state_path") == "method_input"
    }
    if len(declared_ports) != sum(
        getattr(port, "carrier", "state_path") == "method_input"
        for port in selected.declaration.ports
    ):
        raise ValueError("method_input_port_slot_ambiguous")
    consumed: set[str] = set()
    method_fqns: set[str] = set()
    method_registry = get_registry()
    source_resolution = None
    if program_graph.schema_version == "0.3":
        from polisyos.foundry.compile.method_dataflow import (
            resolve_program_graph_method_input_sources,
        )

        source_resolution = resolve_program_graph_method_input_sources(
            program_graph,
            registry=method_registry,
            registry_content=registry_content,
            order=exec_plan.order or [node.node_id for node in program_graph.nodes],
            allow_method_output=True,
        )
    for node in program_graph.nodes:
        if node.node_kind != "method":
            continue
        if not node.method_fqn:
            raise ValueError("method_input_method_instance_profile_unsupported")
        method_class = resolve_selected_method(
            node.method_fqn, version=node.method_version, registry=method_registry
        )
        if method_class.signature.fqn in method_fqns and getattr(node, "input_ports", None) is None:
            raise ValueError("method_input_method_instance_profile_unsupported")
        method_fqns.add(method_class.signature.fqn)
        input_sources = (
            source_resolution.input_sources[node.node_id]
            if source_resolution is not None
            else _stored_method_input_port_sources(node)
        )
        if set(input_sources) != {slot.name for slot in method_class.signature.input_slots}:
            raise ValueError("method_input_abi_join_not_exact")
        _validate_closed_world_method_outputs(node, method_class)
        for input_slot_id, source in input_sources.items():
            if source.source_kind == "method_output":
                continue
            slot_id = source.slot_id
            slot = registry_content.slot_registry.slots.get(slot_id)
            if slot is None:
                raise ValueError("method_input_slot_unregistered")
            input_source = (
                model_state_context.resolve_input_source(
                    slot_id,
                    external_selected=slot_id in records_by_slot or slot_id in declared_ports,
                )
                if model_state_context is not None
                else ("state_path" if slot.state_path is not None else "external_selected")
            )
            layout_backed = input_source == "model_layout_slot"
            if input_source in {"state_path", "model_layout_slot"}:
                if slot_id in records_by_slot or (layout_backed and slot_id in declared_ports):
                    raise ValueError("method_input_shadows_state_slot")
                if layout_backed:
                    assert model_state_context is not None
                    _read_model_state_slot(model_state_context, slot_id)
                    validate_registered_method_input(
                        method_class.signature,
                        input_slot_id=input_slot_id,
                        registered_slot_id=slot_id,
                        registry=registry_content,
                    )
                continue
            validate_registered_method_input(
                method_class.signature,
                input_slot_id=input_slot_id,
                registered_slot_id=slot_id,
                registry=registry_content,
            )
            port = declared_ports.get(slot_id)
            record = records_by_slot.get(slot_id)
            if port is None or record is None:
                raise ValueError("method_input_unbound")
            if record.port_id != port.port_id:
                raise ValueError("method_input_port_binding_mismatch")
            consumed.add(slot_id)
    if consumed != set(records_by_slot):
        raise ValueError("method_input_selected_inventory_mismatch")
    return _ClosedWorldMethodInputs(
        registry=registry_content,
        values=values,
        records=MappingProxyType(records_by_slot),
        notes=notes,
        source_resolution=source_resolution,
    )


def _validate_closed_world_method_outputs(node: ProgramNode, method_class: type[Any]) -> None:
    """Require explicit patch authority before a declared method is invoked."""
    if node.outputs and (
        getattr(method_class.metadata, "side_effect_profile", None)
        is not SideEffectProfile.PATCH_EMISSION
    ):
        raise ProgramNodeValidationError(
            "Declared state outputs require a patch-emitting method",
            node_id=node.node_id,
            method_fqn=node.method_fqn,
            code="method_state_outputs_require_patch_emission",
        )


def _validated_method_patch_operations(
    store: CoreJSONArtifactStore,
    *,
    node: ProgramNode,
    method_class: type[Any],
    registry_bundle_ref: ArtifactRef | None,
    closed_world: _ClosedWorldMethodInputs | None,
    slot_registry: SlotRegistry,
    merge_registry: MergeRuleRegistry,
    model_state_context: ModelStatePatchContext | None = None,
) -> Mapping[str, str]:
    """Validate the actual registry and patch contract at both preparation seams."""
    if not getattr(method_class.signature, "patch_targets", ()):
        return MappingProxyType({})
    from polisyos.foundry.methods.patch_contracts import validate_method_patch_targets

    _validate_closed_world_method_outputs(node, method_class)
    if registry_bundle_ref is None:
        raise ProgramNodeValidationError(
            "Method patch contract requires a selected registry bundle",
            node_id=node.node_id,
            method_fqn=node.method_fqn,
            code="method_patch_registry_bundle_required",
        )
    registry = (
        closed_world.registry
        if closed_world is not None
        else load_registry_bundle_content(store, registry_bundle_ref)
    )
    if slot_registry != registry.slot_registry or merge_registry != registry.merge_registry:
        raise ProgramNodeValidationError(
            "Method patch execution registries differ from the selected bundle",
            node_id=node.node_id,
            method_fqn=node.method_fqn,
            code="method_patch_execution_registry_mismatch",
        )
    model_state_target_values: dict[str, np.ndarray] | None = None
    if model_state_context is not None:
        model_state_target_values = {}
        for contract in method_class.signature.patch_targets:
            target_id = node.method_params.get(contract.target_parameter)
            if isinstance(target_id, str) and _model_state_contains_slot(
                model_state_context, target_id
            ):
                model_state_target_values[target_id] = np.asarray(
                    _read_model_state_slot(model_state_context, target_id)
                )
    return validate_method_patch_targets(
        method_class.signature,
        params=node.method_params,
        declared_outputs=node.outputs,
        registry=registry,
        input_slot_sources=_registry_method_input_sources(node, method_class=method_class),
        model_state_layout=(
            None if model_state_context is None else model_state_context.bound_state.layout
        ),
        model_state_target_values=model_state_target_values,
    )


def _immutable_method_array(value: np.ndarray) -> np.ndarray:
    """Copy numeric data onto immutable bytes, preserving its exact dimensions."""
    if value.dtype.hasobject:
        raise ValueError("method_input_object_array_unsupported")
    return np.frombuffer(value.tobytes(order="C"), dtype=value.dtype).reshape(value.shape)


def _validate_closed_world_method_input_value(
    value: Any, *, node: ProgramNode, method_class: type[Any], slot: Any
) -> None:
    """Apply the existing ABI validator and refuse scalar/vector shape coercion."""
    shape, status = _runtime_slot_shape(value)
    rank = {SlotType.SCALAR: 0, SlotType.VECTOR: 1, SlotType.MATRIX: 2}.get(slot.slot_type)
    if rank is not None and (status != "captured" or shape is None or len(shape) != rank):
        raise ProgramNodeValidationError(
            "Declared method input shape differs from its ABI",
            node_id=node.node_id,
            method_fqn=node.method_fqn,
            slot_id=slot.name,
            code="method_input_abi_shape_mismatch",
        )
    try:
        validate_value_for_slot(slot, value, method_fqn=method_class.signature.fqn, label="input")
    except MethodContractError as error:
        raise ProgramNodeValidationError(
            "Declared method input violates its ABI",
            node_id=node.node_id,
            method_fqn=node.method_fqn,
            slot_id=slot.name,
            code="method_input_abi_value_mismatch",
        ) from error


def _materialize_exact_method_input_state(
    state: Any,
    *,
    node: ProgramNode,
    method_class: type[Any],
    slot_registry: SlotRegistry,
    closed_world: _ClosedWorldMethodInputs | None = None,
    model_state_context: ModelStatePatchContext | None = None,
    method_output_values: Mapping[str, np.ndarray] | None = None,
) -> Any:
    """Materialize exact declared aliases, retaining legacy identity joins only."""
    signature_input_slots = method_class.signature.input_slots
    if closed_world is not None:
        try:
            input_sources = (
                closed_world.source_resolution.input_sources[node.node_id]
                if closed_world.source_resolution is not None
                else _stored_method_input_port_sources(node)
            )
            if set(input_sources) != {slot.name for slot in signature_input_slots}:
                raise ValueError("method_input_abi_join_not_exact")
        except ValueError as error:
            raise ProgramNodeValidationError(
                "Method inputs do not exactly match the selected ABI",
                node_id=node.node_id,
                method_fqn=node.method_fqn,
                code="method_input_abi_join_not_exact",
            ) from error
        materialized: dict[str, Any] = {}
        signature_slots = {slot.name: slot for slot in signature_input_slots}
        for input_slot_id, source in input_sources.items():
            if source.source_kind == "method_output":
                if method_output_values is None or input_slot_id not in method_output_values:
                    raise ValueError("method_dataflow_actual_output_required")
                value = method_output_values[input_slot_id]
                _validate_closed_world_method_input_value(
                    value, node=node, method_class=method_class, slot=signature_slots[input_slot_id]
                )
                materialized[input_slot_id] = value
                continue
            slot_id = source.slot_id
            slot = slot_registry.slots.get(slot_id)
            if slot is None:
                raise ProgramNodeValidationError(
                    "Method input slot is not registered",
                    node_id=node.node_id,
                    slot_id=slot_id,
                    code="method_input_slot_unregistered",
                )
            input_source = (
                model_state_context.resolve_input_source(
                    slot_id, external_selected=slot_id in closed_world.values
                )
                if model_state_context is not None
                else ("state_path" if slot.state_path is not None else "external_selected")
            )
            if input_source == "state_path":
                if slot_id in closed_world.values:
                    raise ProgramNodeValidationError(
                        "Selected method input shadows a state-backed slot",
                        node_id=node.node_id,
                        slot_id=slot_id,
                        code="method_input_shadows_state_slot",
                    )
                value = get_state_path(state, slot.state_path)
                if isinstance(value, np.ndarray):
                    value = _immutable_method_array(value)
            elif input_source == "model_layout_slot":
                if slot_id in closed_world.values:
                    raise ProgramNodeValidationError(
                        "Selected method input shadows a model-state slot",
                        node_id=node.node_id,
                        slot_id=slot_id,
                        code="method_input_shadows_state_slot",
                    )
                assert model_state_context is not None
                value = _immutable_method_array(
                    np.asarray(_read_model_state_slot(model_state_context, slot_id))
                )
            else:
                if slot_id not in closed_world.values:
                    raise ProgramNodeValidationError(
                        "Selected method input is not bound",
                        node_id=node.node_id,
                        slot_id=slot_id,
                        code="method_input_unbound",
                    )
                value = _immutable_method_array(closed_world.values[slot_id])
                record = closed_world.records[slot_id]
                identity = _bounded_value_identity(value)
                digest, shape, dtype = selected_method_input_tensor_identity(record)
                if identity != (digest, shape, np.dtype(dtype).str):
                    raise ProgramNodeValidationError(
                        "Selected method argument differs from its persisted input",
                        node_id=node.node_id,
                        slot_id=slot_id,
                        code="method_input_argument_identity_mismatch",
                    )
            _validate_closed_world_method_input_value(
                value, node=node, method_class=method_class, slot=signature_slots[input_slot_id]
            )
            materialized[input_slot_id] = value
        return MappingProxyType(materialized)
    if len(signature_input_slots) > 32:
        return state
    signature_input_ids = {slot.name for slot in signature_input_slots}
    graph_input_ids = tuple(node.inputs)
    if (
        not signature_input_ids
        or not graph_input_ids
        or len(graph_input_ids) != len(signature_input_ids)
        or set(graph_input_ids) != signature_input_ids
        or len(set(graph_input_ids)) != len(graph_input_ids)
    ):
        return state

    materialized: dict[str, Any] = {}
    try:
        for slot_id in graph_input_ids:
            graph_slot = slot_registry.slots.get(slot_id)
            state_path = graph_slot.state_path if graph_slot is not None else None
            value = state
            for segment in (state_path or slot_id).split("."):
                if isinstance(value, Mapping) and segment in value:
                    value = value[segment]
                elif hasattr(value, segment):
                    value = getattr(value, segment)
                else:
                    raise KeyError(segment)
            materialized[slot_id] = value
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return state
    return materialized


def _verify_selected_method_argument_identities(
    state: Mapping[str, Any],
    *,
    node: ProgramNode,
    selected: _ClosedWorldMethodInputs,
) -> None:
    """Refuse a selected argument changed during a declared method invocation."""
    for input_slot_id, source in _stored_method_input_port_sources(node).items():
        if source.source_kind != "registry_slot":
            continue
        record = selected.records.get(source.slot_id)
        if record is None:
            continue
        digest, shape, dtype = selected_method_input_tensor_identity(record)
        expected = (digest, shape, np.dtype(dtype).str)
        if _bounded_value_identity(state[input_slot_id]) != expected:
            raise ProgramNodeValidationError(
                "Selected method argument changed during invocation",
                node_id=node.node_id,
                slot_id=input_slot_id,
                method_fqn=node.method_fqn,
                code="method_input_argument_mutated",
            )


def _bounded_array_metadata(value: Any) -> tuple[tuple[int, ...], np.dtype[Any], int, int] | None:
    """Read array metadata and enforce dimensions before any device transfer."""
    if not isinstance(value, (np.ndarray, np.generic, jax.Array)):
        return None
    shape = getattr(value, "shape", None)
    dtype = getattr(value, "dtype", None)
    if not isinstance(shape, tuple) or len(shape) > 4 or dtype is None:
        return None
    try:
        if any(type(size) is not int for size in shape):
            return None
        dims = tuple(shape)
        resolved_dtype = np.dtype(dtype)
        if (
            len(dims) > 4
            or any(size < 0 for size in dims)
            or resolved_dtype.hasobject
            or resolved_dtype.kind not in {"i", "u", "f", "b"}
        ):
            return None
        count = math.prod(dims) if dims else 1
        byte_count = count * resolved_dtype.itemsize
        if (
            count > _MAX_METHOD_CAPTURE_ARRAY_ELEMENTS
            or byte_count > _MAX_METHOD_PRESTATE_HASH_BYTES
        ):
            return None
        return dims, resolved_dtype, count, byte_count
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _bounded_array_value(value: Any, *, max_bytes: int) -> np.ndarray | None:
    """Copy one supported NumPy/JAX value only after metadata and byte preflight."""
    metadata = _bounded_array_metadata(value)
    if metadata is None:
        return None
    shape, dtype, _count, byte_count = metadata
    if byte_count > max_bytes:
        return None
    try:
        array = np.asarray(jax.device_get(value))
        if array.shape != shape or array.dtype != dtype or array.dtype.hasobject:
            return None
        if array.nbytes != byte_count:
            return None
        copied = np.array(array, copy=True, order="C")
        if copied.dtype.kind == "f" and not np.isfinite(copied).all():
            return None
        return copied
    except (TypeError, ValueError, OverflowError, RuntimeError, RecursionError):
        return None


def _bounded_method_input_arrays(
    state: Any,
    *,
    slot_ids: tuple[str, ...],
    require_vectors: bool,
    max_bytes: int = _MAX_METHOD_METRIC_INPUT_CAPTURE_BYTES,
) -> dict[str, np.ndarray] | None:
    """Preflight a flat method input map before transferring or copying arrays."""
    if (
        not isinstance(state, Mapping)
        or len(slot_ids) == 0
        or len(slot_ids) > 32
        or len(set(slot_ids)) != len(slot_ids)
        or any(type(slot_id) is not str or not slot_id for slot_id in slot_ids)
        or len(state) != len(slot_ids)
        or set(state) != set(slot_ids)
    ):
        return None
    metadata_by_slot: dict[str, tuple[tuple[int, ...], np.dtype[Any], int, int]] = {}
    total_bytes = 0
    total_elements = 0
    for slot_id in slot_ids:
        metadata = _bounded_array_metadata(state[slot_id])
        if metadata is None:
            return None
        shape, _dtype, count, byte_count = metadata
        if require_vectors and (len(shape) != 1 or count == 0):
            return None
        total_bytes += byte_count
        total_elements += count
        if (
            total_bytes > min(max_bytes, _MAX_METHOD_METRIC_INPUT_CAPTURE_BYTES)
            or total_elements > _MAX_METHOD_CAPTURE_ARRAY_ELEMENTS
        ):
            return None
        metadata_by_slot[slot_id] = metadata
    arrays: dict[str, np.ndarray] = {}
    for slot_id in sorted(slot_ids):
        value = _bounded_array_value(
            state[slot_id],
            max_bytes=metadata_by_slot[slot_id][3],
        )
        if value is None:
            return None
        arrays[slot_id] = value
    return arrays


def _array_identity_bytes(value: np.ndarray) -> memoryview | None:
    """Expose bounded C-order numeric bytes without an avoidable array copy."""
    metadata = _bounded_array_metadata(value)
    if metadata is None:
        return None
    if value.dtype.kind == "f" and not np.isfinite(value).all():
        return None
    try:
        array = value if value.flags.c_contiguous else np.ascontiguousarray(value)
        return memoryview(array).cast("B")
    except (TypeError, ValueError, BufferError):
        return None


def _method_dispatch_input_identity(arrays: Mapping[str, np.ndarray]) -> str:
    """Hash the exact flat method input mapping with a replayable domain-separated rule."""
    digest = hashlib.sha256()
    digest.update(_METHOD_PRESTATE_IDENTITY_DOMAIN)
    for slot_id in sorted(arrays):
        value = arrays[slot_id]
        raw = _array_identity_bytes(value)
        if raw is None:
            raise ValueError("method_dispatch_input_identity_not_bounded")
        slot_bytes = slot_id.encode("utf-8")
        dtype_bytes = value.dtype.str.encode("ascii")
        shape_bytes = json.dumps(value.shape, separators=(",", ":")).encode("ascii")
        for part in (slot_bytes, dtype_bytes, shape_bytes):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def _bounded_value_identity(value: Any) -> tuple[str, tuple[int, ...], str] | None:
    """Return a bounded array identity without coercing lists or unknown values."""
    if isinstance(value, np.ndarray):
        array = value
        if _bounded_array_metadata(array) is None:
            return None
    else:
        array = _bounded_array_value(value, max_bytes=_MAX_METHOD_PRESTATE_HASH_BYTES)
        if array is None:
            return None
    raw = _array_identity_bytes(array)
    if raw is None:
        return None
    from polisyos.foundry.data_plane.selected_tensors import selected_tensor_value_sha256

    shape = tuple(int(size) for size in array.shape)
    digest = selected_tensor_value_sha256(array.dtype, shape, raw)
    return digest, shape, array.dtype.str


def _method_input_slot_values(
    state: Any,
    method_class: type[Any],
    *,
    input_arrays: dict[str, np.ndarray] | None,
) -> tuple[MethodExecutionInputSlot, ...]:
    """Record exact input identities only from the preflighted actual dispatch map."""
    signature_slots = method_class.signature.input_slots
    if len(signature_slots) > 32:
        return ()
    values: list[MethodExecutionInputSlot] = []
    for slot in sorted(signature_slots, key=lambda item: item.name):
        if input_arrays is None or slot.name not in input_arrays:
            values.append(
                MethodExecutionInputSlot(
                    slot_id=slot.name,
                    status="not_established",
                    limitation="method_input_slot_map_not_bounded_or_not_exact",
                )
            )
            continue
        value = input_arrays[slot.name]
        identity = _bounded_value_identity(value)
        if identity is None:
            values.append(
                MethodExecutionInputSlot(
                    slot_id=slot.name,
                    status="not_established",
                    runtime_type=f"{type(value).__module__}.{type(value).__qualname__}",
                    limitation="method_input_slot_content_identity_unavailable_or_over_bound",
                )
            )
            continue
        value_sha256, shape, dtype = identity
        values.append(
            MethodExecutionInputSlot(
                slot_id=slot.name,
                status="captured",
                value_sha256=value_sha256,
                runtime_type=f"{type(value).__module__}.{type(value).__qualname__}",
                runtime_shape=shape,
                runtime_dtype=dtype,
            )
        )
    return tuple(values)


def _capture_method_metric_dispatch_inputs(
    store: CoreJSONArtifactStore,
    *,
    capture: MethodExecutionCapture,
    occurrence_id: str,
    invocation_id: str,
    node_id: str,
    step: int,
    state: Any,
    input_arrays: dict[str, np.ndarray] | None,
    method_class: type[Any],
    binding: MethodMetricBinding | None,
    prestate_identity: str | None,
    source_state_ref: ArtifactRef | None,
) -> tuple[
    tuple[MethodExecutionInputSlot, ...],
    tuple[MethodExecutionInputRole, ...],
    MethodMetricInputCaptureRef | None,
    Literal["captured", "not_established", "not_required"],
    str | None,
    StateSnapshotRef | None,
]:
    """Persist one bounded current-input snapshot and its registered-law metadata."""
    is_registered_ex_ante = (
        binding is not None
        and binding.availability == "available"
        and binding.law_id == METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_ID
        and registered_method_metric_semantics_match(
            binding.law_id, binding.semantics, method_fqn=binding.method_fqn
        )
    )
    if not is_registered_ex_ante or binding is None or binding.semantics is None:
        return (
            _method_input_slot_values(state, method_class, input_arrays=input_arrays),
            (),
            None,
            "not_required",
            None,
            None,
        )

    expected_input_slots = tuple(sorted(slot.name for slot in method_class.signature.input_slots))
    if expected_input_slots != ("baseline", "scenario"):
        return (
            _method_input_slot_values(state, method_class, input_arrays=input_arrays),
            (),
            None,
            "not_established",
            "method_metric_registered_input_set_mismatch",
            None,
        )
    arrays = input_arrays
    if arrays is None or set(arrays) != set(expected_input_slots):
        return (
            _method_input_slot_values(state, method_class, input_arrays=input_arrays),
            (),
            None,
            "not_established",
            "method_metric_required_input_unavailable_or_over_bound",
            None,
        )
    actual_identity = _method_dispatch_input_identity(arrays)
    if prestate_identity is None or prestate_identity != actual_identity:
        return (
            _method_input_slot_values(arrays, method_class, input_arrays=arrays),
            (),
            None,
            "not_established",
            "method_prestate_identity_not_reconciled",
            None,
        )

    signature_slots = {slot.name: slot for slot in method_class.signature.input_slots}
    captured_slots: list[MethodMetricInputCaptureSlot] = []
    input_slot_rows: list[MethodExecutionInputSlot] = []
    for slot_id in expected_input_slots:
        array = arrays[slot_id]
        value_sha256, shape, dtype = _bounded_value_identity(array) or (None, None, None)
        if value_sha256 is None or shape is None or dtype is None:
            return (
                _method_input_slot_values(arrays, method_class, input_arrays=arrays),
                (),
                None,
                "not_established",
                "method_metric_required_input_identity_unavailable",
                None,
            )
        slot = signature_slots[slot_id]
        source_unit = MethodMetricSourceUnit(
            dimension=slot.unit.dimension,
            symbol=slot.unit.symbol,
            scale=float(slot.unit.scale),
        )
        captured_slots.append(
            MethodMetricInputCaptureSlot(
                slot_id=slot_id,
                dtype=dtype,
                shape=shape,
                value_sha256=value_sha256,
                unit=source_unit,
            )
        )
        input_slot_rows.append(
            MethodExecutionInputSlot(
                slot_id=slot_id,
                status="captured",
                value_sha256=value_sha256,
                runtime_type=f"{type(state[slot_id]).__module__}.{type(state[slot_id]).__qualname__}",
                runtime_shape=shape,
                runtime_dtype=dtype,
            )
        )
    captured_by_id = {item.slot_id: item for item in captured_slots}
    role_values = tuple(
        MethodExecutionInputRole(
            role_id=role.role_id,
            slot_id=role.method_input_slot_id,
            value_sha256=captured_by_id[role.method_input_slot_id].value_sha256,
        )
        for role in binding.semantics.input_roles
    )

    snapshot_inputs = (
        [artifact_input_ref(source_state_ref, role="dispatch_origin_state")]
        if source_state_ref is not None
        and source_state_ref.kind == "foundry.state_snapshot"
        and source_state_ref.manifest_profile_sha256 is not None
        else []
    )
    try:
        persisted_snapshot_ref = put_state_snapshot(
            store,
            state=arrays,
            step=step,
            inputs=snapshot_inputs,
            return_selected_profile=True,
        )
        selected_prestate_ref = _selected_typed_ref(
            store,
            persisted_snapshot_ref,
            StateSnapshotRef,
        )
        payload = MethodMetricInputCapturePayload(
            program_graph_ref=capture.program_graph_ref,
            exec_plan_ref=capture.exec_plan_ref,
            method_metric_binding_set_ref=capture.method_metric_binding_set_ref,
            occurrence_id=occurrence_id,
            invocation_id=invocation_id,
            node_id=node_id,
            prestate_identity_algorithm=_METHOD_PRESTATE_IDENTITY_ALGORITHM,
            prestate_identity_sha256=actual_identity,
            pre_dispatch_state_ref=selected_prestate_ref,
            slots=tuple(captured_slots),
        )
        payload_bytes = json.dumps(
            payload.model_dump(mode="json"),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(payload_bytes) > 65536:
            raise ValueError("method_metric_input_capture_metadata_exceeds_byte_limit")
        ref = store.put_json(
            payload,
            PutOptions(
                kind=MethodMetricInputCapturePayload.ARTIFACT_KIND,
                media_type=MethodMetricInputCapturePayload.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=MethodMetricInputCapturePayload.ARTIFACT_SCHEMA_NAME,
                    version=MethodMetricInputCapturePayload.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=[
                    artifact_input_ref(capture.program_graph_ref, role="program_graph"),
                    artifact_input_ref(capture.exec_plan_ref, role="exec_plan"),
                    artifact_input_ref(
                        capture.method_metric_binding_set_ref,
                        role="method_metric_binding_set",
                    ),
                    artifact_input_ref(selected_prestate_ref, role="pre_dispatch_state"),
                ],
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        selected_capture_ref = _selected_typed_ref(store, ref, MethodMetricInputCaptureRef)
    except Exception as exc:
        return (
            tuple(input_slot_rows),
            role_values,
            None,
            "not_established",
            f"method_metric_input_capture_persistence_failed:{type(exc).__name__}",
            None,
        )
    return (
        tuple(input_slot_rows),
        role_values,
        selected_capture_ref,
        "captured",
        None,
        selected_prestate_ref,
    )


def _bounded_method_prestate_identity(state: Any) -> str | None:
    """Hash a flat, bounded method input mapping before recording its provenance."""
    if not isinstance(state, Mapping) or len(state) == 0 or len(state) > 32:
        return None
    slot_ids = tuple(sorted(state))
    if any(type(slot_id) is not str for slot_id in slot_ids):
        return None
    arrays = _bounded_method_input_arrays(state, slot_ids=slot_ids, require_vectors=False)
    return None if arrays is None else _method_dispatch_input_identity(arrays)


def _method_key_words(step_key: jax.Array) -> tuple[int, ...]:
    """Return the bounded exact integer words of the dispatched JAX key."""
    try:
        words = np.asarray(jax.random.key_data(step_key)).reshape(-1)
        return tuple(int(word) for word in words)
    except (AttributeError, TypeError, ValueError, OverflowError, RuntimeError):
        return ()


def _dispatch_record_with_updates(
    planned: MethodExecutionDispatchRecord,
    **updates: Any,
) -> MethodExecutionDispatchRecord:
    """Validate a terminal dispatch record while retaining planned facts."""
    payload = planned.model_dump(mode="python")
    payload.update(updates)
    return MethodExecutionDispatchRecord.model_validate(payload)


def _successful_method_dispatch_record(
    planned: MethodExecutionDispatchRecord,
    *,
    started_at: datetime,
    started_counter: float,
    method_seed: int,
    key_words: tuple[int, ...],
    root_seed: int,
    step: int,
    prestate_identity: str | None,
    input_state_ref: StateSnapshotRef | None,
    source_state_ref: ArtifactRef | None,
    method_class: type[Any],
    method_result: Any,
    input_slot_values: tuple[MethodExecutionInputSlot, ...],
    input_role_values: tuple[MethodExecutionInputRole, ...],
    metric_input_capture_ref: MethodMetricInputCaptureRef | None,
    metric_input_capture_status: Literal["captured", "not_established", "not_required"],
    metric_input_capture_limitation: str | None,
    dispatch_completed_at: datetime | None = None,
    dispatch_elapsed_ms: float | None = None,
) -> MethodExecutionDispatchRecord:
    """Reconcile graph seed, runner identity, timing, and dispatcher trace."""
    completed_at = dispatch_completed_at or datetime.now(UTC)
    reproducibility = method_result.reproducibility
    artifacts = method_result.artifacts if isinstance(method_result.artifacts, Mapping) else {}
    raw_trace = artifacts.get("dispatch_trace")
    trace = raw_trace if isinstance(raw_trace, Mapping) else {}
    requested_backend = trace.get("requested_backend")
    selected_backend = trace.get("selected_backend")
    raw_attempts = trace.get("attempts")
    attempts: list[MethodExecutionBackendAttempt] = []
    trace_valid = (
        isinstance(requested_backend, str)
        and isinstance(selected_backend, str)
        and isinstance(raw_attempts, list)
        and 0 < len(raw_attempts) <= 32
    )
    if trace_valid and isinstance(raw_attempts, list):
        for attempt in raw_attempts:
            if (
                not isinstance(attempt, Mapping)
                or not isinstance(attempt.get("backend"), str)
                or not isinstance(attempt.get("outcome"), str)
            ):
                trace_valid = False
                attempts = []
                break
            attempts.append(
                MethodExecutionBackendAttempt(
                    backend=attempt["backend"],
                    outcome=attempt["outcome"],
                )
            )
        if trace_valid:
            terminal_attempt = attempts[-1]
            trace_valid = (
                terminal_attempt.outcome == "success"
                and terminal_attempt.backend == selected_backend
            )
    if not trace_valid:
        requested_backend = planned.requested_backend
        selected_backend = None
        attempts = []
    actual_backend = getattr(reproducibility.backend, "value", None)
    backend_status = (
        "not_established"
        if not trace_valid or not isinstance(actual_backend, str)
        else "reconciled"
        if actual_backend == selected_backend
        else "mismatch"
    )
    runner_seed = reproducibility.seed
    seed_status: Literal["reconciled", "mismatch", "not_established", "not_started"] = (
        "not_established"
        if runner_seed is None
        else "reconciled"
        if int(runner_seed) == method_seed
        else "mismatch"
    )
    fallback_status: Literal["fell_back", "not_fell_back", "not_established", "not_started"]
    if not trace_valid:
        fallback_status = "not_established"
    elif any(attempt.outcome != "success" for attempt in attempts[:-1]):
        fallback_status = "fell_back"
    else:
        fallback_status = "not_fell_back"
    has_selected_prestate = (
        prestate_identity is not None
        and input_state_ref is not None
        and input_state_ref.manifest_profile_sha256 is not None
    )
    input_status = "captured" if has_selected_prestate else "not_established"
    input_limitation = (
        None
        if has_selected_prestate
        else "method_prestate_selected_snapshot_or_content_identity_unavailable"
    )
    actual_prestate_ref = (
        StateSnapshotRef.model_validate(input_state_ref.model_dump(mode="python"))
        if has_selected_prestate and input_state_ref is not None
        else None
    )
    source_ref = None
    if (
        source_state_ref is not None
        and source_state_ref.kind == "foundry.state_snapshot"
        and source_state_ref.manifest_profile_sha256 is not None
    ):
        source_ref = StateSnapshotRef.model_validate(source_state_ref.model_dump(mode="python"))
    timing = method_result.timing
    return _dispatch_record_with_updates(
        planned,
        outcome="succeeded",
        started_at=started_at,
        completed_at=completed_at,
        dispatch_elapsed_ms=(
            max((time.perf_counter() - started_counter) * 1000.0, 0.0)
            if dispatch_elapsed_ms is None
            else max(float(dispatch_elapsed_ms), 0.0)
        ),
        runner_wall_time_ms=float(timing.wall_time_ms),
        runner_cpu_time_ms=(None if timing.cpu_time_ms is None else float(timing.cpu_time_ms)),
        runner_compile_time_ms=(
            None if timing.compile_time_ms is None else float(timing.compile_time_ms)
        ),
        input_state_ref=actual_prestate_ref,
        input_state_relation=(
            "current_visible_state" if has_selected_prestate else "not_established"
        ),
        input_state_identity_algorithm=(
            _METHOD_PRESTATE_IDENTITY_ALGORITHM if has_selected_prestate else None
        ),
        input_state_identity_sha256=prestate_identity if has_selected_prestate else None,
        input_state_source_ref=source_ref,
        input_state_status=input_status,
        input_state_limitation=input_limitation,
        input_slot_values=input_slot_values,
        input_role_values=input_role_values,
        method_metric_input_capture_ref=metric_input_capture_ref,
        method_metric_input_capture_status=metric_input_capture_status,
        method_metric_input_capture_limitation=metric_input_capture_limitation,
        signature_output_slot_ids=planned.signature_output_slot_ids,
        root_seed=root_seed,
        step=step,
        method_key_words=key_words,
        method_seed=method_seed,
        reproducibility_seed=None if runner_seed is None else int(runner_seed),
        seed_status=seed_status,
        rng_state_status="runner_rng_state_not_retained",
        requested_backend=(requested_backend if isinstance(requested_backend, str) else None),
        selected_backend=(selected_backend if isinstance(selected_backend, str) else None),
        actual_backend=actual_backend if isinstance(actual_backend, str) else None,
        backend_selection_reason=(
            trace.get("selection_reason")
            if isinstance(trace.get("selection_reason"), str)
            else None
        ),
        backend_identity_status=backend_status,
        backend_attempts=tuple(attempts),
        backend_trace_status="captured" if trace_valid else "not_established",
        fallback_status=fallback_status,
    )


def _failed_method_dispatch_record(
    planned: MethodExecutionDispatchRecord,
    *,
    started_at: datetime,
    started_counter: float,
    method_seed: int | None,
    key_words: tuple[int, ...],
    root_seed: int,
    step: int,
    prestate_identity: str | None,
    input_state_ref: StateSnapshotRef | None,
    source_state_ref: ArtifactRef | None,
    method_class: type[Any],
    error: Exception,
    input_slot_values: tuple[MethodExecutionInputSlot, ...],
    input_role_values: tuple[MethodExecutionInputRole, ...],
    metric_input_capture_ref: MethodMetricInputCaptureRef | None,
    metric_input_capture_status: Literal["captured", "not_established", "not_required"],
    metric_input_capture_limitation: str | None,
    dispatch_completed_at: datetime | None = None,
    dispatch_elapsed_ms: float | None = None,
) -> MethodExecutionDispatchRecord:
    """Record a failed invocation without inventing dispatcher observations."""
    completed_at = dispatch_completed_at or datetime.now(UTC)
    has_selected_prestate = (
        prestate_identity is not None
        and input_state_ref is not None
        and input_state_ref.manifest_profile_sha256 is not None
    )
    input_status = "captured" if has_selected_prestate else "not_established"
    input_limitation = (
        None
        if has_selected_prestate
        else "method_prestate_selected_snapshot_or_content_identity_unavailable"
    )
    actual_prestate_ref = (
        StateSnapshotRef.model_validate(input_state_ref.model_dump(mode="python"))
        if has_selected_prestate and input_state_ref is not None
        else None
    )
    source_ref = None
    if (
        source_state_ref is not None
        and source_state_ref.kind == "foundry.state_snapshot"
        and source_state_ref.manifest_profile_sha256 is not None
    ):
        source_ref = StateSnapshotRef.model_validate(source_state_ref.model_dump(mode="python"))
    message = str(error).encode("utf-8", errors="replace")
    return _dispatch_record_with_updates(
        planned,
        outcome="failed",
        started_at=started_at,
        completed_at=completed_at,
        dispatch_elapsed_ms=(
            max((time.perf_counter() - started_counter) * 1000.0, 0.0)
            if dispatch_elapsed_ms is None
            else max(float(dispatch_elapsed_ms), 0.0)
        ),
        input_state_ref=actual_prestate_ref,
        input_state_relation=(
            "current_visible_state" if has_selected_prestate else "not_established"
        ),
        input_state_identity_algorithm=(
            _METHOD_PRESTATE_IDENTITY_ALGORITHM if has_selected_prestate else None
        ),
        input_state_identity_sha256=prestate_identity if has_selected_prestate else None,
        input_state_source_ref=source_ref,
        input_state_status=input_status,
        input_state_limitation=input_limitation,
        input_slot_values=input_slot_values,
        input_role_values=input_role_values,
        method_metric_input_capture_ref=metric_input_capture_ref,
        method_metric_input_capture_status=metric_input_capture_status,
        method_metric_input_capture_limitation=metric_input_capture_limitation,
        signature_output_slot_ids=planned.signature_output_slot_ids,
        root_seed=root_seed,
        step=step,
        method_key_words=key_words,
        method_seed=method_seed,
        seed_status="not_established",
        rng_state_status="runner_rng_state_not_retained",
        backend_identity_status="not_established",
        backend_trace_status="not_established",
        fallback_status="not_established",
        failure_type=f"{type(error).__module__}.{type(error).__qualname__}",
        failure_message_sha256=hashlib.sha256(message).hexdigest(),
        limitations=tuple(
            dict.fromkeys((*planned.limitations, "dispatcher_failure_trace_not_emitted"))
        ),
    )


def _declared_method_slot_type_name(slot: Any | None) -> str | None:
    """Encode a declared slot type with its stable ABI enum identity."""
    if slot is None:
        return None
    return slot.slot_type.name


def _planned_returned_slots(
    method_class: type[Any] | None,
) -> list[MethodExecutionReturnedSlot]:
    """Inventory ABI outputs only when the full declaration fits the cap."""
    if method_class is None:
        return []
    declared = method_class.signature.output_slots
    if len(declared) > _MAX_METHOD_RETURNED_SLOTS:
        return []
    return [
        MethodExecutionReturnedSlot(
            slot_id=slot.name,
            declared_by_signature=True,
            declared_slot_type=_declared_method_slot_type_name(slot),
            declared_shape=tuple(str(dimension)[:128] for dimension in slot.shape[:4]),
            returned="not_returned",
            runtime_shape_status="not_returned",
            codec_status="not_returned",
            retention_status="not_emitted",
            limitation="method_invocation_not_completed",
        )
        for slot in sorted(declared, key=lambda item: item.name)
    ]


def _planned_method_dispatch(
    *,
    node: Any | None,
    method_class: type[Any] | None,
    method_identity: _MethodExecutionIdentity,
    metric_input_capture_required: bool,
) -> MethodExecutionDispatchRecord:
    """Create a terminally honest not-run record before a graph invocation."""
    parameter_values, parameter_limitation, parameter_count, parameter_limit = (
        _method_parameter_values(node, method_class)
    )
    requested_backend = None
    signature_input_slot_ids: tuple[str, ...] = ()
    signature_output_slot_ids: tuple[str, ...] = ()
    signature_parameter_names: tuple[str, ...] = ()
    signature_input_count: int | None = None
    signature_output_count: int | None = None
    signature_parameter_count: int | None = None
    raw_graph_inputs = getattr(node, "inputs", ()) or ()
    graph_input_count = len(raw_graph_inputs)
    graph_input_ids = tuple(raw_graph_inputs) if graph_input_count <= 32 else ()
    if method_class is not None:
        signature = method_class.signature
        requested_backend = signature.backend.value
        signature_input_count = len(signature.input_slots)
        signature_output_count = len(signature.output_slots)
        signature_parameter_count = len(signature.parameters)
        if signature_input_count <= 32:
            signature_input_slot_ids = tuple(sorted(item.name for item in signature.input_slots))
        if signature_output_count <= _MAX_METHOD_RETURNED_SLOTS:
            signature_output_slot_ids = tuple(sorted(item.name for item in signature.output_slots))
        if signature_parameter_count <= _MAX_METHOD_PARAMETER_COUNT:
            signature_parameter_names = tuple(sorted(item.name for item in signature.parameters))
    elif node is not None and node.node_kind == "method":
        requested_backend = None
    limitations = []
    if parameter_limitation:
        limitations.append(parameter_limitation)
    if graph_input_count > 32:
        limitations.append("graph_input_inventory_exceeds_capture_limit")
    if signature_input_count is not None and signature_input_count > 32:
        limitations.append("method_signature_input_inventory_exceeds_capture_limit")
    if signature_output_count is not None and signature_output_count > _MAX_METHOD_RETURNED_SLOTS:
        limitations.append("method_signature_output_inventory_exceeds_capture_limit")
    if (
        signature_parameter_count is not None
        and signature_parameter_count > _MAX_METHOD_PARAMETER_COUNT
    ):
        limitations.append("method_signature_parameter_inventory_exceeds_capture_limit")
    identity_limitation = method_identity.get("limitation")
    if identity_limitation:
        limitations.append(identity_limitation)
    return MethodExecutionDispatchRecord(
        outcome="not_run",
        method_metric_input_capture_status=(
            "not_started" if metric_input_capture_required else "not_required"
        ),
        input_state_status="not_started",
        graph_input_ids=graph_input_ids,
        graph_input_inventory_observed_count=graph_input_count,
        graph_input_inventory_limit=32,
        signature_input_slot_ids=signature_input_slot_ids,
        signature_output_slot_ids=signature_output_slot_ids,
        signature_parameter_names=signature_parameter_names,
        signature_input_inventory_observed_count=signature_input_count,
        signature_input_inventory_limit=32,
        signature_output_inventory_observed_count=signature_output_count,
        signature_output_inventory_limit=_MAX_METHOD_RETURNED_SLOTS,
        signature_parameter_inventory_observed_count=signature_parameter_count,
        signature_parameter_inventory_limit=_MAX_METHOD_PARAMETER_COUNT,
        parameter_values=parameter_values,
        parameter_resolution_status=("not_established" if parameter_limitation else "captured"),
        parameter_resolution_limitation=parameter_limitation,
        parameter_inventory_observed_count=parameter_count,
        parameter_inventory_limit=parameter_limit,
        seed_status="not_started",
        rng_state_status="not_started",
        requested_backend=requested_backend,
        backend_identity_status="not_started",
        backend_trace_status="not_started",
        fallback_status="not_started",
        limitations=tuple(dict.fromkeys(limitations)),
    )


def _planned_method_occurrence(
    *,
    occurrence_id: str,
    invocation_id: str,
    plan_index: int,
    node: Any | None,
    node_id: str,
    method_identity: _MethodExecutionIdentity | None,
    method_class: type[Any] | None,
    selected_slot_ids: tuple[str, ...],
    metric_input_capture_required: bool,
) -> MethodExecutionOccurrence:
    """Predeclare a plan position before execution, including unresolved nodes."""
    node_kind = node.node_kind if node is not None else "unknown"
    if node_kind not in {"method", "mechanism", "op"}:
        node_kind = "unknown"
    method_fqn = (method_identity or {}).get("method_fqn") if node_kind == "method" else None
    if node_kind == "method" and method_fqn is None and node is not None:
        method_fqn = node.method_fqn
    identity = method_identity or {}
    limitations = []
    identity_limitation = identity.get("limitation")
    if node_kind == "method" and identity_limitation:
        limitations.append(identity_limitation)
    slots = [
        MethodExecutionOutputSlot(
            slot_id=slot_id,
            status="not_emitted",
            limitation="method_invocation_not_completed",
        )
        for slot_id in (selected_slot_ids if node_kind == "method" else ())
    ]
    dispatch = (
        _planned_method_dispatch(
            node=node,
            method_class=method_class,
            method_identity=identity,
            metric_input_capture_required=metric_input_capture_required,
        )
        if node_kind == "method"
        else None
    )
    returned_slots = _planned_returned_slots(method_class) if node_kind == "method" else []
    declared_output_count = (
        None
        if node_kind != "method" or method_class is None
        else len(method_class.signature.output_slots)
    )
    returned_inventory_status = (
        "not_established"
        if declared_output_count is not None and declared_output_count > _MAX_METHOD_RETURNED_SLOTS
        else "not_started"
    )
    return MethodExecutionOccurrence(
        occurrence_id=occurrence_id,
        invocation_id=invocation_id,
        plan_index=plan_index,
        node_id=node_id,
        node_kind=node_kind,
        status="planned",
        method_fqn=method_fqn,
        method_version=identity.get("method_version"),
        method_abi_digest=identity.get("method_abi_digest"),
        method_abi_digest_algorithm=identity.get("method_abi_digest_algorithm"),
        method_build_digest=identity.get("method_build_digest"),
        method_build_digest_scope=identity.get("method_build_digest_scope"),
        output_slots=slots,
        returned_slots=returned_slots,
        returned_slot_inventory_status=returned_inventory_status,
        returned_slot_inventory_limitation=(
            "method_signature_output_inventory_exceeds_capture_limit"
            if returned_inventory_status == "not_established"
            else None
        ),
        returned_slot_inventory_observed_count=declared_output_count,
        returned_slot_inventory_limit=(
            _MAX_METHOD_RETURNED_SLOTS if node_kind == "method" else None
        ),
        dispatch=dispatch,
        limitations=tuple(limitations),
    )


def _runtime_slot_shape(
    value: Any,
) -> tuple[tuple[int, ...] | None, Literal["captured", "not_established"]]:
    """Read runtime shape metadata without converting or copying output arrays."""
    shape = getattr(value, "shape", None)
    if shape is not None:
        try:
            if not isinstance(shape, tuple) or len(shape) > 4:
                return None, "not_established"
            if any(type(dimension) is not int for dimension in shape):
                return None, "not_established"
            dims = tuple(shape)
            if (
                all(dimension >= 0 for dimension in dims)
                and math.prod(dims) <= _MAX_METHOD_CAPTURE_ARRAY_ELEMENTS
            ):
                return dims, "captured"
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None, "not_established"
    if isinstance(value, (int, float, bool, str, bytes, type(None), np.generic)):
        return (), "captured"
    if type(value) in {list, tuple}:
        inspected = 0

        def walk(item: Any, depth: int = 0) -> tuple[int, ...] | None:
            nonlocal inspected
            if inspected >= 4096 or depth > 32:
                return None
            inspected += 1
            if type(item) not in {list, tuple}:
                return ()
            child_count = len(item)
            if child_count > min(_MAX_METHOD_RETURNED_SLOTS, 4096 - inspected):
                return None
            child_shapes: list[tuple[int, ...]] = []
            for index in range(child_count):
                if inspected >= 4096:
                    return None
                child_shape = walk(item[index], depth + 1)
                if child_shape is None:
                    return None
                child_shapes.append(child_shape)
            if child_shapes and any(shape != child_shapes[0] for shape in child_shapes[1:]):
                return None
            return (child_count,) + (child_shapes[0] if child_shapes else ())

        resolved = walk(value)
        return (resolved, "captured") if resolved is not None else (None, "not_established")
    return None, "not_established"


def _runtime_slot_codec_status(
    value: Any,
) -> Literal["json_scalar_supported", "unsupported_codec", "not_attempted"]:
    """Classify JSON scalar codec support without materializing array-like values."""
    if isinstance(value, (str, bool, int)) or value is None:
        return "json_scalar_supported"
    if isinstance(value, float):
        return "json_scalar_supported" if math.isfinite(value) else "unsupported_codec"
    if isinstance(value, np.generic):
        if value.dtype.kind in "iufb":
            if value.dtype.kind == "f" and not math.isfinite(float(value)):
                return "unsupported_codec"
            return "json_scalar_supported"
        return "unsupported_codec"
    if isinstance(value, (list, tuple, dict)) or (
        getattr(value, "shape", None) is not None and getattr(value, "dtype", None) is not None
    ):
        return "not_attempted"
    return "unsupported_codec"


def _returned_slot_inventory_row(
    *,
    slot_id: str,
    value: Any,
    declared_slot: Any | None,
    selected_output: MethodExecutionOutputSlot | None,
    dataflow_selected: bool = False,
) -> MethodExecutionReturnedSlot:
    """Describe one returned value without retaining non-selected method outputs."""
    codec_status = _runtime_slot_codec_status(value)
    runtime_shape, shape_status = _runtime_slot_shape(value)
    runtime_type = f"{type(value).__module__}.{type(value).__qualname__}"[:512]
    dtype = getattr(value, "dtype", None)
    if selected_output is not None and selected_output.status == "captured":
        retention_status = (
            "selected_dataflow_output" if dataflow_selected else "selected_metric_output"
        )
        limitation = None
        codec_status = "typed_scalar_supported" if dataflow_selected else "json_scalar_supported"
    elif codec_status == "unsupported_codec":
        retention_status = "unsupported_codec"
        limitation = (
            selected_output.limitation
            if selected_output is not None
            else "returned_method_output_codec_unsupported"
        )
    else:
        retention_status = "not_retained"
        limitation = (
            selected_output.limitation
            if selected_output is not None
            else "unselected_method_output_not_retained"
        )
    return MethodExecutionReturnedSlot(
        slot_id=slot_id,
        declared_by_signature=declared_slot is not None,
        declared_slot_type=_declared_method_slot_type_name(declared_slot),
        declared_shape=(
            None
            if declared_slot is None
            else tuple(str(dimension)[:128] for dimension in declared_slot.shape[:4])
        ),
        returned="returned",
        runtime_type=runtime_type,
        runtime_shape=runtime_shape,
        runtime_shape_status=shape_status,
        runtime_dtype=(
            None
            if dtype is None
            else (np.dtype(dtype).str if dataflow_selected else str(dtype)[:128])
        ),
        codec_status=codec_status,
        retention_status=retention_status,
        limitation=limitation,
    )


def _prepare_method_output_arguments(
    store: CoreJSONArtifactStore,
    *,
    capture: MethodExecutionCapture | None,
    occurrence: MethodExecutionOccurrence | None,
    node: ProgramNode,
    method_class: type[Any],
    method_classes: Mapping[str, type[Any]],
) -> Mapping[str, SelectedMethodOutputValue]:
    """Fresh-read actual earlier outputs before materializing this held call."""
    sources = {
        name: source
        for name, source in _stored_method_input_port_sources(node).items()
        if source.source_kind == "method_output"
    }
    if not sources:
        return MappingProxyType({})
    if capture is None or occurrence is None:
        raise ValueError("method_dataflow_actual_occurrence_capture_required")
    from polisyos.foundry.data_plane.method_output_values import prepare_method_output_input_value

    partial = MethodExecutionBundle(
        schema_version="1.3",
        program_graph_ref=capture.program_graph_ref,
        exec_plan_ref=capture.exec_plan_ref,
        method_metric_binding_set_ref=capture.method_metric_binding_set_ref,
        environment_manifest_ref=capture.environment_manifest_ref,
        occurrences=list(capture.occurrences),
        method_output_consumptions=tuple(capture.method_output_consumptions) or None,
        limitations=tuple(capture.limitations),
    )
    selected: dict[str, SelectedMethodOutputValue] = {}
    for name, source in sources.items():
        producer_class = method_classes.get(source.producer_node_id)
        if producer_class is None:
            raise ValueError("method_dataflow_actual_producer_abi_missing")
        selected[name] = prepare_method_output_input_value(
            store,
            bundle=partial,
            consumer_occurrence_id=occurrence.occurrence_id,
            consumer_input_name=name,
            producer_signature=producer_class.signature,
            consumer_signature=method_class.signature,
            limits=_method_dataflow_read_limits(),
        )
    return MappingProxyType(selected)


def _method_output_consumption_rows(
    *,
    occurrence: MethodExecutionOccurrence,
    method_class: type[Any],
    state: Mapping[str, Any],
    selected: Mapping[str, SelectedMethodOutputValue],
) -> tuple[MethodOutputConsumptionRecord, ...]:
    """Record producer provenance from the exact argument at the dispatch seam."""
    rows: list[MethodOutputConsumptionRecord] = []
    for name, output in selected.items():
        value = state[name]
        identity = _bounded_value_identity(value)
        slot = method_class.signature.get_input_slot(name)
        if identity is None or slot is None or type(value) is not np.ndarray:
            raise ValueError("method_dataflow_consumer_argument_identity_unavailable")
        payload = output.payload
        rows.append(
            MethodOutputConsumptionRecord(
                producer_output_ref=output.output_ref,
                producer_occurrence_id=payload.occurrence_id,
                producer_invocation_id=payload.invocation_id,
                producer_node_id=payload.node_id,
                producer_method_fqn=payload.method_fqn,
                producer_method_version=payload.method_version,
                producer_method_abi_digest=payload.method_abi_digest,
                producer_method_abi_digest_algorithm=payload.method_abi_digest_algorithm,
                producer_output_slot_id=payload.output_slot_id,
                producer_value_identity=payload.value_identity,
                producer_value_sha256_algorithm=payload.value_sha256_algorithm,
                producer_raw_bytes_sha256=payload.raw_bytes_sha256,
                producer_value_sha256=payload.value_sha256,
                consumer_occurrence_id=occurrence.occurrence_id,
                consumer_invocation_id=occurrence.invocation_id,
                consumer_node_id=occurrence.node_id,
                consumer_method_fqn=method_class.signature.fqn,
                consumer_method_version=method_class.signature.version,
                consumer_method_abi_digest=method_class.signature.abi_digest(),
                consumer_method_abi_digest_algorithm="blake2b",
                consumer_input_slot_id=name,
                consumer_argument_identity=MethodOutputScalarValueIdentity(
                    slot_type=slot.slot_type.name,
                    shape=identity[1],
                    dtype=identity[2],
                    unit=MethodMetricSourceUnit(
                        dimension=slot.unit.dimension,
                        symbol=slot.unit.symbol,
                        scale=slot.unit.scale,
                    ),
                    contract_id=slot.contract_id,
                ),
                consumer_argument_raw_bytes_sha256=hashlib.sha256(
                    value.tobytes(order="C")
                ).hexdigest(),
                consumer_argument_value_sha256_algorithm="selected_tensor_value_sha256",
                consumer_argument_value_sha256=identity[0],
            )
        )
    return tuple(rows)


def _require_complete_method_output_transfers(
    capture: MethodExecutionCapture,
    *,
    invocation_id: str,
    resolution: MethodDataflowResolution,
) -> None:
    """Require the actual planned edge denominator before producing a result."""
    occurrences = {
        occurrence.node_id: occurrence
        for occurrence in capture.occurrences
        if occurrence.invocation_id == invocation_id
    }
    expected: dict[tuple[str, str], tuple[str, str]] = {}
    for binding in resolution.bindings:
        producer = occurrences.get(binding.producer_node_id)
        consumer = occurrences.get(binding.consumer_node_id)
        if (
            producer is None
            or consumer is None
            or producer.status != "succeeded"
            or consumer.status != "succeeded"
            or producer.dispatch is None
            or consumer.dispatch is None
            or producer.dispatch.outcome != "succeeded"
            or consumer.dispatch.outcome != "succeeded"
            or producer.dispatch.step != consumer.dispatch.step
        ):
            raise ValueError("method_dataflow_planned_transfer_not_completed")
        expected[(consumer.occurrence_id, binding.consumer_input_slot_id)] = (
            producer.occurrence_id,
            binding.producer_output_slot_id,
        )
    rows = [
        row
        for row in capture.method_output_consumptions
        if row.consumer_invocation_id == invocation_id
    ]
    actual = {
        (row.consumer_occurrence_id, row.consumer_input_slot_id): (
            row.producer_occurrence_id,
            row.producer_output_slot_id,
        )
        for row in rows
    }
    if len(actual) != len(rows) or actual != expected:
        raise ValueError("method_dataflow_consumption_inventory_mismatch")


def _method_dataflow_read_limits() -> CoreJsonReadLimits:
    """Bound the current selected graph/output replay before JSON materialization."""
    return CoreJsonReadLimits(
        max_bytes=_METHOD_METRIC_BINDING_PAYLOAD_LIMIT_BYTES,
        max_depth=_METHOD_METRIC_BINDING_JSON_DEPTH_LIMIT,
        max_elements=_METHOD_METRIC_BINDING_JSON_ELEMENT_LIMIT,
        max_manifest_bytes=_METHOD_METRIC_BINDING_MANIFEST_LIMIT_BYTES,
    )


def _typed_method_output_payload(
    value: Any,
    *,
    occurrence: MethodExecutionOccurrence,
    method_class: type[Any],
    slot_id: str,
) -> MethodOutputPayloadV11:
    """Bind an actual finite float64 scalar buffer to its producing occurrence."""
    slot = method_class.signature.get_output_slot(slot_id)
    metadata = _bounded_array_metadata(value)
    if (
        slot is None
        or slot.slot_type is not SlotType.SCALAR
        or slot.shape != ()
        or metadata is None
        or metadata[0] != ()
        or metadata[1].kind != "f"
        or metadata[1].itemsize != 8
    ):
        raise ValueError("method_dataflow_output_scalar_profile_unsupported")
    array = _bounded_array_value(value, max_bytes=8)
    identity = _bounded_value_identity(array)
    if array is None or identity is None:
        raise ValueError("method_dataflow_output_value_identity_unavailable")
    raw = array.tobytes(order="C")
    return MethodOutputPayloadV11(
        occurrence_id=occurrence.occurrence_id,
        invocation_id=occurrence.invocation_id,
        node_id=occurrence.node_id,
        method_fqn=method_class.signature.fqn,
        method_version=method_class.signature.version,
        method_abi_digest=method_class.signature.abi_digest(),
        method_abi_digest_algorithm="blake2b",
        output_slot_id=slot_id,
        value_identity=MethodOutputScalarValueIdentity(
            slot_type="SCALAR",
            shape=(),
            dtype=array.dtype.str,
            unit=MethodMetricSourceUnit(
                dimension=slot.unit.dimension, symbol=slot.unit.symbol, scale=slot.unit.scale
            ),
            contract_id=slot.contract_id,
        ),
        value_sha256_algorithm="selected_tensor_value_sha256",
        raw_bytes_hex=raw.hex(),
        raw_bytes_sha256=hashlib.sha256(raw).hexdigest(),
        value_sha256=identity[0],
    )


def _capture_method_outputs(
    store: CoreJSONArtifactStore,
    *,
    capture: MethodExecutionCapture,
    occurrence: MethodExecutionOccurrence,
    method_class: type[Any],
    method_result: Any,
    method_identity: _MethodExecutionIdentity,
    bindings: dict[tuple[str, str], MethodMetricBinding],
    dataflow_slots: tuple[str, ...] = (),
) -> tuple[
    list[MethodExecutionOutputSlot],
    list[MethodExecutionReturnedSlot],
    Literal["captured", "not_established"],
    str | None,
    int | None,
    int | None,
]:
    """Capture bounded selected scalars and inventory all returned ABI slots."""
    from polisyos.core.artifacts import validate_core_model_json_artifact

    selected = [
        binding
        for (node_id, _slot_id), binding in bindings.items()
        if node_id == occurrence.node_id
    ]
    if len(selected) > _MAX_METHOD_RETURNED_SLOTS:
        raise ValueError("method_metric_selected_output_inventory_exceeds_capture_limit")
    selected_by_slot: dict[str, MethodMetricBinding | None] = {
        binding.output_slot_id: binding for binding in selected
    }
    if set(dataflow_slots) & set(selected_by_slot):
        raise ValueError("method_dataflow_metric_output_overlap_unsupported")
    selected_by_slot.update(dict.fromkeys(dataflow_slots))
    declared_slots = method_class.signature.output_slots
    declared_slot_count = len(declared_slots)
    result_slots = getattr(method_result, "slot_outputs", None)
    if type(result_slots) is not dict:
        limitation = "method_result_slot_inventory_not_established"
        unavailable = [
            MethodExecutionOutputSlot(
                slot_id=slot_id,
                status="unavailable",
                limitation=limitation,
            )
            for slot_id in sorted(selected_by_slot)
        ]
        return unavailable, [], "not_established", limitation, None, _MAX_METHOD_RETURNED_SLOTS

    returned_slot_count = len(result_slots)
    if (
        declared_slot_count > _MAX_METHOD_RETURNED_SLOTS
        or returned_slot_count > _MAX_METHOD_RETURNED_SLOTS
        or declared_slot_count + returned_slot_count > _MAX_METHOD_RETURNED_SLOTS
    ):
        limitation = "method_result_returned_slot_inventory_exceeds_capture_limit"
        unavailable = [
            MethodExecutionOutputSlot(
                slot_id=slot_id,
                status="unavailable",
                limitation=limitation,
            )
            for slot_id in sorted(selected_by_slot)
        ]
        return (
            unavailable,
            [],
            "not_established",
            limitation,
            returned_slot_count + declared_slot_count,
            _MAX_METHOD_RETURNED_SLOTS,
        )

    returned_ids = tuple(result_slots.keys())
    if any(
        type(slot_id) is not str or not slot_id or len(slot_id) > 256 for slot_id in returned_ids
    ):
        limitation = "method_result_returned_slot_identity_not_bounded"
        unavailable = [
            MethodExecutionOutputSlot(
                slot_id=slot_id,
                status="unavailable",
                limitation=limitation,
            )
            for slot_id in sorted(selected_by_slot)
        ]
        return (
            unavailable,
            [],
            "not_established",
            limitation,
            returned_slot_count + declared_slot_count,
            _MAX_METHOD_RETURNED_SLOTS,
        )
    declared_by_slot = {slot.name: slot for slot in declared_slots}
    all_slot_ids = set(declared_by_slot) | set(returned_ids)
    if len(all_slot_ids) > _MAX_METHOD_RETURNED_SLOTS:
        limitation = "method_result_returned_slot_inventory_exceeds_capture_limit"
        unavailable = [
            MethodExecutionOutputSlot(
                slot_id=slot_id,
                status="unavailable",
                limitation=limitation,
            )
            for slot_id in sorted(selected_by_slot)
        ]
        return (
            unavailable,
            [],
            "not_established",
            limitation,
            len(all_slot_ids),
            _MAX_METHOD_RETURNED_SLOTS,
        )

    typed_payloads = {
        slot_id: _typed_method_output_payload(
            result_slots[slot_id], occurrence=occurrence, method_class=method_class, slot_id=slot_id
        )
        for slot_id in dataflow_slots
        if slot_id in result_slots
    }
    selected_outputs: dict[str, MethodExecutionOutputSlot] = {}
    for slot_id in sorted(selected_by_slot):
        binding = selected_by_slot[slot_id]
        if binding is not None and (
            method_identity.get("method_fqn") != binding.method_fqn
            or method_identity.get("method_version") != binding.method_version
            or method_identity.get("method_abi_digest") != binding.method_abi_digest
            or method_identity.get("method_abi_digest_algorithm")
            != binding.method_abi_digest_algorithm
            or method_identity.get("method_build_digest") != binding.method_build_digest
        ):
            selected_outputs[slot_id] = MethodExecutionOutputSlot(
                slot_id=slot_id,
                status="unavailable",
                limitation="compiled_method_abi_identity_mismatch",
            )
            continue
        if slot_id not in result_slots:
            selected_outputs[slot_id] = MethodExecutionOutputSlot(
                slot_id=slot_id,
                status="not_emitted",
                limitation="declared_method_slot_not_emitted",
            )
            continue
        if binding is None:
            payload = typed_payloads[slot_id]
        else:
            selected_value = result_slots[slot_id]
            path_error = False
            for segment in binding.output_value_path:
                if isinstance(selected_value, Mapping) and segment in selected_value:
                    selected_value = selected_value[segment]
                else:
                    path_error = True
                    break
            if path_error:
                selected_outputs[slot_id] = MethodExecutionOutputSlot(
                    slot_id=slot_id,
                    status="unavailable",
                    limitation="bound_method_output_value_path_not_found",
                )
                continue
            if isinstance(selected_value, bool):
                scalar = None
            elif isinstance(selected_value, int):
                scalar = selected_value if selected_value.bit_length() <= 4096 else None
            elif isinstance(selected_value, float):
                scalar = selected_value
            elif isinstance(selected_value, np.generic) and selected_value.dtype.kind in "iuf":
                scalar = selected_value.item()
            elif getattr(selected_value, "shape", None) == ():
                metadata = _bounded_array_metadata(selected_value)
                array = (
                    _bounded_array_value(selected_value, max_bytes=metadata[3])
                    if metadata is not None and metadata[2] == 1
                    else None
                )
                scalar = (
                    array.item()
                    if array is not None and array.shape == () and array.dtype.kind in "iuf"
                    else None
                )
            else:
                scalar = None
            if scalar is None or isinstance(scalar, bool):
                selected_outputs[slot_id] = MethodExecutionOutputSlot(
                    slot_id=slot_id,
                    status="unavailable",
                    limitation="output_not_finite_numeric_scalar",
                )
                continue
            finite = (isinstance(scalar, int) and scalar.bit_length() <= 4096) or (
                isinstance(scalar, float) and math.isfinite(scalar)
            )
            if not finite:
                selected_outputs[slot_id] = MethodExecutionOutputSlot(
                    slot_id=slot_id,
                    status="unavailable",
                    limitation="output_not_finite_numeric_scalar",
                )
                continue
            payload = MethodOutputPayload(
                occurrence_id=occurrence.occurrence_id,
                invocation_id=occurrence.invocation_id,
                node_id=occurrence.node_id,
                slot_id=slot_id,
                value_path=binding.output_value_path,
                value=scalar,
            )
        try:
            payload_bytes = json.dumps(
                payload.model_dump(mode="json"),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(payload_bytes) > _MAX_METHOD_OUTPUT_PAYLOAD_BYTES:
                raise ValueError("method_output_payload_exceeds_byte_limit")
            if capture.sidecar_refs_used >= _MAX_METHOD_CAPTURE_SIDECAR_REFS:
                raise ValueError("method_output_sidecar_ref_limit_exceeded")
            if len(payload_bytes) > _MAX_METHOD_CAPTURE_SIDECAR_BYTES - capture.sidecar_bytes_used:
                raise ValueError("method_output_sidecar_byte_limit_exceeded")
            output_ref = store.put_json(
                payload,
                PutOptions(
                    kind=type(payload).ARTIFACT_KIND,
                    media_type="application/json",
                    schema=SchemaInfo(
                        name=type(payload).ARTIFACT_SCHEMA_NAME,
                        version=type(payload).ARTIFACT_SCHEMA_VERSION,
                    ),
                    inputs=[
                        artifact_input_ref(capture.program_graph_ref, role="program_graph"),
                        artifact_input_ref(capture.exec_plan_ref, role="exec_plan"),
                        artifact_input_ref(
                            capture.method_metric_binding_set_ref,
                            role="method_metric_binding_set",
                        ),
                    ],
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            selected_output_ref = _selected_typed_ref(store, output_ref, MethodOutputRef)
            validate_core_model_json_artifact(type(payload), store, selected_output_ref)
            if binding is None:
                from polisyos.foundry.data_plane.method_output_values import (
                    read_selected_method_output_value,
                )

                selected_value = read_selected_method_output_value(
                    store, selected_output_ref, limits=_method_dataflow_read_limits()
                )
                if selected_value.payload != payload:
                    raise ValueError("method_dataflow_output_capture_readback_mismatch")
        except Exception as exc:
            if binding is None:
                raise ValueError("method_dataflow_output_capture_failed") from exc
            selected_outputs[slot_id] = MethodExecutionOutputSlot(
                slot_id=slot_id,
                status="unavailable",
                limitation=f"method_output_capture_failed:{type(exc).__name__}"[:512],
            )
            continue
        capture.sidecar_refs_used += 1
        capture.sidecar_bytes_used += len(payload_bytes)
        selected_outputs[slot_id] = MethodExecutionOutputSlot(
            slot_id=slot_id,
            status="captured",
            output_ref=selected_output_ref,
        )

    inventory: list[MethodExecutionReturnedSlot] = []
    for slot_id in sorted(all_slot_ids):
        declared_slot = declared_by_slot.get(slot_id)
        if slot_id not in result_slots:
            inventory.append(
                MethodExecutionReturnedSlot(
                    slot_id=slot_id,
                    declared_by_signature=declared_slot is not None,
                    declared_slot_type=_declared_method_slot_type_name(declared_slot),
                    declared_shape=(
                        None
                        if declared_slot is None
                        else tuple(str(dimension)[:128] for dimension in declared_slot.shape[:4])
                    ),
                    returned="not_returned",
                    runtime_shape_status="not_returned",
                    codec_status="not_returned",
                    retention_status="not_emitted",
                    limitation="declared_method_slot_not_emitted",
                )
            )
        else:
            inventory.append(
                _returned_slot_inventory_row(
                    slot_id=slot_id,
                    value=result_slots[slot_id],
                    declared_slot=declared_slot,
                    selected_output=selected_outputs.get(slot_id),
                    dataflow_selected=slot_id in dataflow_slots,
                )
            )
    return (
        list(selected_outputs.values()),
        inventory,
        "captured",
        None,
        len(inventory),
        _MAX_METHOD_RETURNED_SLOTS,
    )


def _capture_method_artifacts(
    store: CoreJSONArtifactStore,
    *,
    capture: MethodExecutionCapture,
    occurrence: MethodExecutionOccurrence,
    method_result: Any,
) -> tuple[
    list[MethodExecutionArtifact],
    Literal["captured", "not_established"],
    str | None,
    int | None,
    int | None,
]:
    """Persist only bounded JSON sidecars and inventory every exact artifact key."""
    from pydantic import BaseModel

    from polisyos.core.artifacts import validate_core_model_json_artifact

    codec = capture.artifact_output_codec
    if type(codec) is not str or codec not in ("legacy", "bounded_v3"):
        raise ValueError("method_artifact_output_codec_invalid")
    requested_v3 = codec == "bounded_v3"
    if requested_v3:
        from polisyos.foundry.methods.backends.protocol import MethodResult

        if (
            type(capture) is not MethodExecutionCapture
            or type(occurrence) is not MethodExecutionOccurrence
            or type(method_result) is not MethodResult
        ):
            raise ValueError("method_artifact_output_source_unqualified")
    artifacts = getattr(method_result, "artifacts", None)
    if type(artifacts) is not dict:
        return (
            [],
            "not_established",
            "method_artifact_inventory_not_mapping",
            None,
            _MAX_METHOD_ARTIFACTS,
        )
    observed_count = len(artifacts)
    if observed_count > _MAX_METHOD_ARTIFACTS:
        return (
            [],
            "not_established",
            "method_artifact_inventory_exceeds_capture_limit",
            observed_count,
            _MAX_METHOD_ARTIFACTS,
        )
    keys = tuple(artifacts.keys())
    if any(type(key) is not str or not key.strip() or len(key) > 256 for key in keys):
        return (
            [],
            "not_established",
            "method_artifact_key_inventory_not_bounded",
            observed_count,
            _MAX_METHOD_ARTIFACTS,
        )
    if len(set(keys)) != len(keys):
        return (
            [],
            "not_established",
            "method_artifact_key_inventory_not_unique",
            observed_count,
            _MAX_METHOD_ARTIFACTS,
        )

    captured: list[MethodExecutionArtifact] = []
    for artifact_key in sorted(keys):
        raw_payload = artifacts[artifact_key]
        if requested_v3:
            try:
                if type(raw_payload) is not dict:
                    raise ValueError("method_artifact_output_projection_unqualified")
                if (
                    type(capture.sidecar_refs_used) is not int
                    or capture.sidecar_refs_used < 0
                    or type(capture.sidecar_bytes_used) is not int
                    or capture.sidecar_bytes_used < 0
                    or capture.sidecar_refs_used >= _MAX_METHOD_CAPTURE_SIDECAR_REFS
                ):
                    raise ValueError("method_artifact_output_capacity_invalid")
                remaining = _MAX_METHOD_CAPTURE_SIDECAR_BYTES - capture.sidecar_bytes_used
                policy = _method_artifact_output_writer_policy()
                selected, actual_bytes = put_core_json_artifact_bounded(
                    store,
                    {
                        "schema_version": "1.0",
                        "occurrence_id": occurrence.occurrence_id,
                        "invocation_id": occurrence.invocation_id,
                        "node_id": occurrence.node_id,
                        "artifact_key": artifact_key,
                        "payload": raw_payload,
                    },
                    policy=policy,
                    inputs=(
                        capture.program_graph_ref,
                        capture.exec_plan_ref,
                        capture.method_metric_binding_set_ref,
                    ),
                    max_bytes=min(_MAX_METHOD_ARTIFACT_PAYLOAD_BYTES, remaining),
                )
                selected_ref = MethodArtifactOutputRef.model_validate(
                    selected.artifact_ref.model_dump(mode="python")
                )
            except Exception as exc:
                code = getattr(exc, "code", None)
                detail = code if type(code) is str else type(exc).__name__
                if type(exc) is CanonViolation and len(exc.args) == 1 and type(exc.args[0]) is str:
                    detail = exc.args[0]
                captured.append(
                    MethodExecutionArtifact(
                        artifact_key=artifact_key,
                        status="unavailable",
                        limitation=f"method_artifact_capture_failed:{detail}"[:512],
                    )
                )
                continue
            capture.sidecar_refs_used += 1
            capture.sidecar_bytes_used += actual_bytes
            captured.append(
                MethodExecutionArtifact(
                    artifact_key=artifact_key,
                    status="captured",
                    artifact_ref=selected_ref,
                )
            )
            continue
        if type(raw_payload) is not dict and not isinstance(raw_payload, BaseModel):
            captured.append(
                MethodExecutionArtifact(
                    artifact_key=artifact_key,
                    status="unavailable",
                    limitation="method_artifact_payload_not_bounded_json_object",
                )
            )
            continue
        normalized = _bounded_json_value(
            raw_payload,
            max_bytes=_MAX_METHOD_ARTIFACT_PAYLOAD_BYTES,
            max_elements=_MAX_METHOD_ARTIFACT_PAYLOAD_ELEMENTS,
            max_depth=8,
        )
        if normalized is _UNSUPPORTED_BOUNDED_JSON or type(normalized) is not dict:
            captured.append(
                MethodExecutionArtifact(
                    artifact_key=artifact_key,
                    status="unavailable",
                    limitation="method_artifact_payload_exceeds_capture_limit_or_codec_unsupported",
                )
            )
            continue
        try:
            payload = MethodArtifactOutputPayload(
                occurrence_id=occurrence.occurrence_id,
                invocation_id=occurrence.invocation_id,
                node_id=occurrence.node_id,
                artifact_key=artifact_key,
                payload=normalized,
            )
            encoded = json.dumps(
                payload.model_dump(mode="json"),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) > _MAX_METHOD_ARTIFACT_PAYLOAD_BYTES:
                raise ValueError("method_artifact_payload_exceeds_byte_limit")
            if capture.sidecar_refs_used >= _MAX_METHOD_CAPTURE_SIDECAR_REFS:
                raise ValueError("method_artifact_sidecar_ref_limit_exceeded")
            if len(encoded) > _MAX_METHOD_CAPTURE_SIDECAR_BYTES - capture.sidecar_bytes_used:
                raise ValueError("method_artifact_sidecar_byte_limit_exceeded")
            ref = store.put_json(
                payload,
                PutOptions(
                    kind=MethodArtifactOutputPayload.ARTIFACT_KIND,
                    media_type=MethodArtifactOutputPayload.ARTIFACT_MEDIA_TYPE,
                    schema=SchemaInfo(
                        name=MethodArtifactOutputPayload.ARTIFACT_SCHEMA_NAME,
                        version=MethodArtifactOutputPayload.ARTIFACT_SCHEMA_VERSION,
                    ),
                    inputs=[
                        artifact_input_ref(capture.program_graph_ref, role="program_graph"),
                        artifact_input_ref(capture.exec_plan_ref, role="exec_plan"),
                        artifact_input_ref(
                            capture.method_metric_binding_set_ref,
                            role="method_metric_binding_set",
                        ),
                    ],
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            selected_ref = _selected_typed_ref(store, ref, MethodArtifactOutputRef)
            validate_core_model_json_artifact(MethodArtifactOutputPayload, store, selected_ref)
        except Exception as exc:
            captured.append(
                MethodExecutionArtifact(
                    artifact_key=artifact_key,
                    status="unavailable",
                    limitation=f"method_artifact_capture_failed:{type(exc).__name__}"[:512],
                )
            )
            continue
        capture.sidecar_refs_used += 1
        capture.sidecar_bytes_used += len(encoded)
        captured.append(
            MethodExecutionArtifact(
                artifact_key=artifact_key,
                status="captured",
                artifact_ref=selected_ref,
            )
        )
    return captured, "captured", None, observed_count, _MAX_METHOD_ARTIFACTS


def _replace_capture_occurrence(
    capture: MethodExecutionCapture | None,
    occurrence_id: str,
    *,
    status: Literal["succeeded", "failed", "skipped"],
    output_slots: list[MethodExecutionOutputSlot] | None = None,
    returned_slots: list[MethodExecutionReturnedSlot] | None = None,
    returned_slot_inventory_status: Literal["captured", "not_established", "not_started"]
    | None = None,
    returned_slot_inventory_limitation: str | None = None,
    returned_slot_inventory_observed_count: int | None = None,
    returned_slot_inventory_limit: int | None = None,
    artifact_inventory_status: Literal["captured", "not_established", "not_started"] | None = None,
    artifact_inventory_limitation: str | None = None,
    artifact_inventory_observed_count: int | None = None,
    artifact_inventory_limit: int | None = None,
    dispatch: MethodExecutionDispatchRecord | None = None,
    artifacts: list[MethodExecutionArtifact] | None = None,
    restricted_call_witness: RestrictedMethodCallWitness | None = None,
) -> None:
    """Finish one predeclared occurrence without losing its actual identity."""
    if capture is None:
        return
    for occurrence in capture.occurrences:
        if occurrence.occurrence_id != occurrence_id:
            continue
        capture.replace_occurrence(
            occurrence.model_copy(
                update={
                    "status": status,
                    "output_slots": output_slots
                    if output_slots is not None
                    else occurrence.output_slots,
                    "returned_slots": returned_slots
                    if returned_slots is not None
                    else occurrence.returned_slots,
                    "returned_slot_inventory_status": (
                        returned_slot_inventory_status
                        if returned_slot_inventory_status is not None
                        else occurrence.returned_slot_inventory_status
                    ),
                    "returned_slot_inventory_limitation": (
                        returned_slot_inventory_limitation
                        if returned_slot_inventory_status is not None
                        else occurrence.returned_slot_inventory_limitation
                    ),
                    "returned_slot_inventory_observed_count": (
                        returned_slot_inventory_observed_count
                        if returned_slot_inventory_status is not None
                        else occurrence.returned_slot_inventory_observed_count
                    ),
                    "returned_slot_inventory_limit": (
                        returned_slot_inventory_limit
                        if returned_slot_inventory_status is not None
                        else occurrence.returned_slot_inventory_limit
                    ),
                    "artifact_inventory_status": (
                        artifact_inventory_status
                        if artifact_inventory_status is not None
                        else occurrence.artifact_inventory_status
                    ),
                    "artifact_inventory_limitation": (
                        artifact_inventory_limitation
                        if artifact_inventory_status is not None
                        else occurrence.artifact_inventory_limitation
                    ),
                    "artifact_inventory_observed_count": (
                        artifact_inventory_observed_count
                        if artifact_inventory_status is not None
                        else occurrence.artifact_inventory_observed_count
                    ),
                    "artifact_inventory_limit": (
                        artifact_inventory_limit
                        if artifact_inventory_status is not None
                        else occurrence.artifact_inventory_limit
                    ),
                    "dispatch": dispatch if dispatch is not None else occurrence.dispatch,
                    "artifacts": artifacts if artifacts is not None else occurrence.artifacts,
                    "restricted_call_witness": (
                        restricted_call_witness
                        if restricted_call_witness is not None
                        else occurrence.restricted_call_witness
                    ),
                }
            )
        )
        return
    raise ValueError("method_execution_occurrence_not_predeclared")


def _mark_unfinished_capture_occurrences_skipped(
    capture: MethodExecutionCapture | None,
    *,
    invocation_id: str,
    after_plan_index: int,
) -> None:
    """Close all unstarted plan positions when strict execution aborts."""
    if capture is None:
        return
    for occurrence in tuple(capture.occurrences):
        if (
            occurrence.invocation_id == invocation_id
            and occurrence.plan_index > after_plan_index
            and occurrence.status == "planned"
        ):
            capture.replace_occurrence(
                occurrence.model_copy(
                    update={
                        "status": "skipped",
                        "limitations": (
                            *occurrence.limitations,
                            "execution_aborted_before_occurrence",
                        ),
                    }
                )
            )


def _record_method_execution_runtime_schedule(
    capture: MethodExecutionCapture,
    *,
    invocation_id: str,
    mode: Literal["sequential", "async"],
    waves: Iterable[tuple[str, ...]],
) -> None:
    """Persist the actual attempted method waves for one exact invocation."""
    if any(item.invocation_id == invocation_id for item in capture.runtime_schedules):
        raise ValueError("method_execution_runtime_schedule_invocation_duplicate")
    invocation_occurrences = tuple(
        item
        for item in capture.occurrences
        if item.invocation_id == invocation_id and item.node_kind == "method"
    )
    occurrences_by_node = {item.node_id: item for item in invocation_occurrences}
    recorded_waves: list[tuple[str, ...]] = []
    for wave in waves:
        occurrence_ids = tuple(
            occurrences_by_node[node_id].occurrence_id
            for node_id in wave
            if node_id in occurrences_by_node
            and occurrences_by_node[node_id].status in {"succeeded", "failed"}
        )
        if occurrence_ids:
            recorded_waves.append(occurrence_ids)
    scheduled_ids = {occurrence_id for wave in recorded_waves for occurrence_id in wave}
    if not scheduled_ids:
        return
    attempted_occurrences = tuple(
        item for item in invocation_occurrences if item.status in {"succeeded", "failed"}
    )
    expected_ids = {item.occurrence_id for item in attempted_occurrences}
    completed = (
        scheduled_ids == expected_ids
        and len(attempted_occurrences) == len(invocation_occurrences)
        and all(item.status == "succeeded" for item in attempted_occurrences)
    )
    capture.runtime_schedules.append(
        MethodExecutionRuntimeSchedule(
            invocation_id=invocation_id,
            mode=mode,
            waves=tuple(recorded_waves),
            completion="completed" if completed else "partial",
        )
    )


def persist_method_execution_capture(
    store: ArtifactStore,
    capture: MethodExecutionCapture,
) -> MethodExecutionBundleRef:
    """Persist a terminal bundle with the complete occurrence and output edge set."""
    if capture.method_execution_bundle_ref is not None:
        return capture.method_execution_bundle_ref
    if len(capture.occurrences) > _MAX_METHOD_EXECUTION_OCCURRENCES:
        raise ValueError("method_execution_occurrence_inventory_exceeds_capture_limit")
    if (
        capture.sidecar_refs_used > _MAX_METHOD_CAPTURE_SIDECAR_REFS
        or capture.sidecar_bytes_used > _MAX_METHOD_CAPTURE_SIDECAR_BYTES
        or len(capture.limitations) > _MAX_METHOD_CAPTURE_LIMITATIONS
    ):
        raise ValueError("method_execution_capture_resource_limit_exceeded")
    manifest_edge_count = (
        3
        + int(capture.environment_manifest_ref is not None)
        + int(capture.actuation_selection_ref is not None)
    )
    for occurrence in capture.occurrences:
        manifest_edge_count += sum(
            output.output_ref is not None for output in occurrence.output_slots
        )
        manifest_edge_count += sum(
            artifact.artifact_ref is not None for artifact in occurrence.artifacts
        )
        manifest_edge_count += int(
            occurrence.dispatch is not None and occurrence.dispatch.input_state_ref is not None
        )
        manifest_edge_count += int(
            occurrence.dispatch is not None
            and occurrence.dispatch.input_state_source_ref is not None
        )
        manifest_edge_count += int(
            occurrence.dispatch is not None
            and occurrence.dispatch.method_metric_input_capture_ref is not None
        )
        if manifest_edge_count > _MAX_METHOD_CAPTURE_MANIFEST_EDGES:
            raise ValueError("method_execution_bundle_manifest_edge_limit_exceeded")
    occurrences = []
    inputs = [
        artifact_input_ref(capture.program_graph_ref, role="program_graph"),
        artifact_input_ref(capture.exec_plan_ref, role="exec_plan"),
        artifact_input_ref(
            capture.method_metric_binding_set_ref,
            role="method_metric_binding_set",
        ),
    ]
    if capture.actuation_selection_ref is not None:
        inputs.append(
            artifact_input_ref(capture.actuation_selection_ref, role="actuation_selection")
        )
    if capture.environment_manifest_ref is not None:
        inputs.append(
            artifact_input_ref(capture.environment_manifest_ref, role="environment_manifest")
        )
    for occurrence in capture.occurrences:
        terminal = occurrence
        if occurrence.status == "planned":
            terminal = occurrence.model_copy(
                update={
                    "status": "skipped",
                    "limitations": (
                        *occurrence.limitations,
                        "execution_ended_before_occurrence",
                    ),
                }
            )
        occurrences.append(terminal)
        for output in terminal.output_slots:
            if output.output_ref is not None:
                inputs.append(
                    artifact_input_ref(
                        output.output_ref,
                        role=f"method_output:{terminal.occurrence_id}:{output.slot_id}",
                    )
                )
        for artifact in terminal.artifacts:
            if artifact.artifact_ref is not None:
                inputs.append(
                    artifact_input_ref(
                        artifact.artifact_ref,
                        role=f"method_artifact:{terminal.occurrence_id}:{artifact.artifact_key}",
                    )
                )
        if terminal.dispatch is not None and terminal.dispatch.input_state_ref is not None:
            inputs.append(
                artifact_input_ref(
                    terminal.dispatch.input_state_ref,
                    role=f"method_prestate:{terminal.occurrence_id}",
                )
            )
        if terminal.dispatch is not None and terminal.dispatch.input_state_source_ref is not None:
            inputs.append(
                artifact_input_ref(
                    terminal.dispatch.input_state_source_ref,
                    role=f"method_prestate_source:{terminal.occurrence_id}",
                )
            )
        if (
            terminal.dispatch is not None
            and terminal.dispatch.method_metric_input_capture_ref is not None
        ):
            inputs.append(
                artifact_input_ref(
                    terminal.dispatch.method_metric_input_capture_ref,
                    role=f"method_metric_input_capture:{terminal.occurrence_id}",
                )
            )
    bundle = MethodExecutionBundle(
        schema_version=(
            "1.4"
            if capture.runtime_schedules
            else (
                "1.3"
                if capture.method_output_consumptions
                or any(
                    slot.retention_status == "selected_dataflow_output"
                    for row in occurrences
                    for slot in row.returned_slots
                )
                else (
                    "1.2"
                    if any(row.restricted_call_witness is not None for row in occurrences)
                    else "1.1"
                )
            )
        ),
        program_graph_ref=capture.program_graph_ref,
        exec_plan_ref=capture.exec_plan_ref,
        method_metric_binding_set_ref=capture.method_metric_binding_set_ref,
        environment_manifest_ref=capture.environment_manifest_ref,
        occurrences=occurrences,
        method_output_consumptions=(tuple(capture.method_output_consumptions) or None),
        runtime_schedules=tuple(capture.runtime_schedules),
        limitations=tuple(dict.fromkeys(capture.limitations)),
    )
    if len(inputs) > _MAX_METHOD_CAPTURE_MANIFEST_EDGES:
        raise ValueError("method_execution_bundle_manifest_edge_limit_exceeded")
    bundle_bytes = json.dumps(
        bundle.model_dump(mode="json"),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(bundle_bytes) > _MAX_METHOD_CAPTURE_BUNDLE_BYTES:
        raise ValueError("method_execution_bundle_byte_limit_exceeded")
    ref = store.put_json(
        bundle,
        PutOptions(
            kind=MethodExecutionBundle.ARTIFACT_KIND,
            media_type=MethodExecutionBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=MethodExecutionBundle.ARTIFACT_SCHEMA_NAME,
                version=bundle.schema_version,
            ),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    bundle_ref = _selected_typed_ref(
        store,
        ref,
        MethodExecutionBundleRef,
    )
    capture.method_execution_bundle_ref = bundle_ref
    return bundle_ref


def _abort_method_capture_limit(
    store: CoreJSONArtifactStore,
    capture: MethodExecutionCapture,
    *,
    reason: str,
) -> None:
    """Stop before graph execution when its complete capture exceeds declared limits."""
    if (
        reason not in capture.limitations
        and len(capture.limitations) < _MAX_METHOD_CAPTURE_LIMITATIONS
    ):
        capture.limitations.append(reason)
    card = FailureCard(
        node_id="method_metric_capture",
        method_fqn="polisyos.foundry.method_metric_capture",
        severity=FailureSeverity.FATAL,
        failure_kind=FailureKind.CONTRACT,
        error_type="MethodCaptureLimitError",
        error_message=reason,
        traceback_hash=hashlib.sha256(reason.encode("utf-8")).hexdigest(),
        timestamp=time.time(),
        retry_eligible=False,
        details={"capture_status": "not_established", "limitation": reason},
    )
    error = MethodExecutionAbortError(card)
    error.method_execution_bundle_ref = persist_method_execution_capture(store, capture)
    raise error


def _treasury_node_key(root_key: jax.Array, treasury: TreasuryPlan, node_id: str) -> jax.Array:
    """Version one folds low then high 32-bit words of the stream and node salts."""
    key = root_key
    for salt in (treasury.stream_salts["default"], treasury.node_salts[node_id]):
        key = jax.random.fold_in(key, salt & 0xFFFFFFFF)
        key = jax.random.fold_in(key, salt >> 32)
    return key


def _schedule_lowered_constraints(
    lowered_ir: LoweredIR, *, order: Iterable[str], nodes: Mapping[str, ProgramNode]
) -> dict[str, list[LoweredConstraint]]:
    """Bind each lowered declaration to exactly one scheduled check node."""
    if lowered_ir.composite_constraints:
        raise ProgramNodeValidationError(
            "Composite constraints require a supported program graph evaluation profile",
            op_kind="check_constraints",
            code="program_graph_composite_constraints_unsupported",
        )
    declared_ids = {constraint.constraint_id for constraint in lowered_ir.constraints}
    if len(declared_ids) != len(lowered_ir.constraints):
        raise ValueError("Lowered constraints contain duplicate IDs")

    checks_by_constraint: dict[str, str] = {}
    schedule: dict[str, list[LoweredConstraint]] = {}
    for node_id in order:
        node = nodes.get(node_id)
        if node is None or node.node_kind != "op" or node.op is None:
            continue
        if node.op.op_kind != "check_constraints":
            continue
        ids = node.op.params.get("constraint_ids", [])
        if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
            raise ValueError(f"Constraint check '{node_id}' requires a list of constraint IDs")
        for constraint_id in ids:
            if constraint_id not in declared_ids:
                raise ValueError(
                    f"Constraint check '{node_id}' references '{constraint_id}' without a declaration"
                )
            if constraint_id in checks_by_constraint:
                raise ValueError(f"Constraint '{constraint_id}' is scheduled more than once")
            checks_by_constraint[constraint_id] = node_id
        schedule[node_id] = []

    missing_ids = declared_ids.difference(checks_by_constraint)
    if missing_ids:
        raise ValueError(f"Constraint checks are missing for: {', '.join(sorted(missing_ids))}")
    for constraint in lowered_ir.constraints:
        schedule[checks_by_constraint[constraint.constraint_id]].append(constraint)
    return schedule


def _validate_constraint_dependency_order(
    *,
    incoming: Mapping[str, tuple[str, ...]],
    order: list[str],
    nodes: Mapping[str, ProgramNode],
    schedule: Mapping[str, list[LoweredConstraint]],
) -> set[str]:
    """Verify the execution dependencies of scheduled numeric checks."""
    pending = [node_id for node_id, constraints in schedule.items() if constraints]
    if not pending:
        return set()

    positions = {node_id: index for index, node_id in enumerate(order)}
    counts = Counter(order)
    validated: set[str] = set()
    while pending:
        node_id = pending.pop()
        if node_id in validated:
            continue
        validated.add(node_id)
        for predecessor in incoming.get(node_id, ()):
            if (
                predecessor not in nodes
                or counts[predecessor] != 1
                or positions[predecessor] >= positions[node_id]
            ):
                raise ValueError(
                    f"Constraint dependency '{predecessor}' must execute once before '{node_id}'"
                )
            pending.append(predecessor)
    return validated


def execute_program_graph(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef | ArtifactID | str,
    exec_plan_ref: ArtifactRef | ArtifactID | str,
    base_state: Any,
    mechanism_registry: MechanismTypeRegistry,
    slot_registry: SlotRegistry,
    merge_registry: MergeRuleRegistry,
    selector_field_registry: SelectorFieldRegistry | None = None,
    constraint_registry: ConstraintRegistry | None = None,
    step: int = 0,
    seed: int | None = None,
    base_ref: StateSnapshotRef | None = None,
    project_root: str | None = None,
    capture_env: bool = False,
    parameter_overrides: dict[str, dict[str, Any]] | None = None,
    parameter_override_bundle_ref: ArtifactRef | None = None,
    actuation_selection_ref: ProgramGraphActuationSelectionRef | None = None,
    observed_range_bundle_ref: ArtifactRef | None = None,
    welfare_bound_mode: str = "ex_ante",
    persist_welfare_bound_reports: bool = True,
    execution_input_basis_ref: ArtifactRef | None = None,
    registry_bundle_ref: ArtifactRef | None = None,
    input_bindings_ref: ArtifactRef | None = None,
    model_input_invocation: ProgramGraphInputInvocation | None = None,
    semantic_horizon_step: SemanticHorizonStepContext | None = None,
    return_selected_profile: bool = False,
    method_execution_capture: MethodExecutionCapture | None = None,
    method_input_state_source_ref: ArtifactRef | None = None,
    finalize_method_execution_capture: bool = True,
    strictness: ExecutionStrictness = ExecutionStrictness.FAIL_CLOSED,
    method_execution_mode: Literal["sequential", "async"] = "sequential",
    observer: ProgramGraphExecutionObserver | None = None,
    model_state_context: ModelStatePatchContext | None = None,
) -> ExecuteArtifacts:
    """Execute program graph."""
    if method_execution_mode not in {"sequential", "async"}:
        raise ValueError("program_graph_method_execution_mode_invalid")
    start_time = time.perf_counter()
    model_state_context = _validate_model_state_execution_context(
        store,
        base_state=base_state,
        base_ref=base_ref,
        registry_bundle_ref=registry_bundle_ref,
        slot_registry=slot_registry,
        merge_registry=merge_registry,
        model_state_context=model_state_context,
    )
    opening_model_state_context = model_state_context
    units_registry = None
    if model_state_context is not None:
        selected_registry = model_state_context.registry
        mechanism_registry = selected_registry.mechanism_registry
        slot_registry = selected_registry.slot_registry
        merge_registry = selected_registry.merge_registry
        selector_field_registry = selected_registry.selector_field_registry
        constraint_registry = selected_registry.constraint_registry
        units_registry = selected_registry.units_registry
    program_graph = load_model(store, program_ref, ProgramGraph)
    _validate_program_graph_method_input_profile(program_graph)
    exec_plan = load_model(store, exec_plan_ref, ExecPlan)
    # Establish the owner before a refusal can modify or persist a capture.
    binding_rows: tuple[MethodMetricBinding, ...] = ()
    capture = method_execution_capture
    binding_set_ref = _binding_ref_from_exec_plan_manifest(store, exec_plan_ref)
    if binding_set_ref is not None:
        plan_ref = _selected_typed_ref(store, exec_plan_ref, ExecPlanRef)
        graph_ref = _selected_typed_ref(store, program_ref, ProgramGraphRef)
        if capture is not None and (
            capture.program_graph_ref != graph_ref
            or capture.exec_plan_ref != plan_ref
            or capture.method_metric_binding_set_ref != binding_set_ref
        ):
            raise ValueError("method_execution_capture_source_tuple_mismatch")
        if capture is not None and capture.method_metric_bindings is not None:
            binding_rows = capture.method_metric_bindings
        else:
            bounded_store = _require_bounded_core_json_store(store)
            binding_set = _validate_method_metric_plan_binding(
                bounded_store,
                plan_ref=plan_ref,
                graph_ref=graph_ref,
                binding_set_ref=binding_set_ref,
            )
            binding_rows = tuple(binding_set.bindings)
        if capture is None:
            capture = MethodExecutionCapture(
                program_graph_ref=graph_ref,
                exec_plan_ref=plan_ref,
                method_metric_binding_set_ref=binding_set_ref,
                method_metric_bindings=binding_rows,
            )
        if capture.method_metric_bindings is None:
            capture.method_metric_bindings = binding_rows
    elif capture is not None:
        raise ValueError("method_execution_capture_requires_compiled_binding_set")
    if capture is not None:
        # Ordering and constraint checks walk the selected order. Check the
        # complete inventory before either consumer enumerates its members.
        planned = len(exec_plan.order) or len(program_graph.nodes)
        if (
            len(capture.occurrences) + planned > _MAX_METHOD_EXECUTION_OCCURRENCES
            or capture.invocation_count >= _MAX_METHOD_EXECUTION_OCCURRENCES
        ):
            _abort_method_capture_limit(
                store,
                capture,
                reason="method_execution_occurrence_inventory_exceeds_capture_limit",
            )
    if program_graph.lowered_ir_ref is None:
        raise ValueError("program_graph_missing_lowered_ir_ref")
    lowered_ir = load_model(store, program_graph.lowered_ir_ref, LoweredIR)
    required_predecessors = _ordered_predecessors(
        store,
        program_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        graph=program_graph,
        plan=exec_plan,
        lowered=lowered_ir,
    )
    actuation = None
    if actuation_selection_ref is not None:
        from polisyos.foundry.execute.actuation import resolve_program_graph_actuation

        if parameter_overrides or parameter_override_bundle_ref is not None:
            raise ValueError("program_graph_actuation_parameter_override_profile_not_established")
        actuation = resolve_program_graph_actuation(
            store,
            program_ref=program_ref,
            exec_plan_ref=exec_plan_ref,
            actuation_selection_ref=actuation_selection_ref,
        )
    inactive_apply_node_ids = frozenset(
        () if actuation is None else actuation.inactive_apply_node_ids
    )
    closed_world_inputs = _resolve_closed_world_method_inputs(
        store,
        program_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        program_graph=program_graph,
        exec_plan=exec_plan,
        registry_bundle_ref=registry_bundle_ref,
        input_bindings_ref=input_bindings_ref,
        parameter_override_bundle_ref=parameter_override_bundle_ref,
        step=step,
        expected_invocation=model_input_invocation,
        semantic_horizon_step=semantic_horizon_step,
        model_state_context=model_state_context,
    )
    if closed_world_inputs is not None:
        selected_registry = closed_world_inputs.registry
        mechanism_registry = selected_registry.mechanism_registry
        slot_registry = selected_registry.slot_registry
        merge_registry = selected_registry.merge_registry
        selector_field_registry = selected_registry.selector_field_registry
        constraint_registry = selected_registry.constraint_registry
        units_registry = selected_registry.units_registry
    treasury = _execution_treasury(store, program_ref, exec_plan_ref, program_graph, exec_plan)
    dispatch_writes: dict[str, set[tuple[str, str]]] = {}
    if (
        closed_world_inputs is not None
        and any(node.node_kind == "method" for node in program_graph.nodes)
        and any(
            node.node_kind == "mechanism"
            or (
                node.node_kind == "op"
                and node.op is not None
                and node.op.op_kind == "apply_mechanism"
            )
            for node in program_graph.nodes
        )
    ):
        mixed_inventory = _program_graph_call_inventory(
            store,
            program_ref=program_ref,
            exec_plan_ref=exec_plan_ref,
            graph=program_graph,
            plan=exec_plan,
            mechanism_registry=mechanism_registry,
            steps=(step,),
            parameter_overrides=parameter_overrides,
            parameter_override_bundle_ref=parameter_override_bundle_ref,
            actuation_selection_ref=actuation_selection_ref,
        )
        dispatch_writes = _method_input_state_dependencies(
            mixed_inventory,
            execution_graph=program_graph,
            slot_registry=slot_registry,
            step=step,
            model_state_context=model_state_context,
        )
    order = exec_plan.order or [node.node_id for node in program_graph.nodes]
    node_map = {node.node_id: node for node in program_graph.nodes}
    if len(node_map) != len(program_graph.nodes):
        raise ValueError("duplicate_program_graph_node_id")
    mask_barrier_targets = _mask_barrier_targets(program_graph)
    ordering_dependencies: dict[str, tuple[str, ...]] = {}
    if lowered_ir.constraints or mask_barrier_targets:
        from polisyos.foundry.compile._graph import COMPOSITION_RELATIONS

        ordering_dependencies = _incoming_dependencies(
            program_graph, relations=COMPOSITION_RELATIONS | {"depends_on"}
        )
    constraint_input_notes = () if closed_world_inputs is None else closed_world_inputs.notes
    try:
        constraint_schedule = _schedule_lowered_constraints(lowered_ir, order=order, nodes=node_map)
        constraint_nodes = _validate_constraint_dependency_order(
            incoming=ordering_dependencies,
            order=order,
            nodes=node_map,
            schedule=constraint_schedule,
        )
    except (ProgramNodeValidationError, ValueError) as exc:
        refusal_code = exc.code if isinstance(exc, ProgramNodeValidationError) else None
        raise MethodExecutionAbortError(
            _build_failure_card(exc, node_id="check_constraints"),
            semantic_input_notes=(
                *constraint_input_notes,
                refusal_code or _CONSTRAINT_SCHEDULE_NOT_ESTABLISHED,
            ),
        ) from exc
    dataflow_bindings = (
        ()
        if closed_world_inputs is None or closed_world_inputs.source_resolution is None
        else closed_world_inputs.source_resolution.bindings
    )
    dataflow_nodes = {
        node_id
        for binding in dataflow_bindings
        for node_id in (binding.producer_node_id, binding.consumer_node_id)
    }
    if dataflow_nodes and callable(getattr(observer, "method_started", None)):
        raise ValueError("method_dataflow_numerical_observation_profile_not_established")
    metric_bindings: dict[tuple[str, str], MethodMetricBinding] = {}
    selected_slot_ids_by_node: dict[str, tuple[str, ...]] = {}
    metric_input_capture_required_by_node: dict[str, bool] = {}
    if capture is not None:
        if len(binding_rows) > METHOD_METRIC_BINDING_LIMIT:
            _abort_method_capture_limit(
                store,
                capture,
                reason="method_metric_binding_inventory_exceeds_capture_limit",
            )
        metric_bindings = {
            (binding.node_id, binding.output_slot_id): binding for binding in binding_rows
        }
        for binding in binding_rows:
            metric_input_capture_required_by_node[binding.node_id] = (
                metric_input_capture_required_by_node.get(binding.node_id, False)
                or (
                    binding.availability == "available"
                    and binding.law_id == METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_ID
                    and registered_method_metric_semantics_match(
                        binding.law_id, binding.semantics, method_fqn=binding.method_fqn
                    )
                )
            )
        selected_slots: dict[str, set[str]] = {}
        for binding in binding_rows:
            selected_slots.setdefault(binding.node_id, set()).add(binding.output_slot_id)
        selected_slot_ids_by_node = {
            node_id: tuple(sorted(slot_ids)) for node_id, slot_ids in selected_slots.items()
        }
        if any(type(node_id) is not str or not node_id or len(node_id) > 256 for node_id in order):
            _abort_method_capture_limit(
                store,
                capture,
                reason="method_execution_node_identity_exceeds_capture_limit",
            )
    if actuation_selection_ref is not None and capture is None:
        raise ValueError("program_graph_actuation_execution_capture_required")
    if capture is not None and (
        capture.actuation_selection_ref is not None or actuation_selection_ref is not None
    ):
        previous_selection = (
            None
            if capture.actuation_selection_ref is None
            else artifact_ref_identity_key(capture.actuation_selection_ref)
        )
        actual_selection = (
            None
            if actuation_selection_ref is None
            else artifact_ref_identity_key(actuation_selection_ref)
        )
        if capture.invocation_count and previous_selection != actual_selection:
            raise ValueError("program_graph_actuation_capture_selection_mismatch")
        capture.actuation_selection_ref = actuation_selection_ref
    selected_profile = return_selected_profile or capture is not None
    if selected_profile:
        require_return_selected_profile_writer(store, "put_bytes")
    current_invocation_id: str | None = None
    invocation_occurrence_ids: dict[int, str] = {}
    if capture is not None:
        method_classes, method_identities = _resolve_planned_method_identities(order, node_map)
        current_invocation_id = capture.begin_invocation()
        for plan_index, node_id in enumerate(order):
            node = node_map.get(node_id)
            occurrence_id = _method_occurrence_id(current_invocation_id, plan_index, node_id)
            invocation_occurrence_ids[plan_index] = occurrence_id
            planned_occurrence = _planned_method_occurrence(
                occurrence_id=occurrence_id,
                invocation_id=current_invocation_id,
                plan_index=plan_index,
                node=node,
                node_id=node_id,
                method_identity=method_identities.get(node_id),
                method_class=method_classes.get(node_id),
                selected_slot_ids=selected_slot_ids_by_node.get(node_id, ()),
                metric_input_capture_required=(
                    metric_input_capture_required_by_node.get(node_id, False)
                ),
            )
            if node_id in dataflow_nodes and planned_occurrence.dispatch is not None:
                planned_occurrence = planned_occurrence.model_copy(
                    update={
                        "dispatch": _dispatch_record_with_updates(
                            planned_occurrence.dispatch, step=step
                        )
                    }
                )
            capture.occurrences.append(planned_occurrence)
    else:
        method_classes, method_identities = {}, {}
    dataflow_output_slots: dict[str, tuple[str, ...]] = {}
    if dataflow_nodes:
        if capture is None:
            raise ValueError("method_dataflow_actual_occurrence_capture_required")
        if len(capture.method_output_consumptions) + len(dataflow_bindings) > 128:
            raise ValueError("method_dataflow_consumption_inventory_exceeds_capture_limit")
        for dataflow_node_id in sorted(dataflow_nodes):
            signature = method_classes[dataflow_node_id].signature
            if any(
                slot.slot_type is not SlotType.SCALAR or slot.shape != ()
                for slot in signature.output_slots
            ):
                raise ValueError("method_dataflow_output_scalar_profile_unsupported")
            slots = tuple(slot.name for slot in signature.output_slots)
            if any((dataflow_node_id, slot) in metric_bindings for slot in slots):
                raise ValueError("method_dataflow_metric_output_overlap_unsupported")
            dataflow_output_slots[dataflow_node_id] = slots
    effective_seed = (
        seed if seed is not None else ((exec_plan.random_seed or 0) if treasury is not None else 0)
    )
    method_dag_execution: _ProgramGraphMethodExecution | None = None
    method_schedule_mode: Literal["sequential", "async"] | None = None
    method_schedule_waves: list[tuple[str, ...]] = []
    tracks_method_schedule = (
        capture is not None
        and len(order) == len(set(order))
        and any(
            node_map.get(node_id) is not None and node_map[node_id].node_kind == "method"
            for node_id in order
        )
    )
    method_execution_order = tuple(
        node_id
        for node_id in order
        if node_map.get(node_id) is not None and node_map[node_id].node_kind == "method"
    )
    isolated_method_subgraph = _program_graph_has_isolated_method_subgraph(
        program_graph, order=tuple(order)
    )
    if tracks_method_schedule:
        method_schedule_mode = "sequential"
        if method_execution_mode == "async":
            assert capture is not None
            async_barrier_reasons: list[str] = []
            if not isolated_method_subgraph:
                async_barrier_reasons.append("method_dag_async_graph_isolation_not_established")
            if parameter_overrides or parameter_override_bundle_ref is not None:
                async_barrier_reasons.append(
                    "method_dag_async_parameter_override_profile_not_supported"
                )
            if actuation is not None:
                async_barrier_reasons.append("method_dag_async_actuation_profile_not_supported")
            if closed_world_inputs is None:
                async_barrier_reasons.append("method_dag_async_selected_inputs_not_established")
            elif closed_world_inputs.source_resolution is None:
                async_barrier_reasons.append("method_dag_async_input_ports_not_established")
            if observer is not None:
                async_barrier_reasons.append("method_dag_async_observer_order_not_supported")
            if async_barrier_reasons:
                capture.limitations.extend(async_barrier_reasons)
            else:
                method_input_state = _program_graph_method_initial_input_state(
                    program_graph,
                    state=base_state,
                    method_classes=method_classes,
                    slot_registry=slot_registry,
                    closed_world=closed_world_inputs,
                    model_state_context=model_state_context,
                )
                if method_input_state is not None:
                    method_seed_by_node: dict[str, int] = {}
                    root_seed_key = jax.random.PRNGKey(effective_seed)
                    seed_key = root_seed_key
                    for method_node_id in method_execution_order:
                        node_key = (
                            root_seed_key
                            if treasury is None
                            else _treasury_node_key(root_seed_key, treasury, method_node_id)
                        )
                        if treasury is None:
                            seed_key, method_step_key = jax.random.split(seed_key)
                        else:
                            _, method_step_key = jax.random.split(node_key)
                        method_seed_by_node[method_node_id] = _seed_from_key(method_step_key)
                    method_dag_execution = _execute_program_graph_method_dag(
                        program_graph,
                        order=method_execution_order,
                        method_classes=method_classes,
                        initial_state=method_input_state,
                        seed_by_node=method_seed_by_node,
                        allow_parallel=True,
                    )
                    if method_dag_execution is not None:
                        method_schedule_mode = "async"
                        method_schedule_waves = list(method_dag_execution.waves)
                    else:
                        capture.limitations.append("method_dag_async_not_admitted")
                else:
                    capture.limitations.append("method_dag_async_runtime_barrier_present")
    if observer is not None:
        observer.graph_started(
            step=step,
            seed=effective_seed,
            base_state_ref=base_ref,
            nodes=tuple(
                (
                    node_id,
                    str(node_map[node_id].node_kind) if node_id in node_map else "unknown",
                    str(node_map[node_id].op.op_kind)
                    if node_id in node_map and node_map[node_id].op is not None
                    else None,
                )
                for node_id in order
            ),
        )
    env_manifest_ref: EnvironmentManifestRef | None = None
    env_fingerprint: str | None = None
    should_capture_environment = capture_env or (
        capture is not None and capture.environment_manifest_ref is None
    )
    if should_capture_environment:
        loaded_method_identities = [
            method_identities[node_id] for node_id in order if node_id in method_identities
        ]
        env_manifest = capture_environment(
            project_root=project_root,
            include_git=True,
            include_dependencies=True,
            custom_metadata={
                "seed": effective_seed,
                "seed_source": "explicit_override"
                if seed is not None
                else ("exec_plan" if treasury is not None else "legacy_default"),
                "randomization_profile": TREASURY_SALTS_PROFILE
                if treasury is not None
                else "legacy",
                "exec_plan_id": str(artifact_id(exec_plan_ref)),
                "loaded_method_identities": loaded_method_identities,
                "environment_fingerprint_excludes_loaded_method_identity": True,
                "environment_identity_scope": "loaded_method_class_source_only",
            },
        )
        env_manifest_ref = _persist_environment_manifest(
            store,
            env_manifest,
            exec_plan_ref,
            return_selected_profile=selected_profile,
        )
        env_fingerprint = env_manifest.fingerprint
        if capture is not None:
            capture.environment_manifest_ref = env_manifest_ref
            for limitation in (
                "environment_fingerprint_excludes_loaded_method_identity",
                "environment_manifest_captured_before_method_dispatch",
            ):
                if limitation not in capture.limitations:
                    capture.limitations.append(limitation)
        _log_environment_captured(env_manifest)

    observed_ranges = None
    if persist_welfare_bound_reports and welfare_bound_mode != "off":
        observed_ranges = (
            load_observed_range_bundle(store, observed_range_bundle_ref)
            if observed_range_bundle_ref is not None
            else None
        )

    incoming_dependencies = _incoming_dependencies(program_graph)

    n_agents = getattr(base_state.agents, "size", None)
    if n_agents is None:
        n_agents = int(base_state.agents.income.shape[0])
    n_firms = getattr(base_state.firms, "size", None)
    if n_firms is None:
        n_firms = int(base_state.firms.capital.shape[0])

    key = jax.random.PRNGKey(effective_seed)
    root_key = key
    tax_rate_value = _resolve_income_tax_rate(
        program_graph,
        store,
        step,
        parameter_overrides=parameter_overrides,
        inactive_node_ids=inactive_apply_node_ids,
    )
    visible_state = base_state
    patch_records: dict[str, list[dict[str, Any]]] = {}
    precision_tracker = MethodPatchPrecisionTracker(
        {
            slot_id
            for candidate in program_graph.nodes
            if candidate.node_kind == "method"
            for slot_id in candidate.outputs
        }
    )
    ops: list[PatchOp] = []
    applied_nodes = 0
    skipped_nodes = 0
    failure_cards: list[FailureCard] = []
    failure_cards_dropped = 0
    provenance: dict[str, list[str]] = {}
    derived_artifacts: list[tuple[str, ArtifactRef]] = []
    touched_slots: set[str] = set()
    executed_mutating_nodes: set[str] = set()
    pending_writes: set[tuple[str, str]] = set()
    applied_writes: set[tuple[str, str]] = set()
    op_nodes = 0
    masks: dict[str, tuple[jnp.ndarray, SlotScope]] = {}
    constraint_reports: list[ConstraintReport] = []

    def _precision_state_values(
        state: Any,
        slot_ids: Iterable[str],
        context: ModelStatePatchContext | None,
    ) -> dict[str, Any]:
        """Read exact physical state sources without interpreting slot names."""
        values: dict[str, Any] = {}
        for slot_id in slot_ids:
            slot = slot_registry.slots.get(slot_id)
            if slot is None:
                continue
            if slot.state_path:
                values[slot_id] = get_state_path(state, slot.state_path)
            elif _model_state_contains_slot(context, slot_id):
                assert context is not None
                if state is not context.bound_state.state:
                    raise ValueError("model_scalar_state_execution_context_state_mismatch")
                if context.is_agent_boolean_slot(slot_id):
                    continue
                values[slot_id] = _read_model_state_slot(context, slot_id)
        return values

    def _flush_pending_records() -> None:
        nonlocal patch_records, visible_state, model_state_context
        if not patch_records:
            return
        touched_slots.update(patch_records.keys())
        base_values = _precision_state_values(visible_state, patch_records, model_state_context)
        exact_targets = precision_tracker.before_flush(patch_records, base_values)
        merged_ops = merge_patch_records(
            store,
            patch_records,
            base_values=base_values,
            slot_registry=slot_registry,
            merge_registry=merge_registry,
            return_selected_profile=selected_profile,
            model_state_context=model_state_context,
        )
        visible_state = apply_ops_to_state(
            store,
            base_state=visible_state,
            ops=merged_ops,
            slot_registry=slot_registry,
            merge_registry=merge_registry,
            model_state_context=model_state_context,
        )
        if dispatch_writes:
            applied_writes.update(pending_writes)
            pending_writes.clear()
        if model_state_context is not None:
            model_state_context = model_state_context.with_state(visible_state)
        precision_tracker.after_flush(
            exact_targets,
            _precision_state_values(visible_state, exact_targets, model_state_context),
        )
        patch_records = {}

    def _persist_welfare_report(node: Any, report: Any) -> None:
        if report is None or not persist_welfare_bound_reports:
            return
        report_inputs = [
            artifact_input_ref(exec_plan_ref, role="exec_plan"),
        ]
        if base_ref is not None:
            report_inputs.append(input_ref_from_artifact_ref(base_ref, role="base_state_snapshot"))
        if node.params_ref is not None:
            report_inputs.append(
                input_ref_from_artifact_ref(node.params_ref, role="mechanism_params")
            )
        if parameter_override_bundle_ref is not None:
            report_inputs.append(
                input_ref_from_artifact_ref(
                    parameter_override_bundle_ref,
                    role="parameter_override_bundle",
                )
            )
        if observed_range_bundle_ref is not None:
            report_inputs.append(
                input_ref_from_artifact_ref(observed_range_bundle_ref, role="observed_range_bundle")
            )
        report_ref = persist_welfare_bound_report(store, report, inputs=report_inputs)
        derived_artifacts.append((f"welfare_bound_report:{node.node_id}", report_ref))

    pending_method_dag_abort: tuple[MethodExecutionAbortError, Exception | None] | None = None
    processed_method_dag_failed_wave: set[str] = set()
    for plan_index, node_id in enumerate(order):
        occurrence_id = invocation_occurrence_ids.get(plan_index)
        node = node_map.get(node_id)
        if node is None:
            if observer is not None:
                observer.node_finished(
                    step=step, plan_index=plan_index, node_id=node_id, status="failed"
                )
            card = _build_failure_card(
                ProgramNodeValidationError(
                    f"ExecPlan referenced unknown node '{node_id}'",
                    node_id=node_id,
                    code="unknown_exec_plan_node",
                ),
                node_id=node_id,
                slot_context=(),
            )
            failure_cards_dropped += _append_failure_card(failure_cards, card)
            if capture is not None and occurrence_id is not None:
                _replace_capture_occurrence(capture, occurrence_id, status="failed")
            if _should_abort(card, strictness):
                abort_error = MethodExecutionAbortError(
                    card,
                    semantic_input_notes=(
                        () if closed_world_inputs is None else closed_world_inputs.notes
                    ),
                )
                _mark_unfinished_capture_occurrences_skipped(
                    capture,
                    invocation_id=current_invocation_id or "",
                    after_plan_index=plan_index,
                )
                if capture is not None:
                    abort_error.method_execution_bundle_ref = persist_method_execution_capture(
                        store,
                        capture,
                    )
                raise abort_error
            skipped_nodes += 1
            continue
        occurrence_status: Literal["succeeded", "failed", "skipped"] = "succeeded"
        occurrence_output_slots: list[MethodExecutionOutputSlot] | None = None
        occurrence_returned_slots: list[MethodExecutionReturnedSlot] | None = None
        occurrence_inventory_status: (
            Literal["captured", "not_established", "not_started"] | None
        ) = None
        occurrence_inventory_limitation: str | None = None
        occurrence_inventory_observed_count: int | None = None
        occurrence_inventory_limit: int | None = None
        occurrence_dispatch: MethodExecutionDispatchRecord | None = None
        occurrence_artifacts: list[MethodExecutionArtifact] | None = None
        occurrence_restricted_call_witness: RestrictedMethodCallWitness | None = None
        occurrence_artifact_inventory_status: (
            Literal["captured", "not_established", "not_started"] | None
        ) = None
        occurrence_artifact_inventory_limitation: str | None = None
        occurrence_artifact_inventory_observed_count: int | None = None
        occurrence_artifact_inventory_limit: int | None = None
        abort_error: MethodExecutionAbortError | None = None
        abort_cause: Exception | None = None
        try:
            if node_id in inactive_apply_node_ids:
                # Keep the full planned/captured denominator while preventing
                # construction, provider lookup and numerical emission.
                skipped_nodes += 1
                occurrence_status = "skipped"
                continue
            barrier_target = mask_barrier_targets.get(node_id, node_id)
            node_key = (
                _treasury_node_key(root_key, treasury, node_id) if treasury is not None else key
            )
            if patch_records:
                dependencies = incoming_dependencies.get(barrier_target, ())
                if barrier_target != node_id:
                    # A mask reads its own predecessors as well as the paired apply node's.
                    dependencies += ordering_dependencies.get(node_id, ())
                if not executed_mutating_nodes.isdisjoint(dependencies):
                    _flush_pending_records()
            missing_predecessors = tuple(
                predecessor
                for predecessor in required_predecessors.get(node_id, ())
                if predecessor not in executed_mutating_nodes
            )
            if node.node_kind == "op":
                op_nodes += 1
                if node.op is None:
                    raise ProgramNodeValidationError(
                        f"Program op node '{node_id}' is missing op payload",
                        node_id=node_id,
                        op_kind=None,
                        code="missing_program_op",
                    )
                if node.op.op_kind == "make_mask":
                    selector_payload = node.op.params.get("selector") or {}
                    target = _parse_selector_payload(selector_payload, node=node)
                    mask, scope = evaluate_selector(
                        target,
                        visible_state,
                        selector_field_registry=selector_field_registry,
                    )
                    masks[node.node_id] = (mask, scope)
                    continue
                if node.op.op_kind == "apply_mechanism":
                    key, patch_map, payload, welfare_report = _execute_mechanism_like_node(
                        store,
                        node=node,
                        visible_state=visible_state,
                        selector_field_registry=selector_field_registry,
                        masks=masks,
                        step=step,
                        key=node_key,
                        n_agents=n_agents,
                        n_firms=n_firms,
                        mechanism_registry=mechanism_registry,
                        parameter_overrides=parameter_overrides,
                        observed_ranges=observed_ranges,
                        slot_registry=slot_registry,
                        merge_registry=merge_registry,
                        tax_rate_value=tax_rate_value,
                        welfare_bound_mode=welfare_bound_mode,
                        plan_index=plan_index,
                        observer=observer,
                        model_state_context=model_state_context,
                        missing_predecessors=missing_predecessors,
                    )
                    if patch_map is None:
                        skipped_nodes += 1
                        occurrence_status = "skipped"
                        continue
                    _append_patch_map_records(
                        patch_records,
                        node=node,
                        payload=payload,
                        patch_map=patch_map,
                    )
                    if dispatch_writes:
                        pending_writes.update(
                            (node_id, slot_id) for slot_id, changes in patch_map.items() if changes
                        )
                    _persist_welfare_report(node, welfare_report)
                    applied_nodes += 1
                    executed_mutating_nodes.add(node_id)
                    continue
                if node.op.op_kind == "merge_state":
                    _flush_pending_records()
                    continue
                if node.op.op_kind == "check_constraints":
                    lowered_constraints = constraint_schedule[node_id]
                    if not lowered_constraints:
                        continue
                    from polisyos.foundry.validation.constraints_engine import (
                        check_constraints as evaluate_lowered_constraints,
                    )

                    if (
                        units_registry is None
                        and registry_bundle_ref is not None
                        and any(isinstance(item.expected, Mapping) for item in lowered_constraints)
                    ):
                        registry_payload = load_registry_bundle_payload(store, registry_bundle_ref)
                        if registry_payload.units_registry is not None:
                            units_registry = load_model(
                                store, registry_payload.units_registry, UnitsRegistry
                            )
                    constraint_reports.append(
                        evaluate_lowered_constraints(
                            constraints=lowered_constraints,
                            slot_registry=slot_registry,
                            state=visible_state,
                            units_registry=units_registry,
                        )
                    )
                    continue
                raise ProgramNodeValidationError(
                    f"Unsupported program op '{node.op.op_kind}'",
                    node_id=node_id,
                    op_kind=node.op.op_kind,
                    code="unsupported_program_op",
                )
            if node.node_kind == "mechanism":
                key, patch_map, payload, welfare_report = _execute_mechanism_like_node(
                    store,
                    node=node,
                    visible_state=visible_state,
                    selector_field_registry=selector_field_registry,
                    masks=masks,
                    step=step,
                    key=node_key,
                    n_agents=n_agents,
                    n_firms=n_firms,
                    mechanism_registry=mechanism_registry,
                    parameter_overrides=parameter_overrides,
                    observed_ranges=observed_ranges,
                    slot_registry=slot_registry,
                    merge_registry=merge_registry,
                    tax_rate_value=tax_rate_value,
                    welfare_bound_mode=welfare_bound_mode,
                    plan_index=plan_index,
                    observer=observer,
                    model_state_context=model_state_context,
                )
                if patch_map is None:
                    skipped_nodes += 1
                    occurrence_status = "skipped"
                    continue
                _append_patch_map_records(
                    patch_records,
                    node=node,
                    payload=payload,
                    patch_map=patch_map,
                )
                if dispatch_writes:
                    pending_writes.update(
                        (node_id, slot_id) for slot_id, changes in patch_map.items() if changes
                    )
                _persist_welfare_report(node, welfare_report)
                applied_nodes += 1
                executed_mutating_nodes.add(node_id)
                continue
            if node.node_kind == "method":
                if required_writes := dispatch_writes.get(node_id):
                    if (
                        patch_records
                        or not required_writes.issubset(applied_writes)
                        or any(
                            writer not in executed_mutating_nodes for writer, _ in required_writes
                        )
                    ):
                        raise ProgramNodeValidationError(
                            "Selected mechanism writes were not applied before method dispatch.",
                            node_id=node_id,
                            code=_METHOD_STATE_WRITES_MISSING,
                        )
                method_fqn = node.method_fqn
                if not method_fqn:
                    raise ProgramNodeValidationError(
                        f"Method node '{node_id}' is missing method_fqn",
                        node_id=node_id,
                        code="missing_method_fqn",
                    )
                from polisyos.foundry.methods import get_registry, resolve_selected_method
                from polisyos.foundry.methods.backends.dispatch import MethodDispatcher

                registry = get_registry()
                method_class = method_classes.get(node_id) or resolve_selected_method(
                    method_fqn,
                    version=node.method_version,
                    registry=registry,
                )
                signature = method_class.signature
                patch_target_operations = _validated_method_patch_operations(
                    store,
                    node=node,
                    method_class=method_class,
                    registry_bundle_ref=registry_bundle_ref,
                    closed_world=closed_world_inputs,
                    slot_registry=slot_registry,
                    merge_registry=merge_registry,
                    model_state_context=model_state_context,
                )
                if (
                    method_dag_execution is not None
                    and node_id in method_dag_execution.blocked_node_ids
                ):
                    raise _ProgramGraphMethodDependencyBlockedError(
                        node, tuple(method_dag_execution.errors_by_node)
                    )
                dispatcher = MethodDispatcher.get_instance()
                key, step_key = jax.random.split(node_key)
                planned_occurrence = (
                    next(
                        item
                        for item in capture.occurrences
                        if capture is not None and item.occurrence_id == occurrence_id
                    )
                    if capture is not None and occurrence_id is not None
                    else None
                )
                selected_method_outputs = _prepare_method_output_arguments(
                    store,
                    capture=capture,
                    occurrence=planned_occurrence,
                    node=node,
                    method_class=method_class,
                    method_classes=method_classes,
                )
                method_dispatch_state = _materialize_exact_method_input_state(
                    visible_state,
                    node=node,
                    method_class=method_class,
                    slot_registry=slot_registry,
                    closed_world=closed_world_inputs,
                    model_state_context=model_state_context,
                    method_output_values={
                        name: output.value for name, output in selected_method_outputs.items()
                    },
                )
                planned_dispatch = (
                    planned_occurrence.dispatch if planned_occurrence is not None else None
                )
                method_started_at = datetime.now(UTC)
                method_started_counter = time.perf_counter()
                precomputed_dispatch_timing = (
                    None
                    if method_dag_execution is None
                    else method_dag_execution.dispatch_timings_by_node.get(node_id)
                )
                if precomputed_dispatch_timing is not None:
                    method_started_at = precomputed_dispatch_timing.started_at
                    method_started_counter -= precomputed_dispatch_timing.elapsed_ms / 1000.0
                method_seed = _seed_from_key(step_key)
                key_words = _method_key_words(step_key)
                signature_input_ids = (
                    tuple(sorted(slot.name for slot in signature.input_slots))
                    if len(signature.input_slots) <= 32
                    else ()
                )
                remaining_input_bytes = (
                    max(_MAX_METHOD_CAPTURE_INPUT_BYTES - capture.input_capture_bytes_used, 0)
                    if capture is not None
                    else 0
                )
                prestate_arrays = (
                    _bounded_method_input_arrays(
                        method_dispatch_state,
                        slot_ids=signature_input_ids,
                        require_vectors=False,
                        max_bytes=min(_MAX_METHOD_PRESTATE_HASH_BYTES, remaining_input_bytes),
                    )
                    if planned_dispatch is not None and signature_input_ids
                    else None
                )
                prestate_byte_count = (
                    0
                    if prestate_arrays is None
                    else sum(array.nbytes for array in prestate_arrays.values())
                )
                if capture is not None and prestate_arrays is not None:
                    capture.input_capture_bytes_used += prestate_byte_count
                prestate_identity = (
                    _method_dispatch_input_identity(prestate_arrays)
                    if prestate_arrays is not None
                    else None
                )
                selected_bindings = [
                    binding
                    for (bound_node_id, _slot_id), binding in metric_bindings.items()
                    if bound_node_id == node_id
                ]
                input_law_bindings = [
                    binding
                    for binding in selected_bindings
                    if binding.availability == "available"
                    and binding.law_id == METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_ID
                    and registered_method_metric_semantics_match(
                        binding.law_id,
                        binding.semantics,
                        method_fqn=binding.method_fqn,
                    )
                ]
                if len(input_law_bindings) > 1:
                    raise ValueError("method_metric_multiple_input_laws_for_node_dispatch")
                selected_binding = input_law_bindings[0] if input_law_bindings else None
                if capture is not None and occurrence_id is not None:
                    (
                        dispatch_input_slot_values,
                        dispatch_input_role_values,
                        metric_input_capture_ref,
                        metric_input_capture_status,
                        metric_input_capture_limitation,
                        dispatch_prestate_ref,
                    ) = _capture_method_metric_dispatch_inputs(
                        store,
                        capture=capture,
                        occurrence_id=occurrence_id,
                        invocation_id=current_invocation_id or "",
                        node_id=node_id,
                        step=step,
                        state=method_dispatch_state,
                        input_arrays=prestate_arrays,
                        method_class=method_class,
                        binding=selected_binding,
                        prestate_identity=prestate_identity,
                        source_state_ref=(method_input_state_source_ref or base_ref),
                    )
                else:
                    dispatch_input_slot_values = ()
                    dispatch_input_role_values = ()
                    metric_input_capture_ref = None
                    metric_input_capture_status = "not_required"
                    metric_input_capture_limitation = None
                    dispatch_prestate_ref = None
                if selected_method_outputs and (
                    prestate_arrays is None
                    or any(
                        not any(
                            captured.slot_id == name and captured.status == "captured"
                            for captured in dispatch_input_slot_values
                        )
                        for name in selected_method_outputs
                    )
                ):
                    raise ValueError("method_dataflow_consumer_argument_capture_required")
                method_output_consumptions = (
                    _method_output_consumption_rows(
                        occurrence=planned_occurrence,
                        method_class=method_class,
                        state=method_dispatch_state,
                        selected=selected_method_outputs,
                    )
                    if planned_occurrence is not None and selected_method_outputs
                    else ()
                )
                prepared_dispatch_call = None
                if node_id in dataflow_nodes and method_dag_execution is None:
                    prepared_dispatch_call = dispatcher.prepare_call(
                        method_class=method_class,
                        signature=signature,
                        state=method_dispatch_state,
                        params=node.method_params,
                        seed=method_seed,
                    )
                observed_method_started = getattr(observer, "method_started", None)
                observed_method_finished = getattr(observer, "method_finished", None)
                if callable(observed_method_started):
                    if closed_world_inputs is None or not isinstance(
                        method_dispatch_state, Mapping
                    ):
                        raise ProgramNodeValidationError(
                            "Method observation requires the declared closed input profile",
                            node_id=node.node_id,
                            method_fqn=method_fqn,
                            code="method_call_observation_profile_not_established",
                        )
                    prepared_method_call, prepared_dispatch_call = _prepare_method_call_observation(
                        dispatcher=dispatcher,
                        node=node,
                        method_class=method_class,
                        state=method_dispatch_state,
                        step=step,
                        plan_index=plan_index,
                        root_seed=effective_seed,
                        step_key=step_key,
                    )
                    observed_method_started(
                        step=step,
                        plan_index=plan_index,
                        node_id=node_id,
                        prepared_call=prepared_method_call,
                    )
                observed_method_status: Literal["returned", "raised"] = "raised"
                try:
                    try:
                        if method_dag_execution is None:
                            if (
                                tracks_method_schedule
                                and method_schedule_mode == "sequential"
                                and node.node_kind == "method"
                            ):
                                method_schedule_waves.append((node_id,))
                            method_result = dispatcher.dispatch(
                                method_class=method_class,
                                signature=signature,
                                state=method_dispatch_state,
                                params=node.method_params,
                                seed=method_seed,
                                _prepared_call=prepared_dispatch_call,
                            )
                        elif node_id in method_dag_execution.errors_by_node:
                            raise method_dag_execution.errors_by_node[node_id]
                        elif node_id in method_dag_execution.blocked_node_ids:
                            raise _ProgramGraphMethodDependencyBlockedError(
                                node, tuple(method_dag_execution.errors_by_node)
                            )
                        else:
                            method_result = method_dag_execution.results_by_node.get(node_id)
                            if method_result is None:
                                raise ProgramNodeValidationError(
                                    "Parallel method DAG result is absent for an attempted node",
                                    node_id=node_id,
                                    method_fqn=method_fqn,
                                    code="method_dag_runtime_result_missing",
                                )
                        observed_method_status = "returned"
                    except KeyError as lookup_error:
                        if closed_world_inputs is None:
                            raise
                        raise ProgramNodeValidationError(
                            "Declared method invocation attempted an unavailable lookup",
                            node_id=node.node_id,
                            method_fqn=method_fqn,
                            code="method_input_lookup_failed",
                        ) from lookup_error
                    if closed_world_inputs is not None:
                        _verify_selected_method_argument_identities(
                            method_dispatch_state,
                            node=node,
                            selected=closed_world_inputs,
                        )
                    if selected_method_outputs and (
                        planned_occurrence is None
                        or method_output_consumptions
                        != _method_output_consumption_rows(
                            occurrence=planned_occurrence,
                            method_class=method_class,
                            state=method_dispatch_state,
                            selected=selected_method_outputs,
                        )
                    ):
                        raise ValueError("method_dataflow_consumer_argument_mutated")
                except Exception as dispatch_error:
                    if planned_dispatch is not None and not isinstance(
                        dispatch_error, _ProgramGraphMethodDependencyBlockedError
                    ):
                        occurrence_dispatch = _failed_method_dispatch_record(
                            planned_dispatch,
                            started_at=method_started_at,
                            started_counter=method_started_counter,
                            method_seed=method_seed,
                            key_words=key_words,
                            root_seed=effective_seed,
                            step=step,
                            prestate_identity=prestate_identity,
                            input_state_ref=dispatch_prestate_ref,
                            source_state_ref=(method_input_state_source_ref or base_ref),
                            method_class=method_class,
                            error=dispatch_error,
                            input_slot_values=dispatch_input_slot_values,
                            input_role_values=dispatch_input_role_values,
                            metric_input_capture_ref=metric_input_capture_ref,
                            metric_input_capture_status=metric_input_capture_status,
                            metric_input_capture_limitation=metric_input_capture_limitation,
                            dispatch_completed_at=(
                                None
                                if precomputed_dispatch_timing is None
                                else precomputed_dispatch_timing.completed_at
                            ),
                            dispatch_elapsed_ms=(
                                None
                                if precomputed_dispatch_timing is None
                                else precomputed_dispatch_timing.elapsed_ms
                            ),
                        )
                        if method_output_consumptions:
                            assert capture is not None
                            capture.method_output_consumptions.extend(method_output_consumptions)
                    raise
                finally:
                    if prepared_dispatch_call is not None and callable(observed_method_finished):
                        observed_method_finished(
                            step=step,
                            plan_index=plan_index,
                            node_id=node_id,
                            status=observed_method_status,
                        )
                if capture is not None and occurrence_id is not None:
                    occurrence = planned_occurrence
                    if occurrence is None or planned_dispatch is None:
                        raise ValueError("method_execution_occurrence_not_predeclared")
                    identity = method_identities.get(node_id, {})
                    occurrence_dispatch = _successful_method_dispatch_record(
                        planned_dispatch,
                        started_at=method_started_at,
                        started_counter=method_started_counter,
                        method_seed=method_seed,
                        key_words=key_words,
                        root_seed=effective_seed,
                        step=step,
                        prestate_identity=prestate_identity,
                        input_state_ref=dispatch_prestate_ref,
                        source_state_ref=(method_input_state_source_ref or base_ref),
                        method_class=method_class,
                        method_result=method_result,
                        input_slot_values=dispatch_input_slot_values,
                        input_role_values=dispatch_input_role_values,
                        metric_input_capture_ref=metric_input_capture_ref,
                        metric_input_capture_status=metric_input_capture_status,
                        metric_input_capture_limitation=metric_input_capture_limitation,
                        dispatch_completed_at=(
                            None
                            if precomputed_dispatch_timing is None
                            else precomputed_dispatch_timing.completed_at
                        ),
                        dispatch_elapsed_ms=(
                            None
                            if precomputed_dispatch_timing is None
                            else precomputed_dispatch_timing.elapsed_ms
                        ),
                    )
                    if node_id in dataflow_nodes:
                        _append_method_patch_records(
                            {},
                            {},
                            node=node,
                            output_payload=method_result.output,
                            strict_outputs=True,
                            method_class=method_class,
                            patch_target_operations=patch_target_operations,
                        )
                    if registered_ex_ante_quantity_kind(signature.fqn) is not None:
                        from polisyos.foundry.methods.catalog.policy.restricted_executable_profile import (
                            bind_occurrence_call_witness,
                        )

                        occurrence_restricted_call_witness = bind_occurrence_call_witness(
                            evidence=getattr(method_result, "restricted_invocation", None),
                            occurrence=occurrence,
                            input_capture_ref=metric_input_capture_ref,
                            input_capture_status=metric_input_capture_status,
                        )
                    (
                        occurrence_output_slots,
                        occurrence_returned_slots,
                        occurrence_inventory_status,
                        occurrence_inventory_limitation,
                        occurrence_inventory_observed_count,
                        occurrence_inventory_limit,
                    ) = _capture_method_outputs(
                        store,
                        capture=capture,
                        occurrence=occurrence,
                        method_class=method_class,
                        method_result=method_result,
                        method_identity=identity,
                        bindings=metric_bindings,
                        dataflow_slots=dataflow_output_slots.get(node_id, ()),
                    )
                    if node_id in dataflow_nodes and (
                        occurrence_inventory_status != "captured"
                        or set(dataflow_output_slots[node_id])
                        != {
                            output.slot_id
                            for output in occurrence_output_slots
                            if output.status == "captured"
                        }
                    ):
                        raise ValueError("method_dataflow_actual_output_capture_incomplete")
                    (
                        occurrence_artifacts,
                        occurrence_artifact_inventory_status,
                        occurrence_artifact_inventory_limitation,
                        occurrence_artifact_inventory_observed_count,
                        occurrence_artifact_inventory_limit,
                    ) = _capture_method_artifacts(
                        store,
                        capture=capture,
                        occurrence=occurrence,
                        method_result=method_result,
                    )
                if node_id not in dataflow_nodes:
                    _append_method_patch_records(
                        patch_records,
                        provenance,
                        node=node,
                        output_payload=method_result.output,
                        strict_outputs=(
                            closed_world_inputs is not None or bool(patch_target_operations)
                        ),
                        method_class=method_class,
                        patch_target_operations=patch_target_operations,
                    )
                if method_output_consumptions:
                    assert capture is not None
                    capture.method_output_consumptions.extend(method_output_consumptions)
                precision_tracker.activate(patch_target_operations, method_fqn=method_fqn)
                applied_nodes += 1
                executed_mutating_nodes.add(node_id)
                continue
            raise ProgramNodeValidationError(
                f"Unsupported node kind '{node.node_kind}'",
                node_id=node_id,
                code="unsupported_node_kind",
            )
        except _CLASSIFIED_EXECUTOR_FAILURES as exc:
            card = _build_failure_card(
                exc,
                node=node,
                slot_context=tuple(node.inputs) + tuple(node.outputs),
            )
            failure_cards_dropped += _append_failure_card(failure_cards, card)
            logger.warning(
                "Program node '%s' failed [%s/%s]: %s",
                node_id,
                card.severity.value,
                card.failure_kind.value,
                card.error_message,
            )
            refusal_code = (
                exc.code
                if isinstance(
                    exc, (RuntimeMechanismSelectionError, UnsupportedRuntimeFidelityError)
                )
                or (
                    isinstance(exc, ProgramNodeValidationError)
                    and exc.code in {_ORDERED_PREDECESSOR_UNAVAILABLE, _METHOD_STATE_WRITES_MISSING}
                )
                else None
            )
            if refusal_code is None and (
                node_id in constraint_nodes
                or (node.op is not None and node.op.op_kind == "check_constraints")
            ):
                refusal_code = _CONSTRAINT_EVALUATION_NOT_ESTABLISHED
            if isinstance(exc, _ProgramGraphMethodDependencyBlockedError) and refusal_code is None:
                occurrence_status = "skipped"
                skipped_nodes += 1
            elif (
                refusal_code is not None
                or isinstance(exc, MethodPatchArithmeticPrecisionError)
                or _should_abort(card, strictness)
            ):
                occurrence_status = "failed"
                refusal_notes = () if closed_world_inputs is None else closed_world_inputs.notes
                if refusal_code is not None:
                    refusal_notes = (*refusal_notes, refusal_code)
                abort_error = MethodExecutionAbortError(
                    card,
                    semantic_input_notes=refusal_notes,
                )
                abort_cause = exc
            else:
                occurrence_status = "failed"
                skipped_nodes += 1
        finally:
            if observer is not None:
                observer.node_finished(
                    step=step,
                    plan_index=plan_index,
                    node_id=node_id,
                    status=occurrence_status,
                )
            if capture is not None and occurrence_id is not None:
                _replace_capture_occurrence(
                    capture,
                    occurrence_id,
                    status=occurrence_status,
                    output_slots=occurrence_output_slots,
                    returned_slots=occurrence_returned_slots,
                    returned_slot_inventory_status=occurrence_inventory_status,
                    returned_slot_inventory_limitation=occurrence_inventory_limitation,
                    returned_slot_inventory_observed_count=occurrence_inventory_observed_count,
                    returned_slot_inventory_limit=occurrence_inventory_limit,
                    artifact_inventory_status=occurrence_artifact_inventory_status,
                    artifact_inventory_limitation=occurrence_artifact_inventory_limitation,
                    artifact_inventory_observed_count=occurrence_artifact_inventory_observed_count,
                    artifact_inventory_limit=occurrence_artifact_inventory_limit,
                    dispatch=occurrence_dispatch,
                    artifacts=occurrence_artifacts,
                    restricted_call_witness=occurrence_restricted_call_witness,
                )
        if abort_error is not None:
            if (
                method_dag_execution is not None
                and method_dag_execution.errors_by_node
                and strictness is ExecutionStrictness.FAIL_CLOSED
            ):
                if pending_method_dag_abort is None:
                    pending_method_dag_abort = (abort_error, abort_cause)
            else:
                if (
                    tracks_method_schedule
                    and capture is not None
                    and current_invocation_id is not None
                    and method_schedule_mode is not None
                ):
                    _record_method_execution_runtime_schedule(
                        capture,
                        invocation_id=current_invocation_id,
                        mode=method_schedule_mode,
                        waves=method_schedule_waves,
                    )
                _mark_unfinished_capture_occurrences_skipped(
                    capture,
                    invocation_id=current_invocation_id or "",
                    after_plan_index=plan_index,
                )
                if capture is not None:
                    abort_error.method_execution_bundle_ref = persist_method_execution_capture(
                        store,
                        capture,
                    )
                raise abort_error from abort_cause
        if (
            method_dag_execution is not None
            and method_dag_execution.errors_by_node
            and strictness is ExecutionStrictness.FAIL_CLOSED
        ):
            if node_id in method_dag_execution.failed_wave_node_ids:
                processed_method_dag_failed_wave.add(node_id)
            if (
                pending_method_dag_abort is not None
                and method_dag_execution.failed_wave_node_ids <= processed_method_dag_failed_wave
            ):
                pending_error, pending_cause = pending_method_dag_abort
                if (
                    tracks_method_schedule
                    and capture is not None
                    and current_invocation_id is not None
                    and method_schedule_mode is not None
                ):
                    _record_method_execution_runtime_schedule(
                        capture,
                        invocation_id=current_invocation_id,
                        mode=method_schedule_mode,
                        waves=method_schedule_waves,
                    )
                _mark_unfinished_capture_occurrences_skipped(
                    capture,
                    invocation_id=current_invocation_id or "",
                    after_plan_index=plan_index,
                )
                if capture is not None:
                    pending_error.method_execution_bundle_ref = persist_method_execution_capture(
                        store,
                        capture,
                    )
                raise pending_error from pending_cause

    if (
        tracks_method_schedule
        and capture is not None
        and current_invocation_id is not None
        and method_schedule_mode is not None
    ):
        _record_method_execution_runtime_schedule(
            capture,
            invocation_id=current_invocation_id,
            mode=method_schedule_mode,
            waves=method_schedule_waves,
        )

    if dataflow_bindings:
        assert capture is not None
        assert closed_world_inputs is not None
        assert closed_world_inputs.source_resolution is not None
        try:
            _require_complete_method_output_transfers(
                capture,
                invocation_id=current_invocation_id or "",
                resolution=closed_world_inputs.source_resolution,
            )
        except ValueError as exc:
            card = _build_failure_card(exc, slot_context=())
            error = MethodExecutionAbortError(card, semantic_input_notes=closed_world_inputs.notes)
            error.method_execution_bundle_ref = persist_method_execution_capture(store, capture)
            raise error from exc

    checked_constraints = sum(report.total_constraints for report in constraint_reports)
    if checked_constraints != len(lowered_ir.constraints):
        exc = ValueError("Not all scheduled constraints were evaluated")
        error = MethodExecutionAbortError(
            _build_failure_card(exc, node_id="check_constraints"),
            semantic_input_notes=(*constraint_input_notes, _CONSTRAINT_EVALUATION_NOT_ESTABLISHED),
        )
        if capture is not None:
            error.method_execution_bundle_ref = persist_method_execution_capture(store, capture)
        raise error from exc
    hard_fail = any(report.hard_fail for report in constraint_reports)
    penalties = [
        report.penalty_total for report in constraint_reports if report.penalty_total is not None
    ]
    constraint_report = ConstraintReport(
        ok=not hard_fail,
        hard_fail=hard_fail,
        constraint_mode=(
            constraint_reports[0].constraint_mode
            if constraint_reports
            else lowered_ir.constraint_mode
        ),
        total_constraints=checked_constraints,
        violations=[verdict for report in constraint_reports for verdict in report.violations],
        penalty_total=sum(penalties, start=Decimal("0")) if penalties else None,
        notes=[note for report in constraint_reports for note in report.notes],
    )

    try:
        if patch_records:
            _flush_pending_records()

        ops = _build_state_delta_ops(
            store,
            base_state=base_state,
            final_state=visible_state,
            touched_slots=touched_slots,
            slot_registry=slot_registry,
            merge_registry=merge_registry,
            return_selected_profile=selected_profile,
            model_state_context=opening_model_state_context,
        )
        replayed_model_state_context = None
        if opening_model_state_context is not None and any(
            precision_tracker.is_active(op.slot_id) for op in ops
        ):
            replayed_state = apply_ops_to_state(
                store,
                base_state=base_state,
                ops=ops,
                slot_registry=slot_registry,
                merge_registry=merge_registry,
                model_state_context=opening_model_state_context,
            )
            replayed_model_state_context = opening_model_state_context.with_state(replayed_state)
        for op in ops:
            if not precision_tracker.is_active(op.slot_id):
                continue
            if op.op != "add" or op.value_ref is None or op.mask_ref is not None:
                precision_tracker.refuse_active(op.slot_id)
            initial_values = _precision_state_values(
                base_state, (op.slot_id,), opening_model_state_context
            )
            final_values = _precision_state_values(
                visible_state, (op.slot_id,), model_state_context
            )
            if op.slot_id not in initial_values or op.slot_id not in final_values:
                precision_tracker.refuse_active(op.slot_id)
            initial = initial_values[op.slot_id]
            final = final_values[op.slot_id]
            delta = load_tensor(store, op.value_ref)
            if replayed_model_state_context is None:
                replayed = apply_ops_for_slot(store, initial, (op,))
            else:
                replayed_values = _precision_state_values(
                    replayed_model_state_context.bound_state.state,
                    (op.slot_id,),
                    replayed_model_state_context,
                )
                if op.slot_id not in replayed_values:
                    precision_tracker.refuse_active(op.slot_id)
                replayed = replayed_values[op.slot_id]
            precision_tracker.verify_serialized_delta(
                op.slot_id, base=initial, final=final, delta=delta, replayed=replayed
            )
    except MethodPatchArithmeticPrecisionError as exc:
        card = _build_failure_card(exc, slot_context=(exc.slot_id,))
        abort_error = MethodExecutionAbortError(
            card,
            semantic_input_notes=(() if closed_world_inputs is None else closed_world_inputs.notes),
        )
        if capture is not None:
            abort_error.method_execution_bundle_ref = persist_method_execution_capture(
                store, capture
            )
        raise abort_error from exc

    latency_ms = int((time.perf_counter() - start_time) * 1000)

    inputs = [
        artifact_input_ref(program_ref, role="program_graph"),
        artifact_input_ref(exec_plan_ref, role="exec_plan"),
    ]
    if program_graph.lowered_ir_ref is not None:
        inputs.append(input_ref_from_artifact_ref(program_graph.lowered_ir_ref, role="lowered_ir"))
    if parameter_override_bundle_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                parameter_override_bundle_ref,
                role="parameter_override_bundle",
            )
        )
    if execution_input_basis_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(execution_input_basis_ref, role="execution_input_basis")
        )
    if actuation_selection_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(actuation_selection_ref, role="actuation_selection")
        )
    for op in ops:
        if op.value_ref is not None:
            inputs.append(input_ref_from_artifact_ref(op.value_ref, role="patch_value"))
        if op.mask_ref is not None:
            inputs.append(input_ref_from_artifact_ref(op.mask_ref, role="patch_mask"))

    state_delta = StateDelta(base_ref=base_ref, ops=ops)
    state_delta_ref = store.put_json(
        state_delta,
        PutOptions(
            kind=StateDelta.ARTIFACT_KIND,
            media_type=StateDelta.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=StateDelta.ARTIFACT_SCHEMA_NAME,
                version=StateDelta.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=inputs,
        ),
        return_selected_profile=selected_profile,
    )

    metrics = Metrics(
        values={
            "applied_nodes": int(applied_nodes),
            "skipped_nodes": int(skipped_nodes),
            "op_nodes": int(op_nodes),
            "checked_constraints": int(checked_constraints),
            "patch_ops": len(ops),
            "step": int(step),
            "step_latency_ms": latency_ms,
            "constraint_hard_fail": int(constraint_report.hard_fail),
            "failure_cards_recorded": len(failure_cards),
            "failure_cards_dropped": int(failure_cards_dropped),
        }
    )
    metrics_ref = store.put_json(
        metrics,
        PutOptions(
            kind=Metrics.ARTIFACT_KIND,
            media_type=Metrics.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=Metrics.ARTIFACT_SCHEMA_NAME,
                version=Metrics.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=selected_profile,
    )

    constraint_report_ref = None
    if constraint_registry is not None or lowered_ir.constraints:
        cref = store.put_json(
            constraint_report,
            PutOptions(
                kind="foundry.constraint_report",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.core.ConstraintReport", version="1.0"),
                inputs=inputs,
            ),
            return_selected_profile=selected_profile,
        )
        constraint_report_ref = ConstraintReportRef.model_validate(cref.model_dump(mode="python"))

    frozen_provenance = {k: tuple(v) for k, v in provenance.items()}
    degradation_cards = tuple(
        card for card in failure_cards if card.severity != FailureSeverity.FATAL
    )
    method_execution_bundle_ref = (
        persist_method_execution_capture(store, capture)
        if capture is not None and finalize_method_execution_capture
        else None
    )
    if observer is not None:
        observer.graph_finished(step=step, seed=effective_seed)
    return ExecuteArtifacts(
        state_delta_ref=state_delta_ref,
        metrics_ref=metrics_ref,
        derived_artifacts=tuple(derived_artifacts),
        constraint_report_ref=constraint_report_ref,
        constraint_hard_fail=constraint_report.hard_fail,
        environment_ref=env_manifest_ref,
        method_metric_binding_set_ref=(
            capture.method_metric_binding_set_ref if capture is not None else None
        ),
        method_execution_bundle_ref=method_execution_bundle_ref,
        environment_fingerprint=env_fingerprint,
        failure_cards=tuple(failure_cards),
        degradation_cards=degradation_cards,
        is_degraded=len(failure_cards) > 0,
        provenance=frozen_provenance,
        semantic_input_notes=(() if closed_world_inputs is None else closed_world_inputs.notes),
    )


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------


def _classify_failure(exc: Exception) -> FailureSeverity:
    """Classify an exception into a failure severity level."""
    if isinstance(
        exc,
        (
            TypeError,
            ValueError,
            ShapeMismatchError,
            ContractViolationError,
            FoundryExecutionError,
            StatePathTraversalError,
            SelectorEvaluationError,
            ObservationBindingError,
        ),
    ):
        return FailureSeverity.FATAL
    if isinstance(exc, (ModuleNotFoundError, ImportError, TimeoutError)):
        return FailureSeverity.RECOVERABLE
    if isinstance(exc, FloatingPointError):
        return FailureSeverity.DEGRADED
    return FailureSeverity.FATAL


def _classify_failure_kind(exc: Exception) -> FailureKind:
    if isinstance(exc, (ContractViolationError, ShapeMismatchError)):
        return FailureKind.CONTRACT
    if isinstance(exc, StatePathTraversalError):
        return FailureKind.PATH
    if isinstance(exc, SelectorEvaluationError):
        return FailureKind.SELECTOR
    if isinstance(exc, ObservationBindingError):
        return FailureKind.ROUTING
    if type(exc).__name__ == "LifecycleTransitionError":
        return FailureKind.LIFECYCLE
    if isinstance(exc, BackendAdaptationError):
        return FailureKind.BACKEND
    if isinstance(exc, (FloatingPointError, RuntimeWarning)):
        return FailureKind.NUMERICAL
    if isinstance(exc, (ModuleNotFoundError, ImportError, TimeoutError)):
        return FailureKind.DEPENDENCY
    if isinstance(exc, (ProgramNodeValidationError, TypeError, ValueError, FoundryExecutionError)):
        return FailureKind.VALIDATION
    return FailureKind.INTERNAL


def _node_target_fqn(node: Any | None, *, node_id: str | None = None) -> str:
    if node is None:
        return f"executor.graph.{node_id or 'unknown'}@runtime"
    if getattr(node, "method_fqn", None):
        return str(node.method_fqn)
    if getattr(node, "mechanism_type", None):
        return f"mechanism.{node.mechanism_type}@runtime"
    if getattr(node, "op", None) is not None:
        return f"executor.op.{node.op.op_kind}@runtime"
    return f"executor.node.{getattr(node, 'node_id', node_id or 'unknown')}@runtime"


def _build_failure_card(
    exc: Exception,
    *,
    node: Any | None = None,
    node_id: str | None = None,
    slot_context: tuple[str, ...] = (),
) -> FailureCard:
    details = dict(getattr(exc, "details", {}) or {})
    resolved_node_id = (
        getattr(exc, "node_id", None) or getattr(node, "node_id", None) or node_id or "unknown"
    )
    resolved_method_fqn = getattr(exc, "method_fqn", None) or _node_target_fqn(
        node, node_id=resolved_node_id
    )
    resolved_mechanism_type = getattr(exc, "mechanism_type", None) or getattr(
        node, "mechanism_type", None
    )
    resolved_op_kind = getattr(exc, "op_kind", None) or (
        getattr(node.op, "op_kind", None)
        if node is not None and getattr(node, "op", None)
        else None
    )
    resolved_slot_context = tuple(slot_context)
    slot_id = getattr(exc, "slot_id", None)
    if slot_id is not None and slot_id not in resolved_slot_context:
        resolved_slot_context = resolved_slot_context + (str(slot_id),)
    if resolved_slot_context:
        details.setdefault("slot_context", list(resolved_slot_context))
    return FailureCard(
        node_id=str(resolved_node_id),
        method_fqn=str(resolved_method_fqn),
        severity=_classify_failure(exc),
        failure_kind=_classify_failure_kind(exc),
        error_type=type(exc).__name__,
        error_message=str(exc),
        traceback_hash=_hash_traceback(exc),
        timestamp=time.time(),
        retry_eligible=_classify_failure(exc) == FailureSeverity.RECOVERABLE,
        suggested_fallback="retry"
        if _classify_failure(exc) == FailureSeverity.RECOVERABLE
        else None,
        mechanism_type=resolved_mechanism_type,
        op_kind=resolved_op_kind,
        slot_context=resolved_slot_context,
        details=details,
    )


def _should_abort(card: FailureCard, strictness: ExecutionStrictness) -> bool:
    if strictness == ExecutionStrictness.FAIL_CLOSED:
        return True
    if strictness == ExecutionStrictness.DEGRADED:
        return card.severity == FailureSeverity.FATAL
    return False


def _parse_selector_payload(selector_payload: Any, *, node: Any) -> SelectorExpr:
    try:
        return _SELECTOR_ADAPTER.validate_python(selector_payload)
    except (TypeError, ValueError, ValidationError) as exc:
        raise SelectorEvaluationError(
            None,
            f"invalid selector payload for node '{node.node_id}': {exc}",
            value=selector_payload,
        ) from exc


def _append_patch_map_records(
    patch_records: dict[str, list[dict[str, Any]]],
    *,
    node: Any,
    payload: dict[str, Any],
    patch_map: Any,
) -> None:
    if not isinstance(patch_map, dict):
        raise ContractViolationError(
            _node_target_fqn(node),
            "postcondition",
            "patch map must be a dict[str, list[dict]]",
        )
    expected_slots = {str(slot_id) for slot_id in getattr(node, "outputs", [])}
    unexpected_slots = set(map(str, patch_map.keys())) - expected_slots if expected_slots else set()
    if unexpected_slots:
        raise ContractViolationError(
            _node_target_fqn(node),
            "postcondition",
            f"unexpected patch outputs: {sorted(unexpected_slots)}",
        )
    for slot_id, patches in patch_map.items():
        patch_list = patches if isinstance(patches, list) else [patches]
        for patch in patch_list:
            if not isinstance(patch, dict):
                raise ContractViolationError(
                    _node_target_fqn(node),
                    "postcondition",
                    f"patch for slot '{slot_id}' must be a dict",
                )
            record = {
                "node_id": node.node_id,
                "priority": payload.get("priority"),
            }
            record.update(patch)
            patch_records.setdefault(str(slot_id), []).append(record)


def _finite_scalar_method_patch_delta(value: Any) -> bool:
    """Check the finite scalar profile promised by an additive patch ABI."""
    if type(value) in {int, float}:
        try:
            return math.isfinite(value)
        except OverflowError:
            return False
    metadata = _bounded_array_metadata(value)
    if metadata is None or metadata[0] != () or metadata[1].kind not in {"i", "u", "f"}:
        return False
    array = _bounded_array_value(value, max_bytes=metadata[3])
    return array is not None and bool(np.isfinite(array).all())


def _append_method_patch_records(
    patch_records: dict[str, list[dict[str, Any]]],
    provenance: dict[str, list[str]],
    *,
    node: Any,
    output_payload: Any,
    strict_outputs: bool = False,
    method_class: type[Any] | None = None,
    patch_target_operations: Mapping[str, str] | None = None,
) -> None:
    method_fqn = str(node.method_fqn)
    if not isinstance(output_payload, dict):
        raise ContractViolationError(method_fqn, "postcondition", "method output must be a dict")
    patch_payload = output_payload.get("patch_records")
    if patch_payload is None:
        if getattr(node, "outputs", None):
            raise ContractViolationError(
                method_fqn,
                "postcondition",
                "declared outputs require patch_records in method output",
            )
        return
    if not isinstance(patch_payload, dict):
        raise ContractViolationError(
            method_fqn,
            "postcondition",
            "patch_records must be a dict[str, list[dict]]",
        )
    expected_slots = {str(slot_id) for slot_id in getattr(node, "outputs", [])}
    unexpected_slots = (
        set(map(str, patch_payload.keys())) - expected_slots
        if strict_outputs or expected_slots
        else set()
    )
    if unexpected_slots:
        raise ContractViolationError(
            method_fqn,
            "postcondition",
            f"unexpected patch outputs: {sorted(unexpected_slots)}",
        )
    if (
        strict_outputs
        and patch_payload
        and (
            method_class is None
            or method_class.metadata.side_effect_profile is not SideEffectProfile.PATCH_EMISSION
        )
    ):
        raise ContractViolationError(
            method_fqn,
            "postcondition",
            "patch_records require a patch-emitting method",
        )
    materialized_records: dict[str, list[dict[str, Any]]] = {}
    for slot_id, patches in patch_payload.items():
        if not isinstance(patches, list):
            raise ContractViolationError(
                method_fqn,
                "postcondition",
                f"patch_records['{slot_id}'] must be a list of patch dicts",
            )
        for patch in patches:
            if not isinstance(patch, dict):
                raise ContractViolationError(
                    method_fqn,
                    "postcondition",
                    f"patch for slot '{slot_id}' must be a dict",
                )
            operation = (patch_target_operations or {}).get(str(slot_id))
            if operation == "add" and (
                patch.get("delta") is None
                or any(key in patch for key in ("value", "new_value", "base_value"))
                or patch.get("op", "add") != "add"
            ):
                raise ContractViolationError(
                    method_fqn,
                    "postcondition",
                    f"patch for slot '{slot_id}' does not match declared add operation",
                )
            if operation == "add" and not _finite_scalar_method_patch_delta(patch["delta"]):
                raise ContractViolationError(
                    method_fqn,
                    "postcondition",
                    f"patch for slot '{slot_id}' requires a finite scalar delta",
                )
            materialized_patch = dict(patch)
            materialized_patch.setdefault("node_id", node.node_id)
            materialized_records.setdefault(str(slot_id), []).append(materialized_patch)
    for slot_id, records in materialized_records.items():
        patch_records.setdefault(slot_id, []).extend(records)
        provenance.setdefault(slot_id, []).extend(method_fqn for _ in records)


def _hash_traceback(exc: Exception) -> str:
    """Produce a short hash of the traceback for deduplication."""
    import hashlib
    import traceback as tb_mod

    tb_str = "".join(tb_mod.format_exception(type(exc), exc, exc.__traceback__))
    return hashlib.sha256(tb_str.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _incoming_dependencies(
    program_graph: ProgramGraph, *, relations: frozenset[str] | None = None
) -> dict[str, tuple[str, ...]]:
    incoming: dict[str, list[str]] = {}
    for edge in program_graph.edges:
        if relations is None or edge.relation in relations:
            incoming.setdefault(edge.dst, []).append(edge.src)
    return {node_id: tuple(sorted(srcs)) for node_id, srcs in incoming.items()}


def _mask_barrier_targets(program_graph: ProgramGraph) -> dict[str, str]:
    targets: dict[str, str] = {}
    for node in program_graph.nodes:
        if node.op is None or node.op.op_kind not in {
            "apply_mechanism",
            "apply_method",
        }:
            continue
        mask_id = node.op.params.get("mask_id")
        if isinstance(mask_id, str):
            targets[mask_id] = node.node_id
    return targets


def _append_failure_card(failure_cards: list[FailureCard], card: FailureCard) -> int:
    if len(failure_cards) < _MAX_FAILURE_CARDS:
        failure_cards.append(card)
        return 0
    return 1


def _seed_from_key(key: jax.Array) -> int:
    key_words = np.asarray(jax.random.key_data(key), dtype=np.uint32).reshape(-1)
    acc = 0
    for word in key_words:
        acc = (acc * 1664525 + int(word) + 1013904223) % (2**31 - 1)
    return int(acc or 1)


def _construct_program_graph_mechanism(
    *,
    mechanism_type: str,
    payload: dict[str, Any],
    n_agents: int,
    n_firms: int,
    mechanism_registry: MechanismTypeRegistry,
    tax_rate_value: jnp.ndarray | None,
) -> Any:
    """Use the same selected factory and runtime overrides as graph execution."""
    mechanism = create_mechanism_from_spec(
        mechanism_type,
        payload.get("params", {}),
        n_agents=n_agents,
        n_firms=n_firms,
        mechanism_spec=mechanism_registry.mechanisms.get(mechanism_type),
        selected_fidelity=payload.get("selected_fidelity"),
        executable_binding=read_mechanism_executable_binding(payload),
    )
    if (
        tax_rate_value is not None
        and isinstance(mechanism, AdaptiveAgentMechanism)
        and (
            "global.tax_rate" in mechanism.observation_space
            or "policy.tax_rate" in mechanism.observation_space
        )
    ):
        mechanism = mechanism.with_runtime_overrides(tax_rate_value=tax_rate_value)
    return mechanism


@dataclass(frozen=True, slots=True)
class _ProgramGraphCallInventory:
    """One ordered source census shared by both bounded call preparations."""

    nodes: Mapping[str, ProgramNode]
    order: tuple[str, ...]
    mixed: bool
    active_mechanisms: Mapping[tuple[int, str], dict[str, Any]]
    mechanism_writes: Mapping[tuple[int, str], tuple[str, ...]]
    treasury: TreasuryPlan | None
    inactive_apply_node_ids: frozenset[str]


def _program_graph_call_inventory(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef | ArtifactID | str,
    exec_plan_ref: ArtifactRef | ArtifactID | str,
    graph: ProgramGraph,
    plan: ExecPlan,
    mechanism_registry: MechanismTypeRegistry,
    steps: tuple[int, ...],
    parameter_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    parameter_override_bundle_ref: ArtifactRef | None = None,
    actuation_selection_ref: ProgramGraphActuationSelectionRef | None = None,
) -> _ProgramGraphCallInventory:
    """Validate the actual ordered mixed profile without running an upstream node."""
    inactive_apply_node_ids: frozenset[str] = frozenset()
    if actuation_selection_ref is not None:
        from polisyos.foundry.execute.actuation import resolve_program_graph_actuation

        if parameter_overrides or parameter_override_bundle_ref is not None:
            raise ValueError("program_graph_actuation_parameter_override_profile_not_established")
        selection = resolve_program_graph_actuation(
            store,
            program_ref=program_ref,
            exec_plan_ref=exec_plan_ref,
            actuation_selection_ref=actuation_selection_ref,
        )
        inactive_apply_node_ids = frozenset(selection.inactive_apply_node_ids)
    nodes = {node.node_id: node for node in graph.nodes}
    order = tuple(plan.order or [node.node_id for node in graph.nodes])
    has_methods = any(node.node_kind == "method" for node in graph.nodes)
    mechanism_nodes = [
        node
        for node in graph.nodes
        if node.node_kind == "mechanism"
        or (node.node_kind == "op" and node.op is not None and node.op.op_kind == "apply_mechanism")
    ]
    mixed = has_methods and bool(mechanism_nodes)
    if (
        len(nodes) != len(graph.nodes)
        or len(order) > 256
        or len(order) * len(steps) > 4096
        or any(node_id not in nodes for node_id in order)
        or (has_methods and (len(order) != len(set(order)) or set(order) != set(nodes)))
    ):
        raise ValueError("program_graph_call_preparation_census_unsupported")
    treasury = None
    if has_methods:
        _validate_program_graph_method_input_profile(graph)
    if mixed:
        if parameter_overrides or parameter_override_bundle_ref is not None:
            raise ValueError("program_graph_mixed_parameter_override_profile_not_established")
        if len(steps) != 1 or any(node.node_kind != "op" for node in mechanism_nodes):
            raise ValueError("program_graph_mixed_call_profile_not_established")
        treasury = _execution_treasury(store, program_ref, exec_plan_ref, graph, plan)
        # emit_patches returns its own key. Only explicit per-node Treasury keys
        # make a later method seed knowable without executing that mechanism.
        if treasury is None:
            raise ValueError("program_graph_mixed_treasury_profile_required")
    active: dict[tuple[int, str], dict[str, Any]] = {}
    writes: dict[tuple[int, str], tuple[str, ...]] = {}
    for step in steps:
        for node_id in order:
            node = nodes[node_id]
            if node.node_kind == "method":
                if (
                    not node.method_fqn
                    or not node.method_version
                    or node.op is not None
                    or node.mechanism_type is not None
                ):
                    raise ValueError("program_graph_call_preparation_method_not_established")
                continue
            op_kind = node.op.op_kind if node.op is not None else None
            if node.node_kind == "op" and op_kind in {
                "make_mask",
                "merge_state",
                "check_constraints",
            }:
                continue
            if (
                not (
                    node.node_kind == "mechanism"
                    or (node.node_kind == "op" and op_kind == "apply_mechanism")
                )
                or node.params_ref is None
            ):
                raise ValueError("program_graph_call_preparation_node_unsupported")
            if node_id in inactive_apply_node_ids:
                continue
            payload = _load_node_payload(store, node=node, parameter_overrides=None)
            start, end = schedule_range(ScheduleSpec.model_validate(payload.get("schedule", {})))
            if step < start or step > end:
                continue
            mechanism_type = node.mechanism_type or payload.get("mechanism_id")
            if not isinstance(mechanism_type, str) or not mechanism_type.strip():
                raise ValueError("program_graph_call_preparation_mechanism_missing")
            active[(step, node_id)] = payload
            if mixed:
                spec = mechanism_registry.mechanisms.get(mechanism_type)
                if (
                    spec is None
                    or not spec.writes_slots
                    or len(spec.writes_slots) != len(set(spec.writes_slots))
                    or len(node.outputs) != len(set(node.outputs))
                    or set(node.outputs) != set(spec.writes_slots)
                ):
                    raise ValueError("program_graph_mixed_mechanism_writes_not_established")
                writes[(step, node_id)] = tuple(spec.writes_slots)
    if (
        mixed
        and not active
        and not (
            actuation_selection_ref is not None
            and not active
            and all(node.node_id in inactive_apply_node_ids for node in mechanism_nodes)
        )
    ):
        raise ValueError("program_graph_mixed_active_mechanism_required")
    return _ProgramGraphCallInventory(
        nodes=MappingProxyType(nodes),
        order=order,
        mixed=mixed,
        active_mechanisms=MappingProxyType(active),
        mechanism_writes=MappingProxyType(writes),
        treasury=treasury,
        inactive_apply_node_ids=inactive_apply_node_ids,
    )


def _require_preparable_method_inputs(
    inventory: _ProgramGraphCallInventory,
    *,
    slot_registry: SlotRegistry,
    step: int,
    model_state_context: ModelStatePatchContext | None = None,
) -> None:
    """Reject inputs whose value would require numerical execution to discover."""
    _method_input_state_dependencies(
        inventory,
        slot_registry=slot_registry,
        step=step,
        model_state_context=model_state_context,
        execution_graph=None,
    )


def _method_input_state_dependencies(
    inventory: _ProgramGraphCallInventory,
    *,
    slot_registry: SlotRegistry,
    step: int,
    model_state_context: ModelStatePatchContext | None,
    execution_graph: ProgramGraph | None,
) -> dict[str, set[tuple[str, str]]]:
    """Require actual mechanism writes for exact agent vectors at sequential dispatch.

    Held-call preparation cannot know post-intervention values. Execution can
    read them only after the declared producer and the state merge have run.
    """
    required: dict[str, set[tuple[str, str]]] = {}
    dependencies = {
        (edge.src, edge.dst)
        for edge in (execution_graph.edges if execution_graph else ())
        if edge.relation == "depends_on"
    }
    positions = {node_id: index for index, node_id in enumerate(inventory.order)}
    if execution_graph is not None and (
        len(positions) != len(inventory.order)
        or set(positions) != set(inventory.nodes)
        or any(
            edge.src not in positions
            or edge.dst not in positions
            or positions[edge.src] >= positions[edge.dst]
            for edge in execution_graph.edges
        )
    ):
        raise ValueError("program_graph_method_state_order_not_established")
    written_paths: dict[str, set[tuple[str, str]]] = {}
    written_model_slots: set[str] = set()
    # Collect active producers before reading the requested order. A missing
    # edge must not allow a reader to hide the writer by running first.
    for (at_step, writer), slot_ids in inventory.mechanism_writes.items():
        if at_step != step:
            continue
        for slot_id in slot_ids:
            slot = slot_registry.slots.get(slot_id)
            if slot is None:
                raise ValueError("program_graph_method_write_path_not_established")
            if _model_state_contains_slot(model_state_context, slot_id):
                written_model_slots.add(slot_id)
            elif slot.state_path:
                written_paths.setdefault(slot.state_path, set()).add((writer, slot_id))
            else:
                raise ValueError("program_graph_method_write_path_not_established")
    for node_id in inventory.order:
        node = inventory.nodes[node_id]
        if node.node_kind == "method":
            for slot_id in node.inputs:
                slot = slot_registry.slots.get(slot_id)
                if slot is None:
                    raise ValueError("method_input_slot_unregistered")
                if _model_state_contains_slot(model_state_context, slot_id) and (
                    slot_id in written_model_slots
                ):
                    raise ValueError("program_graph_method_future_state_not_established")
                if slot.state_path is None:
                    continue
                for path, writers in written_paths.items():
                    if not (
                        slot.state_path == path
                        or slot.state_path.startswith(path + ".")
                        or path.startswith(slot.state_path + ".")
                    ):
                        continue
                    if (
                        execution_graph is None
                        or path != slot.state_path
                        or slot.scope != SlotScope.PER_AGENT
                        or tuple(slot.shape or ()) != ("n_agents",)
                        or any(
                            source_slot != slot_id
                            or (step, writer) not in inventory.active_mechanisms
                            or positions.get(writer, len(positions)) >= positions[node_id]
                            or (writer, node_id) not in dependencies
                            for writer, source_slot in writers
                        )
                    ):
                        raise ValueError("program_graph_method_future_state_not_established")
                    required.setdefault(node_id, set()).update(writers)
        else:
            continue
        for slot_id in node.outputs:
            slot = slot_registry.slots.get(slot_id)
            if slot is None:
                raise ValueError("program_graph_method_write_path_not_established")
            if _model_state_contains_slot(model_state_context, slot_id):
                written_model_slots.add(slot_id)
            elif slot.state_path:
                written_paths.setdefault(slot.state_path, set()).add((node_id, slot_id))
            else:
                raise ValueError("program_graph_method_write_path_not_established")
    return required


def _require_preparable_method_output_intent(graph: ProgramGraph) -> None:
    """Refuse unknown upstream values before keys or held calls are prepared."""
    if any(
        source.source_kind == "method_output"
        for node in graph.nodes
        for source in (node.input_ports or {}).values()
    ):
        raise ValueError("program_graph_method_output_intent_not_established")


def prepare_program_graph_method_calls(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef,
    exec_plan_ref: ArtifactRef,
    registry_bundle_ref: ArtifactRef,
    input_bindings_ref: ArtifactRef,
    base_state: Any,
    steps: tuple[int, ...],
    expected_invocation: ProgramGraphInputInvocation | None = None,
    seed: int | None = None,
    parameter_override_bundle_ref: ArtifactRef | None = None,
    semantic_horizon_step: SemanticHorizonStepContext | None = None,
    model_state_context: ModelStatePatchContext | None = None,
    actuation_selection_ref: ProgramGraphActuationSelectionRef | None = None,
) -> tuple[PreparedProgramGraphMethodCall, ...]:
    """Prepare the actual bounded selected-method route without executing it.

    The same owner loads the declaration, registry, physical selected values,
    method ABI, defaults, RNG and held backend call at physical dispatch. This
    initial profile covers one step and independent declared NumPy methods.
    Later state produced by a node is not guessed: a subsequent method reading
    a previously writable state path is not established by preparation.

    Args:
        store: Selected source, input and registry artifact reader.
        program_ref: Exact selected compiled graph.
        exec_plan_ref: Exact selected compiled plan.
        registry_bundle_ref: Registry used for materialization and patch merge.
        input_bindings_ref: Canonical selected method input owner artifact.
        base_state: Owner-loaded opening state for this selected execution.
        steps: A one-element tuple containing the exact requested step.
        expected_invocation: Optional exact semantic preflight invocation.
        seed: Effective graph seed, matching ``execute_program_graph``.
        parameter_override_bundle_ref: Source-bound override identity. Overrides
            are unsupported in this initial bounded profile.
        semantic_horizon_step: Exact one-step semantic context, when applicable.
        model_state_context: Canonically admitted opening state/layout when the
            snapshot contains persistent scalar model state.
        actuation_selection_ref: Exact whole-policy selection shared with dispatch.

    Returns:
        Ordered held-call observations; none is an execution witness by itself.

    Raises:
        ValueError: If this bounded profile or its exact input basis is missing.
    """
    from polisyos.foundry.data_plane.bindings import load_input_bindings
    from polisyos.foundry.methods import get_registry, resolve_selected_method
    from polisyos.foundry.methods.backends.dispatch import MethodDispatcher

    if (
        type(steps) is not tuple
        or len(steps) != 1
        or type(steps[0]) is not int
        or steps[0] < 0
        or (seed is not None and type(seed) is not int)
        or parameter_override_bundle_ref is not None
    ):
        raise ValueError("program_graph_method_call_preparation_scope_not_established")
    for ref, kind in (
        (program_ref, ProgramGraph.ARTIFACT_KIND),
        (exec_plan_ref, ExecPlan.ARTIFACT_KIND),
    ):
        if (
            not isinstance(ref, ArtifactRef)
            or ref.kind != kind
            or ref.media_type != "application/json"
            or ref.manifest_profile_sha256 is None
        ):
            raise ValueError("program_graph_method_call_preparation_source_not_established")
    graph = load_model(store, program_ref, ProgramGraph)
    plan = load_model(store, exec_plan_ref, ExecPlan)
    _validate_program_graph_method_input_profile(graph)
    if (
        plan.program_ref.artifact_id != program_ref.artifact_id
        or plan.program_ref.manifest_profile_sha256 != program_ref.manifest_profile_sha256
        or load_input_bindings(store, input_bindings_ref).schema_version != "1.4"
    ):
        raise ValueError("program_graph_method_call_preparation_source_not_established")
    if model_state_context is None and (
        getattr(base_state, "model_scalar_state", None) is not None
        or getattr(base_state, "model_agent_boolean_state", None) is not None
    ):
        raise ValueError("program_graph_method_model_state_basis_not_established")
    if model_state_context is not None:
        _validate_model_state_execution_context(
            store,
            base_state=base_state,
            base_ref=model_state_context.base_ref,
            registry_bundle_ref=registry_bundle_ref,
            slot_registry=model_state_context.registry.slot_registry,
            merge_registry=model_state_context.registry.merge_registry,
            model_state_context=model_state_context,
        )
    step = steps[0]
    selected = _resolve_closed_world_method_inputs(
        store,
        program_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        program_graph=graph,
        exec_plan=plan,
        registry_bundle_ref=registry_bundle_ref,
        input_bindings_ref=input_bindings_ref,
        parameter_override_bundle_ref=parameter_override_bundle_ref,
        step=step,
        expected_invocation=expected_invocation,
        semantic_horizon_step=semantic_horizon_step,
        model_state_context=model_state_context,
    )
    if selected is None:
        raise ValueError("program_graph_method_call_preparation_declared_model_required")
    _require_preparable_method_output_intent(graph)
    inventory = _program_graph_call_inventory(
        store,
        program_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        graph=graph,
        plan=plan,
        mechanism_registry=selected.registry.mechanism_registry,
        steps=steps,
        parameter_override_bundle_ref=parameter_override_bundle_ref,
        actuation_selection_ref=actuation_selection_ref,
    )
    if not inventory.order:
        raise ValueError("program_graph_method_call_preparation_census_not_established")
    _require_preparable_method_inputs(
        inventory,
        slot_registry=selected.registry.slot_registry,
        step=step,
        model_state_context=model_state_context,
    )
    treasury = inventory.treasury or _execution_treasury(
        store, program_ref, exec_plan_ref, graph, plan
    )
    effective_seed = seed if seed is not None else ((plan.random_seed or 0) if treasury else 0)
    root_key = key = jax.random.PRNGKey(effective_seed)
    calls: list[PreparedProgramGraphMethodCall] = []
    method_registry = get_registry()
    dispatcher = MethodDispatcher.get_instance()
    for plan_index, node_id in enumerate(inventory.order):
        node = inventory.nodes[node_id]
        if node.node_kind != "method":
            continue
        if not node.method_fqn:
            raise ValueError("program_graph_method_call_preparation_node_not_established")
        method_class = resolve_selected_method(
            node.method_fqn, version=node.method_version, registry=method_registry
        )
        _validated_method_patch_operations(
            store,
            node=node,
            method_class=method_class,
            registry_bundle_ref=registry_bundle_ref,
            closed_world=selected,
            slot_registry=selected.registry.slot_registry,
            merge_registry=selected.registry.merge_registry,
            model_state_context=model_state_context,
        )
        dispatch_state = _materialize_exact_method_input_state(
            base_state,
            node=node,
            method_class=method_class,
            slot_registry=selected.registry.slot_registry,
            closed_world=selected,
            model_state_context=model_state_context,
        )
        node_key = _treasury_node_key(root_key, treasury, node_id) if treasury else key
        key, step_key = jax.random.split(node_key)
        row, _prepared = _prepare_method_call_observation(
            dispatcher=dispatcher,
            node=node,
            method_class=method_class,
            state=dispatch_state,
            step=step,
            plan_index=plan_index,
            root_seed=effective_seed,
            step_key=step_key,
        )
        calls.append(row)
    if not calls:
        raise ValueError("program_graph_method_call_preparation_census_not_established")
    return tuple(calls)


def prepare_program_graph_mechanism_calls(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef,
    exec_plan_ref: ArtifactRef,
    base_state: Any,
    mechanism_registry: MechanismTypeRegistry,
    steps: tuple[int, ...],
    actuation_selection_ref: ProgramGraphActuationSelectionRef | None = None,
) -> tuple[tuple[int, str, int, Callable[..., object]], ...]:
    """Prepare the graph's scheduled bound calls without running its nodes.

    This is a bounded factory observation, not a simulation, an execution
    witness, or an independent proof of a later node's state. The caller must
    first admit the selected graph, plan, registry and opening state through
    their respective owners, then compare these calls with the original trace.

    Args:
        store: Selected graph and parameter artifact reader.
        program_ref: Exact selected ProgramGraph reference.
        exec_plan_ref: Exact selected ExecPlan reference.
        base_state: Owner-prepared opening GlobalState.
        mechanism_registry: Owner-prepared selected mechanism registry.
        steps: Exact finite requested horizon steps.
        actuation_selection_ref: Exact whole-policy selection shared with dispatch.

    Returns:
        Ordered tuples of plan index, node ID, step, and the actual bound method.

    Raises:
        ValueError: If the selected graph or bounded structural profile is unsupported.
    """
    if (
        getattr(base_state, "model_scalar_state", None) is not None
        or getattr(base_state, "model_agent_boolean_state", None) is not None
    ):
        raise ValueError("program_graph_mechanism_model_state_basis_not_established")
    if (
        not isinstance(program_ref, ArtifactRef)
        or program_ref.kind != ProgramGraph.ARTIFACT_KIND
        or program_ref.media_type != ProgramGraph.ARTIFACT_MEDIA_TYPE
        or program_ref.manifest_profile_sha256 is None
        or not isinstance(exec_plan_ref, ArtifactRef)
        or exec_plan_ref.kind != ExecPlan.ARTIFACT_KIND
        or exec_plan_ref.media_type != ExecPlan.ARTIFACT_MEDIA_TYPE
        or exec_plan_ref.manifest_profile_sha256 is None
        or type(steps) is not tuple
        or not steps
        or len(steps) > 256
        or any(type(step) is not int or step < 0 for step in steps)
        or len(set(steps)) != len(steps)
    ):
        raise ValueError("program_graph_call_preparation_scope_unsupported")
    graph = load_model(store, program_ref, ProgramGraph)
    plan = load_model(store, exec_plan_ref, ExecPlan)
    if plan.program_ref.artifact_id != program_ref.artifact_id or (
        plan.program_ref.manifest_profile_sha256 is not None
        and plan.program_ref.manifest_profile_sha256 != program_ref.manifest_profile_sha256
    ):
        raise ValueError("program_graph_call_preparation_source_mismatch")
    _require_preparable_method_output_intent(graph)
    inventory = _program_graph_call_inventory(
        store,
        program_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        graph=graph,
        plan=plan,
        mechanism_registry=mechanism_registry,
        steps=steps,
        actuation_selection_ref=actuation_selection_ref,
    )
    n_agents = getattr(base_state.agents, "size", None)
    if n_agents is None:
        n_agents = int(base_state.agents.income.shape[0])
    n_firms = getattr(base_state.firms, "size", None)
    if n_firms is None:
        n_firms = int(base_state.firms.capital.shape[0])
    calls: list[tuple[int, str, int, Callable[..., object]]] = []
    for step in steps:
        tax_rate_value = _resolve_income_tax_rate(
            graph, store, step, inactive_node_ids=inventory.inactive_apply_node_ids
        )
        for plan_index, node_id in enumerate(inventory.order):
            node = inventory.nodes[node_id]
            payload = inventory.active_mechanisms.get((step, node_id))
            if payload is None:
                continue
            mechanism_type = node.mechanism_type or payload.get("mechanism_id")
            if not isinstance(mechanism_type, str) or not mechanism_type.strip():
                raise ValueError("program_graph_call_preparation_mechanism_missing")
            mechanism = _construct_program_graph_mechanism(
                mechanism_type=mechanism_type,
                payload=payload,
                n_agents=n_agents,
                n_firms=n_firms,
                mechanism_registry=mechanism_registry,
                tax_rate_value=tax_rate_value,
            )
            calls.append((plan_index, node_id, step, mechanism.emit_patches))
    return tuple(calls)


def _execute_mechanism_like_node(
    store: CoreJSONArtifactStore,
    *,
    node: Any,
    visible_state: Any,
    selector_field_registry: SelectorFieldRegistry | None,
    masks: dict[str, tuple[jnp.ndarray, SlotScope]],
    step: int,
    key: jax.Array,
    n_agents: int,
    n_firms: int,
    mechanism_registry: MechanismTypeRegistry,
    parameter_overrides: dict[str, dict[str, Any]] | None,
    observed_ranges: Any | None,
    slot_registry: SlotRegistry,
    merge_registry: MergeRuleRegistry,
    tax_rate_value: jnp.ndarray | None,
    welfare_bound_mode: str,
    plan_index: int,
    observer: ProgramGraphExecutionObserver | None,
    model_state_context: ModelStatePatchContext | None = None,
    missing_predecessors: tuple[str, ...] = (),
) -> tuple[jax.Array, dict[str, Any] | None, dict[str, Any], Any | None]:
    if node.params_ref is None:
        raise ProgramNodeValidationError(
            f"Node '{node.node_id}' is missing params_ref",
            node_id=node.node_id,
            mechanism_type=node.mechanism_type,
            op_kind=getattr(node.op, "op_kind", None),
            code="missing_params_ref",
        )
    payload = _load_node_payload(
        store,
        node=node,
        parameter_overrides=parameter_overrides,
    )
    schedule = ScheduleSpec.model_validate(payload.get("schedule", {}))
    start, end = schedule_range(schedule)
    if step < start or step > end:
        return key, None, payload, None
    if missing_predecessors:
        raise ProgramNodeValidationError(
            f"Node '{node.node_id}' requires completed step inputs from {', '.join(missing_predecessors)}",
            node_id=node.node_id,
            mechanism_type=node.mechanism_type,
            op_kind=getattr(node.op, "op_kind", None),
            code=_ORDERED_PREDECESSOR_UNAVAILABLE,
            details={"required_predecessor_node_ids": missing_predecessors},
        )

    mechanism_type = node.mechanism_type or payload.get("mechanism_id")
    if not isinstance(mechanism_type, str) or not mechanism_type.strip():
        raise ProgramNodeValidationError(
            f"Node '{node.node_id}' is missing mechanism_type",
            node_id=node.node_id,
            code="missing_mechanism_type",
        )
    mask_info: tuple[jnp.ndarray, SlotScope] | None = None
    if node.node_kind == "op" and node.op is not None and node.op.op_kind == "apply_mechanism":
        mask_id = node.op.params.get("mask_id")
        if isinstance(mask_id, str):
            mask_info = masks.get(mask_id)
            if mask_info is None:
                raise ProgramNodeValidationError(
                    f"Node '{node.node_id}' referenced unresolved mask '{mask_id}'",
                    node_id=node.node_id,
                    mechanism_type=mechanism_type,
                    op_kind=node.op.op_kind,
                    code="missing_mask_dependency",
                )
        if mask_info is None:
            selector_payload = payload.get("selector") or payload.get("target")
            if selector_payload is None:
                raise ProgramNodeValidationError(
                    f"Node '{node.node_id}' is missing selector payload",
                    node_id=node.node_id,
                    mechanism_type=mechanism_type,
                    op_kind=node.op.op_kind,
                    code="missing_selector_payload",
                )
            target = _parse_selector_payload(selector_payload, node=node)
            mask_info = evaluate_selector(
                target, visible_state, selector_field_registry=selector_field_registry
            )

    mechanism = _construct_program_graph_mechanism(
        mechanism_type=mechanism_type,
        payload=payload,
        n_agents=n_agents,
        n_firms=n_firms,
        mechanism_registry=mechanism_registry,
        tax_rate_value=tax_rate_value,
    )

    key, step_key = jax.random.split(key)
    target_mask = None
    if mask_info is not None:
        mask, mask_scope = mask_info
        if mask_scope in {SlotScope.PER_AGENT, SlotScope.PER_FIRM}:
            target_mask = mask
    selected_call = mechanism.emit_patches
    if observer is not None:
        observer.mechanism_started(
            step=step,
            plan_index=plan_index,
            node_id=node.node_id,
            selected_call=selected_call,
            state=visible_state,
            key=step_key,
            target_mask=target_mask,
        )
    try:
        patch_map, key = selected_call(visible_state, step_key, target_mask=target_mask)
    except BaseException:
        if observer is not None:
            observer.mechanism_finished(
                step=step, plan_index=plan_index, node_id=node.node_id, status="raised"
            )
        raise
    if observer is not None:
        observer.mechanism_finished(
            step=step, plan_index=plan_index, node_id=node.node_id, status="returned"
        )
    if patch_map is None:
        raise ContractViolationError(
            _node_target_fqn(node),
            "postcondition",
            f"mechanism '{mechanism_type}' did not emit patches",
        )
    welfare_report = None
    state_after_error: str | None = None
    if welfare_bound_mode != "off":
        state_after = None
        if welfare_bound_mode in {"ex_post", "both"}:
            try:
                state_after = apply_patch_map(
                    visible_state,
                    patch_map,
                    slot_registry=slot_registry,
                    merge_registry=merge_registry,
                    default_node_id=node.node_id,
                    priority=payload.get("priority"),
                    model_state_context=model_state_context,
                )
            except Exception as exc:  # pragma: no cover - defensive envelope
                state_after_error = f"{type(exc).__name__}: {exc}"
        welfare_report = safe_compute_mechanism_welfare_bound_report(
            mechanism_type,
            mechanism,
            visible_state,
            observed_ranges,
            state_after=state_after,
            node_id=node.node_id,
            target_mask=target_mask,
            mode=welfare_bound_mode,
        )
    if welfare_report is not None and state_after_error is not None:
        welfare_report = welfare_report.model_copy(
            update={
                "status": "warning",
                "notes": [
                    *welfare_report.notes,
                    f"state_after_reconstruction_failed:{state_after_error}",
                ],
            }
        )
    return key, patch_map, payload, welfare_report


def _build_state_delta_ops(
    store: CoreJSONArtifactStore,
    *,
    base_state: Any,
    final_state: Any,
    touched_slots: set[str],
    slot_registry: SlotRegistry,
    merge_registry: MergeRuleRegistry,
    return_selected_profile: bool = False,
    model_state_context: ModelStatePatchContext | None = None,
) -> list[PatchOp]:
    final_model_state_context = (
        None if model_state_context is None else model_state_context.with_state(final_state)
    )
    ops: list[PatchOp] = []
    for slot_id in sorted(touched_slots):
        slot_spec = slot_registry.slots.get(slot_id)
        if slot_spec is None:
            raise ValueError(f"Slot '{slot_id}' is unregistered for execution")
        if slot_spec.state_path:
            base_value = get_state_path(base_state, slot_spec.state_path)
            final_value = get_state_path(final_state, slot_spec.state_path)
        elif _model_state_contains_slot(model_state_context, slot_id):
            assert model_state_context is not None
            assert final_model_state_context is not None
            if model_state_context.is_agent_boolean_slot(slot_id):
                base_value, base_present = model_state_context.read_agent_boolean_slot(slot_id)
                final_value, final_present = final_model_state_context.read_agent_boolean_slot(
                    slot_id
                )
                changed = np.asarray(
                    (base_value != final_value) | (base_present != final_present),
                    dtype=np.bool_,
                )
                if not bool(changed.any()):
                    continue
                value_ref = put_tensor(
                    store, final_value, return_selected_profile=return_selected_profile
                )
                mask_ref = put_tensor(
                    store, changed, return_selected_profile=return_selected_profile
                )
                ops.append(
                    PatchOp(
                        slot_id=slot_id,
                        op="set",
                        value_ref=value_ref,
                        mask_ref=mask_ref,
                        mask_scope="per_agent",
                        notes=[
                            "merge:registered_per_agent_boolean",
                            "source:visible_state_diff",
                        ],
                    )
                )
                continue
            base_value = model_state_context.read_slot(slot_id)
            final_value = final_model_state_context.read_slot(slot_id)
        else:
            raise ValueError(f"Slot '{slot_id}' missing selected state source for execution")
        rule = merge_registry.rules.get(slot_spec.merge_rule.rule_id)
        if rule is None:
            raise ValueError(f"Unknown merge rule '{slot_spec.merge_rule.rule_id}' for '{slot_id}'")
        if rule.kind == MergeRuleKind.SUM:
            payload = jnp.asarray(final_value) - jnp.asarray(base_value)
            op_kind = "add"
        else:
            payload = jnp.asarray(final_value)
            op_kind = "set"
        value_ref = put_tensor(store, payload, return_selected_profile=return_selected_profile)
        ops.append(
            PatchOp(
                slot_id=slot_id,
                op=op_kind,
                value_ref=value_ref,
                notes=[f"merge:{rule.kind.value}", "source:visible_state_diff"],
            )
        )
    return ops


def _persist_environment_manifest(
    store: CoreJSONArtifactStore,
    manifest: EnvironmentManifest,
    exec_plan_ref: ArtifactRef | ArtifactID | str,
    *,
    return_selected_profile: bool = False,
) -> EnvironmentManifestRef:
    artifact_ref = store.put_json(
        manifest,
        PutOptions(
            kind="foundry.environment_manifest",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.artifacts.environment.EnvironmentManifest",
                version="1.0",
            ),
            inputs=[artifact_input_ref(exec_plan_ref, role="exec_plan")],
        ),
        return_selected_profile=return_selected_profile,
    )
    return EnvironmentManifestRef.model_validate(artifact_ref.model_dump(mode="python"))


def _log_environment_captured(manifest: EnvironmentManifest) -> None:
    from polisyos.common.logger import get_logger

    log = get_logger(__name__)
    log.info(
        "Environment captured",
        fingerprint=manifest.fingerprint,
        cpu_arch=manifest.cpu.architecture,
        jax_version=manifest.jax.jax_version,
        cuda_version=manifest.gpu.cuda_version,
        python_version=manifest.python.version,
        git_commit=manifest.git.commit_short if manifest.git else None,
    )


def _resolve_income_tax_rate(
    program_graph: ProgramGraph,
    store: CoreJSONArtifactStore,
    step: int,
    parameter_overrides: dict[str, dict[str, Any]] | None = None,
    *,
    inactive_node_ids: frozenset[str] = frozenset(),
) -> jnp.ndarray | None:
    for node in program_graph.nodes:
        if node.node_id in inactive_node_ids:
            continue
        if node.mechanism_type != "income_tax" or node.params_ref is None:
            continue
        payload = _load_node_payload(
            store,
            node=node,
            parameter_overrides=parameter_overrides,
        )
        schedule = ScheduleSpec.model_validate(payload.get("schedule", {}))
        start, end = schedule_range(schedule)
        if step < start or step > end:
            continue
        params = payload.get("params", {})
        numeric = coerce_number(params.get("rate"))
        if numeric is None:
            continue
        return jnp.array(float(numeric), dtype=jnp.float32)
    return None


def _load_node_payload(
    store: CoreJSONArtifactStore,
    *,
    node: Any,
    parameter_overrides: dict[str, dict[str, Any]] | None,
) -> dict[str, Any]:
    payload = load_payload(store, node.params_ref)
    if not isinstance(payload, dict):
        raise ProgramNodeValidationError(
            f"Node '{node.node_id}' params payload must be a dict",
            node_id=node.node_id,
            mechanism_type=getattr(node, "mechanism_type", None),
            op_kind=getattr(node.op, "op_kind", None) if getattr(node, "op", None) else None,
            code="invalid_node_payload",
        )
    if getattr(node.params_ref, "kind", None) == "foundry.lowered_mechanism_payload":
        manifest = store.get_manifest(node.params_ref)
        validate_lowered_mechanism_payload_profile(payload, manifest.artifact_schema)
    if not parameter_overrides:
        return payload
    node_overrides = parameter_overrides.get(str(node.node_id))
    if not isinstance(node_overrides, dict) or not node_overrides:
        return payload
    merged_payload = dict(payload)
    params = payload.get("params")
    merged_payload["params"] = {
        **(params if isinstance(params, dict) else {}),
        **node_overrides,
    }
    return merged_payload
