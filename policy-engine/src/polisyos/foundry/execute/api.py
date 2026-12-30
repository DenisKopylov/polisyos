"""Execute compiled Foundry plans from bound runtime state snapshots.

`execute()` is the public runtime entrypoint paired with
`polisyos.foundry.compile.api.compile`. It resolves
`FoundryInputBindingsRef -> StateSnapshotRef`, replays the persisted
`ExecPlan` deterministically with the requested seed, and writes
`foundry.simulation_result` plus runtime-derived artifacts back to CAS.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar, cast

import numpy as np
from pydantic import BaseModel

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    CoreJsonArtifactBoundedRead,
    CoreJsonReadLimits,
    RegistryBundlePayload,
    artifact_manifest_profile_sha256,
    ensure_ir_artifact_store,
    read_core_json_writer_artifact_bounded,
    resolve_manifest_by_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts import (
    require_return_selected_profile_writer as _require_return_selected_profile_writer,
)
from polisyos.core.artifacts.manifest import (
    ArtifactManifest,
    ArtifactRef,
    ArtifactTenantContextInfo,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.protocol import (
    ArtifactStore,
    CoreJSONArtifactProfileReader,
    CoreJSONArtifactStore,
    VerifiableArtifactReader,
)
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import (
    DataSnapshot,
    DataSnapshotOwnerBound,
    ModelStateResourceLimits,
    ProgramGraphInputInvocation,
    ResolvedInputBindingManifest,
    UncertaintyEnvelopeRef,
    data_snapshot_manifest_inputs_match,
    data_snapshot_owner_input_requirements,
    load_model_input_obligation,
)
from polisyos.core.contracts.decision_validity import RegisteredSQLAdmissionBinding
from polisyos.core.contracts.foundry import (
    DerivedArtifact,
    EquilibriumMultiplicityReport,
    EquilibriumMultiplicityReportRef,
    ExecPlan,
    ExecuteRequest,
    ExecuteResult,
    FeedbackConfig,
    FeedbackConvergenceCertificate,
    FeedbackConvergenceCertificateRef,
    FeedbackExecutionContext,
    FeedbackFixedPointCandidate,
    FeedbackIterationRecord,
    FeedbackJacobianDiagnostics,
    FeedbackJacobianDiagnosticsRef,
    FeedbackMapEvaluationRecord,
    FeedbackResultRef,
    FeedbackSolveResult,
    FeedbackStateSnapshot,
    FeedbackTrace,
    FeedbackTraceRef,
    FoundryExecConfig,
    FoundryExecutionInputBasis,
    FoundryExecutionInputBasisRef,
    FoundryInputBindings,
    FoundryInputBindingsRef,
    FoundrySelectedMethodInput,
    MethodExecutionBundle,
    MethodExecutionBundleRef,
    MethodExecutionOccurrence,
    Metrics,
    MetricsRef,
    ParameterOverrideBundle,
    ParameterOverrideBundleRef,
    ProgramGraph,
    SemanticHorizonStepContext,
    SimulationResult,
    SimulationResultRef,
    StateDelta,
    StateDeltaRef,
    StateSnapshot,
    StateSnapshotRef,
    WelfareBoundReportRef,
    selected_method_input_tensor_identity,
)
from polisyos.core.registry import (
    RegistryBundleContent,
    load_registry_bundle_content,
    load_registry_bundle_payload,
)
from polisyos.foundry._artifact_capabilities import (
    _VerifiableCoreJSONArtifactProfileReader,
    resolve_core_json_profile_store,
    resolve_verifiable_core_json_profile_reader,
)
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.data_plane import (
    extract_feedback_diagnostics,
    extract_feedback_state,
    inject_feedback_state,
    load_input_bindings,
)
from polisyos.foundry.data_plane.bindings import (
    _require_semantic_snapshot_lineage_version,
    reconcile_semantic_input_bindings,
    require_resolved_input_binding_manifest_edge,
)
from polisyos.foundry.execute._internal.posture import (
    ResolvedExecutionPosture,
    resolve_execution_posture,
)
from polisyos.foundry.execute._internal.precision import (
    METHOD_PATCH_PRECISION_REFUSAL,
    MethodPatchArithmeticPrecisionError,
)
from polisyos.foundry.execute.actuation import (
    ProgramGraphActuationResolution,
    resolve_program_graph_actuation,
)
from polisyos.foundry.execute.executor import (
    ApplyArtifacts,
    ExecuteArtifacts,
    MethodExecutionCapture,
    apply_state_delta,
    apply_state_delta_and_snapshot,
    execute_program_graph,
    load_state_snapshot,
    new_method_execution_capture,
    persist_method_execution_capture,
    put_state_snapshot,
)
from polisyos.foundry.execute.observation import ProgramGraphExecutionObserver
from polisyos.foundry.execute.patch_vm import ModelStatePatchContext
from polisyos.foundry.feedback import (
    AlternativeSolution,
    FeedbackMapEvaluationRecorder,
    MapEvaluation,
    PreparedFeedbackConfig,
    SolveOutcome,
    discover_equilibria,
    prepare_feedback_config,
    snapshot_from_vector,
    solve_fixed_point,
)
from polisyos.foundry.feedback.reconciliation import (
    FeedbackExecutionReconciliation,
    reconcile_feedback_execution,
)
from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
    MissingRuntimeMechanismSupportError,
)
from polisyos.foundry.methods.exceptions import MethodExecutionAbortError
from polisyos.ir import TrinityBundle
from polisyos.ir.governance import ORDERED_POLICY_SPEC_SCHEMA_VERSION
from polisyos.ir.trinity import load_trinity_bundle_artifact

_ModelT = TypeVar("_ModelT", bound=BaseModel)

if TYPE_CHECKING:
    from polisyos.foundry.model_state_slots import BoundModelState
type _ProfiledExecutionReader = ArtifactStore | _VerifiableCoreJSONArtifactProfileReader


@dataclass(frozen=True)
class _ResolvedStateSource:
    """Internal bundle describing where the execution base state came from."""

    state_snapshot_ref: StateSnapshotRef
    bindings: FoundryInputBindings
    notes: tuple[str, ...]
    input_refs: tuple[InputRef, ...]


@dataclass(frozen=True)
class _FeedbackExecutionEvaluation:
    """Internal one-shot execution result used by the outer feedback solver."""

    map_evaluation: MapEvaluation
    final_state: GlobalState


@dataclass(frozen=True)
class _FeedbackFinalMaterialization:
    """Final graph execution plus the downstream reads that establish its map."""

    exec_artifacts: ExecuteArtifacts
    derived_refs: list[DerivedArtifact]
    welfare_bound_failure_notes: list[str]
    final_state: GlobalState
    applied: ApplyArtifacts
    final_feedback_observed: FeedbackStateSnapshot
    final_feedback_diagnostics: dict[str, float]


ExecutionSourceMode = Literal[
    "legacy_profileless",
    "single_step_basis",
    "feedback_uncomposed",
    "feedback_basis",
    "semantic_horizon_step",
]


@dataclass(frozen=True)
class ExecutionSourceAdmission:
    """Source mode and exact owner artifacts recomputed from the selected CAS view.

    The frozen dataclass and tuple inventory prevent top-level reassignment. The
    contained Pydantic models retain their existing mutability contract.
    """

    mode: ExecutionSourceMode
    simulation_result_ref: SimulationResultRef
    simulation_result: SimulationResult
    simulation_manifest: ArtifactManifest
    basis_ref: FoundryExecutionInputBasisRef | None = None
    basis: FoundryExecutionInputBasis | None = None
    basis_manifest: ArtifactManifest | None = None
    basis_inventory: tuple[InputRef, ...] | None = None
    source_read_bytes: int | None = None
    semantic_input_limitation_codes: tuple[str, ...] | None = None


class ExecutionSourceAdmissionRefusal(ValueError):
    """A source-admission refusal carrying the unchanged owner reason string."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ExecutionSourceBoundedReadRefusal(ExecutionSourceAdmissionRefusal):
    """A source admission stopped because its shared byte budget was exhausted."""

    def __init__(
        self,
        reason: str,
        *,
        observed_bytes: int,
        limit_bytes: int,
    ) -> None:
        if type(observed_bytes) is not int or observed_bytes < 0:
            raise ValueError("execution_source_bounded_read_observed_bytes_invalid")
        if type(limit_bytes) is not int or limit_bytes < 0:
            raise ValueError("execution_source_bounded_read_limit_bytes_invalid")
        self.observed_bytes = observed_bytes
        self.limit_bytes = limit_bytes
        super().__init__(reason)


class BoundedSemanticInputReader(CoreJSONArtifactProfileReader, VerifiableArtifactReader, Protocol):
    """Read-only semantic replay whose actual transfers share the source budget."""

    @property
    def observed_source_bytes(self) -> int:
        """Return the shared owner's cumulative measured transfer count."""
        ...


class BoundedExecutionSourceReader(Protocol):
    """Read source artifacts through a shared, aggregate-bounded Core reader.

    Every method must resolve the exact selected profile, verify the selected
    manifest and payload integrity, and charge all bytes actually read to the
    same server-owned budget. ``read_typed_model`` must use the normal strict
    Core schema/profile validation path. A budget refusal must raise
    ``ExecutionSourceBoundedReadRefusal``; this protocol has no unbounded
    fallback.
    """

    def read_selected_manifest(self, ref: ArtifactRef) -> tuple[ArtifactManifest, int]:
        """Read and verify one exact selected-profile artifact view."""
        ...

    def read_edge_manifest(
        self,
        parent_ref: ArtifactRef,
        edge: InputRef,
    ) -> tuple[ArtifactRef, ArtifactManifest, int]:
        """Resolve one exact edge while preserving its selected direct parent."""
        ...

    def read_typed_model(
        self,
        model: type[BaseModel],
        ref: ArtifactRef,
    ) -> tuple[ArtifactManifest, BaseModel, int, int]:
        """Read a strict Core model and report observed manifest/payload bytes."""
        ...


@dataclass
class _BoundedExecutionSourceReadSession:
    """Track actual reads while reusing one caller-owned bounded reader."""

    reader: BoundedExecutionSourceReader
    observed_bytes: int = 0

    def add(self, count: int) -> None:
        if type(count) is not int or count < 0:
            raise TypeError("execution_source_reader_observed_bytes_invalid")
        self.observed_bytes += count

    @contextmanager
    def semantic_input_view(self) -> Iterator[BoundedSemanticInputReader]:
        """Count the same owner's transfers while the canonical replayer runs."""
        factory = getattr(self.reader, "semantic_input_reader", None)
        if not callable(factory):
            raise ExecutionSourceAdmissionRefusal(
                "execution_source_semantic_bounded_reader_not_established"
            )
        view = factory()
        before = view.observed_source_bytes
        if (
            type(before) is not int
            or before < 0
            or any(hasattr(view, name) for name in ("put_bytes", "put_json"))
        ):
            raise TypeError("execution_source_semantic_bounded_reader_contract_mismatch")
        try:
            yield view
        except Exception as exc:
            # Core/Catalog preserve refusal causes while wrapping their own
            # semantic boundaries. Keep the actual shared-budget refusal typed.
            cause: BaseException | None = exc
            seen: set[int] = set()
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                if isinstance(cause, ExecutionSourceBoundedReadRefusal):
                    raise cause from cause.__cause__
                cause = cause.__cause__ or (
                    None if cause.__suppress_context__ else cause.__context__
                )
            raise
        finally:
            after = view.observed_source_bytes
            if type(after) is not int or after < before:
                raise TypeError("execution_source_semantic_bounded_usage_invalid")
            self.add(after - before)

    def selected_manifest(self, ref: ArtifactRef) -> ArtifactManifest:
        manifest, observed_bytes = self.reader.read_selected_manifest(ref)
        self.add(observed_bytes)
        _require_selected_manifest_identity(manifest, ref)
        return manifest

    def edge_ref_and_manifest(
        self,
        parent_ref: ArtifactRef,
        edge: InputRef,
    ) -> tuple[ArtifactRef, ArtifactManifest]:
        """Resolve one edge with its selected parent context intact."""
        ref, manifest, observed_bytes = self.reader.read_edge_manifest(parent_ref, edge)
        self.add(observed_bytes)
        if (
            edge.manifest_profile_sha256 is None
            or ref.artifact_id != edge.artifact_id
            or ref.manifest_profile_sha256 != edge.manifest_profile_sha256
            or manifest.artifact_id != ref.artifact_id
            or manifest.kind != ref.kind
            or manifest.media_type != ref.media_type
            or artifact_manifest_profile_sha256(manifest) != edge.manifest_profile_sha256
        ):
            raise ValueError("execution_source_edge_profile_identity_mismatch")
        return ref, manifest

    def typed_model(self, model: type[_ModelT], ref: ArtifactRef) -> _ModelT:
        """Read one bounded typed model and return its value."""
        return self.typed_model_with_manifest(model, ref)[1]

    def typed_model_with_manifest(
        self,
        model: type[_ModelT],
        ref: ArtifactRef,
    ) -> tuple[ArtifactManifest, _ModelT]:
        """Read one bounded typed model with its exact selected manifest."""
        manifest, value, manifest_bytes, payload_bytes = self.reader.read_typed_model(model, ref)
        self.add(manifest_bytes)
        self.add(payload_bytes)
        _require_selected_manifest_identity(manifest, ref)
        if not isinstance(value, model):
            raise TypeError("execution_source_reader_typed_model_contract_mismatch")
        return manifest, cast("_ModelT", value)


def _method_execution_abort_result(
    store: ArtifactStore,
    *,
    capture: MethodExecutionCapture | None,
    error: MethodExecutionAbortError,
    notes: list[str] | None = None,
) -> ExecuteResult:
    """Surface a strict graph failure and its persisted capture without success aliasing."""
    bundle_ref = getattr(error, "method_execution_bundle_ref", None)
    if bundle_ref is None and capture is not None:
        bundle_ref = capture.method_execution_bundle_ref
    derived_refs = _persisted_method_metric_capture_refs(store, capture)
    return ExecuteResult(
        schema_version="1.1" if bundle_ref is not None else "1.0",
        ok=False,
        simulation_result_ref=None,
        method_execution_bundle_ref=bundle_ref,
        derived_refs=derived_refs,
        notes=[
            *(notes or []),
            *error.semantic_input_notes,
            "method_execution_aborted",
            *(
                [METHOD_PATCH_PRECISION_REFUSAL]
                if getattr(error.card, "error_type", None)
                == MethodPatchArithmeticPrecisionError.__name__
                else []
            ),
            f"method_execution_failure_type:{type(error).__module__}.{type(error).__qualname__}",
        ],
    )


def _require_selected_manifest_identity(manifest: ArtifactManifest, ref: ArtifactRef) -> None:
    """Require a returned manifest to match a complete selected artifact ref."""
    if (
        ref.manifest_profile_sha256 is None
        or manifest.artifact_id != ref.artifact_id
        or manifest.kind != ref.kind
        or manifest.media_type != ref.media_type
        or artifact_manifest_profile_sha256(manifest) != ref.manifest_profile_sha256
    ):
        raise ValueError("execution_source_manifest_selected_identity_mismatch")


def _read_typed_model(
    model: type[_ModelT],
    store: _ProfiledExecutionReader,
    ref: ArtifactRef,
    *,
    read_session: _BoundedExecutionSourceReadSession | None,
) -> _ModelT:
    """Read with Core's owner validator or the required bounded Core facade."""
    if read_session is None:
        return validate_core_model_json_artifact(model, store, ref)
    return read_session.typed_model(model, ref)


def _require_registered_sql_state_vector_execution_selection(
    bindings: FoundryInputBindings,
    store: _ProfiledExecutionReader,
    *,
    read_session: _BoundedExecutionSourceReadSession | None,
) -> None:
    """Reject keyed SQL staging inputs unless a complete v5 selection is bound.

    A v1.1 SQL binding may be used as a predecessor while constructing the
    candidate selection. It is not an executable input on its own. The final
    v5 manifest is replayed by the normal semantic-input consumer after this
    admission check.
    """
    keyed_rules = tuple(rule for rule in bindings.rules if rule.entity_id_source_path is not None)
    if not keyed_rules:
        return
    manifest_ref = bindings.resolved_binding_manifest_ref
    if (
        bindings.schema_version != "1.3"
        or bindings.registered_sql_admission_ref is None
        or manifest_ref is None
        or len(keyed_rules) != len(bindings.rules)
    ):
        raise ExecutionSourceAdmissionRefusal(
            "execution_source_registered_sql_state_vector_selection_required"
        )
    manifest = _read_typed_model(
        ResolvedInputBindingManifest,
        store,
        manifest_ref,
        read_session=read_session,
    )
    rows = manifest.sql_state_vectors
    rules_by_id = {rule.binding_id: rule for rule in keyed_rules}
    if (
        manifest.schema_version != "5.0"
        or not rows
        or len(rules_by_id) != len(keyed_rules)
        or len(rows) != len(rules_by_id)
        or tuple(row.binding_id for row in rows) != tuple(sorted(rules_by_id))
        or any(
            (rule := rules_by_id.get(row.binding_id)) is None
            or row.source_path != rule.source_path
            or row.entity_id_source_path != rule.entity_id_source_path
            for row in rows
        )
    ):
        raise ExecutionSourceAdmissionRefusal(
            "execution_source_registered_sql_state_vector_selection_required"
        )


def _read_registry_bundle_payload(
    store: ArtifactStore,
    ref: ArtifactRef,
    *,
    read_session: _BoundedExecutionSourceReadSession | None,
) -> RegistryBundlePayload:
    """Keep the legacy loader while bounding the selected projection reader."""
    if read_session is None:
        return load_registry_bundle_payload(store, ref)
    return read_session.typed_model(RegistryBundlePayload, ref)


def _selected_manifest(
    store: _ProfiledExecutionReader,
    ref: ArtifactRef,
    *,
    read_session: _BoundedExecutionSourceReadSession | None = None,
) -> ArtifactManifest:
    """Resolve one exact selected manifest and verify its payload bytes."""
    if ref.manifest_profile_sha256 is None:
        raise ValueError("execution_source_selected_profile_missing")
    if read_session is not None:
        return read_session.selected_manifest(ref)
    manifest = resolve_manifest_by_profile(store, ref.artifact_id, ref.manifest_profile_sha256)
    if manifest.kind != ref.kind or manifest.media_type != ref.media_type:
        raise ValueError("execution_source_manifest_contract_mismatch")
    if not store.verify(ref).ok:
        raise ValueError("execution_source_manifest_integrity_failure")
    return manifest


def _selected_ref_from_edge(
    store: _ProfiledExecutionReader,
    parent_ref: ArtifactRef,
    role: str,
    *,
    expected_kind: str | None = None,
    read_session: _BoundedExecutionSourceReadSession | None = None,
) -> ArtifactRef:
    """Resolve a unique content-bound parent edge without falling back to the default view."""
    parent_manifest = _selected_manifest(store, parent_ref, read_session=read_session)
    edges = [edge for edge in parent_manifest.inputs if edge.role == role]
    if len(edges) != 1:
        raise ValueError(f"execution_source_requires_one_edge:{role}")
    edge = edges[0]
    if edge.manifest_profile_sha256 is None:
        raise ValueError(f"execution_source_edge_profile_missing:{role}")
    if read_session is None:
        manifest = resolve_manifest_by_profile(
            store, edge.artifact_id, edge.manifest_profile_sha256
        )
        ref = ArtifactRef(
            artifact_id=manifest.artifact_id,
            kind=manifest.kind,
            media_type=manifest.media_type,
            manifest_profile_sha256=edge.manifest_profile_sha256,
        )
    else:
        ref, manifest = read_session.edge_ref_and_manifest(parent_ref, edge)
    if expected_kind is not None and manifest.kind != expected_kind:
        raise ValueError(f"execution_source_edge_kind_mismatch:{role}")
    if read_session is None:
        _selected_manifest(store, ref)
    return ref


def _execution_source_inventory(
    store: ArtifactStore,
    sources: list[tuple[str, ArtifactRef]],
    *,
    read_session: _BoundedExecutionSourceReadSession | None = None,
) -> list[InputRef]:
    """Inventory exact selected source manifests and each complete direct edge set."""
    inventory: list[InputRef] = []
    for source_role, source_ref in sources:
        manifest = _selected_manifest(store, source_ref, read_session=read_session)
        inventory.append(
            input_ref_from_artifact_ref(source_ref, role=f"basis.source.{source_role}")
        )
        for edge in manifest.inputs:
            if edge.manifest_profile_sha256 is None:
                raise ValueError(f"execution_source_edge_profile_missing:{source_role}.{edge.role}")
            if read_session is None:
                resolve_manifest_by_profile(store, edge.artifact_id, edge.manifest_profile_sha256)
            else:
                read_session.edge_ref_and_manifest(source_ref, edge)
            inventory.append(
                InputRef(
                    artifact_id=edge.artifact_id,
                    role=f"basis.edge.{source_role}.{edge.role}",
                    manifest_profile_sha256=edge.manifest_profile_sha256,
                )
            )
    return inventory


def execution_input_basis_sources(
    basis: FoundryExecutionInputBasis,
) -> list[tuple[str, ArtifactRef]]:
    """Return the producer-owned, role-qualified selected execution inputs.

    The returned order is the persisted Foundry basis writer order. This
    enumeration alone does not admit source bytes, authority, or currentness.

    Args:
        basis: Typed execution input basis selected by the Foundry owner.

    Returns:
        Ordered role and exact artifact-reference pairs, including repetitions.
    """
    sources: list[tuple[str, ArtifactRef]] = [
        ("exec_plan", basis.exec_plan_ref),
        ("program_graph", basis.program_graph_ref),
        ("trinity_bundle", basis.trinity_bundle_ref),
        ("candidate", basis.candidate_ref),
        ("candidate_data_snapshot", basis.candidate_data_snapshot_ref),
        ("candidate_registry_bundle", basis.candidate_registry_bundle_ref),
        ("input_bindings", basis.input_bindings_ref),
        ("actual_data_snapshot", basis.data_snapshot_ref),
        ("bound_state_snapshot", basis.bound_state_snapshot_ref),
        ("base_state_snapshot", basis.base_state_snapshot_ref),
        ("binding_registry_bundle", basis.binding_registry_ref),
        ("compile_registry_bundle", basis.compile_registry_ref),
        ("runtime_registry_bundle", basis.runtime_registry_ref),
    ]
    if basis.actuation_selection_ref is not None:
        sources.append(("actuation_selection", basis.actuation_selection_ref))
    if basis.registered_sql_admission_ref is not None:
        sources.append(("registered_sql_admission", basis.registered_sql_admission_ref))
    step = basis.semantic_horizon_step
    if step is not None:
        sources.append(("semantic_obligation_set", step.obligation_set_ref))
        if step.previous_result_ref is not None:
            sources.append(("semantic_previous_result", step.previous_result_ref))
    for role, payload in (
        ("binding", basis.binding_registry_members),
        ("compile", basis.compile_registry_members),
        ("runtime", basis.runtime_registry_members),
    ):
        for member_role, member_ref in payload.model_dump(mode="python").items():
            if member_ref is not None:
                sources.append(
                    (
                        f"{role}_registry_member.{member_role}",
                        ArtifactRef.model_validate(member_ref),
                    )
                )
    if basis.parameter_override_bundle_ref is not None:
        sources.append(("parameter_override_bundle", basis.parameter_override_bundle_ref))
    if basis.observed_range_bundle_ref is not None:
        sources.append(("observed_range_bundle", basis.observed_range_bundle_ref))
    if basis.request.feedback_config_ref is not None:
        sources.append(("feedback_config", basis.request.feedback_config_ref))
    feedback = basis.feedback_execution_context
    if feedback is not None:
        sources.extend(
            (
                ("feedback_final_injected_state", feedback.final_injected_state_snapshot_ref),
                ("feedback_result", feedback.feedback_result_ref),
                ("feedback_trace", feedback.feedback_trace_ref),
            )
        )
        if feedback.final_parameter_override_bundle_ref is not None:
            sources.append(
                ("feedback_final_override", feedback.final_parameter_override_bundle_ref)
            )
        if feedback.final_method_execution_bundle_ref is not None:
            sources.append(
                ("feedback_final_method_bundle", feedback.final_method_execution_bundle_ref)
            )
    return sources


