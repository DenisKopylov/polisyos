"""Bind selected candidate inputs to the actual compiled graph before dispatch."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    artifact_ref_identity_key,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    DataSnapshot,
    MethodOutputInputPortSource,
    ModelInputContext,
    ModelInputStepSubject,
    ProgramGraph,
    ProgramGraphInputInvocation,
    ProgramGraphRef,
    ResolvedInputBindingManifest,
    ResolvedMeasurementInput,
    SelectedEntityVectorSourceMeaning,
    SelectedVariableBindingRef,
    SemanticHorizonStepContext,
    load_model_input_obligation,
    load_model_input_obligation_set,
    persist_resolved_input_binding_manifest,
)
from polisyos.data_forge import read_api
from polisyos.foundry.data_plane import build_input_bindings, load_input_bindings
from polisyos.ir.trinity import TrinityBundle
from polisyos.runtime.quality.model_input_requirements import (
    derive_program_graph_input_interface,
    preflight_program_graph_inputs,
)
from polisyos.scientist.policy_design import PolicyCandidateSchema

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import ArtifactTenantContextInfo, CoreJSONArtifactStore
    from polisyos.core.contracts import (
        CompileRequest,
        CompileResult,
        DataSnapshotRef,
        ExecuteRequest,
        RegisteredSQLGraphInputSelection,
    )

_MEASUREMENT_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=4 * 1024 * 1024,
    max_depth=32,
    max_elements=100_000,
    max_manifest_bytes=512 * 1024,
)
_MEASUREMENT_BINDING_ID = "registered_sql_measurement"


class _CompiledGraphInput:
    """Reopen one actual compiler result in the worker that produced it."""

    def __init__(
        self,
        *,
        current_snapshot: Callable[[], DataSnapshotRef],
        tenant_context: ArtifactTenantContextInfo,
        run_id: str,
    ) -> None:
        self._current_snapshot = current_snapshot
        self._tenant_context = tenant_context
        self._run_id = run_id
        self._compiled: tuple[CompileRequest, CompileResult] | None = None
        self._prepared = False

    def capture_compiled(self, request: CompileRequest, result: CompileResult) -> None:
        """Retain the selected plan actually produced in this invocation."""
        if result.ok:
            if self._compiled is not None:
                raise ValueError("registered_sql_graph_input_compile_ambiguous")
            self._compiled = (request, result)

    def _open_compiled(
        self,
        store: CoreJSONArtifactStore,
        request: ExecuteRequest,
        *,
        derived_tenant_context: ArtifactTenantContextInfo | None,
    ) -> tuple[ProgramGraphRef, ProgramGraph, ArtifactRef]:
        """Read the single selected graph emitted by this invocation."""
        if (
            self._prepared
            or derived_tenant_context != self._tenant_context
            or request.schema_version != "1.0"
            or request.feedback_config_ref is not None
            or request.actuation_selection_ref is not None
            or request.parameter_override_bundle_ref is not None
            or request.observed_range_bundle_ref is not None
            or request.welfare_bound_mode != "ex_ante"
            or request.welfare_bound_required
            or request.exec_config.max_steps not in {None, 1}
        ):
            raise ValueError("registered_sql_graph_input_execution_profile_not_supported")
        if self._compiled is None:
            raise ValueError("registered_sql_graph_input_compile_not_established")
        compilation, result = self._compiled
        registry_ref = request.registry_bundle_ref
        graph_refs = [item.ref for item in result.derived_refs if item.role == "program_graph"]
        if (
            compilation.schema_version not in {"1.2", "1.3"}
            or (
                compilation.schema_version == "1.3"
                and (
                    compilation.preflight_report_ref is None
                    or compilation.preflight_report_ref.manifest_profile_sha256 is None
                )
            )
            or not compilation.return_selected_profile
            or registry_ref is None
            or not _same_selected_ref(compilation.registry_bundle_ref, registry_ref)
            or not _same_selected_ref(result.exec_plan_ref, request.exec_plan_ref)
            or len(graph_refs) != 1
        ):
            raise ValueError("registered_sql_graph_input_compiled_origin_mismatch")
        graph_ref = ProgramGraphRef.model_validate(graph_refs[0].model_dump())
        graph = validate_core_model_json_artifact(ProgramGraph, store, graph_ref)
        if not _same_selected_ref(graph.ir_ref, compilation.policy_ref):
            raise ValueError("registered_sql_graph_input_graph_profile_not_supported")
        return graph_ref, graph, registry_ref

    def _candidate_context(
        self, store: CoreJSONArtifactStore, trinity_ref: ArtifactRef
    ) -> ModelInputContext:
        edges = [
            edge
            for edge in store.get_manifest(trinity_ref).inputs
            if edge.role == "policy_candidate"
        ]
        if len(edges) != 1 or edges[0].manifest_profile_sha256 is None:
            raise ValueError("registered_sql_graph_input_candidate_origin_not_established")
        candidate_ref = ArtifactRef(
            artifact_id=edges[0].artifact_id,
            kind=PolicyCandidateSchema.ARTIFACT_KIND,
            media_type=PolicyCandidateSchema.ARTIFACT_MEDIA_TYPE,
            manifest_profile_sha256=edges[0].manifest_profile_sha256,
        )
        candidate = validate_core_model_json_artifact(PolicyCandidateSchema, store, candidate_ref)
        if candidate.trinity_bundle != validate_core_model_json_artifact(
            TrinityBundle, store, trinity_ref
        ):
            raise ValueError("registered_sql_graph_input_candidate_origin_mismatch")
        return ModelInputContext(
            run_id=self._run_id,
            candidate_id=candidate.candidate_id,
            candidate_content_hash=str(candidate_ref.artifact_id),
            design_problem_ref=str(trinity_ref.artifact_id),
            candidate_source_ref=candidate_ref,
        )


class RegisteredSQLGraphInput(_CompiledGraphInput):
    """Carry one job's explicit candidate selection across the stock Foundry compile."""

    def __init__(
        self,
        *,
        selection: RegisteredSQLGraphInputSelection,
        registered_sql_admission_ref: ArtifactRef,
        current_snapshot: Callable[[], DataSnapshotRef],
        tenant_context: ArtifactTenantContextInfo,
        run_id: str,
    ) -> None:
        self._selection = selection
        self._admission_ref = registered_sql_admission_ref
        super().__init__(
            current_snapshot=current_snapshot, tenant_context=tenant_context, run_id=run_id
        )

    def prepare_execution(
        self,
        store: CoreJSONArtifactStore,
        request: ExecuteRequest,
        *,
        derived_tenant_context: ArtifactTenantContextInfo | None,
    ) -> ExecuteRequest:
        """Extend the selected SQL predecessor with one verified semantic binding."""
        graph_ref, graph, registry_ref = self._open_compiled(
            store, request, derived_tenant_context=derived_tenant_context
        )
        if graph.schema_version != "0.3" or not any(
            isinstance(port, MethodOutputInputPortSource)
            for node in graph.nodes
            for port in (node.input_ports or {}).values()
        ):
            raise ValueError("registered_sql_graph_input_graph_profile_not_supported")
        predecessor = load_input_bindings(store, request.input_bindings_ref)
        snapshot_ref = self._current_snapshot()
        if (
            predecessor.schema_version != "1.1"
            or not _same_selected_ref(predecessor.data_snapshot_ref, snapshot_ref)
            or not _same_selected_ref(predecessor.registered_sql_admission_ref, self._admission_ref)
            or not _same_selected_ref(predecessor.registry_bundle_ref, registry_ref)
        ):
            raise ValueError("registered_sql_graph_input_predecessor_mismatch")
        interface_ref = derive_program_graph_input_interface(
            store,
            program_graph_ref=graph_ref,
            exec_plan_ref=request.exec_plan_ref,
            registry_bundle_ref=registry_ref,
        )
        if interface_ref is None:
            raise ValueError("registered_sql_graph_input_model_interface_missing")
        preflight = preflight_program_graph_inputs(
            store,
            interface_ref=interface_ref,
            program_graph_ref=graph_ref,
            exec_plan_ref=request.exec_plan_ref,
            registry_bundle_ref=registry_ref,
            input_bindings_ref=request.input_bindings_ref,
            context=self._candidate_context(store, graph.ir_ref),
            steps=(0,),
        )
        if len(preflight.obligation_refs) != 1:
            raise ValueError("registered_sql_graph_input_single_obligation_required")
        (obligation_ref,) = preflight.obligation_refs
        port = load_model_input_obligation(store, obligation_ref).port
        selection = self._selection
        if (
            port.port_id != selection.port_id
            or port.carrier != "state_path"
            or port.purpose != "initial_state"
            or port.physical_encoding is None
            or port.physical_encoding.shape
        ):
            raise ValueError("registered_sql_graph_input_scalar_port_not_established")
        occurrence_ref = read_api.catalog.materialize_registered_sql_measurement_occurrence(
            store,
            registered_sql_admission_ref=self._admission_ref,
            source_path=selection.source_path,
            source_definition_ref=selection.source_definition_ref,
            source_representation_ref=selection.source_representation_ref,
            source_scope=selection.source_scope,
            declared_release=selection.declared_release,
            read_limits=_MEASUREMENT_READ_LIMITS,
        )
        correspondence = read_api.catalog.assess_selected_measurement_to_model_candidate(
            store,
            occurrence_ref=occurrence_ref,
            source_definition_ref=selection.source_definition_ref,
            source_representation_ref=selection.source_representation_ref,
            model_interface_ref=_selected_ref(interface_ref),
            port_id=selection.port_id,
        )
        if correspondence.status != "candidate" or correspondence.correspondence_basis_ref is None:
            raise ValueError("registered_sql_graph_input_correspondence_not_established")
        resolved_ref = persist_resolved_input_binding_manifest(
            store,
            ResolvedInputBindingManifest(
                data_snapshot_ref=_selected_ref(snapshot_ref),
                model_input_obligation_set_ref=_selected_ref(preflight.obligation_set_ref),
                measurements=(
                    ResolvedMeasurementInput(
                        binding_id=_MEASUREMENT_BINDING_ID,
                        model_input_obligation_ref=_selected_ref(obligation_ref),
                        selected_occurrence_ref=occurrence_ref,
                        correspondence_ref=correspondence.correspondence_basis_ref,
                        source_path=selection.source_path,
                    ),
                ),
                retained_binding_ids=tuple(
                    rule.binding_id
                    for rule in predecessor.rules
                    if rule.target_slot_id in preflight.supplied_initial_slots
                ),
            ),
        )
        bindings = build_input_bindings(
            store,
            data_snapshot_ref=snapshot_ref,
            registry_bundle_ref=registry_ref,
            quality_report_ref=predecessor.quality_report_ref,
            registered_sql_admission_ref=self._admission_ref,
            resolved_binding_manifest_ref=resolved_ref,
            return_selected_profile=True,
        )
        if not _same_selected_ref(self._current_snapshot(), snapshot_ref):
            raise ValueError("registered_sql_graph_input_source_changed_before_dispatch")
        self._prepared = True
        return request.model_copy(
            update={
                "input_bindings_ref": bindings.input_bindings_ref,
                "return_selected_profile": True,
            }
        )


