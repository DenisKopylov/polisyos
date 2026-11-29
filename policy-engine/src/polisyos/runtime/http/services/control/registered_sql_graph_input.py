"""Bind one currently admitted SQL measurement to the actual compiled candidate."""

from __future__ import annotations

from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJsonReadLimits,
    artifact_ref_identity_key,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts.foundry import ProgramGraph, ProgramGraphRef
from polisyos.core.contracts.method_input import MethodOutputInputPortSource
from polisyos.core.contracts.model_input_requirements import (
    ModelInputContext,
    load_model_input_obligation,
)
from polisyos.core.contracts.semantic_input_binding import (
    ResolvedInputBindingManifest,
    ResolvedMeasurementInput,
    persist_resolved_input_binding_manifest,
)
from polisyos.core.contracts.variable_binding import SelectedVariableBindingRef
from polisyos.data_forge import read_api
from polisyos.foundry.data_plane.bindings import build_input_bindings, load_input_bindings
from polisyos.ir.trinity import TrinityBundle
from polisyos.runtime.quality.model_input_requirements import (
    derive_program_graph_input_interface,
    preflight_program_graph_inputs,
)
from polisyos.scientist.policy_design.schema import PolicyCandidateSchema

if TYPE_CHECKING:
    from collections.abc import Callable

    from polisyos.core.artifacts import ArtifactTenantContextInfo
    from polisyos.core.artifacts.protocol import CoreJSONArtifactStore
    from polisyos.core.contracts.control import RegisteredSQLGraphInputSelection
    from polisyos.core.contracts.fabric import DataSnapshotRef
    from polisyos.core.contracts.foundry import CompileRequest, CompileResult, ExecuteRequest

_SQL_MEASUREMENT_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=4 * 1024 * 1024,
    max_depth=32,
    max_elements=100_000,
    max_manifest_bytes=512 * 1024,
)
_MEASUREMENT_BINDING_ID = "registered_sql_measurement"


class RegisteredSQLGraphInput:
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

    def prepare_execution(
        self,
        store: CoreJSONArtifactStore,
        request: ExecuteRequest,
        *,
        derived_tenant_context: ArtifactTenantContextInfo | None,
    ) -> ExecuteRequest:
        """Extend the selected SQL predecessor with one verified semantic binding."""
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
            compilation.schema_version != "1.2"
            or not compilation.return_selected_profile
            or registry_ref is None
            or not _same_selected_ref(compilation.registry_bundle_ref, registry_ref)
            or not _same_selected_ref(result.exec_plan_ref, request.exec_plan_ref)
            or len(graph_refs) != 1
        ):
            raise ValueError("registered_sql_graph_input_compiled_origin_mismatch")
        graph_ref = ProgramGraphRef.model_validate(graph_refs[0].model_dump())
        graph = validate_core_model_json_artifact(ProgramGraph, store, graph_ref)
        if (
            graph.schema_version != "0.3"
            or not _same_selected_ref(graph.ir_ref, compilation.policy_ref)
            or not any(
                isinstance(port, MethodOutputInputPortSource)
                for node in graph.nodes
                for port in (node.input_ports or {}).values()
            )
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
            read_limits=_SQL_MEASUREMENT_READ_LIMITS,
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


def _selected_ref(ref: ArtifactRef) -> SelectedVariableBindingRef:
    return SelectedVariableBindingRef.model_validate(ref.model_dump())


def _same_selected_ref(left: ArtifactRef | None, right: ArtifactRef | None) -> bool:
    return (
        left is not None
        and left.manifest_profile_sha256 is not None
        and right is not None
        and artifact_ref_identity_key(left) == artifact_ref_identity_key(right)
    )