def _execution_input_basis_inventory(
    store: ArtifactStore,
    basis: FoundryExecutionInputBasis,
    *,
    read_session: _BoundedExecutionSourceReadSession | None = None,
) -> list[InputRef]:
    """Recompute the exact basis inventory through the executor's source reader."""
    return _execution_source_inventory(
        store,
        execution_input_basis_sources(basis),
        read_session=read_session,
    )


def _execution_input_inventory_key(
    items: list[InputRef],
) -> list[tuple[str, str, str | None]]:
    return sorted(
        (str(item.artifact_id), item.role, item.manifest_profile_sha256) for item in items
    )


def _execution_ref_key(
    ref: ArtifactRef | UncertaintyEnvelopeRef,
) -> tuple[str, str, str, str | None]:
    return (
        str(ref.artifact_id),
        ref.kind,
        ref.media_type,
        ref.manifest_profile_sha256,
    )


def _require_execution_edge_ref(
    store: _ProfiledExecutionReader,
    parent_ref: ArtifactRef,
    role: str,
    expected_ref: ArtifactRef | UncertaintyEnvelopeRef,
    *,
    expected_kind: str,
    read_session: _BoundedExecutionSourceReadSession | None = None,
) -> ArtifactRef:
    """Resolve one exact selected parent edge and compare its complete child identity."""
    selected_ref = _selected_ref_from_edge(
        store,
        parent_ref,
        role,
        expected_kind=expected_kind,
        read_session=read_session,
    )
    if _execution_ref_key(selected_ref) != _execution_ref_key(expected_ref):
        raise ValueError(f"execution_source_edge_payload_disagrees:{role}")
    return selected_ref


def _verify_execution_data_snapshot_edges(
    store: ArtifactStore,
    ref: ArtifactRef,
    snapshot: DataSnapshot,
    *,
    selected_manifest: ArtifactManifest | None = None,
    read_session: _BoundedExecutionSourceReadSession | None = None,
) -> bool:
    """Reconcile selected DataSnapshot fields and report semantic owner lineage."""
    manifest = selected_manifest
    if manifest is None:
        manifest = _selected_manifest(store, ref, read_session=read_session)
    else:
        _require_selected_manifest_identity(manifest, ref)
    schema = manifest.artifact_schema
    semantic_owner_lineage = _require_semantic_snapshot_lineage_version(snapshot, schema)
    owner_bound_schema = (
        schema is not None
        and schema.name == DataSnapshotOwnerBound.ARTIFACT_SCHEMA_NAME
        and schema.version in DataSnapshotOwnerBound.ARTIFACT_SCHEMA_VERSIONS
    )
    if owner_bound_schema or snapshot.source_lineage is not None:
        if schema is None:
            raise ValueError("execution_source_data_snapshot_owner_lineage_disagrees")
        if not data_snapshot_manifest_inputs_match(
            snapshot, manifest.inputs, schema_version=schema.version
        ):
            raise ValueError("execution_source_data_snapshot_owner_lineage_disagrees")
        try:
            owner_requirements = data_snapshot_owner_input_requirements(snapshot)
        except (TypeError, ValueError) as exc:
            raise ValueError("execution_source_data_snapshot_owner_lineage_disagrees") from exc
        expected_inputs = [
            input_ref_from_artifact_ref(owner_ref, role=role)
            for owner_ref, role in owner_requirements
        ]
        if Counter(_execution_input_inventory_key(manifest.inputs)) != Counter(
            _execution_input_inventory_key(expected_inputs)
        ):
            raise ValueError("execution_source_data_snapshot_owner_inputs_disagree")
        for owner_ref, role in owner_requirements:
            if owner_ref.manifest_profile_sha256 is None:
                raise ValueError("execution_source_data_snapshot_owner_profile_missing")
            _require_execution_edge_ref(
                store,
                ref,
                role,
                owner_ref,
                expected_kind=owner_ref.kind,
                read_session=read_session,
            )
        # Owner transport and acquired semantic-input ownership are separate
        # axes. In particular, a derived .3 snapshot is never an acquired .4.
        return semantic_owner_lineage

    for role, raw_ref in (
        ("data_ref", snapshot.data_ref),
        ("uncertainty_envelope_ref", snapshot.uncertainty_envelope_ref),
    ):
        edges = [edge for edge in manifest.inputs if edge.role == role]
        if raw_ref is None:
            if edges:
                raise ValueError(f"execution_source_data_snapshot_unexpected_edge:{role}")
            continue
        if len(edges) != 1 or edges[0].manifest_profile_sha256 is None:
            raise ValueError(f"execution_source_data_snapshot_requires_selected_edge:{role}")
        _require_execution_edge_ref(
            store,
            ref,
            role,
            raw_ref,
            expected_kind=raw_ref.kind,
            read_session=read_session,
        )
    return False


def _simulation_result_manifest(
    store: ArtifactStore,
    ref: SimulationResultRef,
    *,
    read_session: _BoundedExecutionSourceReadSession | None,
) -> ArtifactManifest:
    """Read the selected result manifest, isolating legacy profileless access."""
    if read_session is not None:
        if ref.manifest_profile_sha256 is None:
            raise ValueError("execution_source_selected_profile_missing")
        return read_session.selected_manifest(ref)
    if ref.manifest_profile_sha256 is None:
        manifest = store.get_manifest(ref)
        if not store.verify(ref).ok:
            raise ValueError("execution_source_manifest_integrity_failure")
        return manifest
    return _selected_manifest(store, ref)


def _admit_execution_source(
    store: ArtifactStore,
    simulation_result_ref: SimulationResultRef,
    *,
    read_session: _BoundedExecutionSourceReadSession | None = None,
    allow_semantic_horizon_step: bool = False,
    limits: ModelStateResourceLimits | None = None,
) -> ExecutionSourceAdmission:
    """Admit a result's explicit source mode and, when selected, its exact basis.

    The reference field alone does not select replay behavior. Only an exact
    single-step basis whose owner request, source-result edges, and complete CAS
    source inventory agree can select profiled replay. Legacy and feedback modes
    remain distinct, explicit outcomes.
    """
    simulation_manifest = _simulation_result_manifest(
        store,
        simulation_result_ref,
        read_session=read_session,
    )
    if simulation_manifest.kind != SimulationResult.ARTIFACT_KIND:
        raise ValueError("execution_source_simulation_result_kind_mismatch")
    simulation_result = _read_typed_model(
        SimulationResult,
        store,
        simulation_result_ref,
        read_session=read_session,
    )
    roles = [item.role for item in simulation_manifest.inputs]
    if len(roles) != len(set(roles)):
        raise ValueError("execution_source_simulation_result_duplicate_input_role")
    basis_edges = [
        item for item in simulation_manifest.inputs if item.role == "execution_input_basis"
    ]

    if (
        simulation_result.schema_version == SimulationResult.LEGACY_ARTIFACT_SCHEMA_VERSION
        and simulation_result.execution_source_status == "not_recorded"
        and simulation_result.execution_input_basis_ref is None
    ):
        if basis_edges:
            raise ValueError("execution_source_legacy_result_has_basis_edge")
        return ExecutionSourceAdmission(
            mode="legacy_profileless",
            simulation_result_ref=simulation_result_ref,
            simulation_result=simulation_result,
            simulation_manifest=simulation_manifest,
            source_read_bytes=(read_session.observed_bytes if read_session is not None else None),
        )

    if simulation_result_ref.manifest_profile_sha256 is None:
        raise ValueError("execution_source_selected_profile_missing")

    if (
        simulation_result.schema_version == SimulationResult.ARTIFACT_SCHEMA_VERSION
        and simulation_result.execution_source_status == "feedback_uncomposed"
        and simulation_result.execution_input_basis_ref is None
        and simulation_result.feedback_result_ref is not None
    ):
        if basis_edges:
            raise ValueError("execution_source_feedback_result_has_basis_edge")
        feedback_ref = simulation_result.feedback_result_ref
        if feedback_ref.manifest_profile_sha256 is None:
            raise ValueError("execution_source_feedback_result_profile_missing")
        _require_execution_edge_ref(
            store,
            simulation_result_ref,
            "artifact.feedback_result_ref",
            feedback_ref,
            expected_kind="foundry.feedback_result",
            read_session=read_session,
        )
        _read_typed_model(FeedbackSolveResult, store, feedback_ref, read_session=read_session)
        feedback_config_ref = _selected_ref_from_edge(
            store,
            simulation_result_ref,
            "input.feedback_config_ref",
            expected_kind=FeedbackConfig.ARTIFACT_KIND,
            read_session=read_session,
        )
        feedback_config = _read_typed_model(
            FeedbackConfig, store, feedback_config_ref, read_session=read_session
        )
        if feedback_config.mode != "fixed_point":
            raise ValueError("execution_source_feedback_config_does_not_match_refusal_mode")
        return ExecutionSourceAdmission(
            mode="feedback_uncomposed",
            simulation_result_ref=simulation_result_ref,
            simulation_result=simulation_result,
            simulation_manifest=simulation_manifest,
            source_read_bytes=(read_session.observed_bytes if read_session is not None else None),
        )

    feedback_basis = (
        simulation_result.schema_version == SimulationResult.FEEDBACK_BASIS_ARTIFACT_SCHEMA_VERSION
        and simulation_result.execution_source_status == "feedback_basis"
        and simulation_result.execution_input_basis_ref is not None
        and simulation_result.feedback_result_ref is not None
    )
    if feedback_basis and read_session is not None:
        raise ExecutionSourceAdmissionRefusal(
            "execution_source_feedback_bounded_replay_not_established"
        )
    if not feedback_basis and (
        simulation_result.schema_version != SimulationResult.ARTIFACT_SCHEMA_VERSION
        or simulation_result.execution_source_status != "single_step_basis"
        or simulation_result.execution_input_basis_ref is None
        or simulation_result.feedback_result_ref is not None
    ):
        raise ValueError("execution_source_status_has_no_admitted_mode")

    basis_ref = simulation_result.execution_input_basis_ref
    if basis_ref.manifest_profile_sha256 is None:
        raise ValueError("execution_source_basis_selected_profile_missing")
    if len(basis_edges) != 1:
        raise ValueError("execution_source_requires_one_execution_input_basis_edge")
    basis_edge = basis_edges[0]
    if (
        basis_edge.artifact_id != basis_ref.artifact_id
        or basis_edge.manifest_profile_sha256 != basis_ref.manifest_profile_sha256
    ):
        raise ValueError("execution_source_basis_ref_differs_from_exact_result_edge")
    basis_manifest = _selected_manifest(store, basis_ref, read_session=read_session)
    basis_schema = basis_manifest.artifact_schema
    if (
        basis_schema is None
        or basis_schema.name != FoundryExecutionInputBasis.ARTIFACT_SCHEMA_NAME
        or basis_schema.version not in FoundryExecutionInputBasis.ARTIFACT_SCHEMA_VERSIONS
    ):
        raise ValueError("execution_source_basis_schema_mismatch")
    basis = _read_typed_model(
        FoundryExecutionInputBasis,
        store,
        basis_ref,
        read_session=read_session,
    )
    if basis.schema_version != basis_schema.version:
        raise ValueError("execution_source_basis_schema_mismatch")
    if feedback_basis != (basis.feedback_execution_context is not None):
        raise ValueError("execution_source_feedback_basis_profile_mismatch")
    if feedback_basis and (
        basis.schema_version != "1.3"
        or basis.execution_mode != "feedback"
        or basis.semantic_horizon_step is not None
    ):
        raise ValueError("execution_source_feedback_basis_profile_mismatch")
    semantic_step = basis.semantic_horizon_step
    bounded_horizon = semantic_step is not None and read_session is not None
    if semantic_step is not None and (
        not allow_semantic_horizon_step
        or (
            bounded_horizon
            and (
                semantic_step.steps != (basis.effective_step,)
                or semantic_step.step_index != 0
                or semantic_step.previous_result_ref is not None
            )
        )
    ):
        raise ExecutionSourceAdmissionRefusal("execution_source_semantic_horizon_consumer_required")

    fields_set = basis.request_fields_set
    if fields_set != tuple(sorted(set(fields_set))) or set(fields_set) - set(
        ExecuteRequest.model_fields
    ):
        raise ValueError("execution_source_basis_request_fields_set_invalid")
    if (
        basis.request.return_selected_profile is not True
        or "return_selected_profile" not in fields_set
    ):
        raise ValueError("execution_source_basis_request_did_not_explicitly_select_profiles")
    config_fields_set = basis.request_exec_config_fields_set
    if config_fields_set != tuple(sorted(set(config_fields_set))) or set(config_fields_set) - set(
        FoundryExecConfig.model_fields
    ):
        raise ValueError("execution_source_basis_exec_config_fields_set_invalid")

    if (
        _execution_ref_key(basis.exec_plan_ref)
        != _execution_ref_key(simulation_result.exec_plan_ref)
        or _execution_ref_key(basis.request.exec_plan_ref)
        != _execution_ref_key(basis.exec_plan_ref)
        or _execution_ref_key(basis.request.input_bindings_ref)
        != _execution_ref_key(basis.input_bindings_ref)
        or basis.request.registry_bundle_ref is None
        or _execution_ref_key(basis.request.registry_bundle_ref)
        != _execution_ref_key(basis.runtime_registry_ref)
        or (basis.request.parameter_override_bundle_ref is None)
        != (basis.parameter_override_bundle_ref is None)
        or (
            basis.request.parameter_override_bundle_ref is not None
            and basis.parameter_override_bundle_ref is not None
            and _execution_ref_key(basis.request.parameter_override_bundle_ref)
            != _execution_ref_key(basis.parameter_override_bundle_ref)
        )
        or (basis.request.observed_range_bundle_ref is None)
        != (basis.observed_range_bundle_ref is None)
        or (
            basis.request.observed_range_bundle_ref is not None
            and basis.observed_range_bundle_ref is not None
            and _execution_ref_key(basis.request.observed_range_bundle_ref)
            != _execution_ref_key(basis.observed_range_bundle_ref)
        )
    ):
        raise ValueError("execution_source_basis_request_refs_disagree")

    source_plan_ref = _selected_ref_from_edge(
        store,
        simulation_result_ref,
        "exec_plan",
        expected_kind=ExecPlan.ARTIFACT_KIND,
        read_session=read_session,
    )
    source_bindings_ref = _selected_ref_from_edge(
        store,
        simulation_result_ref,
        "input.input_bindings_ref",
        expected_kind="foundry.input_bindings",
        read_session=read_session,
    )
    if _execution_ref_key(source_plan_ref) != _execution_ref_key(
        basis.exec_plan_ref
    ) or _execution_ref_key(source_bindings_ref) != _execution_ref_key(
        basis.request.input_bindings_ref
    ):
        raise ValueError("execution_source_basis_request_does_not_match_result_inputs")

    override_edges = [
        item for item in simulation_manifest.inputs if item.role == "parameter_override_bundle"
    ]
    if basis.request.parameter_override_bundle_ref is None:
        if override_edges:
            raise ValueError("execution_source_unrequested_parameter_override_edge")
    else:
        if len(override_edges) != 1:
            raise ValueError("execution_source_requires_one_parameter_override_edge")
        source_override_ref = _selected_ref_from_edge(
            store,
            simulation_result_ref,
            "parameter_override_bundle",
            expected_kind=ParameterOverrideBundle.ARTIFACT_KIND,
            read_session=read_session,
        )
        if _execution_ref_key(source_override_ref) != _execution_ref_key(
            basis.request.parameter_override_bundle_ref
        ):
            raise ValueError("execution_source_basis_override_differs_from_result_input")

    exec_plan = _read_typed_model(ExecPlan, store, basis.exec_plan_ref, read_session=read_session)
    if _execution_ref_key(exec_plan.program_ref) != _execution_ref_key(basis.program_graph_ref):
        raise ValueError("execution_source_basis_graph_differs_from_exec_plan")
    _require_execution_edge_ref(
        store,
        basis.exec_plan_ref,
        "program_graph",
        basis.program_graph_ref,
        expected_kind=ProgramGraph.ARTIFACT_KIND,
        read_session=read_session,
    )
    graph = _read_typed_model(
        ProgramGraph, store, basis.program_graph_ref, read_session=read_session
    )
    has_method_output_sources = any(
        source.source_kind == "method_output"
        for node in graph.nodes
        for source in (node.input_ports or {}).values()
    )
    actuation = None
    selection_edges = [
        edge for edge in simulation_manifest.inputs if edge.role == "actuation_selection"
    ]
    if basis.actuation_selection_ref is None:
        if selection_edges:
            raise ValueError("execution_source_unrequested_actuation_selection")
    else:
        _require_execution_edge_ref(
            store,
            simulation_result_ref,
            "actuation_selection",
            basis.actuation_selection_ref,
            expected_kind=basis.actuation_selection_ref.kind,
            read_session=read_session,
        )
    if _execution_ref_key(graph.ir_ref) != _execution_ref_key(basis.trinity_bundle_ref):
        raise ValueError("execution_source_basis_trinity_differs_from_program_graph")
    _require_execution_edge_ref(
        store,
        basis.program_graph_ref,
        "ir",
        basis.trinity_bundle_ref,
        expected_kind=basis.trinity_bundle_ref.kind,
        read_session=read_session,
    )
    if read_session is None:
        from polisyos.foundry.execute._internal.graph import _ordered_predecessors

        _ordered_predecessors(
            store,
            program_ref=basis.program_graph_ref,
            exec_plan_ref=basis.exec_plan_ref,
            graph=graph,
            plan=exec_plan,
        )
    elif (
        _read_typed_model(
            TrinityBundle, store, basis.trinity_bundle_ref, read_session=read_session
        ).policy_spec.schema_version
        == ORDERED_POLICY_SPEC_SCHEMA_VERSION
    ):
        raise ExecutionSourceAdmissionRefusal(
            "execution_source_ordered_composition_bounded_replay_not_established"
        )
    _require_execution_edge_ref(
        store,
        basis.program_graph_ref,
        "registry_bundle",
        basis.compile_registry_ref,
        expected_kind="core.registry_bundle",
        read_session=read_session,
    )

    _require_execution_edge_ref(
        store,
        basis.trinity_bundle_ref,
        "policy_candidate",
        basis.candidate_ref,
        expected_kind="scientist.policy_design.candidate",
        read_session=read_session,
    )

    bindings = _read_typed_model(
        FoundryInputBindings,
        store,
        basis.input_bindings_ref,
        read_session=read_session,
    )
    if bindings.bound_state_snapshot_ref is None or (
        _execution_ref_key(bindings.data_snapshot_ref)
        != _execution_ref_key(basis.data_snapshot_ref)
        or _execution_ref_key(bindings.bound_state_snapshot_ref)
        != _execution_ref_key(basis.bound_state_snapshot_ref)
        or _execution_ref_key(bindings.registry_bundle_ref)
        != _execution_ref_key(basis.binding_registry_ref)
        or (
            (semantic_step is None or semantic_step.step_index == 0)
            and _execution_ref_key(basis.base_state_snapshot_ref)
            != _execution_ref_key(bindings.bound_state_snapshot_ref)
        )
    ):
        raise ValueError("execution_source_basis_bindings_disagree")
    source_binding: RegisteredSQLAdmissionBinding | None = None
    binding_manifest = _selected_manifest(
        store, basis.input_bindings_ref, read_session=read_session
    )
    require_resolved_input_binding_manifest_edge(bindings, binding_manifest)
    _require_registered_sql_state_vector_execution_selection(
        bindings,
        store,
        read_session=read_session,
    )
    semantic_view = None
    # A measured state input has no SQL carrier or selected method tensors.
    # Reconstruct its complete resolved manifest (including retained rules)
    # and the step's resulting state on the same bounded reader.
    bounded_measured_state = (
        read_session is not None
        and basis.schema_version in {"1.0", "1.4"}
        and basis.execution_mode == "single_step"
        and basis.effective_step == 0
        and semantic_step is None
        and not has_method_output_sources
        and bindings.schema_version == "1.2"
        and basis.registered_sql_admission_ref is None
        and bindings.registered_sql_admission_ref is None
        and bindings.resolved_binding_manifest_ref is not None
    )
    if basis.actuation_selection_ref is not None:
        if read_session is not None and not bounded_measured_state:
            raise ExecutionSourceAdmissionRefusal(
                "execution_source_actuation_bounded_replay_not_established"
            )
        with (
            nullcontext(store) if read_session is None else read_session.semantic_input_view()
        ) as selection_store:
            actuation = resolve_program_graph_actuation(
                selection_store,
                program_ref=basis.program_graph_ref,
                exec_plan_ref=basis.exec_plan_ref,
                actuation_selection_ref=basis.actuation_selection_ref,
            )
    if read_session is not None:
        if bounded_horizon and (
            bindings.schema_version != "1.5"
            or bindings.resolved_binding_manifest_ref is None
            or bindings.registered_sql_admission_ref is not None
            or has_method_output_sources
        ):
            raise ExecutionSourceAdmissionRefusal(
                "execution_source_semantic_bounded_replay_not_established"
            )
        supports_bounded_semantic_replay = (
            bounded_horizon
            or bounded_measured_state
            or (
                bindings.schema_version == "1.3"
                and bindings.registered_sql_admission_ref is not None
                and bindings.resolved_binding_manifest_ref is not None
            )
        )
        if has_method_output_sources and not supports_bounded_semantic_replay:
            raise ExecutionSourceAdmissionRefusal(
                "execution_source_method_dataflow_bounded_replay_not_established"
            )
        if bindings.resolved_binding_manifest_ref is not None:
            if not supports_bounded_semantic_replay:
                raise ExecutionSourceAdmissionRefusal(
                    "execution_source_semantic_bounded_replay_not_established"
                )
            semantic_view = read_session.semantic_input_view()
    semantic_input_limitation_codes: tuple[str, ...] | None = None
    if read_session is None or semantic_view is not None:
        with nullcontext(store) if semantic_view is None else semantic_view as replay_store:
            if bindings.schema_version in {"1.4", "1.5"}:
                from polisyos.foundry.data_plane.bindings import (
                    reconcile_selected_method_input_bindings,
                )

                selected_inputs = reconcile_selected_method_input_bindings(
                    replay_store,
                    input_bindings_ref=basis.input_bindings_ref,
                    execute_request=basis.request,
                    effective_step=basis.effective_step,
                    semantic_horizon_step=semantic_step,
                    historical_execution_ref=simulation_result_ref,
                )
                semantic_notes = selected_inputs.notes
                _reconcile_selected_method_dispatch_inputs(
                    replay_store,
                    simulation_result_ref=simulation_result_ref,
                    basis=basis,
                    graph=graph,
                    records=selected_inputs.records,
                )
            else:
                semantic_notes = reconcile_semantic_input_bindings(
                    replay_store,
                    bindings,
                    execute_request=basis.request,
                    effective_step=basis.effective_step,
                    semantic_horizon_step=semantic_step,
                )
                if has_method_output_sources:
                    bundle_ref, bundle = _load_execution_method_bundle(
                        replay_store, simulation_result_ref=simulation_result_ref, basis=basis
                    )
                    _reconcile_method_output_transfers(
                        replay_store,
                        bundle_ref=bundle_ref,
                        bundle=bundle,
                        basis=basis,
                        graph=graph,
                        plan=exec_plan,
                    )
            historical_projection_notes = {
                "semantic_input_limitation:method_historical_abi_completeness_not_established",
                "semantic_input_limitation:method_historical_provider_completeness_not_established",
                "semantic_input_limitation:method_provider_completeness_not_established",
            }
            if not all(
                note in simulation_result.notes
                for note in semantic_notes
                if note not in historical_projection_notes
            ):
                raise ValueError("execution_source_semantic_input_limitations_missing")
            prefix = "semantic_input_limitation:"
            semantic_input_limitation_codes = tuple(
                sorted(
                    {
                        note.removeprefix(prefix)
                        for note in semantic_notes
                        if note.startswith(prefix)
                    }
                )
            )
    elif semantic_step is not None:
        raise ValueError("foundry_input_bindings_semantic_manifest_required")
    transport_edges = [
        edge
        for edge in binding_manifest.inputs
        if edge.role == "input.registered_sql_admission_ref"
    ]
    if (basis.registered_sql_admission_ref is None) != (
        bindings.registered_sql_admission_ref is None
    ):
        raise ValueError("execution_source_registered_sql_binding_disagrees")
    if basis.registered_sql_admission_ref is None:
        if transport_edges:
            raise ValueError("execution_source_unrequested_registered_sql_edge")
    else:
        source_ref = basis.registered_sql_admission_ref
        if bindings.registered_sql_admission_ref is None or _execution_ref_key(
            source_ref
        ) != _execution_ref_key(bindings.registered_sql_admission_ref):
            raise ValueError("execution_source_registered_sql_binding_disagrees")
        _require_execution_edge_ref(
            store,
            basis.input_bindings_ref,
            "input.registered_sql_admission_ref",
            source_ref,
            expected_kind=RegisteredSQLAdmissionBinding.ARTIFACT_KIND,
            read_session=read_session,
        )
        source_binding = _read_typed_model(
            RegisteredSQLAdmissionBinding, store, source_ref, read_session=read_session
        )
        if _execution_ref_key(source_binding.materialization.snapshot_ref) != _execution_ref_key(
            basis.data_snapshot_ref
        ):
            raise ValueError("execution_source_registered_sql_snapshot_disagrees")
        _require_execution_edge_ref(
            store,
            source_ref,
            "source.snapshot",
            basis.data_snapshot_ref,
            expected_kind=DataSnapshot.ARTIFACT_KIND,
            read_session=read_session,
        )
    _require_execution_edge_ref(
        store,
        basis.input_bindings_ref,
        "input.data_snapshot_ref",
        basis.data_snapshot_ref,
        expected_kind=DataSnapshot.ARTIFACT_KIND,
        read_session=read_session,
    )
    _require_execution_edge_ref(
        store,
        basis.input_bindings_ref,
        "input.registry_bundle_ref",
        basis.binding_registry_ref,
        expected_kind="core.registry_bundle",
        read_session=read_session,
    )
    _require_execution_edge_ref(
        store,
        basis.input_bindings_ref,
        "artifact.bound_state_snapshot_ref",
        basis.bound_state_snapshot_ref,
        expected_kind="foundry.state_snapshot",
        read_session=read_session,
    )
    _require_execution_edge_ref(
        store,
        simulation_result_ref,
        "input.data_snapshot_ref",
        bindings.data_snapshot_ref,
        expected_kind=DataSnapshot.ARTIFACT_KIND,
        read_session=read_session,
    )
    _require_execution_edge_ref(
        store,
        simulation_result_ref,
        "input.bound_state_snapshot_ref",
        bindings.bound_state_snapshot_ref,
        expected_kind="foundry.state_snapshot",
        read_session=read_session,
    )
    for registry_ref, declared_members in (
        (basis.binding_registry_ref, basis.binding_registry_members),
        (basis.compile_registry_ref, basis.compile_registry_members),
        (basis.runtime_registry_ref, basis.runtime_registry_members),
    ):
        if (
            _read_registry_bundle_payload(
                store,
                registry_ref,
                read_session=read_session,
            )
            != declared_members
        ):
            raise ValueError("execution_source_basis_registry_members_disagree")

    if basis.request.feedback_config_ref is not None:
        feedback_config = _read_typed_model(
            FeedbackConfig,
            store,
            basis.request.feedback_config_ref,
            read_session=read_session,
        )
        if feedback_config.mode != ("fixed_point" if feedback_basis else "off"):
            raise ValueError("execution_source_feedback_basis_uncomposed")

    configured = FoundryExecConfig.model_construct(
        _fields_set=set(basis.request_exec_config_fields_set),
        **basis.request.exec_config.model_dump(mode="python"),
    )
    posture = resolve_execution_posture(exec_plan, configured)
    effective_posture = {
        "effective_seed": posture.seed,
        "effective_seed_source": posture.seed_source,
        "effective_mode": posture.mode,
        "effective_max_steps": posture.max_steps,
        "effective_determinism_tier": posture.determinism_tier,
        "effective_nan_guard_enabled": posture.nan_guard_enabled,
        "effective_jit": posture.jit,
        "effective_capture_env": posture.capture_env,
    }
    if any(getattr(basis, key) != value for key, value in effective_posture.items()):
        raise ValueError("execution_source_basis_effective_posture_does_not_recompute")

    if basis.data_snapshot_ref.manifest_profile_sha256 is None:
        raise ValueError("execution_source_data_snapshot_profile_missing")
    if read_session is None:
        data_snapshot = _read_typed_model(
            DataSnapshot,
            store,
            basis.data_snapshot_ref,
            read_session=None,
        )
        data_snapshot_manifest = None
    else:
        data_snapshot_manifest, data_snapshot = read_session.typed_model_with_manifest(
            DataSnapshot,
            basis.data_snapshot_ref,
        )
    if bounded_measured_state:
        from polisyos.core.contracts import MeasurementRootDataSnapshotLineage

        if type(data_snapshot.source_lineage) is not MeasurementRootDataSnapshotLineage:
            raise ExecutionSourceAdmissionRefusal(
                "execution_source_semantic_bounded_replay_not_established"
            )
    semantic_owner_lineage = _verify_execution_data_snapshot_edges(
        store,
        basis.data_snapshot_ref,
        data_snapshot,
        selected_manifest=data_snapshot_manifest,
        read_session=read_session,
    )
    if read_session is not None and semantic_owner_lineage:
        raise ExecutionSourceAdmissionRefusal(
            "execution_source_semantic_bounded_replay_not_established"
        )
    if data_snapshot.data_ref.manifest_profile_sha256 is None:
        raise ValueError("execution_source_data_snapshot_state_profile_missing")

    if basis.registered_sql_admission_ref is not None:
        source_ref = basis.registered_sql_admission_ref
        if source_binding is None:
            raise ValueError("execution_source_registered_sql_binding_missing")
        registration = source_binding.materialization.registration
        expected_source_edges = [
            (basis.data_snapshot_ref, "source.snapshot"),
            (registration.effective_view_contract_ref, "source.view"),
            (registration.use_contract_ref, "source.use"),
            *(
                (ref, "snapshot." + role)
                for ref, role in data_snapshot_owner_input_requirements(data_snapshot)
            ),
            (source_binding.materialization.producer_capture_ref, "source.capture"),
        ]
        source_manifest = _selected_manifest(store, source_ref, read_session=read_session)
        expected_inputs = [
            input_ref_from_artifact_ref(ref, role=role) for ref, role in expected_source_edges
        ]
        if Counter(_execution_input_inventory_key(source_manifest.inputs)) != Counter(
            _execution_input_inventory_key(expected_inputs)
        ):
            raise ValueError("execution_source_registered_sql_edges_disagree")
        for expected_ref, role in expected_source_edges:
            _require_execution_edge_ref(
                store,
                source_ref,
                role,
                expected_ref,
                expected_kind=expected_ref.kind,
                read_session=read_session,
            )

    if basis.parameter_override_bundle_ref is None:
        expected_overrides = None
    else:
        override_payload = _read_typed_model(
            ParameterOverrideBundle,
            store,
            basis.parameter_override_bundle_ref,
            read_session=read_session,
        )
        expected_overrides = {
            str(node_id): dict(values)
            for node_id, values in override_payload.overrides.items()
            if isinstance(values, dict)
        }
    if basis.parameter_overrides != expected_overrides:
        raise ValueError("execution_source_basis_parameter_overrides_disagree")

    metrics_ref = simulation_result.metrics_ref
    if metrics_ref is None:
        raise ValueError("execution_source_result_missing:metrics")
    for role, output_ref in (
        ("metrics", simulation_result.metrics_ref),
        ("state_snapshot", simulation_result.state_snapshot_ref),
    ):
        if output_ref is None:
            raise ValueError(f"execution_source_result_missing:{role}")
        _require_execution_edge_ref(
            store,
            simulation_result_ref,
            role,
            output_ref,
            expected_kind=output_ref.kind,
            read_session=read_session,
        )
    state_delta_ref = _selected_ref_from_edge(
        store,
        simulation_result_ref,
        "state_delta",
        expected_kind=StateDelta.ARTIFACT_KIND,
        read_session=read_session,
    )
    state_delta = _read_typed_model(StateDelta, store, state_delta_ref, read_session=read_session)
    feedback_context = basis.feedback_execution_context
    delta_base_ref = (
        feedback_context.final_injected_state_snapshot_ref
        if feedback_context is not None
        else basis.base_state_snapshot_ref
    )
    if state_delta.base_ref is None or _execution_ref_key(
        state_delta.base_ref
    ) != _execution_ref_key(delta_base_ref):
        raise ValueError("execution_source_state_delta_base_differs_from_basis")
    if not feedback_basis:
        for parent_ref in (metrics_ref, state_delta_ref):
            _require_execution_edge_ref(
                store,
                parent_ref,
                "execution_input_basis",
                basis_ref,
                expected_kind=FoundryExecutionInputBasis.ARTIFACT_KIND,
                read_session=read_session,
            )
    metrics = _read_typed_model(Metrics, store, metrics_ref, read_session=read_session)
    if metrics.values.get("step") != basis.effective_step:
        raise ValueError("execution_source_metrics_step_differs_from_basis")
    if actuation is not None:
        assert basis.actuation_selection_ref is not None
        for parent_ref in (metrics_ref, state_delta_ref):
            _require_execution_edge_ref(
                store,
                parent_ref,
                "actuation_selection",
                basis.actuation_selection_ref,
                expected_kind=basis.actuation_selection_ref.kind,
                read_session=read_session,
            )
        with (
            nullcontext(store) if read_session is None else read_session.semantic_input_view()
        ) as execution_store:
            _reconcile_program_graph_actuation_execution(
                execution_store,
                simulation_result_ref=simulation_result_ref,
                basis=basis,
                graph=graph,
                actuation=actuation,
            )
    model_state_profile = _is_model_state_snapshot_manifest(
        _selected_manifest(store, basis.base_state_snapshot_ref, read_session=read_session)
    )
    if model_state_profile and read_session is not None:
        raise ExecutionSourceAdmissionRefusal(
            "execution_source_model_state_bounded_replay_not_established"
        )
    if (semantic_step is not None or bounded_measured_state) and read_session is not None:
        # The selected base state, delta and poststate share the same transfer
        # budget as input replay. Never reopen them on the unrestricted store.
        with read_session.semantic_input_view() as poststate_store:
            _verify_semantic_horizon_poststate(
                poststate_store, basis, simulation_result, state_delta_ref, limits=limits
            )
    elif semantic_step is not None or model_state_profile or feedback_basis:
        _verify_semantic_horizon_poststate(
            store, basis, simulation_result, state_delta_ref, limits=limits
        )

    expected_inventory = _execution_input_basis_inventory(store, basis, read_session=read_session)
    if _execution_input_inventory_key(basis_manifest.inputs) != _execution_input_inventory_key(
        expected_inventory
    ):
        raise ValueError("execution_source_basis_manifest_does_not_bind_complete_source_graph")
    if bindings.resolved_binding_manifest_ref is None and any(
        edge.role == "basis.edge.trinity_bundle.model_input_port_declaration"
        for edge in expected_inventory
    ):
        raise ValueError("foundry_input_bindings_semantic_manifest_required")
    if feedback_basis:
        feedback_limits = _reconcile_feedback_execution_source(
            store,
            simulation_result_ref=simulation_result_ref,
            simulation_result=simulation_result,
            basis_ref=basis_ref,
            basis=basis,
            limits=limits,
        )
        semantic_input_limitation_codes = tuple(
            sorted({*(semantic_input_limitation_codes or ()), *feedback_limits})
        )
    return ExecutionSourceAdmission(
        mode=(
            "feedback_basis"
            if feedback_basis
            else "single_step_basis"
            if semantic_step is None
            else "semantic_horizon_step"
        ),
        simulation_result_ref=simulation_result_ref,
        simulation_result=simulation_result,
        simulation_manifest=simulation_manifest,
        basis_ref=basis_ref,
        basis=basis,
        basis_manifest=basis_manifest,
        basis_inventory=tuple(expected_inventory),
        semantic_input_limitation_codes=semantic_input_limitation_codes,
        source_read_bytes=(read_session.observed_bytes if read_session is not None else None),
    )