class CandidateVectorSelection(BaseModel):
    """Explicit source meanings for one candidate step, never a proof of origin."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal["1.0"]
    by_port: dict[str, SelectedEntityVectorSourceMeaning] = Field(min_length=1, max_length=32)


class CandidateVectorGraphInput(_CompiledGraphInput):
    """Select declared entity arrays after the candidate graph has been compiled."""

    def __init__(
        self,
        *,
        selection: CandidateVectorSelection,
        current_snapshot: Callable[[], DataSnapshotRef],
        tenant_context: ArtifactTenantContextInfo,
        run_id: str,
    ) -> None:
        super().__init__(
            current_snapshot=current_snapshot, tenant_context=tenant_context, run_id=run_id
        )
        self._sources = dict(selection.by_port)
        self._selected_step: (
            tuple[ProgramGraphInputInvocation, SemanticHorizonStepContext] | None
        ) = None

    def selected_step(self) -> tuple[ProgramGraphInputInvocation, SemanticHorizonStepContext]:
        """Return only the invocation derived from this worker's actual compiler result."""
        if not self._prepared or self._selected_step is None:
            raise ValueError("candidate_vector_dispatch_not_prepared")
        return self._selected_step

    def prepare_execution(
        self,
        store: CoreJSONArtifactStore,
        request: ExecuteRequest,
        *,
        derived_tenant_context: ArtifactTenantContextInfo | None,
    ) -> ExecuteRequest:
        """Recompute the entire port set and persist the selected, replayable manifest."""
        graph_ref, graph, registry_ref = self._open_compiled(
            store, request, derived_tenant_context=derived_tenant_context
        )
        if self._compiled is None or self._compiled[0].schema_version != "1.3":
            raise ValueError("candidate_vector_preflight_not_established")
        plan = self._compiled[0].method_execution_plan_ref
        if plan is None or plan.manifest_profile_sha256 is None:
            raise ValueError("candidate_vector_method_plan_not_selected")
        model = validate_core_model_json_artifact(TrinityBundle, store, graph.ir_ref).model_spec
        if model.time_semantics is None or model.time_semantics.step_count != 1:
            raise ValueError("candidate_vector_single_step_required")
        snapshot_ref = self._current_snapshot()
        predecessor = load_input_bindings(store, request.input_bindings_ref)
        if (
            predecessor.resolved_binding_manifest_ref is not None
            or predecessor.registered_sql_admission_ref is not None
            or not _same_selected_ref(predecessor.data_snapshot_ref, snapshot_ref)
            or not _same_selected_ref(predecessor.registry_bundle_ref, registry_ref)
            or not any(node.node_kind == "method" for node in graph.nodes)
        ):
            raise ValueError("candidate_vector_predecessor_mismatch")
        snapshot = validate_core_model_json_artifact(DataSnapshot, store, snapshot_ref)
        for meaning in self._sources.values():
            if not _same_selected_ref(
                meaning.source_descriptor.source_view_ref, snapshot.data_ref
            ) or not _same_selected_ref(meaning.source_registry_bundle_ref, registry_ref):
                raise ValueError("candidate_vector_source_view_mismatch")
        interface = derive_program_graph_input_interface(
            store,
            program_graph_ref=graph_ref,
            exec_plan_ref=request.exec_plan_ref,
            registry_bundle_ref=registry_ref,
        )
        if interface is None:
            raise ValueError("candidate_vector_interface_missing")
        preflight = preflight_program_graph_inputs(
            store,
            interface_ref=interface,
            program_graph_ref=graph_ref,
            exec_plan_ref=request.exec_plan_ref,
            registry_bundle_ref=registry_ref,
            input_bindings_ref=request.input_bindings_ref,
            context=self._candidate_context(store, graph.ir_ref),
            steps=(0,),
        )
        selected, obligations = load_model_input_obligation_set(store, preflight.obligation_set_ref)
        by_port = {
            item.port.port_id: ref
            for item, ref in zip(obligations, selected.obligation_refs, strict=True)
        }
        scopes = selected.required_step_scopes or ()
        if (
            len(by_port) != len(obligations)
            or set(self._sources) != set(by_port)
            or preflight.supplied_initial_slots
            or [(scope.port_id, scope.step) for scope in scopes]
            != [(key, 0) for key in sorted(by_port)]
        ):
            raise ValueError("candidate_vector_port_coverage_mismatch")
        manifest = read_api.catalog.prepare_registered_entity_vector_input_steps(
            store,
            data_snapshot_ref=snapshot_ref,
            obligation_set_ref=preflight.obligation_set_ref,
            source_inputs=tuple(
                (
                    ModelInputStepSubject(
                        model_input_obligation_ref=by_port[scope.port_id], step_scope=scope
                    ),
                    self._sources[scope.port_id],
                )
                for scope in scopes
            ),
            read_limits=_MEASUREMENT_READ_LIMITS,
        )
        bindings = build_input_bindings(
            store,
            data_snapshot_ref=snapshot_ref,
            registry_bundle_ref=registry_ref,
            quality_report_ref=predecessor.quality_report_ref,
            resolved_binding_manifest_ref=manifest,
            return_selected_profile=True,
        )
        # The snapshot is immutable. Re-enter the job owner to check that the
        # same worker lease still covers this dispatch after source replay.
        if not _same_selected_ref(self._current_snapshot(), snapshot_ref):
            raise ValueError("candidate_vector_worker_snapshot_mismatch")
        self._selected_step = (
            selected.invocation,
            SemanticHorizonStepContext(
                obligation_set_ref=preflight.obligation_set_ref,
                steps=selected.invocation.steps,
                step_index=0,
                replication_seed=request.exec_config.seed,
                previous_result_ref=None,
            ),
        )
        self._prepared = True
        return request.model_copy(
            update={
                "input_bindings_ref": bindings.input_bindings_ref,
                "return_selected_profile": True,
            }
        )


def _selected_ref(ref: ArtifactRef) -> SelectedVariableBindingRef:
    return SelectedVariableBindingRef.model_validate(ref.model_dump())


def _same_selected_ref(left: ArtifactRef | None, right: ArtifactRef | None) -> bool:
    return (
        left is not None
        and left.manifest_profile_sha256 is not None
        and right is not None
        and artifact_ref_identity_key(left) == artifact_ref_identity_key(right)
    )