def _feedback_reconciliation_limitations(
    reconciliation: FeedbackExecutionReconciliation,
) -> tuple[str, ...]:
    """Keep identity and tolerance admission separate from empirical authority."""
    if reconciliation.graph_invocation_status != "recomputed":
        raise ValueError("execution_source_feedback_final_graph_not_established")
    if reconciliation.fixed_point_tolerance_status == "recomputed" and (
        reconciliation.fixed_point_tolerance_satisfied is not True
        or reconciliation.solver_convergence_claim_matches is not True
    ):
        raise ValueError("execution_source_feedback_final_tolerance_mismatch")
    return tuple(f"feedback_{code}" for code in reconciliation.limitations)


def _reconcile_feedback_execution_source(
    store: _ProfiledExecutionReader,
    *,
    simulation_result_ref: SimulationResultRef,
    simulation_result: SimulationResult,
    basis_ref: FoundryExecutionInputBasisRef,
    basis: FoundryExecutionInputBasis,
    limits: ModelStateResourceLimits | None = None,
) -> tuple[str, ...]:
    """Reopen the actual final feedback call without recursive source admission."""
    from polisyos.foundry.execute._internal.snapshots import state_snapshot_value_projection

    context = basis.feedback_execution_context
    config_ref = basis.request.feedback_config_ref
    if (
        context is None
        or config_ref is None
        or basis.schema_version != "1.3"
        or basis.execution_mode != "feedback"
        or basis.semantic_horizon_step is not None
        or simulation_result.execution_source_status != "feedback_basis"
        or simulation_result.schema_version != "1.5"
    ):
        raise ValueError("execution_source_feedback_basis_profile_mismatch")
    for parent_ref, role, expected in (
        (simulation_result_ref, "artifact.feedback_result_ref", context.feedback_result_ref),
        (simulation_result_ref, "input.feedback_config_ref", config_ref),
        (
            simulation_result_ref,
            "input.feedback_base_state_snapshot_ref",
            context.final_injected_state_snapshot_ref,
        ),
        (context.feedback_result_ref, "artifact.feedback_trace_ref", context.feedback_trace_ref),
        (context.feedback_result_ref, "metrics", simulation_result.metrics_ref),
        (context.feedback_trace_ref, "input.feedback_base_state", basis.base_state_snapshot_ref),
        (context.feedback_trace_ref, "input.feedback_config_ref", config_ref),
        (
            context.final_injected_state_snapshot_ref,
            "input.bound_state_snapshot_ref",
            basis.base_state_snapshot_ref,
        ),
        (context.final_injected_state_snapshot_ref, "input.feedback_config_ref", config_ref),
    ):
        _require_execution_edge_ref(store, parent_ref, role, expected, expected_kind=expected.kind)
    core_store = resolve_verifiable_core_json_profile_reader(store)
    if core_store is None:
        raise CanonicalProfileRefusalError("canon_profile_raw_manifest_unavailable")
    config = _read_typed_model(FeedbackConfig, store, config_ref, read_session=None)
    result = _read_typed_model(
        FeedbackSolveResult, store, context.feedback_result_ref, read_session=None
    )
    trace = _read_typed_model(FeedbackTrace, store, context.feedback_trace_ref, read_session=None)
    if config.mode != "fixed_point" or not result.converged or result.status != "converged":
        raise ValueError("execution_source_feedback_solve_not_converged")
    bundle_ref, bundle = _load_execution_method_bundle(
        store, simulation_result_ref=simulation_result_ref, basis=basis
    )
    _require_execution_edge_ref(
        store,
        context.feedback_trace_ref,
        "artifact.method_execution_bundle_ref",
        bundle_ref,
        expected_kind=MethodExecutionBundle.ARTIFACT_KIND,
    )
    delta_ref = _selected_ref_from_edge(
        store, simulation_result_ref, "state_delta", expected_kind=StateDelta.ARTIFACT_KIND
    )
    delta = _read_typed_model(StateDelta, store, delta_ref, read_session=None)
    for output_ref in (simulation_result.metrics_ref, delta_ref):
        for role, expected in (
            ("program_graph", basis.program_graph_ref),
            ("exec_plan", basis.exec_plan_ref),
        ):
            _require_execution_edge_ref(
                store, output_ref, role, expected, expected_kind=expected.kind
            )
        override_ref = context.final_parameter_override_bundle_ref
        if override_ref is not None:
            _require_execution_edge_ref(
                store,
                output_ref,
                "parameter_override_bundle",
                override_ref,
                expected_kind=ParameterOverrideBundle.ARTIFACT_KIND,
            )
        elif any(
            edge.role == "parameter_override_bundle"
            for edge in _selected_manifest(store, output_ref).inputs
        ):
            raise ValueError("execution_source_feedback_unrequested_final_override")
    reconciliation = reconcile_feedback_execution(
        simulation_result=simulation_result,
        execution_input_basis=basis,
        execution_input_basis_ref=basis_ref,
        feedback_config=config,
        feedback_config_ref=config_ref,
        feedback_result=result,
        feedback_result_ref=context.feedback_result_ref,
        feedback_trace=trace,
        feedback_trace_ref=context.feedback_trace_ref,
        state_delta=delta,
        state_delta_ref=StateDeltaRef.model_validate(delta_ref.model_dump(mode="python")),
        method_execution_bundle=bundle,
        method_execution_bundle_ref=MethodExecutionBundleRef.model_validate(
            bundle_ref.model_dump(mode="python")
        ),
    )
    final_records = tuple(
        record
        for record in trace.map_evaluations or ()
        if record.phase == "final_materialization"
        and record.evaluation_id == context.final_map_evaluation_id
    )
    # The shared reconciler has already required one completed final record.
    (final_record,) = final_records
    prepared = prepare_feedback_config(config, initial_state=result.initial_state)
    candidate = snapshot_from_vector(
        prepared, np.asarray(final_record.candidate_values, dtype=float)
    )
    logical_state, model_context = _load_execution_base_state(
        core_store,
        snapshot_ref=basis.base_state_snapshot_ref,
        registry_bundle_ref=basis.runtime_registry_ref,
        limits=limits,
    )
    if model_context is not None:
        raise ValueError("foundry_model_state_feedback_basis_not_established")
    expected_initial = _build_initial_feedback_state(logical_state, config)
    if expected_initial.model_dump(exclude={"notes"}) != result.initial_state.model_dump(
        exclude={"notes"}
    ):
        raise ValueError("execution_source_feedback_initial_state_mismatch")
    if simulation_result.state_snapshot_ref is None:
        raise ValueError("execution_source_feedback_final_state_missing")
    actual_poststate = load_state_snapshot(
        core_store,
        snapshot_ref=simulation_result.state_snapshot_ref,
        limits=limits,
    )
    metrics = _read_typed_model(Metrics, store, simulation_result.metrics_ref, read_session=None)
    actual_feedback_state = extract_feedback_state(
        actual_poststate, config=config, metrics=metrics.values
    )
    if actual_feedback_state.model_dump(exclude={"notes"}) != result.final_state.model_dump(
        exclude={"notes"}
    ):
        raise ValueError("execution_source_feedback_final_state_mismatch")
    expected_injected, feedback_overrides = inject_feedback_state(
        logical_state, config=config, snapshot=candidate
    )
    actual_injected = load_state_snapshot(
        core_store, snapshot_ref=context.final_injected_state_snapshot_ref
    )
    if state_snapshot_value_projection(actual_injected) != state_snapshot_value_projection(
        expected_injected
    ):
        raise ValueError("execution_source_feedback_injected_state_mismatch")
    expected_overrides = _merge_parameter_overrides(basis.parameter_overrides, feedback_overrides)
    override_ref = context.final_parameter_override_bundle_ref
    if override_ref is None:
        if expected_overrides:
            raise ValueError("execution_source_feedback_final_override_missing")
    else:
        for parent_ref in (simulation_result_ref, context.final_injected_state_snapshot_ref):
            _require_execution_edge_ref(
                store,
                parent_ref,
                "feedback.parameter_override_bundle",
                override_ref,
                expected_kind=ParameterOverrideBundle.ARTIFACT_KIND,
            )
        actual_overrides = _read_typed_model(
            ParameterOverrideBundle, store, override_ref, read_session=None
        )
        if actual_overrides.overrides != (expected_overrides or {}):
            raise ValueError("execution_source_feedback_final_override_mismatch")
    limitations = _feedback_reconciliation_limitations(reconciliation)
    if any(
        f"semantic_input_limitation:{code}" not in simulation_result.notes for code in limitations
    ):
        raise ValueError("execution_source_feedback_limitations_missing")
    return limitations


def _load_execution_method_bundle(
    store: _ProfiledExecutionReader,
    *,
    simulation_result_ref: SimulationResultRef,
    basis: FoundryExecutionInputBasis,
) -> tuple[ArtifactRef, MethodExecutionBundle]:
    """Join the actual result, bundle, graph and plan without today's method ABI."""
    bundle_ref = _selected_ref_from_edge(
        store,
        simulation_result_ref,
        "method_execution",
        expected_kind=MethodExecutionBundle.ARTIFACT_KIND,
    )
    bundle = _read_typed_model(MethodExecutionBundle, store, bundle_ref, read_session=None)
    for role, expected in (
        ("program_graph", basis.program_graph_ref),
        ("exec_plan", basis.exec_plan_ref),
    ):
        actual = getattr(bundle, role + "_ref")
        if _execution_ref_key(actual) != _execution_ref_key(expected):
            raise ValueError("execution_source_method_input_capture_origin_mismatch")
        _require_execution_edge_ref(
            store,
            bundle_ref,
            role,
            expected,
            expected_kind=expected.kind,
        )
    return bundle_ref, bundle


def _reconcile_program_graph_actuation_execution(
    store: _ProfiledExecutionReader,
    *,
    simulation_result_ref: SimulationResultRef,
    basis: FoundryExecutionInputBasis,
    graph: ProgramGraph,
    actuation: ProgramGraphActuationResolution,
) -> None:
    """Join the complete persisted execute/skip census without a current ABI."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.ir.governance import ScheduleSpec, schedule_range

    bundle_ref, bundle = _load_execution_method_bundle(
        store, simulation_result_ref=simulation_result_ref, basis=basis
    )
    if basis.actuation_selection_ref is None:
        raise ValueError("execution_source_actuation_selection_missing")
    _require_execution_edge_ref(
        store,
        bundle_ref,
        "actuation_selection",
        basis.actuation_selection_ref,
        expected_kind=basis.actuation_selection_ref.kind,
    )
    invocations = {row.invocation_id for row in bundle.occurrences}
    if len(invocations) != 1 or len(bundle.occurrences) != len(actuation.node_execution):
        raise ValueError("execution_source_actuation_occurrence_census_mismatch")
    expected_status = dict(actuation.node_execution)
    # The existing schedule skip remains separate from policy selection.
    for group in actuation.binding_groups:
        if expected_status[group.apply_node_id] == "skip":
            continue
        payload = load_core_json_artifact(
            store,
            ArtifactRef.model_validate(group.effective_params_ref.model_dump(mode="json")),
        )
        start, end = schedule_range(ScheduleSpec.model_validate(payload.get("schedule", {})))
        if basis.effective_step < start or basis.effective_step > end:
            expected_status[group.apply_node_id] = "skip"
    nodes = {node.node_id: node for node in graph.nodes}
    for index, ((node_id, _), row) in enumerate(
        zip(actuation.node_execution, bundle.occurrences, strict=True)
    ):
        wanted = "skipped" if expected_status[node_id] == "skip" else "succeeded"
        if (
            row.plan_index != index
            or row.node_id != node_id
            or row.node_kind != nodes[node_id].node_kind
            or row.status != wanted
            or "execution_ended_before_occurrence" in row.limitations
        ):
            raise ValueError("execution_source_actuation_occurrence_status_mismatch")


def _require_sequential_dataflow_schedule(
    bundle: MethodExecutionBundle, plan: ExecPlan, graph: ProgramGraph
) -> None:
    """Establish every sequential method wave against the selected compiler order."""
    nodes = {node.node_id: node for node in graph.nodes}
    if (
        len(bundle.runtime_schedules) != 1
        or len(nodes) != len(graph.nodes)
        or len(plan.order) != len(nodes)
        or set(plan.order) != set(nodes)
    ):
        raise ValueError("execution_source_method_dataflow_schedule_not_established")
    (schedule,) = bundle.runtime_schedules
    methods = [
        (index, node_id)
        for index, node_id in enumerate(plan.order)
        if nodes[node_id].node_kind == "method"
    ]
    attempted = [row for row in bundle.occurrences if row.node_kind == "method"]
    if (
        schedule.mode != "sequential"
        or schedule.completion != "completed"
        or [(row.plan_index, row.node_id) for row in attempted] != methods
        or any(
            row.status != "succeeded" or row.invocation_id != schedule.invocation_id
            for row in attempted
        )
        or schedule.waves != tuple((row.occurrence_id,) for row in attempted)
    ):
        raise ValueError("execution_source_method_dataflow_schedule_not_established")


def _reconcile_method_output_transfers(
    store: _ProfiledExecutionReader,
    *,
    bundle_ref: ArtifactRef,
    bundle: MethodExecutionBundle,
    basis: FoundryExecutionInputBasis,
    graph: ProgramGraph,
    plan: ExecPlan | None = None,
) -> None:
    """Replay every actual dataflow edge and selected output from stored bytes."""
    from polisyos.foundry.data_plane.method_output_values import (
        MethodOutputValueRefusal,
        read_selected_method_output_value,
        reconcile_method_output_consumption,
    )
    from polisyos.foundry.execute._internal.graph import _stored_method_input_port_sources

    source_maps = {
        node.node_id: _stored_method_input_port_sources(node)
        for node in graph.nodes
        if node.node_kind == "method"
    }
    internal_sources = {
        (node_id, local_name): source
        for node_id, sources in source_maps.items()
        for local_name, source in sources.items()
        if source.source_kind == "method_output"
    }
    rows = tuple(bundle.method_output_consumptions or ())
    typed_returns = [
        slot
        for occurrence in bundle.occurrences
        for slot in occurrence.returned_slots
        if slot.retention_status == "selected_dataflow_output"
    ]
    if not internal_sources:
        if rows or typed_returns or bundle.schema_version == "1.3":
            raise ValueError("execution_source_method_dataflow_not_declared")
        return
    if bundle.schema_version == "1.4":
        if plan is None:
            plan = _read_typed_model(ExecPlan, store, basis.exec_plan_ref, read_session=None)
        _require_sequential_dataflow_schedule(bundle, plan, graph)
    elif bundle.schema_version != "1.3":
        raise ValueError("execution_source_method_dataflow_bundle_profile_required")
    nodes = {node.node_id: node for node in graph.nodes}
    participants = {node_id for node_id, _name in internal_sources} | {
        source.producer_node_id for source in internal_sources.values()
    }
    invocations = {occurrence.invocation_id for occurrence in bundle.occurrences}
    expected_consumptions: set[tuple[str, str]] = set()
    selected_outputs = {}
    limits = CoreJsonReadLimits(
        max_bytes=1024 * 1024,
        max_depth=24,
        max_elements=32768,
        max_manifest_bytes=64 * 1024,
    )
    for invocation_id in invocations:
        for node_id in participants:
            matches = [
                occurrence
                for occurrence in bundle.occurrences
                if occurrence.invocation_id == invocation_id and occurrence.node_id == node_id
            ]
            if len(matches) != 1:
                raise ValueError("execution_source_method_dataflow_occurrence_not_exact")
            occurrence = matches[0]
            dispatch = occurrence.dispatch
            node = nodes.get(node_id)
            if (
                node is None
                or occurrence.status != "succeeded"
                or occurrence.node_kind != "method"
                or occurrence.method_fqn != node.method_fqn
                or occurrence.method_version != node.method_version
                or dispatch is None
                or dispatch.outcome != "succeeded"
                or dispatch.step != basis.effective_step
                or dispatch.graph_input_ids != tuple(node.inputs)
                or dispatch.graph_input_inventory_observed_count != len(node.inputs)
                or set(dispatch.signature_input_slot_ids) != set(source_maps[node_id])
                or dispatch.signature_input_inventory_observed_count != len(source_maps[node_id])
            ):
                raise ValueError("execution_source_method_dataflow_dispatch_not_established")
            for local_name, source in source_maps[node_id].items():
                if source.source_kind == "method_output":
                    expected_consumptions.add((occurrence.occurrence_id, local_name))
            returned = {
                slot.slot_id: slot
                for slot in occurrence.returned_slots
                if slot.retention_status == "selected_dataflow_output"
            }
            captured = {
                slot.slot_id: slot for slot in occurrence.output_slots if slot.status == "captured"
            }
            if (
                set(returned) != set(dispatch.signature_output_slot_ids)
                or set(captured) != set(returned)
                or occurrence.returned_slot_inventory_status != "captured"
            ):
                raise ValueError("execution_source_method_dataflow_outputs_incomplete")
            for slot_id, output in captured.items():
                if output.output_ref is None:
                    raise ValueError("execution_source_method_dataflow_output_ref_missing")
                _require_execution_edge_ref(
                    store,
                    bundle_ref,
                    f"method_output:{occurrence.occurrence_id}:{slot_id}",
                    output.output_ref,
                    expected_kind=output.output_ref.kind,
                )
                try:
                    selected = read_selected_method_output_value(
                        store, output.output_ref, limits=limits
                    )
                except MethodOutputValueRefusal as exc:
                    raise ValueError(str(exc)) from exc
                payload = selected.payload
                returned_slot = returned[slot_id]
                if (
                    payload.occurrence_id != occurrence.occurrence_id
                    or payload.invocation_id != occurrence.invocation_id
                    or payload.node_id != node_id
                    or payload.method_fqn != occurrence.method_fqn
                    or payload.method_version != occurrence.method_version
                    or payload.method_abi_digest != occurrence.method_abi_digest
                    or payload.method_abi_digest_algorithm != occurrence.method_abi_digest_algorithm
                    or payload.output_slot_id != slot_id
                    or returned_slot.codec_status != "typed_scalar_supported"
                    or returned_slot.runtime_dtype != payload.value_identity.dtype
                    or returned_slot.runtime_shape != payload.value_identity.shape
                ):
                    raise ValueError("execution_source_method_dataflow_output_identity_mismatch")
                for role, parent_ref in (
                    ("program_graph", basis.program_graph_ref),
                    ("exec_plan", basis.exec_plan_ref),
                    ("method_metric_binding_set", bundle.method_metric_binding_set_ref),
                ):
                    _require_execution_edge_ref(
                        store,
                        output.output_ref,
                        role,
                        parent_ref,
                        expected_kind=parent_ref.kind,
                    )
                selected_outputs[_execution_ref_key(output.output_ref)] = selected
    actual_consumptions = {
        (row.consumer_occurrence_id, row.consumer_input_slot_id): row for row in rows
    }
    if len(actual_consumptions) != len(rows) or set(actual_consumptions) != expected_consumptions:
        raise ValueError("execution_source_method_dataflow_consumption_inventory_mismatch")
    for row in rows:
        selected = selected_outputs.get(_execution_ref_key(row.producer_output_ref))
        if selected is None:
            raise ValueError("execution_source_method_dataflow_selected_output_missing")
        try:
            reconcile_method_output_consumption(
                program_graph_ref=basis.program_graph_ref,
                graph=graph,
                bundle=bundle,
                consumption=row,
                selected_output=selected,
            )
        except MethodOutputValueRefusal as exc:
            raise ValueError(str(exc)) from exc


def _reconcile_selected_method_dispatch_inputs(
    store: _ProfiledExecutionReader,
    *,
    simulation_result_ref: SimulationResultRef,
    basis: FoundryExecutionInputBasis,
    graph: ProgramGraph,
    records: tuple[FoundrySelectedMethodInput, ...],
) -> tuple[MethodExecutionOccurrence, ...]:
    """Join stored method arguments to selected inputs without live method lookup."""
    from polisyos.foundry.execute._internal.graph import _stored_method_input_port_sources

    bundle_ref, bundle = _load_execution_method_bundle(
        store, simulation_result_ref=simulation_result_ref, basis=basis
    )
    _reconcile_method_output_transfers(
        store, bundle_ref=bundle_ref, bundle=bundle, basis=basis, graph=graph
    )
    nodes = {node.node_id: node for node in graph.nodes}
    feedback = basis.feedback_execution_context
    for record in records:
        obligation = load_model_input_obligation(store, record.model_input_obligation_ref)
        if any(
            _execution_ref_key(actual) != _execution_ref_key(expected)
            for actual, expected in (
                (obligation.program_graph_ref, basis.program_graph_ref),
                (obligation.exec_plan_ref, basis.exec_plan_ref),
                (obligation.registry_bundle_ref, basis.runtime_registry_ref),
            )
        ):
            raise ValueError("execution_source_method_input_dependency_origin_mismatch")
        dependencies = [item for item in obligation.dependencies if item.kind == "method_read"]
        if not dependencies or obligation.port.slot_id != record.slot_id:
            raise ValueError("execution_source_method_input_dependency_mismatch")
        for dependency in dependencies:
            required_steps = dependency.required_steps or (dependency.first_required_step,)
            if basis.effective_step not in required_steps:
                raise ValueError("execution_source_method_input_dependency_step_mismatch")
            node = nodes.get(dependency.node_id)
            if node is None or node.node_kind != "method" or record.slot_id not in node.inputs:
                raise ValueError("execution_source_method_input_dependency_mismatch")
            matches = [
                item
                for item in bundle.occurrences
                if item.node_id == node.node_id
                and item.node_kind == "method"
                and item.status == "succeeded"
                and item.method_fqn == node.method_fqn
                and item.method_version == node.method_version
                and item.method_abi_digest == dependency.method_abi_digest
                and item.dispatch is not None
                and item.dispatch.step == basis.effective_step
                and (feedback is None or item.invocation_id == feedback.final_graph_invocation_id)
            ]
            if len(matches) != 1:
                raise ValueError("execution_source_method_input_dispatch_not_established")
            dispatch = matches[0].dispatch
            if dispatch is None:
                raise ValueError("execution_source_method_input_dispatch_not_established")
            input_sources = _stored_method_input_port_sources(node)
            if (
                dispatch.graph_input_ids != tuple(node.inputs)
                or dispatch.graph_input_inventory_observed_count != len(node.inputs)
                or set(dispatch.signature_input_slot_ids) != set(input_sources)
                or dispatch.signature_input_inventory_observed_count != len(input_sources)
            ):
                raise ValueError("execution_source_method_input_abi_join_not_exact")
            local_aliases = {
                local
                for local, source in input_sources.items()
                if source.source_kind == "registry_slot" and source.slot_id == record.slot_id
            }
            if not local_aliases:
                raise ValueError("execution_source_method_input_dependency_mismatch")
            value_sha256, value_shape, value_dtype = selected_method_input_tensor_identity(record)
            for local_name in local_aliases:
                captured = [
                    item for item in dispatch.input_slot_values if item.slot_id == local_name
                ]
                if len(captured) != 1 or (
                    captured[0].status != "captured"
                    or captured[0].value_sha256 != value_sha256
                    or captured[0].runtime_shape != value_shape
                    or captured[0].runtime_dtype != np.dtype(value_dtype).str
                ):
                    raise ValueError("execution_source_method_input_argument_identity_mismatch")
    return tuple(bundle.occurrences)


def load_stored_selected_method_input_occurrences(
    store: _ProfiledExecutionReader,
    *,
    historical_execution_ref: ArtifactRef,
    input_bindings_ref: ArtifactRef,
    limits: ModelStateResourceLimits | None = None,
) -> tuple[MethodExecutionOccurrence, ...]:
    """Open a selected execution's stored call facts without live ABI lookup.

    This is the immutable input for historical semantic replay, not a new
    execution admission or a reconstruction of the old full method signature.
    Source semantics and physical selected values remain the binding owner's
    separate replay; no call to ``admit_execution_source`` is made here.

    Args:
        store: Profiled reader for the selected execution artifacts.
        historical_execution_ref: Exact persisted execution to inspect.
        input_bindings_ref: The input bindings selected by the consumer.
        limits: Optional resource profile for feedback state replay.
    """
    result_ref = SimulationResultRef.model_validate(
        historical_execution_ref.model_dump(mode="python")
    )
    result = _read_typed_model(SimulationResult, store, result_ref, read_session=None)
    basis_ref = result.execution_input_basis_ref
    if basis_ref is None:
        raise ValueError("execution_source_method_input_basis_not_established")
    _require_execution_edge_ref(
        store,
        result_ref,
        "execution_input_basis",
        basis_ref,
        expected_kind=FoundryExecutionInputBasis.ARTIFACT_KIND,
    )
    basis = _read_typed_model(FoundryExecutionInputBasis, store, basis_ref, read_session=None)
    if basis.feedback_execution_context is not None:
        _reconcile_feedback_execution_source(
            store,
            simulation_result_ref=result_ref,
            simulation_result=result,
            basis_ref=basis_ref,
            basis=basis,
            limits=limits,
        )
    if (
        _execution_ref_key(basis.input_bindings_ref) != _execution_ref_key(input_bindings_ref)
        or _execution_ref_key(basis.request.input_bindings_ref)
        != _execution_ref_key(input_bindings_ref)
        or _execution_ref_key(result.exec_plan_ref) != _execution_ref_key(basis.exec_plan_ref)
    ):
        raise ValueError("execution_source_method_input_basis_origin_mismatch")
    for parent, role, expected in (
        (result_ref, "input.input_bindings_ref", input_bindings_ref),
        (result_ref, "exec_plan", basis.exec_plan_ref),
        (basis_ref, "basis.source.input_bindings", input_bindings_ref),
        (basis_ref, "basis.source.program_graph", basis.program_graph_ref),
        (basis_ref, "basis.source.exec_plan", basis.exec_plan_ref),
        (basis.exec_plan_ref, "program_graph", basis.program_graph_ref),
    ):
        _require_execution_edge_ref(store, parent, role, expected, expected_kind=expected.kind)
    plan = _read_typed_model(ExecPlan, store, basis.exec_plan_ref, read_session=None)
    if _execution_ref_key(plan.program_ref) != _execution_ref_key(basis.program_graph_ref):
        raise ValueError("execution_source_method_input_capture_origin_mismatch")
    graph = _read_typed_model(ProgramGraph, store, basis.program_graph_ref, read_session=None)
    if _execution_ref_key(graph.ir_ref) != _execution_ref_key(basis.trinity_bundle_ref):
        raise ValueError("execution_source_basis_trinity_differs_from_program_graph")
    for parent, role, expected, expected_kind in (
        (basis.program_graph_ref, "ir", basis.trinity_bundle_ref, basis.trinity_bundle_ref.kind),
        (
            basis.program_graph_ref,
            "registry_bundle",
            basis.compile_registry_ref,
            "core.registry_bundle",
        ),
        (
            basis.trinity_bundle_ref,
            "policy_candidate",
            basis.candidate_ref,
            "scientist.policy_design.candidate",
        ),
    ):
        _require_execution_edge_ref(store, parent, role, expected, expected_kind=expected_kind)
    core_store = resolve_verifiable_core_json_profile_reader(store)
    if core_store is None:
        raise CanonicalProfileRefusalError("canon_profile_raw_manifest_unavailable")
    bindings = load_input_bindings(core_store, input_bindings_ref)
    if bindings.schema_version == "1.4" and bindings.selected_method_inputs is not None:
        records = bindings.selected_method_inputs
    elif bindings.schema_version == "1.5":
        from polisyos.foundry.data_plane.bindings import (
            _load_selected_method_step_input_binding,
        )

        _, _, _, step_records = _load_selected_method_step_input_binding(
            core_store, input_bindings_ref
        )
        step = basis.semantic_horizon_step
        if step is None or step.effective_step != basis.effective_step:
            raise ValueError("execution_source_method_input_horizon_not_established")
        records = tuple(
            row.input for row in step_records if row.step_scope.step == basis.effective_step
        )
        if not records:
            raise ValueError("execution_source_method_input_dispatch_not_established")
    else:
        raise ValueError("execution_source_method_input_profile_required")
    return _reconcile_selected_method_dispatch_inputs(
        store,
        simulation_result_ref=result_ref,
        basis=basis,
        graph=graph,
        records=records,
    )


def admit_execution_source(
    store: ArtifactStore,
    simulation_result_ref: SimulationResultRef,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> ExecutionSourceAdmission:
    """Recompute the selected execution-source mode and its complete CAS basis.

    Refusal text is the existing owner reason string; the subtype only adds a
    typed facade boundary. Only a single-step basis carries an inventory.

    Args:
        store: Artifact reader for the persisted execution source.
        simulation_result_ref: Exact result to admit.
        limits: Optional resource profile for selected state snapshot reads.
    """
    try:
        return _admit_execution_source(store, simulation_result_ref, limits=limits)
    except ExecutionSourceAdmissionRefusal:
        raise
    except ValueError as exc:
        # Only plain owner reason strings become admission refusals. Preserve
        # typed storage and payload-validation errors as their original classes.
        if type(exc) is not ValueError:
            raise
        raise ExecutionSourceAdmissionRefusal(str(exc)) from exc


def _is_model_state_snapshot_manifest(manifest: ArtifactManifest) -> bool:
    schema = manifest.artifact_schema
    model_state_manifest_versions = {
        StateSnapshot.SCHEMA_MANIFEST_VERSION_BY_PAYLOAD_VERSION[version]
        for version in (
            StateSnapshot.MODEL_SCALAR_STATE_SCHEMA_VERSION,
            StateSnapshot.MODEL_STATE_SCHEMA_VERSION,
        )
    }
    return (
        schema.name == "polisyos.core.StateSnapshot"
        and schema.version in model_state_manifest_versions
    )


def _model_state_snapshot_payload_version(
    model_state_context: ModelStatePatchContext | None,
) -> str:
    """Select the payload version from the bound model-state layout family."""
    if model_state_context is None:
        return "2.2"
    if model_state_context.bound_state.agent_boolean_layout is not None:
        return StateSnapshot.MODEL_STATE_SCHEMA_VERSION
    return StateSnapshot.MODEL_SCALAR_STATE_SCHEMA_VERSION


def _load_execution_base_state(
    store: CoreJSONArtifactProfileReader,
    *,
    snapshot_ref: StateSnapshotRef,
    registry_bundle_ref: ArtifactRef,
    limits: ModelStateResourceLimits | None = None,
) -> tuple[GlobalState, ModelStatePatchContext | None]:
    """Open the actual selected base with its format's canonical state owner."""
    if _is_model_state_snapshot_manifest(store.get_manifest(snapshot_ref)):
        context = ModelStatePatchContext(
            store=store,
            base_ref=snapshot_ref,
            registry_bundle_ref=registry_bundle_ref,
            limits=limits,
        )
        return context.bound_state.state, context
    if limits is None:
        return load_state_snapshot(store, snapshot_ref=snapshot_ref), None
    return load_state_snapshot(store, snapshot_ref=snapshot_ref, limits=limits), None


def _verify_semantic_horizon_poststate(
    store: ArtifactStore | BoundedSemanticInputReader,
    basis: FoundryExecutionInputBasis,
    result: SimulationResult,
    delta_ref: ArtifactRef,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> None:
    from polisyos.foundry.execute._internal.snapshots import _flatten_state

    core_store = resolve_verifiable_core_json_profile_reader(store)
    poststate_ref = result.state_snapshot_ref
    if core_store is None or poststate_ref is None:
        raise ValueError("semantic_horizon_poststate_unavailable")
    feedback = basis.feedback_execution_context
    base_state_ref = (
        feedback.final_injected_state_snapshot_ref
        if feedback is not None
        else basis.base_state_snapshot_ref
    )
    _require_execution_edge_ref(
        store, poststate_ref, "state_delta", delta_ref, expected_kind=StateDelta.ARTIFACT_KIND
    )
    _require_execution_edge_ref(
        store,
        poststate_ref,
        "base_state",
        base_state_ref,
        expected_kind="foundry.state_snapshot",
    )
    base, model_state_context = _load_execution_base_state(
        core_store,
        snapshot_ref=base_state_ref,
        registry_bundle_ref=basis.runtime_registry_ref,
        limits=limits,
    )
    bounded_poststate: BoundModelState | GlobalState | None = None
    if limits is not None:
        if model_state_context is None:
            bounded_poststate = load_state_snapshot(
                core_store,
                snapshot_ref=poststate_ref,
                limits=limits,
            )
        else:
            from polisyos.foundry.execute._internal.snapshots import (
                load_bound_model_state_snapshot,
            )

            bounded_poststate = load_bound_model_state_snapshot(
                core_store,
                snapshot_ref=poststate_ref,
                limits=model_state_context.limits,
            )
    poststate = _load_model(core_store, poststate_ref, StateSnapshot)
    registry = (
        model_state_context.registry
        if model_state_context is not None
        else load_registry_bundle_content(core_store, basis.runtime_registry_ref)
    )
    replayed = apply_state_delta(
        core_store,
        base_state=base,
        state_delta_ref=delta_ref,
        slot_registry=registry.slot_registry,
        merge_registry=registry.merge_registry,
        model_state_context=model_state_context,
    )
    encoded = BytesIO()
    np.savez(encoded, **dict(_flatten_state(replayed)))
    checksum = sha256(encoded.getvalue()).hexdigest()
    if (
        poststate.schema_version != _model_state_snapshot_payload_version(model_state_context)
        or poststate.step != basis.effective_step
        or poststate.checksum_sha256 != checksum
        or poststate.state_ref.artifact_id.hex != checksum
    ):
        raise ValueError("semantic_horizon_poststate_replay_mismatch")
    if model_state_context is None:
        if bounded_poststate is None:
            load_state_snapshot(core_store, snapshot_ref=poststate_ref)
    else:
        if bounded_poststate is None:
            from polisyos.foundry.execute._internal.snapshots import (
                load_bound_model_state_snapshot,
            )

            bounded_poststate = load_bound_model_state_snapshot(
                core_store,
                snapshot_ref=poststate_ref,
                limits=model_state_context.limits,
            )
        actual = cast("BoundModelState", bounded_poststate)
        if (
            actual.layout != model_state_context.bound_state.layout
            or actual.layout_ref != model_state_context.bound_state.layout_ref
            or actual.agent_boolean_layout != model_state_context.bound_state.agent_boolean_layout
            or actual.agent_boolean_layout_ref
            != model_state_context.bound_state.agent_boolean_layout_ref
        ):
            raise ValueError("model_scalar_state_poststate_layout_mismatch")


def _require_semantic_predecessor(
    previous: ExecutionSourceAdmission,
    request: ExecuteRequest,
    step: SemanticHorizonStepContext,
) -> StateSnapshotRef:
    basis = previous.basis
    if (
        previous.mode != "semantic_horizon_step"
        or basis is None
        or basis.semantic_horizon_step is None
        or previous.simulation_result.state_snapshot_ref is None
        or step.previous_result_ref != previous.simulation_result_ref
    ):
        raise ValueError("semantic_horizon_predecessor_not_admitted")
    previous_step = basis.semantic_horizon_step
    if (
        previous_step.obligation_set_ref != step.obligation_set_ref
        or previous_step.steps != step.steps
        or previous_step.step_index + 1 != step.step_index
        or previous_step.replication_seed != step.replication_seed
        or basis.request.model_dump(exclude={"exec_config"})
        != request.model_dump(exclude={"exec_config"})
        or basis.request.exec_config.model_dump(exclude={"seed"})
        != request.exec_config.model_dump(exclude={"seed"})
    ):
        raise ValueError("semantic_horizon_predecessor_scope_mismatch")
    return previous.simulation_result.state_snapshot_ref


def admit_semantic_horizon_step_chain(
    store: ArtifactStore,
    result_refs: tuple[SimulationResultRef, ...],
    *,
    limits: ModelStateResourceLimits | None = None,
) -> tuple[ExecutionSourceAdmission, ...]:
    """Reopen selected physical steps and verify their complete predecessor chain.

    Args:
        store: Artifact reader for the selected physical steps.
        result_refs: Exact ordered results in the chain.
        limits: Optional resource profile for selected state snapshot reopens.
    """
    if not result_refs or len(result_refs) > 64:
        raise ValueError("semantic_horizon_result_schedule_mismatch")
    admissions: list[ExecutionSourceAdmission] = []
    for index, ref in enumerate(result_refs):
        admission = _admit_execution_source(
            store, ref, allow_semantic_horizon_step=True, limits=limits
        )
        basis = admission.basis
        step = None if basis is None else basis.semantic_horizon_step
        if (
            basis is None
            or step is None
            or step.step_index != index
            or len(step.steps) != len(result_refs)
        ):
            raise ValueError("semantic_horizon_result_schedule_mismatch")
        if admissions:
            expected_base = _require_semantic_predecessor(admissions[-1], basis.request, step)
            if basis.base_state_snapshot_ref != expected_base:
                raise ValueError("semantic_horizon_predecessor_poststate_mismatch")
        admissions.append(admission)
    return tuple(admissions)


def _admit_semantic_horizon_prefix(
    store: ArtifactStore,
    step: SemanticHorizonStepContext,
    *,
    limits: ModelStateResourceLimits | None = None,
) -> ExecutionSourceAdmission:
    """Admit the exact bounded predecessor prefix before another physical step."""
    ref = step.previous_result_ref
    head = None
    successor = None
    for index in range(step.step_index - 1, -1, -1):
        if ref is None:
            raise ValueError("semantic_horizon_predecessor_not_admitted")
        admitted = _admit_execution_source(
            store, ref, allow_semantic_horizon_step=True, limits=limits
        )
        basis = admitted.basis
        selected_step = None if basis is None else basis.semantic_horizon_step
        if basis is None or selected_step is None or selected_step.step_index != index:
            raise ValueError("semantic_horizon_predecessor_scope_mismatch")
        if successor is not None:
            successor_basis, successor_step = successor
            expected_base = _require_semantic_predecessor(
                admitted, successor_basis.request, successor_step
            )
            if successor_basis.base_state_snapshot_ref != expected_base:
                raise ValueError("semantic_horizon_predecessor_poststate_mismatch")
        if head is None:
            head = admitted
        successor = basis, selected_step
        ref = selected_step.previous_result_ref
    if head is None or ref is not None:
        raise ValueError("semantic_horizon_predecessor_not_admitted")
    return head


def admit_execution_source_bounded(
    store: ArtifactStore,
    simulation_result_ref: SimulationResultRef,
    *,
    reader: BoundedExecutionSourceReader,
    allow_complete_single_step_horizon: bool = False,
) -> ExecutionSourceAdmission:
    """Recompute source admission through one required aggregate-bounded reader.

    Unlike the compatibility entry point, this method requires a fully selected
    SimulationResult profile and routes every manifest, edge, and typed payload
    read through the supplied Core reader. The same source-basis predicate and
    refusal reasons are used by both entry points; this method has no
    profileless or unbounded fallback.

    Args:
        store: The configured artifact store. It is not used as a fallback
            reader; the supplied reader owns all source bytes and budget checks.
        simulation_result_ref: The exact selected-profile SimulationResult.
        reader: A server-owned reader that charges every actual read against a
            shared aggregate byte budget.
        allow_complete_single_step_horizon: Opt into a complete one-step
            selected-input schedule with bounded dispatch and poststate replay.
            The returned mode remains ``semantic_horizon_step``.

    Returns:
        The recomputed source admission, including aggregate observed read bytes.

    Raises:
        ExecutionSourceAdmissionRefusal: If the selected result does not pass
            the existing source admission predicate.
        ExecutionSourceBoundedReadRefusal: If aggregate reader budget is spent.
    """
    if simulation_result_ref.manifest_profile_sha256 is None:
        raise ExecutionSourceAdmissionRefusal("execution_source_selected_profile_missing")
    read_session = _BoundedExecutionSourceReadSession(reader=reader)
    try:
        return _admit_execution_source(
            store,
            simulation_result_ref,
            read_session=read_session,
            allow_semantic_horizon_step=allow_complete_single_step_horizon is True,
        )
    except ExecutionSourceAdmissionRefusal:
        raise
    except ValueError as exc:
        if type(exc) is not ValueError:
            raise
        raise ExecutionSourceAdmissionRefusal(str(exc)) from exc


def _build_execution_input_basis(
    store: CoreJSONArtifactStore,
    *,
    request: ExecuteRequest,
    resolved_state: _ResolvedStateSource,
    exec_plan: ExecPlan,
    posture: ResolvedExecutionPosture,
    current_step: int,
    parameter_overrides: dict[str, dict[str, object]] | None,
    semantic_horizon_step: SemanticHorizonStepContext | None = None,
    feedback_execution_context: FeedbackExecutionContext | None = None,
) -> FoundryExecutionInputBasisRef:
    """Persist a selected source basis from the same objects used by the executor."""
    bindings = resolved_state.bindings
    graph_ref = exec_plan.program_ref
    graph = _load_model(store, graph_ref, ProgramGraph)
    trinity_ref = graph.ir_ref
    trinity = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), trinity_ref)
    candidate_ref = _selected_ref_from_edge(
        store,
        trinity_ref,
        "policy_candidate",
        expected_kind="scientist.policy_design.candidate",
    )
    candidate_data_snapshot_ref = _selected_ref_from_edge(
        store,
        candidate_ref,
        "world_model_data_snapshot",
        expected_kind="fabric.data_snapshot",
    )
    candidate_registry_bundle_ref = _selected_ref_from_edge(
        store,
        candidate_ref,
        "world_model_registry",
        expected_kind="core.registry_bundle",
    )
    compile_registry_ref = _selected_ref_from_edge(
        store, graph_ref, "registry_bundle", expected_kind="core.registry_bundle"
    )
    if not isinstance(trinity, TrinityBundle):
        raise TypeError("execution_source_trinity_contract_invalid")
    if str(trinity.model_spec.registry_bundle_ref) != str(
        candidate_registry_bundle_ref.artifact_id
    ):
        raise ValueError("execution_source_candidate_registry_edge_disagrees_with_trinity")
    binding_registry_ref = bindings.registry_bundle_ref
    runtime_registry_ref = request.registry_bundle_ref
    if runtime_registry_ref is None:
        raise ValueError("registry_bundle_ref is required for selected execution basis")
    registry_payloads = {
        role: load_registry_bundle_payload(store, ref)
        for role, ref in (
            ("binding", binding_registry_ref),
            ("compile", compile_registry_ref),
            ("runtime", runtime_registry_ref),
        )
    }
    basis = FoundryExecutionInputBasis(
        schema_version=(
            "1.3"
            if feedback_execution_context is not None
            else "1.4"
            if request.actuation_selection_ref is not None
            else "1.2"
            if semantic_horizon_step is not None
            else "1.1"
            if bindings.registered_sql_admission_ref is not None
            else "1.0"
        ),
        execution_mode="feedback" if feedback_execution_context is not None else "single_step",
        registered_sql_admission_ref=bindings.registered_sql_admission_ref,
        actuation_selection_ref=request.actuation_selection_ref,
        request=request,
        request_fields_set=tuple(sorted(request.model_fields_set)),
        request_exec_config_fields_set=tuple(sorted(request.exec_config.model_fields_set)),
        exec_plan_ref=request.exec_plan_ref,
        program_graph_ref=graph_ref,
        trinity_bundle_ref=trinity_ref,
        candidate_ref=candidate_ref,
        candidate_data_snapshot_ref=candidate_data_snapshot_ref,
        candidate_registry_bundle_ref=candidate_registry_bundle_ref,
        input_bindings_ref=request.input_bindings_ref,
        data_snapshot_ref=bindings.data_snapshot_ref,
        bound_state_snapshot_ref=bindings.bound_state_snapshot_ref,
        binding_registry_ref=binding_registry_ref,
        compile_registry_ref=compile_registry_ref,
        runtime_registry_ref=runtime_registry_ref,
        binding_registry_members=registry_payloads["binding"],
        compile_registry_members=registry_payloads["compile"],
        runtime_registry_members=registry_payloads["runtime"],
        base_state_snapshot_ref=resolved_state.state_snapshot_ref,
        parameter_override_bundle_ref=request.parameter_override_bundle_ref,
        observed_range_bundle_ref=request.observed_range_bundle_ref,
        parameter_overrides=parameter_overrides,
        effective_step=current_step,
        effective_seed=posture.seed,
        effective_seed_source=posture.seed_source,
        effective_mode=posture.mode,
        effective_max_steps=posture.max_steps,
        effective_determinism_tier=posture.determinism_tier,
        effective_nan_guard_enabled=posture.nan_guard_enabled,
        effective_jit=posture.jit,
        effective_capture_env=posture.capture_env,
        semantic_horizon_step=semantic_horizon_step,
        feedback_execution_context=feedback_execution_context,
    )
    # The same owner now enumerates writer and fresh-reader sources. Preserve
    # the writer's historical exact order and multiplicity in the manifest.
    inventory = _execution_source_inventory(store, execution_input_basis_sources(basis))
    payload_ref = store.put_json(
        basis,
        PutOptions(
            kind=FoundryExecutionInputBasis.ARTIFACT_KIND,
            media_type=FoundryExecutionInputBasis.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=FoundryExecutionInputBasis.ARTIFACT_SCHEMA_NAME,
                version=basis.schema_version,
            ),
            inputs=inventory,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return FoundryExecutionInputBasisRef.model_validate(payload_ref.model_dump(mode="python"))


def read_method_artifact_output_bounded(
    store: object,
    ref: ArtifactRef,
    *,
    max_bytes: int | None = None,
) -> CoreJsonArtifactBoundedRead:
    """Consume the actual `.3` method sidecar contract without enabling writing.

    Kind, schema, complete profile, input-role inventory and primitive DTO domain
    are checked through the defining owner's bounded policy. This is not proof
    of producer authenticity or a new policy authority role.
    """
    from polisyos.foundry.execute._internal.graph import _method_artifact_output_writer_policy

    policy = _method_artifact_output_writer_policy()
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
        raise CanonicalProfileRefusalError("method_artifact_output_read_limit_invalid")
    limit = None if max_bytes is None else min(max_bytes, policy.read_limits.max_bytes)
    return read_core_json_writer_artifact_bounded(store, ref, policy=policy, max_bytes=limit)


def execute(
    store: ArtifactStore,
    request: ExecuteRequest,
    *,
    artifact_output_codec: Literal["legacy", "bounded_v3"] = "legacy",
    derived_tenant_context: ArtifactTenantContextInfo | None = None,
    observer: ProgramGraphExecutionObserver | None = None,
    limits: ModelStateResourceLimits | None = None,
) -> ExecuteResult:
    """Execute a compiled Foundry plan from a bound state snapshot.

    `request.input_bindings_ref` is treated as the canonical boundary object
    between Fabric data ingestion and Foundry runtime state. Execution reads
    the bound `StateSnapshotRef`, applies the `ExecPlan`, persists metrics,
    state-delta, optional constraint/environment artifacts, and finally writes
    a `SimulationResult` whose `state_snapshot_ref` points to the updated
    post-step snapshot.

    Deterministic replay is expected when the same `exec_plan_ref`,
    `input_bindings_ref`, `registry_bundle_ref`, parameter overrides, and
    `exec_config.seed` are reused against identical CAS content. Runtime
    unsupported-mechanism errors are returned as `ExecuteResult(ok=False, ...)`
    envelopes; malformed requests and missing registry references raise.

    Args:
        store: CAS containing the `ExecPlan`, registry bundle, input bindings,
            and parameter override artifacts, and receiving runtime outputs.
        request: Execution contract referencing the compiled plan, bound
            input snapshot, registry bundle, and runtime configuration.
        derived_tenant_context: Validated run-owner scope for the produced
            simulation result, when an owning run supplies one.
        artifact_output_codec: Source-owned method-sidecar request. ``legacy``
            preserves default CAN.2 behavior. ``bounded_v3`` requests only the
            local primitive MethodArtifactOutputPayload cohort; unsupported
            stores/projections are recorded as unavailable sidecars. It does
            not activate other writers or establish installed/G acceptance.
        observer: Optional diagnostic observer of actual graph calls. It cannot
            replace numerical calls or confer execution/publication authority.
        limits: Optional caller-selected bounded model-state profile. The
            default preserves existing admission bounds; a larger profile only
            changes resource ceilings and does not establish policy authority.

    Returns:
        `ExecuteResult` with `simulation_result_ref` and derived artifact refs
        on success, or `ok=False` plus notes such as
        `missing_runtime_mechanism_support:*` or
        `hard_constraint_violation` when execution is rejected.

    Raises:
        ValueError: If `registry_bundle_ref` is missing or the request points
            to unreadable or invalid artifacts.

    Example:
        ```python
        from polisyos.core.contracts.foundry import ExecuteRequest
        from polisyos.foundry import execute

        result = execute(
            store,
            ExecuteRequest(
                exec_plan_ref=compile_result.exec_plan_ref,
                input_bindings_ref=input_bindings_ref,
                registry_bundle_ref=registry_bundle_ref,
            ),
        )
        if result.ok:
            simulation_ref = result.simulation_result_ref
        ```
    """
    return _execute(
        store,
        request,
        artifact_output_codec=artifact_output_codec,
        derived_tenant_context=derived_tenant_context,
        program_graph_observer=observer,
        limits=limits,
    )


def execute_semantic_horizon_step(
    store: ArtifactStore,
    request: ExecuteRequest,
    *,
    expected_invocation: ProgramGraphInputInvocation,
    step: SemanticHorizonStepContext,
    observer: ProgramGraphExecutionObserver | None = None,
    derived_tenant_context: ArtifactTenantContextInfo | None = None,
    limits: ModelStateResourceLimits | None = None,
) -> ExecuteResult:
    """Execute one selected step from the opening binding or exact prior result.

    Args:
        limits: Optional caller-selected bounded model-state profile. The
            same limits govern selected base and poststate reopens.
    """
    if type(expected_invocation) is not ProgramGraphInputInvocation:
        raise ValueError("semantic_horizon_expected_invocation_untyped")
    expected_invocation = ProgramGraphInputInvocation.model_validate(
        expected_invocation.model_dump()
    )
    step = SemanticHorizonStepContext.model_validate(step.model_dump())
    if not request.return_selected_profile or request.feedback_config_ref is not None:
        raise ValueError("semantic_horizon_execution_profile_unsupported")
    request = request.model_copy(
        update={"exec_config": request.exec_config.model_copy(update={"seed": step.effective_seed})}
    )
    return _execute(
        store,
        request,
        semantic_horizon_step=step,
        expected_invocation=expected_invocation,
        derived_tenant_context=derived_tenant_context,
        program_graph_observer=observer,
        limits=limits,
    )


def _execute(
    store: ArtifactStore,
    request: ExecuteRequest,
    *,
    artifact_output_codec: Literal["legacy", "bounded_v3"] = "legacy",
    semantic_horizon_step: SemanticHorizonStepContext | None = None,
    expected_invocation: ProgramGraphInputInvocation | None = None,
    derived_tenant_context: ArtifactTenantContextInfo | None = None,
    program_graph_observer: ProgramGraphExecutionObserver | None = None,
    limits: ModelStateResourceLimits | None = None,
) -> ExecuteResult:
    # Recompute the new profile at actual intake, including model_copy callers.
    request.validate_actuation_profile()
    if derived_tenant_context is not None:
        if type(derived_tenant_context) is not ArtifactTenantContextInfo:
            raise TypeError("foundry_derived_tenant_context_untyped")
        context_fields = vars(derived_tenant_context)
        if (
            any(type(name) is not str for name in context_fields)
            or set(context_fields) != {"tenant_id", "cell_id"}
            or derived_tenant_context.model_extra is not None
            or type(context_fields["tenant_id"]) is not str
            or (
                context_fields["cell_id"] is not None and type(context_fields["cell_id"]) is not str
            )
        ):
            raise ValueError("foundry_derived_tenant_context_invalid")
        derived_tenant_context = ArtifactTenantContextInfo(**context_fields)
    if type(artifact_output_codec) is not str or artifact_output_codec not in (
        "legacy",
        "bounded_v3",
    ):
        raise ValueError("method_artifact_output_codec_invalid")

    core_json_store = resolve_core_json_profile_store(store)
    if core_json_store is None:
        raise CanonicalProfileRefusalError("canon_profile_raw_manifest_unavailable")
    store = core_json_store
    resolved_state = _resolve_state_snapshot(
        store,
        request,
        semantic_horizon_step=semantic_horizon_step,
        expected_invocation=expected_invocation,
        limits=limits,
    )
    state_snapshot_ref = resolved_state.state_snapshot_ref
    registry_bundle_ref = request.registry_bundle_ref
    if registry_bundle_ref is None:
        raise ValueError("registry_bundle_ref is required for execute()")

    exec_plan = _load_model(store, request.exec_plan_ref, ExecPlan)
    from polisyos.foundry.execute.model_input_requirements import (
        resolve_program_graph_input_declaration,
    )

    declaration = resolve_program_graph_input_declaration(
        store,
        program_graph_ref=exec_plan.program_ref,
        exec_plan_ref=request.exec_plan_ref,
        registry_bundle_ref=registry_bundle_ref,
        loaded_plan=exec_plan,
    )
    if declaration is not None and resolved_state.bindings.resolved_binding_manifest_ref is None:
        raise ValueError("foundry_input_bindings_semantic_manifest_required")
    if declaration is None and resolved_state.bindings.schema_version in {"1.4", "1.5"}:
        raise ValueError("method_input_declared_model_required")
    registry_content = load_registry_bundle_content(store, registry_bundle_ref)
    base_state, model_state_context = _load_execution_base_state(
        store,
        snapshot_ref=state_snapshot_ref,
        registry_bundle_ref=registry_bundle_ref,
        limits=limits,
    )

    method_execution_capture = new_method_execution_capture(
        store,
        program_ref=exec_plan.program_ref,
        exec_plan_ref=request.exec_plan_ref,
        artifact_output_codec=artifact_output_codec,
    )
    if method_execution_capture is not None:
        if resolved_state.bindings.resolved_binding_manifest_ref is not None and _execution_ref_key(
            method_execution_capture.exec_plan_ref
        ) != _execution_ref_key(request.exec_plan_ref):
            raise ValueError("foundry_input_bindings_semantic_execution_mismatch")
        request = request.model_copy(
            update={
                "exec_plan_ref": method_execution_capture.exec_plan_ref,
                "return_selected_profile": True,
            }
        )
    posture = resolve_execution_posture(exec_plan, request.exec_config)
    current_step = (
        int(getattr(base_state, "step", 0))
        if semantic_horizon_step is None
        else semantic_horizon_step.effective_step
    )
    execution_notes = [*resolved_state.notes, *posture.notes]
    if posture.max_steps is not None and current_step >= posture.max_steps:
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=[],
            notes=[
                *execution_notes,
                f"max_steps_reached:{current_step}>={posture.max_steps}",
            ],
        )
    parameter_overrides: dict[str, dict[str, object]] | None = None
    parameter_override_inputs: list[InputRef] = []
    if request.parameter_override_bundle_ref is not None:
        bundle = _load_model(
            store,
            request.parameter_override_bundle_ref,
            ParameterOverrideBundle,
        )
        parameter_overrides = {
            str(node_id): dict(values)
            for node_id, values in bundle.overrides.items()
            if isinstance(values, dict)
        }
        parameter_override_inputs.append(
            input_ref_from_artifact_ref(
                request.parameter_override_bundle_ref,
                role="parameter_override_bundle",
            )
        )
    execution_input_basis_ref: FoundryExecutionInputBasisRef | None = None
    if request.return_selected_profile or derived_tenant_context is not None:
        _require_return_selected_profile_writer(store, "put_json")
    if request.feedback_config_ref is not None:
        feedback_config = _load_model(store, request.feedback_config_ref, FeedbackConfig)
        if feedback_config.mode == "fixed_point":
            if model_state_context is not None:
                raise ValueError("foundry_model_state_feedback_basis_not_established")
            return _execute_with_feedback(
                store,
                request=request,
                resolved_state=resolved_state,
                registry_content=registry_content,
                base_state=base_state,
                exec_plan=exec_plan,
                posture=posture,
                current_step=current_step,
                execution_notes=execution_notes,
                parameter_overrides=parameter_overrides,
                parameter_override_inputs=parameter_override_inputs,
                feedback_config=feedback_config,
                method_execution_capture=method_execution_capture,
                derived_tenant_context=derived_tenant_context,
            )
    if request.return_selected_profile:
        execution_input_basis_ref = _build_execution_input_basis(
            store,
            request=request,
            resolved_state=resolved_state,
            exec_plan=exec_plan,
            posture=posture,
            current_step=current_step,
            parameter_overrides=parameter_overrides,
            semantic_horizon_step=semantic_horizon_step,
        )
    try:
        exec_artifacts = execute_program_graph(
            store,
            program_ref=exec_plan.program_ref,
            exec_plan_ref=request.exec_plan_ref,
            base_state=base_state,
            mechanism_registry=registry_content.mechanism_registry,
            slot_registry=registry_content.slot_registry,
            merge_registry=registry_content.merge_registry,
            selector_field_registry=registry_content.selector_field_registry,
            constraint_registry=registry_content.constraint_registry,
            step=current_step,
            seed=posture.seed,
            base_ref=state_snapshot_ref,
            capture_env=posture.capture_env,
            parameter_overrides=parameter_overrides,
            parameter_override_bundle_ref=request.parameter_override_bundle_ref,
            actuation_selection_ref=request.actuation_selection_ref,
            observed_range_bundle_ref=request.observed_range_bundle_ref,
            welfare_bound_mode=request.welfare_bound_mode,
            execution_input_basis_ref=execution_input_basis_ref,
            registry_bundle_ref=registry_bundle_ref,
            input_bindings_ref=request.input_bindings_ref,
            model_input_invocation=expected_invocation,
            semantic_horizon_step=semantic_horizon_step,
            return_selected_profile=request.return_selected_profile,
            method_execution_capture=method_execution_capture,
            method_execution_mode=request.exec_config.method_execution_mode,
            finalize_method_execution_capture=True,
            observer=program_graph_observer,
            model_state_context=model_state_context,
        )
    except MethodExecutionAbortError as exc:
        return _method_execution_abort_result(
            store,
            capture=method_execution_capture,
            error=exc,
            notes=execution_notes,
        )
    except MissingRuntimeMechanismSupportError as exc:
        failed_refs: list[DerivedArtifact] = []
        bundle_ref = None
        if method_execution_capture is not None:
            bundle_ref = persist_method_execution_capture(store, method_execution_capture)
            failed_refs = [
                DerivedArtifact(
                    role="method_metric_binding_set",
                    ref=method_execution_capture.method_metric_binding_set_ref,
                ),
                DerivedArtifact(role="method_execution_bundle", ref=bundle_ref),
            ]
        return ExecuteResult(
            schema_version="1.1" if bundle_ref is not None else "1.0",
            ok=False,
            simulation_result_ref=None,
            method_execution_bundle_ref=bundle_ref,
            derived_refs=failed_refs,
            notes=[
                f"missing_runtime_mechanism_support:{exc.mech_type}",
                str(exc),
            ],
        )

    execution_notes.extend(
        note for note in exec_artifacts.semantic_input_notes if note not in execution_notes
    )
    derived_refs = _build_standard_derived_refs(exec_artifacts)
    welfare_bound_failure_notes = _evaluate_welfare_bound_requirement(
        store,
        request=request,
        derived_refs=derived_refs,
    )

    if exec_artifacts.constraint_hard_fail:
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=derived_refs,
            notes=[*execution_notes, "hard_constraint_violation"],
        )
    if welfare_bound_failure_notes:
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=derived_refs,
            notes=[*execution_notes, *welfare_bound_failure_notes],
        )

    _, applied = apply_state_delta_and_snapshot(
        store,
        base_state=base_state,
        state_delta_ref=exec_artifacts.state_delta_ref,
        slot_registry=registry_content.slot_registry,
        merge_registry=registry_content.merge_registry,
        step=current_step,
        base_ref=state_snapshot_ref,
        return_selected_profile=request.return_selected_profile,
        model_state_context=model_state_context,
    )

    sim_result = SimulationResult(
        schema_version=(
            SimulationResult.ARTIFACT_SCHEMA_VERSION
            if execution_input_basis_ref is not None
            else SimulationResult.LEGACY_ARTIFACT_SCHEMA_VERSION
        ),
        exec_plan_ref=request.exec_plan_ref,
        metrics_ref=(
            MetricsRef.model_validate(exec_artifacts.metrics_ref.model_dump(mode="python"))
            if request.return_selected_profile
            else MetricsRef(artifact_id=exec_artifacts.metrics_ref.artifact_id)
        ),
        state_snapshot_ref=(
            StateSnapshotRef.model_validate(applied.state_snapshot_ref.model_dump(mode="python"))
            if request.return_selected_profile
            else StateSnapshotRef(artifact_id=applied.state_snapshot_ref.artifact_id)
        ),
        execution_input_basis_ref=execution_input_basis_ref,
        execution_source_status=(
            "single_step_basis" if execution_input_basis_ref is not None else "not_recorded"
        ),
        environment_ref=exec_artifacts.environment_ref,
        environment_fingerprint=(
            exec_artifacts.environment_fingerprint or posture.current_environment_fingerprint
        ),
        welfare_bound_refs=_extract_welfare_bound_refs(derived_refs),
        notes=list(execution_notes),
    )
    sim_inputs = [
        input_ref_from_artifact_ref(request.exec_plan_ref, role="exec_plan"),
        input_ref_from_artifact_ref(exec_artifacts.metrics_ref, role="metrics"),
        input_ref_from_artifact_ref(exec_artifacts.state_delta_ref, role="state_delta"),
        input_ref_from_artifact_ref(applied.state_snapshot_ref, role="state_snapshot"),
    ]
    sim_inputs.extend(resolved_state.input_refs)
    sim_inputs.extend(parameter_override_inputs)
    if request.actuation_selection_ref is not None:
        sim_inputs.append(
            input_ref_from_artifact_ref(request.actuation_selection_ref, role="actuation_selection")
        )
    if exec_artifacts.method_execution_bundle_ref is not None:
        sim_inputs.append(
            input_ref_from_artifact_ref(
                exec_artifacts.method_execution_bundle_ref,
                role="method_execution",
            )
        )
    if execution_input_basis_ref is not None:
        sim_inputs.append(
            input_ref_from_artifact_ref(execution_input_basis_ref, role="execution_input_basis")
        )
    sim_result_ref = store.put_json(
        sim_result.to_artifact_payload(),
        PutOptions(
            kind=SimulationResult.ARTIFACT_KIND,
            media_type=SimulationResult.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                version=sim_result.schema_version,
            ),
            inputs=sim_inputs,
            tenant_context=derived_tenant_context,
        ),
        return_selected_profile=(
            request.return_selected_profile or derived_tenant_context is not None
        ),
    )

    return ExecuteResult(
        schema_version=("1.1" if exec_artifacts.method_execution_bundle_ref is not None else "1.0"),
        ok=True,
        simulation_result_ref=(
            SimulationResultRef.model_validate(sim_result_ref.model_dump(mode="python"))
            if request.return_selected_profile or derived_tenant_context is not None
            else SimulationResultRef(artifact_id=sim_result_ref.artifact_id)
        ),
        method_execution_bundle_ref=exec_artifacts.method_execution_bundle_ref,
        derived_refs=derived_refs,
        notes=execution_notes,
    )


def _resolve_state_snapshot(
    store: CoreJSONArtifactStore,
    request: ExecuteRequest,
    *,
    semantic_horizon_step: SemanticHorizonStepContext | None = None,
    expected_invocation: ProgramGraphInputInvocation | None = None,
    limits: ModelStateResourceLimits | None = None,
) -> _ResolvedStateSource:
    """Load and validate the bound snapshot referenced by `request`."""
    bindings_ref = FoundryInputBindingsRef.model_validate(request.input_bindings_ref.model_dump())
    bindings = load_input_bindings(store, bindings_ref)
    _require_registered_sql_state_vector_execution_selection(
        bindings,
        store,
        read_session=None,
    )
    if bindings.resolved_binding_manifest_ref is not None and not request.return_selected_profile:
        raise ValueError("foundry_input_bindings_semantic_selected_execution_required")
    if (
        bindings.resolved_binding_manifest_ref is not None
        and request.feedback_config_ref is not None
        and not (
            bindings.schema_version == "1.4"
            and bindings.selected_method_inputs is not None
            and request.return_selected_profile
        )
    ):
        raise ValueError("foundry_input_bindings_semantic_feedback_not_established")
    # The one-step method profile retains its once-at-graph replay. Temporal
    # inputs also require complete scope coverage before a physical graph call.
    if bindings.schema_version == "1.5":
        from polisyos.foundry.data_plane.bindings import (
            reconcile_selected_method_input_bindings,
        )

        semantic_notes = reconcile_selected_method_input_bindings(
            store,
            input_bindings_ref=bindings_ref,
            execute_request=request,
            expected_invocation=expected_invocation,
            effective_step=(
                None if semantic_horizon_step is None else semantic_horizon_step.effective_step
            ),
            semantic_horizon_step=semantic_horizon_step,
        ).notes
    elif bindings.schema_version == "1.4":
        semantic_notes = ()
    else:
        semantic_notes = reconcile_semantic_input_bindings(
            store,
            bindings,
            execute_request=request,
            semantic_horizon_step=semantic_horizon_step,
            expected_invocation=expected_invocation,
        )
    _ensure_readable(store, bindings.data_snapshot_ref)
    _ensure_readable(store, bindings.bound_state_snapshot_ref)
    base_ref = bindings.bound_state_snapshot_ref
    if semantic_horizon_step is not None and semantic_horizon_step.previous_result_ref is not None:
        previous = _admit_semantic_horizon_prefix(
            store,
            semantic_horizon_step,
            limits=limits,
        )
        base_ref = _require_semantic_predecessor(previous, request, semantic_horizon_step)
    return _ResolvedStateSource(
        state_snapshot_ref=base_ref,
        bindings=bindings,
        notes=("state_source:input_bindings_ref", *semantic_notes),
        input_refs=(
            input_ref_from_artifact_ref(bindings_ref, role="input.input_bindings_ref"),
            input_ref_from_artifact_ref(bindings.data_snapshot_ref, role="input.data_snapshot_ref"),
            input_ref_from_artifact_ref(
                bindings.bound_state_snapshot_ref,
                role="input.bound_state_snapshot_ref",
            ),
        ),
    )


def _ensure_readable(store: ArtifactStore, ref: ArtifactRef) -> None:
    """Raise if `ref` does not resolve to a readable CAS manifest."""
    store.get_manifest(ref)


def _load_model[ModelT: BaseModel](
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
    model_cls: type[ModelT],
) -> ModelT:
    """Deserialize a CAS JSON artifact into the requested Pydantic model."""
    from polisyos.core.artifacts import validate_core_model_json_artifact

    return validate_core_model_json_artifact(model_cls, store, ref)


def _execute_with_feedback(
    store: CoreJSONArtifactStore,
    *,
    request: ExecuteRequest,
    resolved_state: _ResolvedStateSource,
    registry_content: RegistryBundleContent,
    base_state: GlobalState,
    exec_plan: ExecPlan,
    posture: ResolvedExecutionPosture,
    current_step: int,
    execution_notes: list[str],
    parameter_overrides: dict[str, dict[str, object]] | None,
    parameter_override_inputs: list[InputRef],
    feedback_config: FeedbackConfig,
    method_execution_capture: MethodExecutionCapture | None = None,
    derived_tenant_context: ArtifactTenantContextInfo | None = None,
) -> ExecuteResult:
    compose_selected_inputs = (
        request.return_selected_profile
        and resolved_state.bindings.schema_version == "1.4"
        and bool(resolved_state.bindings.selected_method_inputs)
    )
    if compose_selected_inputs and method_execution_capture is None:
        raise ValueError("foundry_feedback_selected_method_capture_required")
    if compose_selected_inputs:
        if request.feedback_config_ref is None:
            raise ValueError("foundry_feedback_selected_config_required")
        _selected_manifest(store, request.feedback_config_ref)
    initial_feedback_state = _build_initial_feedback_state(base_state, feedback_config)
    prepared = prepare_feedback_config(
        feedback_config,
        initial_state=initial_feedback_state,
    )
    map_evaluation_recorder = FeedbackMapEvaluationRecorder(
        base_state_ref=resolved_state.state_snapshot_ref
    )
    active_graph_invocation_id: str | None = None

    def current_graph_invocation_id() -> str | None:
        return active_graph_invocation_id

    def evaluate_feedback_map(values: np.ndarray) -> MapEvaluation:
        nonlocal active_graph_invocation_id
        active_graph_invocation_id = None
        occurrence_start = (
            len(method_execution_capture.occurrences) if method_execution_capture is not None else 0
        )
        snapshot = snapshot_from_vector(prepared, np.asarray(values, dtype=float))
        injected_state, feedback_overrides = inject_feedback_state(
            base_state,
            config=feedback_config,
            snapshot=snapshot,
        )
        merged_overrides = _merge_parameter_overrides(parameter_overrides, feedback_overrides)
        try:
            evaluation = _run_feedback_iteration(
                store,
                exec_plan=exec_plan,
                request=request,
                registry_content=registry_content,
                posture=posture,
                current_step=current_step,
                base_state=injected_state,
                parameter_overrides=merged_overrides,
                feedback_config=feedback_config,
                method_execution_capture=method_execution_capture,
                method_input_state_source_ref=resolved_state.state_snapshot_ref,
            )
        finally:
            active_graph_invocation_id = _captured_feedback_graph_invocation_id(
                method_execution_capture,
                occurrence_start,
            )
        result = evaluation.map_evaluation
        return MapEvaluation(
            map_value=result.map_value,
            diagnostics=result.diagnostics,
            budget_gap=result.budget_gap,
            noise_sd=result.noise_sd,
            graph_invocation_id=active_graph_invocation_id,
        )

    recorded_solver_map = map_evaluation_recorder.wrap(
        evaluate_feedback_map,
        phase="solver_map",
        execution_link_provider=current_graph_invocation_id,
    )

    def persist_interrupted_solver_trace(reason: str) -> FeedbackTraceRef:
        interrupted = SolveOutcome(
            converged=False,
            status="failed",
            failure_reason=reason,
            solution=np.asarray(prepared.initial_values, dtype=float).copy(),
            initial=np.asarray(prepared.initial_values, dtype=float).copy(),
            trace=(),
            final_residual_norm=None,
            final_step_norm=None,
            final_budget_gap=None,
            final_diagnostics={"solver_interrupted": 1.0},
            jacobian=None,
            alternative_solutions=(),
        )
        return _persist_feedback_trace(
            store,
            outcome=interrupted,
            request=request,
            map_evaluations=map_evaluation_recorder.records,
            evaluation_scope="complete",
            base_state_ref=resolved_state.state_snapshot_ref,
            method_execution_bundle_ref=_persist_feedback_capture_bundle(
                store,
                method_execution_capture,
            ),
            selected_profile=compose_selected_inputs,
        )

    try:
        outcome = solve_fixed_point(
            prepared=prepared,
            evaluate_map=recorded_solver_map,
        )
    except MethodExecutionAbortError as exc:
        trace_ref = persist_interrupted_solver_trace(
            f"{type(exc).__module__}.{type(exc).__qualname__}"
        )
        aborted = _method_execution_abort_result(
            store,
            capture=method_execution_capture,
            error=exc,
            notes=["feedback_mode:fixed_point"],
        )
        return aborted.model_copy(
            update={
                "derived_refs": [
                    *aborted.derived_refs,
                    DerivedArtifact(role="feedback_trace", ref=trace_ref),
                ]
            }
        )
    except MissingRuntimeMechanismSupportError as exc:
        trace_ref = persist_interrupted_solver_trace(
            f"{type(exc).__module__}.{type(exc).__qualname__}"
        )
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=[
                *_persisted_method_metric_capture_refs(store, method_execution_capture),
                DerivedArtifact(role="feedback_trace", ref=trace_ref),
            ],
            notes=[
                *execution_notes,
                "feedback_mode:fixed_point",
                f"missing_runtime_mechanism_support:{exc.mech_type}",
                str(exc),
            ],
        )
    except RuntimeError as exc:
        trace_ref = persist_interrupted_solver_trace(
            f"{type(exc).__module__}.{type(exc).__qualname__}"
        )
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=[
                *_persisted_method_metric_capture_refs(store, method_execution_capture),
                DerivedArtifact(role="feedback_trace", ref=trace_ref),
            ],
            notes=[
                *execution_notes,
                "feedback_mode:fixed_point",
                f"feedback_solve_failed:{exc}",
            ],
        )
    except BaseException as exc:
        try:
            trace_ref = persist_interrupted_solver_trace(
                f"{type(exc).__module__}.{type(exc).__qualname__}"
            )
        except BaseException as trace_error:
            try:
                exc.add_note(
                    "feedback interruption trace persistence failed: "
                    f"{type(trace_error).__module__}.{type(trace_error).__qualname__}"
                )
            except BaseException:
                pass
        else:
            try:
                exc.add_note(f"feedback_interrupted_trace:{trace_ref.artifact_id}")
            except BaseException:
                pass
        raise
    solved_feedback_state = snapshot_from_vector(
        prepared,
        np.asarray(outcome.solution, dtype=float),
        notes=[
            "fixed_point_solution" if outcome.converged else "fixed_point_candidate",
            outcome.status,
        ],
    )
    solver_prefix_trace_ref = _persist_feedback_trace(
        store,
        outcome=outcome,
        request=request,
        map_evaluations=map_evaluation_recorder.records,
        evaluation_scope="solver_prefix",
        base_state_ref=resolved_state.state_snapshot_ref,
        selected_profile=compose_selected_inputs,
    )
    feedback_jacobian_ref = _persist_feedback_jacobian(
        store,
        outcome=outcome,
        request=request,
        trace_ref=solver_prefix_trace_ref,
        selected_profile=compose_selected_inputs,
    )
    feedback_certificate_ref = _persist_feedback_convergence_certificate(
        store,
        outcome=outcome,
        request=request,
        prepared=prepared,
        trace_ref=solver_prefix_trace_ref,
        jacobian_ref=feedback_jacobian_ref,
        selected_profile=compose_selected_inputs,
    )
    feedback_artifacts = [
        DerivedArtifact(role="feedback_trace_solver_prefix", ref=solver_prefix_trace_ref),
        DerivedArtifact(role="feedback_convergence_certificate", ref=feedback_certificate_ref),
    ]
    if feedback_jacobian_ref is not None:
        feedback_artifacts.append(
            DerivedArtifact(role="feedback_jacobian_diagnostics", ref=feedback_jacobian_ref)
        )
    multiplicity_report_ref: EquilibriumMultiplicityReportRef | None = None
    multiplicity_notes: list[str] = []
    if (
        feedback_config.solver.detect_multiplicity
        or feedback_config.solver.multiplicity_mode != "off"
    ):
        try:
            report = discover_equilibria(
                prepared=prepared,
                evaluate_map=map_evaluation_recorder.wrap(
                    evaluate_feedback_map,
                    phase="equilibrium_discovery",
                    execution_link_provider=current_graph_invocation_id,
                ),
                base_outcome=outcome,
                runtime_refs=[
                    str(solver_prefix_trace_ref.artifact_id),
                    str(feedback_certificate_ref.artifact_id),
                    *(
                        [str(feedback_jacobian_ref.artifact_id)]
                        if feedback_jacobian_ref is not None
                        else []
                    ),
                ],
            )
            multiplicity_report_ref = _persist_equilibrium_multiplicity_report(
                store,
                request=request,
                report=report,
                trace_ref=solver_prefix_trace_ref,
                jacobian_ref=feedback_jacobian_ref,
                convergence_certificate_ref=feedback_certificate_ref,
                selected_profile=compose_selected_inputs,
            )
            feedback_artifacts.append(
                DerivedArtifact(
                    role="equilibrium_multiplicity_report",
                    ref=multiplicity_report_ref,
                )
            )
            multiplicity_notes.append("feedback_multiplicity_report:created")
        except RuntimeError as exc:
            multiplicity_notes.append(f"feedback_multiplicity_report_failed:{exc}")

    if not outcome.converged:
        completed_trace_ref = _persist_feedback_trace(
            store,
            outcome=outcome,
            request=request,
            map_evaluations=map_evaluation_recorder.records,
            evaluation_scope="complete",
            base_state_ref=resolved_state.state_snapshot_ref,
            solver_prefix_trace_ref=solver_prefix_trace_ref,
            method_execution_bundle_ref=_persist_feedback_capture_bundle(
                store,
                method_execution_capture,
            ),
            selected_profile=compose_selected_inputs,
        )
        feedback_artifacts.append(DerivedArtifact(role="feedback_trace", ref=completed_trace_ref))
        feedback_result_ref = _persist_feedback_result(
            store,
            request=request,
            prepared=prepared,
            exec_artifacts=None,
            initial_feedback_state=initial_feedback_state,
            final_feedback_state=solved_feedback_state,
            final_feedback_diagnostics=outcome.final_diagnostics,
            final_override_bundle_ref=None,
            trace_ref=completed_trace_ref,
            jacobian_ref=feedback_jacobian_ref,
            convergence_certificate_ref=feedback_certificate_ref,
            multiplicity_report_ref=multiplicity_report_ref,
            status=outcome.status,
            converged=False,
            failure_reason=outcome.failure_reason,
            alternative_solutions=outcome.alternative_solutions,
            notes=[
                "feedback_mode:fixed_point",
                f"feedback_status:{outcome.status}",
                *multiplicity_notes,
            ],
        )
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=[
                *_persisted_method_metric_capture_refs(store, method_execution_capture),
                *feedback_artifacts,
                DerivedArtifact(role="feedback_result", ref=feedback_result_ref),
            ],
            notes=[
                *execution_notes,
                "feedback_mode:fixed_point",
                f"feedback_status:{outcome.status}",
                *multiplicity_notes,
                *([f"feedback_failure:{outcome.failure_reason}"] if outcome.failure_reason else []),
            ],
        )

    final_injected_state, final_feedback_overrides = inject_feedback_state(
        base_state,
        config=feedback_config,
        snapshot=solved_feedback_state,
    )
    merged_final_overrides = _merge_parameter_overrides(
        parameter_overrides,
        final_feedback_overrides,
    )
    final_override_bundle_ref = _persist_parameter_override_bundle(
        store,
        request=request,
        merged_overrides=merged_final_overrides,
        feedback_notes=feedback_config.notes,
        selected_profile=compose_selected_inputs,
    )

    feedback_base_inputs = [
        input_ref_from_artifact_ref(
            resolved_state.state_snapshot_ref,
            role="input.bound_state_snapshot_ref",
        )
    ]
    if request.feedback_config_ref is not None:
        feedback_base_inputs.append(
            input_ref_from_artifact_ref(
                request.feedback_config_ref,
                role="input.feedback_config_ref",
            )
        )
    if final_override_bundle_ref is not None:
        feedback_base_inputs.append(
            input_ref_from_artifact_ref(
                final_override_bundle_ref,
                role="feedback.parameter_override_bundle",
            )
        )
    feedback_base_state_ref = put_state_snapshot(
        store,
        state=final_injected_state,
        step=current_step,
        inputs=feedback_base_inputs,
        return_selected_profile=request.return_selected_profile,
    )
    feedback_base_state_snapshot_ref = (
        StateSnapshotRef.model_validate(feedback_base_state_ref.model_dump(mode="python"))
        if request.return_selected_profile
        else StateSnapshotRef(artifact_id=feedback_base_state_ref.artifact_id)
    )

    final_occurrence_start = (
        len(method_execution_capture.occurrences) if method_execution_capture is not None else 0
    )

    def execute_and_read_final_materialization() -> tuple[
        _FeedbackFinalMaterialization, np.ndarray
    ]:
        exec_artifacts = execute_program_graph(
            store,
            program_ref=exec_plan.program_ref,
            exec_plan_ref=request.exec_plan_ref,
            base_state=final_injected_state,
            mechanism_registry=registry_content.mechanism_registry,
            slot_registry=registry_content.slot_registry,
            merge_registry=registry_content.merge_registry,
            selector_field_registry=registry_content.selector_field_registry,
            constraint_registry=registry_content.constraint_registry,
            step=current_step,
            seed=posture.seed,
            base_ref=feedback_base_state_snapshot_ref,
            capture_env=posture.capture_env,
            parameter_overrides=merged_final_overrides,
            parameter_override_bundle_ref=final_override_bundle_ref
            if final_override_bundle_ref is not None
            else request.parameter_override_bundle_ref,
            observed_range_bundle_ref=request.observed_range_bundle_ref,
            welfare_bound_mode=request.welfare_bound_mode,
            return_selected_profile=request.return_selected_profile,
            registry_bundle_ref=request.registry_bundle_ref,
            input_bindings_ref=request.input_bindings_ref,
            method_execution_capture=method_execution_capture,
            method_execution_mode=request.exec_config.method_execution_mode,
            finalize_method_execution_capture=True,
            method_input_state_source_ref=resolved_state.state_snapshot_ref,
        )
        derived_refs = _build_standard_derived_refs(exec_artifacts)
        welfare_bound_failure_notes = _evaluate_welfare_bound_requirement(
            store,
            request=request,
            derived_refs=derived_refs,
        )
        final_state, applied = apply_state_delta_and_snapshot(
            store,
            base_state=final_injected_state,
            state_delta_ref=exec_artifacts.state_delta_ref,
            slot_registry=registry_content.slot_registry,
            merge_registry=registry_content.merge_registry,
            step=current_step,
            base_ref=feedback_base_state_snapshot_ref,
            return_selected_profile=request.return_selected_profile,
        )
        final_metrics = _load_model(store, exec_artifacts.metrics_ref, Metrics)
        final_feedback_observed = extract_feedback_state(
            final_state,
            config=feedback_config,
            metrics=final_metrics.values,
        )
        final_feedback_diagnostics = extract_feedback_diagnostics(
            final_state,
            config=feedback_config,
            metrics=final_metrics.values,
        )
        if exec_artifacts.constraint_hard_fail:
            final_feedback_diagnostics["constraint_hard_fail"] = 1.0
        return (
            _FeedbackFinalMaterialization(
                exec_artifacts=exec_artifacts,
                derived_refs=derived_refs,
                welfare_bound_failure_notes=welfare_bound_failure_notes,
                final_state=final_state,
                applied=applied,
                final_feedback_observed=final_feedback_observed,
                final_feedback_diagnostics=final_feedback_diagnostics,
            ),
            np.asarray(final_feedback_observed.values, dtype=float),
        )

    try:
        final_materialization = map_evaluation_recorder.run_final_materialization(
            candidate_values=np.asarray(outcome.solution, dtype=float),
            materialize=execute_and_read_final_materialization,
            execution_link_provider=lambda: _captured_feedback_graph_invocation_id(
                method_execution_capture,
                final_occurrence_start,
            ),
        )
    except MethodExecutionAbortError as exc:
        completed_trace_ref = _persist_feedback_trace(
            store,
            outcome=outcome,
            request=request,
            map_evaluations=map_evaluation_recorder.records,
            evaluation_scope="complete",
            base_state_ref=resolved_state.state_snapshot_ref,
            solver_prefix_trace_ref=solver_prefix_trace_ref,
            method_execution_bundle_ref=_persist_feedback_capture_bundle(
                store,
                method_execution_capture,
            ),
            selected_profile=compose_selected_inputs,
        )
        aborted = _method_execution_abort_result(
            store,
            capture=method_execution_capture,
            error=exc,
            notes=["feedback_mode:fixed_point"],
        )
        return aborted.model_copy(
            update={
                "derived_refs": [
                    *aborted.derived_refs,
                    DerivedArtifact(
                        role="feedback_trace_solver_prefix", ref=solver_prefix_trace_ref
                    ),
                    DerivedArtifact(role="feedback_trace", ref=completed_trace_ref),
                ]
            }
        )
    except MissingRuntimeMechanismSupportError as exc:
        completed_trace_ref = _persist_feedback_trace(
            store,
            outcome=outcome,
            request=request,
            map_evaluations=map_evaluation_recorder.records,
            evaluation_scope="complete",
            base_state_ref=resolved_state.state_snapshot_ref,
            solver_prefix_trace_ref=solver_prefix_trace_ref,
            method_execution_bundle_ref=_persist_feedback_capture_bundle(
                store,
                method_execution_capture,
            ),
            selected_profile=compose_selected_inputs,
        )
        feedback_artifacts.append(DerivedArtifact(role="feedback_trace", ref=completed_trace_ref))
        feedback_result_ref = _persist_feedback_result(
            store,
            request=request,
            prepared=prepared,
            exec_artifacts=None,
            initial_feedback_state=initial_feedback_state,
            final_feedback_state=solved_feedback_state,
            final_feedback_diagnostics={
                **outcome.final_diagnostics,
                "final_execution_failed": 1,
            },
            final_override_bundle_ref=final_override_bundle_ref,
            trace_ref=completed_trace_ref,
            jacobian_ref=feedback_jacobian_ref,
            convergence_certificate_ref=feedback_certificate_ref,
            multiplicity_report_ref=multiplicity_report_ref,
            status="failed",
            converged=False,
            failure_reason=str(exc),
            alternative_solutions=outcome.alternative_solutions,
            notes=[
                "feedback_mode:fixed_point",
                "feedback_status:failed",
                *multiplicity_notes,
                f"missing_runtime_mechanism_support:{exc.mech_type}",
            ],
        )
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=[
                *_persisted_method_metric_capture_refs(store, method_execution_capture),
                *feedback_artifacts,
                DerivedArtifact(role="feedback_result", ref=feedback_result_ref),
            ],
            notes=[
                *execution_notes,
                "feedback_mode:fixed_point",
                "feedback_status:failed",
                *multiplicity_notes,
                f"missing_runtime_mechanism_support:{exc.mech_type}",
                str(exc),
            ],
        )
    except BaseException as exc:
        try:
            _persist_feedback_trace(
                store,
                outcome=outcome,
                request=request,
                map_evaluations=map_evaluation_recorder.records,
                evaluation_scope="complete",
                base_state_ref=resolved_state.state_snapshot_ref,
                solver_prefix_trace_ref=solver_prefix_trace_ref,
                method_execution_bundle_ref=_persist_feedback_capture_bundle(
                    store,
                    method_execution_capture,
                ),
                selected_profile=compose_selected_inputs,
            )
        except BaseException as persist_error:
            exc.add_note(
                "feedback_trace_persist_failed:"
                f"{type(persist_error).__module__}.{type(persist_error).__qualname__}"
            )
        raise

    exec_artifacts = final_materialization.exec_artifacts
    derived_refs = final_materialization.derived_refs
    welfare_bound_failure_notes = final_materialization.welfare_bound_failure_notes
    final_state = final_materialization.final_state
    applied = final_materialization.applied
    final_feedback_observed = final_materialization.final_feedback_observed
    final_feedback_diagnostics = final_materialization.final_feedback_diagnostics
    final_graph_invocation_id = map_evaluation_recorder.records[-1].graph_invocation_id
    final_feedback_diagnostics["final_graph_invocation_id"] = final_graph_invocation_id
    completed_trace_ref = _persist_feedback_trace(
        store,
        outcome=outcome,
        request=request,
        map_evaluations=map_evaluation_recorder.records,
        evaluation_scope="complete",
        base_state_ref=resolved_state.state_snapshot_ref,
        solver_prefix_trace_ref=solver_prefix_trace_ref,
        method_execution_bundle_ref=exec_artifacts.method_execution_bundle_ref,
        selected_profile=compose_selected_inputs,
    )
    feedback_artifacts.append(DerivedArtifact(role="feedback_trace", ref=completed_trace_ref))

    feedback_result_ref = _persist_feedback_result(
        store,
        request=request,
        prepared=prepared,
        exec_artifacts=exec_artifacts,
        initial_feedback_state=initial_feedback_state,
        final_feedback_state=final_feedback_observed,
        final_feedback_diagnostics=final_feedback_diagnostics,
        final_override_bundle_ref=final_override_bundle_ref,
        trace_ref=completed_trace_ref,
        jacobian_ref=feedback_jacobian_ref,
        convergence_certificate_ref=feedback_certificate_ref,
        multiplicity_report_ref=multiplicity_report_ref,
        status=outcome.status,
        converged=outcome.converged,
        failure_reason=outcome.failure_reason,
        alternative_solutions=outcome.alternative_solutions,
        notes=[
            "feedback_mode:fixed_point",
            f"feedback_converged:{int(outcome.converged)}",
            f"feedback_status:{outcome.status}",
            *multiplicity_notes,
        ],
    )
    derived_refs.extend(
        [
            *feedback_artifacts,
            DerivedArtifact(role="feedback_result", ref=feedback_result_ref),
        ]
    )

    if welfare_bound_failure_notes:
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=derived_refs,
            notes=[
                *execution_notes,
                "feedback_mode:fixed_point",
                *welfare_bound_failure_notes,
            ],
        )

    feedback_notes = [
        *execution_notes,
        "feedback_mode:fixed_point",
        f"feedback_iterations:{len(outcome.trace)}",
        f"feedback_status:{outcome.status}",
        *multiplicity_notes,
    ]
    execution_input_basis_ref = None
    if compose_selected_inputs:
        if exec_artifacts.method_execution_bundle_ref is None or final_graph_invocation_id is None:
            raise ValueError("foundry_feedback_final_graph_capture_not_established")
        feedback_notes.extend(
            note for note in exec_artifacts.semantic_input_notes if note not in feedback_notes
        )
        final_record = map_evaluation_recorder.records[-1]
        context = FeedbackExecutionContext(
            final_injected_state_snapshot_ref=feedback_base_state_snapshot_ref,
            final_parameter_override_bundle_ref=final_override_bundle_ref,
            final_method_execution_bundle_ref=exec_artifacts.method_execution_bundle_ref,
            feedback_result_ref=feedback_result_ref,
            feedback_trace_ref=completed_trace_ref,
            final_map_evaluation_id=final_record.evaluation_id,
            final_graph_invocation_id=final_graph_invocation_id,
            execution_link_status="captured",
        )
        execution_input_basis_ref = _build_execution_input_basis(
            store,
            request=request,
            resolved_state=resolved_state,
            exec_plan=exec_plan,
            posture=posture,
            current_step=current_step,
            parameter_overrides=parameter_overrides,
            feedback_execution_context=context,
        )
    sim_result = SimulationResult(
        schema_version=(
            SimulationResult.FEEDBACK_BASIS_ARTIFACT_SCHEMA_VERSION
            if execution_input_basis_ref is not None
            else SimulationResult.ARTIFACT_SCHEMA_VERSION
            if request.return_selected_profile
            else SimulationResult.LEGACY_ARTIFACT_SCHEMA_VERSION
        ),
        exec_plan_ref=request.exec_plan_ref,
        metrics_ref=(
            MetricsRef.model_validate(exec_artifacts.metrics_ref.model_dump(mode="python"))
            if request.return_selected_profile
            else MetricsRef(artifact_id=exec_artifacts.metrics_ref.artifact_id)
        ),
        state_snapshot_ref=(
            StateSnapshotRef.model_validate(applied.state_snapshot_ref.model_dump(mode="python"))
            if request.return_selected_profile
            else StateSnapshotRef(artifact_id=applied.state_snapshot_ref.artifact_id)
        ),
        execution_input_basis_ref=execution_input_basis_ref,
        execution_source_status=(
            "feedback_basis"
            if execution_input_basis_ref is not None
            else "feedback_uncomposed"
            if request.return_selected_profile
            else "not_recorded"
        ),
        environment_ref=exec_artifacts.environment_ref,
        environment_fingerprint=(
            exec_artifacts.environment_fingerprint or posture.current_environment_fingerprint
        ),
        feedback_result_ref=feedback_result_ref,
        welfare_bound_refs=_extract_welfare_bound_refs(derived_refs),
        notes=feedback_notes,
    )
    if execution_input_basis_ref is not None:
        assert request.feedback_config_ref is not None
        assert exec_artifacts.method_execution_bundle_ref is not None
        basis = _load_model(store, execution_input_basis_ref, FoundryExecutionInputBasis)
        reconciliation = reconcile_feedback_execution(
            simulation_result=sim_result,
            execution_input_basis=basis,
            execution_input_basis_ref=execution_input_basis_ref,
            feedback_config=feedback_config,
            feedback_config_ref=request.feedback_config_ref,
            feedback_result=_load_model(store, feedback_result_ref, FeedbackSolveResult),
            feedback_result_ref=feedback_result_ref,
            feedback_trace=_load_model(store, completed_trace_ref, FeedbackTrace),
            feedback_trace_ref=completed_trace_ref,
            state_delta=_load_model(store, exec_artifacts.state_delta_ref, StateDelta),
            state_delta_ref=StateDeltaRef.model_validate(
                exec_artifacts.state_delta_ref.model_dump(mode="python")
            ),
            method_execution_bundle=_load_model(
                store, exec_artifacts.method_execution_bundle_ref, MethodExecutionBundle
            ),
            method_execution_bundle_ref=exec_artifacts.method_execution_bundle_ref,
        )
        try:
            limitations = _feedback_reconciliation_limitations(reconciliation)
        except ValueError as exc:
            return ExecuteResult(
                schema_version="1.1",
                ok=False,
                simulation_result_ref=None,
                method_execution_bundle_ref=exec_artifacts.method_execution_bundle_ref,
                derived_refs=derived_refs,
                notes=[*feedback_notes, f"feedback_final_reconciliation_refused:{exc}"],
            )
        feedback_notes.extend(f"semantic_input_limitation:{code}" for code in limitations)
        sim_result = sim_result.model_copy(update={"notes": list(feedback_notes)})
    sim_inputs = [
        input_ref_from_artifact_ref(request.exec_plan_ref, role="exec_plan"),
        input_ref_from_artifact_ref(exec_artifacts.metrics_ref, role="metrics"),
        input_ref_from_artifact_ref(exec_artifacts.state_delta_ref, role="state_delta"),
        input_ref_from_artifact_ref(applied.state_snapshot_ref, role="state_snapshot"),
        input_ref_from_artifact_ref(
            feedback_base_state_snapshot_ref,
            role="input.feedback_base_state_snapshot_ref",
        ),
        input_ref_from_artifact_ref(feedback_result_ref, role="artifact.feedback_result_ref"),
        input_ref_from_artifact_ref(
            feedback_certificate_ref,
            role="artifact.feedback_convergence_certificate_ref",
        ),
    ]
    sim_inputs.extend(resolved_state.input_refs)
    sim_inputs.extend(parameter_override_inputs)
    if execution_input_basis_ref is not None:
        sim_inputs.append(
            input_ref_from_artifact_ref(execution_input_basis_ref, role="execution_input_basis")
        )
    if exec_artifacts.method_execution_bundle_ref is not None:
        sim_inputs.append(
            input_ref_from_artifact_ref(
                exec_artifacts.method_execution_bundle_ref,
                role="method_execution",
            )
        )
    if request.feedback_config_ref is not None:
        sim_inputs.append(
            input_ref_from_artifact_ref(
                request.feedback_config_ref,
                role="input.feedback_config_ref",
            )
        )
    if final_override_bundle_ref is not None:
        sim_inputs.append(
            input_ref_from_artifact_ref(
                final_override_bundle_ref,
                role="feedback.parameter_override_bundle",
            )
        )
    sim_result_ref = store.put_json(
        sim_result.to_artifact_payload(),
        PutOptions(
            kind=SimulationResult.ARTIFACT_KIND,
            media_type=SimulationResult.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                version=sim_result.schema_version,
            ),
            inputs=sim_inputs,
            tenant_context=derived_tenant_context,
        ),
        return_selected_profile=(
            request.return_selected_profile or derived_tenant_context is not None
        ),
    )

    if exec_artifacts.constraint_hard_fail:
        return ExecuteResult(
            ok=False,
            simulation_result_ref=None,
            derived_refs=derived_refs,
            notes=[*feedback_notes, "hard_constraint_violation"],
        )

    return ExecuteResult(
        schema_version=("1.1" if exec_artifacts.method_execution_bundle_ref is not None else "1.0"),
        ok=True,
        simulation_result_ref=(
            SimulationResultRef.model_validate(sim_result_ref.model_dump(mode="python"))
            if request.return_selected_profile or derived_tenant_context is not None
            else SimulationResultRef(artifact_id=sim_result_ref.artifact_id)
        ),
        method_execution_bundle_ref=exec_artifacts.method_execution_bundle_ref,
        derived_refs=derived_refs,
        notes=feedback_notes,
    )


def _persisted_method_metric_capture_refs(
    store: ArtifactStore,
    capture: MethodExecutionCapture | None,
) -> list[DerivedArtifact]:
    """Persist refs-only graph evidence after a feedback failure with actual invocations."""
    if capture is None or capture.invocation_count == 0:
        return []
    bundle_ref = persist_method_execution_capture(store, capture)
    return [
        DerivedArtifact(
            role="method_metric_binding_set",
            ref=capture.method_metric_binding_set_ref,
        ),
        DerivedArtifact(role="method_execution_bundle", ref=bundle_ref),
    ]


def _captured_feedback_graph_invocation_id(
    capture: MethodExecutionCapture | None,
    occurrence_start: int,
) -> str | None:
    """Return the sole actual graph invocation appended by one feedback evaluation."""
    if capture is None:
        return None
    invocation_ids = {
        occurrence.invocation_id for occurrence in capture.occurrences[occurrence_start:]
    }
    if len(invocation_ids) > 1:
        raise RuntimeError("feedback_map_evaluation_multiple_graph_invocations")
    return next(iter(invocation_ids), None)


def _persist_feedback_capture_bundle(
    store: ArtifactStore,
    capture: MethodExecutionCapture | None,
) -> MethodExecutionBundleRef | None:
    """Persist the actual graph-call inventory when feedback stops before final replay."""
    if capture is None or capture.invocation_count == 0:
        return None
    return persist_method_execution_capture(store, capture)


def _run_feedback_iteration(
    store: CoreJSONArtifactStore,
    *,
    exec_plan: ExecPlan,
    request: ExecuteRequest,
    registry_content: RegistryBundleContent,
    posture: ResolvedExecutionPosture,
    current_step: int,
    base_state: GlobalState,
    parameter_overrides: dict[str, dict[str, object]] | None,
    feedback_config: FeedbackConfig,
    method_execution_capture: MethodExecutionCapture | None = None,
    method_input_state_source_ref: ArtifactRef | None = None,
) -> _FeedbackExecutionEvaluation:
    exec_artifacts = execute_program_graph(
        store,
        program_ref=exec_plan.program_ref,
        exec_plan_ref=request.exec_plan_ref,
        base_state=base_state,
        mechanism_registry=registry_content.mechanism_registry,
        slot_registry=registry_content.slot_registry,
        merge_registry=registry_content.merge_registry,
        selector_field_registry=registry_content.selector_field_registry,
        constraint_registry=registry_content.constraint_registry,
        step=current_step,
        seed=posture.seed,
        base_ref=None,
        capture_env=False,
        parameter_overrides=parameter_overrides,
        parameter_override_bundle_ref=request.parameter_override_bundle_ref,
        observed_range_bundle_ref=request.observed_range_bundle_ref,
        welfare_bound_mode="off",
        return_selected_profile=method_execution_capture is not None,
        registry_bundle_ref=request.registry_bundle_ref,
        input_bindings_ref=request.input_bindings_ref,
        method_execution_capture=method_execution_capture,
        method_execution_mode=request.exec_config.method_execution_mode,
        method_input_state_source_ref=method_input_state_source_ref,
        finalize_method_execution_capture=False,
    )
    final_state = apply_state_delta(
        store,
        base_state=base_state,
        state_delta_ref=exec_artifacts.state_delta_ref,
        slot_registry=registry_content.slot_registry,
        merge_registry=registry_content.merge_registry,
    )
    metrics = _load_model(store, exec_artifacts.metrics_ref, Metrics)
    diagnostics = extract_feedback_diagnostics(
        final_state,
        config=feedback_config,
        metrics=metrics.values,
    )
    feedback_state = extract_feedback_state(
        final_state,
        config=feedback_config,
        metrics=metrics.values,
    )
    if exec_artifacts.constraint_hard_fail:
        diagnostics["constraint_hard_fail"] = 1.0
    budget_gap = None
    if feedback_config.solver.budget_diagnostic_id is not None:
        raw_budget_gap = diagnostics.get(feedback_config.solver.budget_diagnostic_id)
        if raw_budget_gap is not None:
            budget_gap = float(raw_budget_gap)
    noise_sd = None
    if diagnostics.get("noise_sd") is not None:
        noise_sd = float(diagnostics["noise_sd"])
    return _FeedbackExecutionEvaluation(
        map_evaluation=MapEvaluation(
            map_value=np.asarray(feedback_state.values, dtype=float),
            diagnostics=diagnostics,
            budget_gap=budget_gap,
            noise_sd=noise_sd,
        ),
        final_state=final_state,
    )


def _build_initial_feedback_state(
    base_state: GlobalState,
    feedback_config: FeedbackConfig,
) -> FeedbackStateSnapshot:
    values: list[float] = []
    for variable in feedback_config.variables:
        if variable.initial_value is not None:
            values.append(float(variable.initial_value))
            continue
        if variable.source_kind != "state_path":
            raise ValueError(
                f"Feedback variable '{variable.variable_id}' requires initial_value when "
                "source_kind is not 'state_path'"
            )
        single_config = FeedbackConfig(
            schema_version="1.0",
            mode="fixed_point",
            variables=[variable],
            solver=feedback_config.solver,
            notes=feedback_config.notes,
        )
        extracted = extract_feedback_state(base_state, config=single_config, metrics={})
        values.append(float(extracted.values[0]))
    return FeedbackStateSnapshot(
        variable_ids=[variable.variable_id for variable in feedback_config.variables],
        values=values,
        scales=[
            float(variable.scale) if variable.scale is not None else 1.0
            for variable in feedback_config.variables
        ],
        lower_bounds=[variable.lower_bound for variable in feedback_config.variables],
        upper_bounds=[variable.upper_bound for variable in feedback_config.variables],
        weights=[float(variable.weight) for variable in feedback_config.variables],
        notes=["initial_feedback_state"],
    )


def _merge_parameter_overrides(
    base: dict[str, dict[str, object]] | None,
    extra: dict[str, dict[str, object]] | None,
) -> dict[str, dict[str, object]] | None:
    if not base and not extra:
        return None
    merged: dict[str, dict[str, object]] = {
        str(node_id): dict(values) for node_id, values in (base or {}).items()
    }
    for node_id, values in (extra or {}).items():
        merged.setdefault(str(node_id), {}).update(dict(values))
    return merged


def _persist_parameter_override_bundle(
    store: ArtifactStore,
    *,
    request: ExecuteRequest,
    merged_overrides: dict[str, dict[str, object]] | None,
    feedback_notes: list[str],
    selected_profile: bool = False,
) -> ParameterOverrideBundleRef | None:
    if not merged_overrides:
        return request.parameter_override_bundle_ref
    payload = ParameterOverrideBundle(
        schema_version="1.0",
        overrides=merged_overrides,
        sources={str(node_id): ["feedback_solver"] for node_id in merged_overrides},
        notes=["merged_for_feedback_mode", *feedback_notes],
    )
    ref = store.put_json(
        payload,
        PutOptions(
            kind=ParameterOverrideBundle.ARTIFACT_KIND,
            media_type=ParameterOverrideBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=ParameterOverrideBundle.ARTIFACT_SCHEMA_NAME,
                version=ParameterOverrideBundle.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=(
                [
                    input_ref_from_artifact_ref(
                        request.parameter_override_bundle_ref,
                        role="input.original_parameter_override_bundle_ref",
                    )
                ]
                if request.parameter_override_bundle_ref is not None
                else []
            )
            + (
                [
                    input_ref_from_artifact_ref(
                        request.feedback_config_ref,
                        role="input.feedback_config_ref",
                    )
                ]
                if request.feedback_config_ref is not None
                else []
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=selected_profile,
    )
    return (
        ParameterOverrideBundleRef.model_validate(ref.model_dump(mode="python"))
        if selected_profile
        else ParameterOverrideBundleRef(artifact_id=ref.artifact_id)
    )


def _build_standard_derived_refs(
    exec_artifacts: ExecuteArtifacts,
) -> list[DerivedArtifact]:
    derived_refs = [
        DerivedArtifact(role="metrics", ref=exec_artifacts.metrics_ref),
        DerivedArtifact(role="state_delta", ref=exec_artifacts.state_delta_ref),
    ]
    if exec_artifacts.constraint_report_ref is not None:
        derived_refs.append(
            DerivedArtifact(role="constraint_report", ref=exec_artifacts.constraint_report_ref)
        )
    if exec_artifacts.environment_ref is not None:
        derived_refs.append(
            DerivedArtifact(role="environment_manifest", ref=exec_artifacts.environment_ref)
        )
    if exec_artifacts.method_metric_binding_set_ref is not None:
        derived_refs.append(
            DerivedArtifact(
                role="method_metric_binding_set",
                ref=exec_artifacts.method_metric_binding_set_ref,
            )
        )
    if exec_artifacts.method_execution_bundle_ref is not None:
        derived_refs.append(
            DerivedArtifact(
                role="method_execution_bundle",
                ref=exec_artifacts.method_execution_bundle_ref,
            )
        )
    derived_refs.extend(
        DerivedArtifact(role=role, ref=ref) for role, ref in exec_artifacts.derived_artifacts
    )
    return derived_refs


def _extract_welfare_bound_refs(
    derived_refs: list[DerivedArtifact],
) -> dict[str, WelfareBoundReportRef] | None:
    refs: dict[str, WelfareBoundReportRef] = {}
    prefix = "welfare_bound_report:"
    for item in derived_refs:
        if not item.role.startswith(prefix):
            continue
        node_id = item.role[len(prefix) :].strip()
        if not node_id:
            continue
        refs[node_id] = WelfareBoundReportRef.model_validate(item.ref.model_dump())
    return refs or None


def _evaluate_welfare_bound_requirement(
    store: ArtifactStore,
    *,
    request: ExecuteRequest,
    derived_refs: list[DerivedArtifact],
) -> list[str]:
    from polisyos.core.artifacts import load_core_json_artifact

    if not request.welfare_bound_required:
        return []
    if request.welfare_bound_mode not in {"ex_ante", "ex_post", "both"}:
        return [f"invalid_welfare_bound_mode:{request.welfare_bound_mode}"]
    report_refs = [
        item.ref for item in derived_refs if item.role.startswith("welfare_bound_report:")
    ]
    if not report_refs:
        return ["missing_required_welfare_bound_reports"]

    failures: list[str] = []
    for ref in report_refs:
        payload = load_core_json_artifact(store, ref)
        status = str(payload.get("status", "")).strip().lower()
        if status == "ok":
            continue
        node_id = str(payload.get("node_id") or "unknown")
        mechanism_type = str(payload.get("mechanism_type") or "unknown")
        failures.append(f"required_welfare_bound_failed:{mechanism_type}:{node_id}:{status}")
    return failures


def _persist_feedback_trace(
    store: ArtifactStore,
    *,
    outcome: SolveOutcome,
    request: ExecuteRequest,
    map_evaluations: tuple[FeedbackMapEvaluationRecord, ...],
    evaluation_scope: Literal["solver_prefix", "complete"],
    base_state_ref: StateSnapshotRef,
    solver_prefix_trace_ref: FeedbackTraceRef | None = None,
    method_execution_bundle_ref: MethodExecutionBundleRef | None = None,
    selected_profile: bool = False,
) -> FeedbackTraceRef:
    if evaluation_scope == "complete":
        linked_invocation_ids = {
            record.graph_invocation_id
            for record in map_evaluations
            if record.graph_invocation_id is not None
        }
        if linked_invocation_ids and method_execution_bundle_ref is None:
            raise RuntimeError("feedback_trace_method_execution_bundle_required")
        if method_execution_bundle_ref is not None:
            method_execution_bundle = _load_model(
                store,
                method_execution_bundle_ref,
                MethodExecutionBundle,
            )
            captured_invocation_ids = {
                occurrence.invocation_id for occurrence in method_execution_bundle.occurrences
            }
            if captured_invocation_ids != linked_invocation_ids:
                raise RuntimeError(
                    "feedback_trace_method_execution_invocation_reconciliation_failed"
                )
    trace_schema_version = "1.1" if map_evaluations else "1.0"
    trace = FeedbackTrace(
        schema_version=trace_schema_version,
        records=[
            FeedbackIterationRecord(
                stage_alpha=float(record.stage_alpha),
                iteration=int(record.iteration),
                residual_norm=float(record.residual_norm),
                step_norm=float(record.step_norm),
                damping=float(record.damping),
                method=record.method,
                accepted=bool(record.accepted),
                iterate=np.asarray(record.iterate, dtype=float).tolist(),
                residual=np.asarray(record.residual, dtype=float).tolist(),
                diagnostics=_sanitize_diagnostics(record.diagnostics),
                notes=list(record.notes),
            )
            for record in outcome.trace
        ],
        **(
            {
                "map_evaluations": map_evaluations,
                "evaluation_scope": evaluation_scope,
                "solver_prefix_trace_ref": solver_prefix_trace_ref,
            }
            if map_evaluations
            else {}
        ),
        notes=[
            "feedback_mode:fixed_point",
            f"feedback_trace_scope:{evaluation_scope}",
        ],
    )
    ref = store.put_json(
        trace,
        PutOptions(
            kind="foundry.feedback_trace",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.FeedbackTrace",
                version=trace_schema_version,
            ),
            inputs=[
                input_ref_from_artifact_ref(request.exec_plan_ref, role="exec_plan"),
                input_ref_from_artifact_ref(base_state_ref, role="input.feedback_base_state"),
            ]
            + (
                [
                    input_ref_from_artifact_ref(
                        solver_prefix_trace_ref,
                        role="artifact.solver_prefix_trace_ref",
                    )
                ]
                if solver_prefix_trace_ref is not None
                else []
            )
            + (
                [
                    input_ref_from_artifact_ref(
                        method_execution_bundle_ref,
                        role="artifact.method_execution_bundle_ref",
                    )
                ]
                if method_execution_bundle_ref is not None
                else []
            )
            + (
                [
                    input_ref_from_artifact_ref(
                        request.feedback_config_ref,
                        role="input.feedback_config_ref",
                    )
                ]
                if request.feedback_config_ref is not None
                else []
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=selected_profile,
    )
    return (
        FeedbackTraceRef.model_validate(ref.model_dump(mode="python"))
        if selected_profile
        else FeedbackTraceRef(artifact_id=ref.artifact_id)
    )


def _persist_feedback_jacobian(
    store: ArtifactStore,
    *,
    outcome: SolveOutcome,
    request: ExecuteRequest,
    trace_ref: FeedbackTraceRef,
    selected_profile: bool = False,
) -> FeedbackJacobianDiagnosticsRef | None:
    if outcome.jacobian is None:
        return None
    diagnostics = FeedbackJacobianDiagnostics(
        schema_version="1.0",
        dimension=int(outcome.jacobian.matrix.shape[0]),
        jacobian=np.asarray(outcome.jacobian.matrix, dtype=float).tolist(),
        spectral_radius=outcome.jacobian.spectral_radius,
        operator_norm_inf=outcome.jacobian.operator_norm_inf,
        condition_number=outcome.jacobian.condition_number,
        smallest_singular_value_i_minus_j=(outcome.jacobian.smallest_singular_value_i_minus_j),
        near_fold=outcome.jacobian.near_fold,
        near_flip=outcome.jacobian.near_flip,
        near_loss_of_stability=outcome.jacobian.near_loss_of_stability,
        near_bifurcation=outcome.jacobian.near_bifurcation,
        notes=list(outcome.jacobian.notes),
    )
    ref = store.put_json(
        diagnostics,
        PutOptions(
            kind="foundry.feedback_jacobian_diagnostics",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.FeedbackJacobianDiagnostics", version="1.0"),
            inputs=[
                input_ref_from_artifact_ref(trace_ref, role="artifact.feedback_trace_ref"),
            ]
            + (
                [
                    input_ref_from_artifact_ref(
                        request.feedback_config_ref,
                        role="input.feedback_config_ref",
                    )
                ]
                if request.feedback_config_ref is not None
                else []
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=selected_profile,
    )
    return (
        FeedbackJacobianDiagnosticsRef.model_validate(ref.model_dump(mode="python"))
        if selected_profile
        else FeedbackJacobianDiagnosticsRef(artifact_id=ref.artifact_id)
    )


def _feedback_convergence_status(
    status: str,
) -> Literal[
    "converged",
    "max_iter_exceeded",
    "restarts_exhausted",
    "diverged",
    "oscillating",
    "stagnated",
    "failed",
]:
    """Retain only the existing convergence status vocabulary."""
    if status == "converged":
        return "converged"
    if status == "max_iter_exceeded":
        return "max_iter_exceeded"
    if status == "restarts_exhausted":
        return "restarts_exhausted"
    if status == "diverged":
        return "diverged"
    if status == "oscillating":
        return "oscillating"
    if status == "stagnated":
        return "stagnated"
    if status == "failed":
        return "failed"
    return "failed"


def _persist_feedback_convergence_certificate(
    store: ArtifactStore,
    *,
    outcome: SolveOutcome,
    request: ExecuteRequest,
    prepared: PreparedFeedbackConfig,
    trace_ref: FeedbackTraceRef,
    jacobian_ref: FeedbackJacobianDiagnosticsRef | None,
    selected_profile: bool = False,
) -> FeedbackConvergenceCertificateRef:
    final_record = outcome.trace[-1] if outcome.trace else None
    diagnostics = _sanitize_diagnostics(outcome.final_diagnostics)
    status = _feedback_convergence_status(outcome.status)
    certificate = FeedbackConvergenceCertificate(
        schema_version="1.0",
        status=status,
        converged=bool(outcome.converged),
        final_stage_alpha=float(final_record.stage_alpha) if final_record is not None else None,
        final_iteration=int(final_record.iteration) if final_record is not None else None,
        final_residual_norm=(
            None if outcome.final_residual_norm is None else float(outcome.final_residual_norm)
        ),
        final_step_norm=None if outcome.final_step_norm is None else float(outcome.final_step_norm),
        budget_gap=None if outcome.final_budget_gap is None else float(outcome.final_budget_gap),
        budget_tolerance=prepared.config.solver.budget_tolerance,
        multiple_fixed_points=bool(outcome.alternative_solutions)
        or bool(diagnostics.get("multiple_fixed_points", False)),
        oscillation_detected=bool(diagnostics.get("oscillation_detected", False)),
        divergence_detected=bool(diagnostics.get("divergence_detected", False)),
        stagnation_detected=bool(diagnostics.get("stagnation_detected", False)),
        near_bifurcation=bool(diagnostics.get("near_bifurcation", False)),
        notes=(
            ["feedback_mode:fixed_point"]
            + ([f"failure_reason:{outcome.failure_reason}"] if outcome.failure_reason else [])
        ),
    )
    inputs = [
        input_ref_from_artifact_ref(request.exec_plan_ref, role="exec_plan"),
        input_ref_from_artifact_ref(trace_ref, role="artifact.feedback_trace_ref"),
    ]
    if request.feedback_config_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                request.feedback_config_ref,
                role="input.feedback_config_ref",
            )
        )
    if jacobian_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                jacobian_ref,
                role="artifact.feedback_jacobian_diagnostics_ref",
            )
        )
    ref = store.put_json(
        certificate,
        PutOptions(
            kind="foundry.feedback_convergence_certificate",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.FeedbackConvergenceCertificate",
                version="1.0",
            ),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=selected_profile,
    )
    return (
        FeedbackConvergenceCertificateRef.model_validate(ref.model_dump(mode="python"))
        if selected_profile
        else FeedbackConvergenceCertificateRef(artifact_id=ref.artifact_id)
    )


def _persist_equilibrium_multiplicity_report(
    store: ArtifactStore,
    *,
    request: ExecuteRequest,
    report: EquilibriumMultiplicityReport,
    trace_ref: FeedbackTraceRef,
    jacobian_ref: FeedbackJacobianDiagnosticsRef | None,
    convergence_certificate_ref: FeedbackConvergenceCertificateRef,
    selected_profile: bool = False,
) -> EquilibriumMultiplicityReportRef:
    inputs = [
        input_ref_from_artifact_ref(request.exec_plan_ref, role="exec_plan"),
        input_ref_from_artifact_ref(trace_ref, role="artifact.feedback_trace_ref"),
        input_ref_from_artifact_ref(
            convergence_certificate_ref,
            role="artifact.feedback_convergence_certificate_ref",
        ),
    ]
    if request.feedback_config_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                request.feedback_config_ref,
                role="input.feedback_config_ref",
            )
        )
    if jacobian_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                jacobian_ref,
                role="artifact.feedback_jacobian_diagnostics_ref",
            )
        )
    ref = store.put_json(
        report,
        PutOptions(
            kind="foundry.equilibrium_multiplicity_report",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.EquilibriumMultiplicityReport",
                version="1.0",
            ),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=selected_profile,
    )
    return (
        EquilibriumMultiplicityReportRef.model_validate(ref.model_dump(mode="python"))
        if selected_profile
        else EquilibriumMultiplicityReportRef(artifact_id=ref.artifact_id)
    )


def _persist_feedback_result(
    store: ArtifactStore,
    *,
    request: ExecuteRequest,
    prepared: PreparedFeedbackConfig,
    exec_artifacts: ExecuteArtifacts | None,
    initial_feedback_state: FeedbackStateSnapshot,
    final_feedback_state: FeedbackStateSnapshot,
    final_feedback_diagnostics: Mapping[str, object],
    final_override_bundle_ref: ParameterOverrideBundleRef | None,
    trace_ref: FeedbackTraceRef,
    jacobian_ref: FeedbackJacobianDiagnosticsRef | None,
    convergence_certificate_ref: FeedbackConvergenceCertificateRef | None,
    multiplicity_report_ref: EquilibriumMultiplicityReportRef | None,
    status: str,
    converged: bool,
    failure_reason: str | None,
    alternative_solutions: tuple[AlternativeSolution, ...],
    notes: list[str],
) -> FeedbackResultRef:
    result = FeedbackSolveResult(
        schema_version="1.0",
        status=status,
        converged=converged,
        initial_state=initial_feedback_state,
        final_state=final_feedback_state,
        trace_ref=trace_ref,
        jacobian_diagnostics_ref=jacobian_ref,
        convergence_certificate_ref=convergence_certificate_ref,
        final_parameter_override_bundle_ref=final_override_bundle_ref,
        multiplicity_report_ref=multiplicity_report_ref,
        alternative_fixed_points=[
            FeedbackFixedPointCandidate(
                state=snapshot_from_vector(
                    prepared,
                    np.asarray(candidate.solution, dtype=float),
                    notes=list(candidate.notes),
                ),
                residual_norm=(
                    None if candidate.residual_norm is None else float(candidate.residual_norm)
                ),
                diagnostics=_sanitize_diagnostics(candidate.diagnostics),
                notes=list(candidate.notes),
            )
            for candidate in alternative_solutions
        ],
        failure_reason=failure_reason,
        final_diagnostics=_sanitize_diagnostics(final_feedback_diagnostics),
        notes=notes,
    )
    inputs = [
        input_ref_from_artifact_ref(request.exec_plan_ref, role="exec_plan"),
        input_ref_from_artifact_ref(trace_ref, role="artifact.feedback_trace_ref"),
    ]
    if exec_artifacts is not None:
        inputs.append(input_ref_from_artifact_ref(exec_artifacts.metrics_ref, role="metrics"))
    if request.feedback_config_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                request.feedback_config_ref,
                role="input.feedback_config_ref",
            )
        )
    if jacobian_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                jacobian_ref,
                role="artifact.feedback_jacobian_diagnostics_ref",
            )
        )
    if convergence_certificate_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                convergence_certificate_ref,
                role="artifact.feedback_convergence_certificate_ref",
            )
        )
    if final_override_bundle_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                final_override_bundle_ref,
                role="feedback.parameter_override_bundle",
            )
        )
    if multiplicity_report_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                multiplicity_report_ref,
                role="artifact.equilibrium_multiplicity_report_ref",
            )
        )
    ref = store.put_json(
        result,
        PutOptions(
            kind="foundry.feedback_result",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.FeedbackSolveResult", version="1.0"),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=request.return_selected_profile,
    )
    if request.return_selected_profile:
        return FeedbackResultRef.model_validate(ref.model_dump(mode="python"))
    return FeedbackResultRef(artifact_id=ref.artifact_id)


def _sanitize_diagnostics(values: Mapping[str, object]) -> dict[str, object]:
    sanitized: dict[str, object] = {}
    for key, value in values.items():
        sanitized[key] = _sanitize_value(value)
    return sanitized


def _sanitize_value(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, (np.floating, float)):
        return float(value)
    if isinstance(value, (np.integer, int)):
        return int(value)
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, np.ndarray):
        return [_sanitize_value(item) for item in value.tolist()]
    if isinstance(value, dict):
        return {str(key): _sanitize_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    return str(value)
