"""Fresh bounded registered SQL source-use projections for selected Foundry results."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from io import BytesIO
from typing import TYPE_CHECKING, Any, cast

from polisyos.core.artifacts import ArtifactRef, CoreJsonReadLimits, SchemaInfo
from polisyos.core.artifacts.canonical_profile import read_core_manifest_profile_bounded
from polisyos.core.artifacts.manifest import (
    ArtifactManifest,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.contracts.decision_validity import (
    RegisteredSQLAdmissionBinding,
    RegisteredSQLUseContract,
    SourceAdmissionCarrier,
    SourceCurrentUseProjection,
    source_admission_basis_digest,
)
from polisyos.core.contracts.fabric import DataSnapshotOwnerBound
from polisyos.core.contracts.foundry import (
    ExecPlan,
    FoundryInputBindings,
    MethodExecutionBundle,
    MethodExecutionOccurrence,
    ProgramGraph,
    SimulationResultRef,
)
from polisyos.core.contracts.runtime import (
    ExAnteSourceUseDebugView,
    GraphMethodExecutionSelection,
    RegisteredSQLGraphOccurrenceUse,
    RegisteredSQLGraphOutputUse,
    RegisteredSQLGraphSourceUseDebugView,
)
from polisyos.core.security import (
    AccessScope,
    get_current_access_scope_or_none,
    tenant_scope,
)
from polisyos.ir.kernel.slots import SlotRegistry
from polisyos.runtime.http.resilience import _require_runtime_ambient_ownership

if TYPE_CHECKING:
    from polisyos.core.artifacts.protocol import ArtifactStore
    from polisyos.core.contracts import ModelInputPort, ResolvedInputBindingManifest
    from polisyos.core.contracts.foundry import FoundryExecutionInputBasis
    from polisyos.runtime.http.services.control import ControlPlaneService
    from polisyos.runtime.http.services.run_index import IndexedRunRecord
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        _BoundedExecutionSourceReader,
        _ProjectionReadBudget,
        _VerifiedRestrictedExAnteCall,
    )


def _unknown(reason: str) -> ExAnteSourceUseDebugView:
    return ExAnteSourceUseDebugView(
        status="unknown",
        method_replay_status="verification_missing",
        limitations=(reason,),
    )


def _unknown_graph(reason: str) -> RegisteredSQLGraphSourceUseDebugView:
    return RegisteredSQLGraphSourceUseDebugView(status="unknown", limitations=(reason,))


_REGISTERED_SQL_STATE_VECTOR_CANDIDATE_NOTES = (
    "registered_sql_state_vector_candidate_only",
    "registered_sql_source_column_units_unverified",
    "registered_sql_population_coverage_unverified",
)


def _same(left: ArtifactRef, right: ArtifactRef) -> bool:
    return artifact_ref_identity_key(left) == artifact_ref_identity_key(right)


def _selected_terminal_graph_execution(
    store: ArtifactStore,
    *,
    control: ControlPlaneService,
    run: IndexedRunRecord,
    simulation_ref: ArtifactRef,
    tenant: str,
    cell: str,
    budget: _ProjectionReadBudget,
) -> GraphMethodExecutionSelection:
    """Reconcile the same complete job selection and strict terminal run bindings."""
    from polisyos.runtime.http.services.adapters.core_run import _terminal_workflow_output_refs

    manifest_ref = run.details.manifest_ref
    if manifest_ref is None:
        raise ValueError("terminal_manifest_missing")
    final_state, report, unscoped = _terminal_workflow_output_refs(
        store=store,
        run_dir=run.run_dir,
        run_id=run.run_id,
        tenant_id=tenant,
        cell_id=cell,
        expected_manifest_ref=manifest_ref,
        aggregate_read_budget=budget,
    )
    if (
        unscoped
        or run.experiment_state_ref is None
        or run.workflow_report_ref is None
        or not _same(final_state, run.experiment_state_ref)
        or not _same(report, run.workflow_report_ref)
    ):
        raise ValueError("terminal_finalization_not_established")
    selection = control.get_method_execution_selection(
        run_id=run.run_id,
        tenant_id=tenant,
        cell_id=cell,
        aggregate_read_budget=budget,
    )
    if (
        type(selection) is not GraphMethodExecutionSelection
        or not _same(selection.source_experiment_state_ref, final_state)
        or not _same(selection.simulation_result_ref, simulation_ref)
    ):
        raise ValueError("registered_sql_method_selection_not_established")
    return selection


def _registered_source_carrier(
    reader: _BoundedExecutionSourceReader,
    *,
    control: ControlPlaneService,
    source_ref: ArtifactRef,
    basis: FoundryExecutionInputBasis,
    tenant: str,
    cell: str,
) -> SourceAdmissionCarrier:
    """Reopen the canonical original owner materialization before reading current use."""
    _, binding, _, _ = reader.read_typed_model(RegisteredSQLAdmissionBinding, source_ref)
    materialization = binding.materialization
    carrier = binding.receipt.carrier
    if (
        carrier is None
        or (carrier.tenant_id, carrier.cell_id) != (tenant, cell)
        or not _same(materialization.snapshot_ref, basis.data_snapshot_ref)
        or not _same(carrier.snapshot_ref, basis.data_snapshot_ref)
    ):
        raise ValueError("registered_sql_carrier_basis_mismatch")
    _, use, _, _ = reader.read_typed_model(
        RegisteredSQLUseContract, materialization.registration.use_contract_ref
    )
    if (
        use.use_key != RegisteredSQLUseContract.FOUNDRY_SELECTED_BASIS_USE_KEY
        or use.selection_mode != "any_active"
    ):
        raise ValueError("registered_sql_use_not_supported")
    original = control._decision_validity_service.resolve_source_materialization_history(
        carrier, event_id=binding.receipt.event_id
    )
    if original != (binding.receipt, materialization, binding.expected_predecessor):
        raise ValueError("registered_sql_original_history_mismatch")
    return carrier


def _require_established_current_use(
    projection: SourceCurrentUseProjection, carrier: SourceAdmissionCarrier
) -> None:
    if (
        projection.status not in {"current", "withdrawn"}
        or projection.selection_checked
        or projection.basis_digest
        != source_admission_basis_digest((carrier,), require_selected=False)
        or (projection.status == "current" and projection.predicate_provenance != "recomputed")
    ):
        raise ValueError("registered_sql_current_use_not_established")


def _is_supported_restricted_graph(graph: ProgramGraph, *, method_node_id: str) -> bool:
    """Admit the compiler-derived empty housekeeping closure for one method.

    The completed-score owner separately replays the complete canonical graph
    and plan. This check narrows that graph to a method that cannot depend on a
    hidden mechanism, constraint, additional input or operation. The compiler
    owns housekeeping names and collision handling.
    """
    from polisyos.foundry.compile import build_method_housekeeping_nodes

    if len(graph.nodes) != 3:
        return False
    method = graph.nodes[0]
    housekeeping, edges = build_method_housekeeping_nodes(method)
    return (
        method.node_id == method_node_id
        and method.node_kind == "method"
        and method.mechanism_type is None
        and method.op is None
        and method.params_ref is None
        and len(method.inputs) == 2
        and set(method.inputs) == {"baseline", "scenario"}
        and method.outputs == []
        and graph.nodes == [method, *housekeeping]
        and graph.entrypoints == [method_node_id]
        and graph.edges == edges
    )


def _is_supported_restricted_execution_bundle(
    *,
    graph: ProgramGraph,
    bundle: MethodExecutionBundle,
    method_occurrence: MethodExecutionOccurrence,
) -> bool:
    """Require the one verified method and every successful compiler housekeeping step."""
    if (
        not _is_supported_restricted_graph(graph, method_node_id=method_occurrence.node_id)
        or len(bundle.occurrences) != len(graph.nodes)
        or method_occurrence.node_kind != "method"
        or method_occurrence.status != "succeeded"
        or method_occurrence.restricted_call_witness is None
        or method_occurrence.restricted_call_witness.status != "verified"
        or bundle.occurrences[0] != method_occurrence
    ):
        return False
    invocation_id = method_occurrence.invocation_id
    return all(
        occurrence.invocation_id == invocation_id
        and occurrence.plan_index == index
        and occurrence.node_id == node.node_id
        and occurrence.node_kind == node.node_kind
        and occurrence.status == "succeeded"
        for index, (occurrence, node) in enumerate(
            zip(bundle.occurrences, graph.nodes, strict=True)
        )
    )


def _require_bound_blob(
    store: ArtifactStore,
    *,
    state_ref: ArtifactRef,
    expected: bytes,
    budget: _ProjectionReadBudget,
) -> None:
    """Check the actual selected state bytes under one measured aggregate allowance."""
    from polisyos.core.artifacts.canonical_profile import CoreJsonReadBoundsRefusalError

    remaining = budget.remaining_bytes
    manifest_limit = min(budget.max_manifest_bytes, remaining // 4)
    if manifest_limit < 1 or len(expected) > remaining - 2 * manifest_limit:
        raise ValueError("registered_sql_bound_state_budget_exceeded")
    try:
        # StateSnapshot owns this binary child and its exact profile. NPZ is not
        # canonical JSON, so its genuine manifest has no canonical payload profile.
        selected = read_core_manifest_profile_bounded(
            store,
            state_ref,
            max_manifest_bytes=manifest_limit,
            allow_profile_absent=True,
        )
    except CoreJsonReadBoundsRefusalError as exc:
        measured = exc.observed_source_bytes
        if type(measured) is not int or measured < 0:
            budget.mark_source_usage_unestablished()
            raise ValueError("registered_sql_bound_state_usage_unavailable") from exc
        budget.account_refused_execution_source_bytes(measured)
        raise
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        budget.mark_source_usage_unestablished()
        raise
    measured = selected.observed_source_bytes
    if type(measured) is not int or measured < 0:
        budget.mark_source_usage_unestablished()
        raise ValueError("registered_sql_bound_state_usage_unavailable")
    budget.account_execution_source_bytes(measured)
    if (
        selected.effective_ref != state_ref
        or selected.manifest.kind != "foundry.state_blob"
        or selected.manifest.media_type != "application/x-npz"
        or selected.manifest.artifact_schema is not None
        or selected.manifest.canon is not None
        or selected.manifest.byte_size != len(expected)
    ):
        raise ValueError("registered_sql_bound_state_manifest_mismatch")
    remaining = budget.remaining_bytes
    if len(expected) > remaining - manifest_limit:
        raise ValueError("registered_sql_bound_state_budget_exceeded")
    try:
        attempt = store.open_member_bounded(
            state_ref,
            "blob",
            max_manifest_bytes=manifest_limit,
            expected_manifest_sha256=hashlib.sha256(selected.raw_manifest_bytes).hexdigest(),
            max_member_bytes=remaining - manifest_limit,
        )
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        budget.mark_source_usage_unestablished()
        raise
    try:
        with attempt as member:
            if member.member_size_bytes != len(expected):
                raise ValueError("registered_sql_bound_state_size_mismatch")
            offset = 0
            while offset < len(expected):
                part = member.read(min(1024 * 1024, len(expected) - offset))
                if not part or part != expected[offset : offset + len(part)]:
                    raise ValueError("registered_sql_bound_state_bytes_mismatch")
                offset += len(part)
            if member.read(1):
                raise ValueError("registered_sql_bound_state_size_mismatch")
    except Exception as exc:
        # Core's attempt object retains exact partial usage even if enter,
        # transfer, semantic comparison or context exit refuses.
        usage = getattr(attempt, "usage", None)
        observed = getattr(usage, "observed_source_bytes", None)
        if type(observed) is not int or observed < 0:
            budget.mark_source_usage_unestablished()
            raise ValueError("registered_sql_bound_state_usage_unavailable") from exc
        budget.account_refused_execution_source_bytes(observed)
        raise
    usage = getattr(attempt, "usage", None)
    observed = getattr(usage, "observed_source_bytes", None)
    if type(observed) is not int or observed < 0:
        budget.mark_source_usage_unestablished()
        raise ValueError("registered_sql_bound_state_usage_unavailable")
    # Account the actual transfer before semantic receipt checks can refuse it.
    budget.account_execution_source_bytes(observed)
    manifest_bytes = member.observed_manifest_verification_bytes
    payload_bytes = member.observed_payload_bytes
    if (
        type(manifest_bytes) is not int
        or type(payload_bytes) is not int
        or manifest_bytes < 0
        or payload_bytes != len(expected)
        or observed != manifest_bytes + payload_bytes
        or member.payload_integrity_verified is not True
    ):
        raise ValueError("registered_sql_bound_state_integrity_not_established")


def _reconcile_selected_sql_inputs(
    store: ArtifactStore,
    *,
    basis: FoundryExecutionInputBasis,
    graph: ProgramGraph | None = None,
    call: _VerifiedRestrictedExAnteCall,
    budget: _ProjectionReadBudget,
    candidate_notes_collector: list[str] | None = None,
) -> None:
    """Replay the consumed rows and compare the real captured method arrays."""
    import numpy as np

    from polisyos.core.contracts.fabric import FabricBridgeDataSnapshotLineage
    from polisyos.core.contracts.foundry import StateSnapshot
    from polisyos.foundry.data_plane.bindings import _recompute_registered_sql_state
    from polisyos.scientist.adapters import parse_data_view_request
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        MAX_METHOD_METRIC_SOURCE_BYTES,
        _BoundedExecutionSourceReader,
        _read_bounded_method_metric_artifact,
        _selected_ref,
    )

    reader = _BoundedExecutionSourceReader(cast("Any", store), budget)
    bindings_manifest, bindings, _, _ = reader.read_typed_model(
        FoundryInputBindings, basis.input_bindings_ref
    )
    _, snapshot, _, _ = reader.read_typed_model(DataSnapshotOwnerBound, basis.data_snapshot_ref)
    slot_ref = basis.binding_registry_members.slot_registry
    slot_manifest, slots, _, _ = reader.read_typed_model(SlotRegistry, slot_ref)
    if (
        slot_ref.kind != "ir.slot_registry"
        or slot_manifest.artifact_schema
        != SchemaInfo(name="polisyos.ir.kernel.SlotRegistry", version="1.0")
        or not _same(bindings.data_snapshot_ref, basis.data_snapshot_ref)
        or not _same(bindings.bound_state_snapshot_ref, basis.bound_state_snapshot_ref)
    ):
        raise ValueError("registered_sql_replay_input_identity_mismatch")
    payload_ref = _selected_ref(snapshot.data_ref, kind="fabric.tabular_payload")
    payload = _read_bounded_method_metric_artifact(
        cast("Any", store),
        ref=payload_ref,
        max_bytes=MAX_METHOD_METRIC_SOURCE_BYTES,
        read_budget=budget,
    )
    lineage = snapshot.source_lineage
    if (
        not isinstance(lineage, FabricBridgeDataSnapshotLineage)
        or payload.manifest.kind != "fabric.tabular_payload"
        or payload.manifest.media_type != "application/json"
        or payload.manifest.artifact_schema
        != SchemaInfo(name="polisyos.fabric.TabularPayload", version="1.0")
        or payload.manifest.inputs
        != [
            input_ref_from_artifact_ref(lineage.data_view_request_ref, role="data_view_request_ref")
        ]
    ):
        raise ValueError("registered_sql_replay_payload_mismatch")
    request_ref = _selected_ref(lineage.data_view_request_ref, kind="ir.data_view_request")
    request = _read_bounded_method_metric_artifact(
        cast("Any", store),
        ref=request_ref,
        max_bytes=MAX_METHOD_METRIC_SOURCE_BYTES,
        read_budget=budget,
    )
    if request.manifest.artifact_schema != SchemaInfo(
        name="polisyos.ir.DataViewRequest", version="1.0"
    ):
        raise ValueError("registered_sql_replay_request_schema_mismatch")
    parse_data_view_request(request.value)
    encoded, entry_count = _recompute_registered_sql_state(
        cast("Any", store),
        snapshot=snapshot,
        payload=payload.value,
        slot_registry=slots,
        rules=bindings.rules,
    )
    state_manifest, state, _, _ = reader.read_typed_model(
        StateSnapshot, basis.bound_state_snapshot_ref
    )
    expected_inputs = [
        input_ref_from_artifact_ref(basis.data_snapshot_ref, role="input.data_snapshot_ref"),
        input_ref_from_artifact_ref(basis.binding_registry_ref, role="input.registry_bundle_ref"),
        input_ref_from_artifact_ref(state.state_ref, role="state_blob"),
    ]
    if (
        state.schema_version != "2.2"
        or state.checksum_sha256 != hashlib.sha256(encoded).hexdigest()
        or state.state_ref.artifact_id.hex != state.checksum_sha256
        or state.entry_count != entry_count
        or state.lineage_inputs != expected_inputs
        or state_manifest.inputs != expected_inputs
    ):
        raise ValueError("registered_sql_replay_state_mismatch")
    _require_bound_blob(store, state_ref=state.state_ref, expected=encoded, budget=budget)
    if bindings.schema_version == "1.3" and bindings.resolved_binding_manifest_ref is not None:
        from polisyos.core.contracts import ResolvedInputBindingManifest

        resolved_manifest, resolved, _, _ = reader.read_typed_model(
            ResolvedInputBindingManifest, bindings.resolved_binding_manifest_ref
        )
        if resolved.schema_version == "5.0":
            selected_graph = graph
            if selected_graph is None:
                _, selected_graph, _, _ = reader.read_typed_model(
                    ProgramGraph, basis.program_graph_ref
                )
            _reconcile_selected_sql_state_vectors(
                reader=reader,
                basis=basis,
                bindings_manifest=bindings_manifest,
                bindings=bindings,
                resolved_manifest=resolved_manifest,
                resolved=resolved,
                payload=payload.value,
                slots=slots,
                graph=selected_graph,
                call=call,
                encoded=encoded,
            )
            if candidate_notes_collector is not None:
                candidate_notes_collector.extend(_REGISTERED_SQL_STATE_VECTOR_CANDIDATE_NOTES)
            return
    captured = call.input_values
    if tuple(item.slot_id for item in captured) != ("baseline", "scenario") or not {
        "baseline",
        "scenario",
    }.issubset({rule.target_slot_id for rule in bindings.rules}):
        raise ValueError("registered_sql_replay_input_inventory_mismatch")
    with np.load(BytesIO(encoded), allow_pickle=False) as state_arrays:
        for item in captured:
            slot = slots.slots.get(item.slot_id)
            path = slot.state_path if slot is not None else None
            if not path or path not in state_arrays:
                raise ValueError("registered_sql_replay_input_path_missing")
            value = state_arrays[path]
            if (
                value.dtype.str != item.dtype
                or tuple(value.shape) != item.shape
                or value.tobytes(order="C")
                != np.asarray(item.values, dtype=value.dtype).reshape(item.shape).tobytes(order="C")
            ):
                raise ValueError("registered_sql_replay_method_input_mismatch")


def _selected_sql_method_inputs(
    graph: ProgramGraph, node_id: str, ports: Mapping[str, ModelInputPort]
) -> dict[str, str]:
    """Bind each selected obligation to exactly one actual method input."""
    method_nodes = [node for node in graph.nodes if node.node_kind == "method"]
    if len(method_nodes) != 1 or method_nodes[0].node_id != node_id:
        raise ValueError("registered_sql_state_vector_single_method_required")
    input_ports = method_nodes[0].input_ports
    if not isinstance(input_ports, Mapping) or not input_ports or len(input_ports) != len(ports):
        raise ValueError("registered_sql_state_vector_graph_ports_not_established")
    slots: dict[str, str] = {}
    for binding_id, port in ports.items():
        matches = [
            slot_id
            for slot_id, source in input_ports.items()
            if source.source_kind == "registry_slot" and source.slot_id == port.slot_id
        ]
        if len(matches) != 1:
            raise ValueError("registered_sql_state_vector_graph_binding_mismatch")
        slots[binding_id] = matches[0]
    if set(slots.values()) != set(input_ports):
        raise ValueError("registered_sql_state_vector_graph_binding_mismatch")
    return slots


def _reconcile_selected_sql_state_vectors(
    *,
    reader: _BoundedExecutionSourceReader,
    basis: FoundryExecutionInputBasis,
    bindings_manifest: ArtifactManifest,
    bindings: FoundryInputBindings,
    resolved_manifest: ArtifactManifest,
    resolved: ResolvedInputBindingManifest,
    slots: SlotRegistry,
    graph: ProgramGraph,
    call: _VerifiedRestrictedExAnteCall,
    payload: object,
    encoded: bytes,
) -> None:
    """Reopen keyed SQL rows and prove they match the axis and actual method call."""
    import numpy as np

    from polisyos.core.contracts import (
        ResolvedInputBindingManifest,
        SelectedEntityAxis,
        load_model_input_obligation_set,
        load_program_graph_input_interface,
    )
    from polisyos.foundry.data_plane import (
        align_registered_sql_state_vector_rows_to_axis,
        verify_registered_sql_state_vector_axis,
    )
    from polisyos.foundry.data_plane.bindings import require_resolved_input_binding_manifest_edge
    from polisyos.ir.kernel.slots import SlotScope, SlotValueType
    from polisyos.ir.trinity import TrinityBundle

    if (
        bindings.schema_version != "1.3"
        or bindings.resolved_binding_manifest_ref is None
        or bindings.registered_sql_admission_ref is None
        or resolved.schema_version != "5.0"
        or not _same(bindings.data_snapshot_ref, basis.data_snapshot_ref)
        or not _same(bindings.bound_state_snapshot_ref, basis.bound_state_snapshot_ref)
        or not _same(bindings.registered_sql_admission_ref, basis.registered_sql_admission_ref)
        or not _same(resolved.data_snapshot_ref, basis.data_snapshot_ref)
        or not resolved.sql_state_vectors
        or resolved.measurements
        or resolved.derivations
        or resolved.method_input_steps
        or resolved.entity_vector_steps
        or resolved.retained_binding_ids
        or not set(_REGISTERED_SQL_STATE_VECTOR_CANDIDATE_NOTES).issubset(bindings.notes)
    ):
        raise ValueError("registered_sql_state_vector_profile_not_established")
    require_resolved_input_binding_manifest_edge(bindings, bindings_manifest)
    # Validate the manifest and model from the same bounded, profile-selected read.
    if resolved_manifest.artifact_schema != SchemaInfo(
        name=ResolvedInputBindingManifest.ARTIFACT_SCHEMA_NAME, version="5.0"
    ):
        raise ValueError("registered_sql_state_vector_manifest_profile_mismatch")
    resolved.require_lineage(resolved_manifest)

    rows = resolved.sql_state_vectors
    rules = tuple(bindings.rules)
    if (
        tuple(row.binding_id for row in rows) != tuple(sorted(row.binding_id for row in rows))
        or tuple(rule.binding_id for rule in rules)
        != tuple(sorted(rule.binding_id for rule in rules))
        or tuple(row.binding_id for row in rows) != tuple(rule.binding_id for rule in rules)
        or not rules
        or any(
            row.source_path != rule.source_path
            or row.entity_id_source_path != rule.entity_id_source_path
            for row, rule in zip(rows, rules, strict=True)
        )
    ):
        raise ValueError("registered_sql_state_vector_rule_inventory_mismatch")

    semantic_store = reader.semantic_input_reader()
    obligation_set, obligations = load_model_input_obligation_set(
        semantic_store, resolved.model_input_obligation_set_ref
    )
    interface = load_program_graph_input_interface(
        semantic_store, obligation_set.invocation.interface_ref
    )
    _, trinity, _, _ = reader.read_typed_model(TrinityBundle, basis.trinity_bundle_ref)
    declaration_ref = trinity.model_spec.model_input_port_declaration_ref
    if (
        interface.schema_version != "1.3"
        or interface.trinity_bundle_ref is None
        or interface.declaration_ref is None
        or declaration_ref is None
        or not _same(graph.ir_ref, basis.trinity_bundle_ref)
        or not _same(interface.trinity_bundle_ref, basis.trinity_bundle_ref)
        or not _same(interface.declaration_ref, declaration_ref)
    ):
        raise ValueError("registered_sql_state_vector_selected_model_mismatch")
    selected_refs = tuple(artifact_ref_identity_key(row.model_input_obligation_ref) for row in rows)
    set_refs = tuple(artifact_ref_identity_key(ref) for ref in obligation_set.obligation_refs)
    if (
        len(set(selected_refs)) != len(selected_refs)
        or len(set_refs) != len(selected_refs)
        or set(set_refs) != set(selected_refs)
        or not _same(obligation_set.invocation.program_graph_ref, basis.program_graph_ref)
        or not _same(obligation_set.invocation.exec_plan_ref, basis.exec_plan_ref)
        or not _same(obligation_set.invocation.registry_bundle_ref, basis.runtime_registry_ref)
        or obligation_set.invocation.steps != (basis.effective_step,)
    ):
        raise ValueError("registered_sql_state_vector_obligation_set_mismatch")
    obligations_by_ref = {
        artifact_ref_identity_key(ref): obligation
        for ref, obligation in zip(obligation_set.obligation_refs, obligations, strict=True)
    }
    ports: dict[str, ModelInputPort] = {}
    for row, rule in zip(rows, rules, strict=True):
        obligation = obligations_by_ref.get(
            artifact_ref_identity_key(row.model_input_obligation_ref)
        )
        if (
            obligation is None
            or not _same(obligation.program_graph_ref, basis.program_graph_ref)
            or not _same(obligation.exec_plan_ref, basis.exec_plan_ref)
            or not _same(obligation.registry_bundle_ref, basis.runtime_registry_ref)
            or obligation.port.port_id != row.port_id
            or obligation.port.carrier != "state_path"
            or obligation.port.purpose != "initial_state"
            or obligation.port.slot_id != rule.target_slot_id
            or obligation.port.state_path is None
            or obligation.port.entity_axis_ref is None
            or obligation.port.physical_encoding is None
        ):
            raise ValueError("registered_sql_state_vector_obligation_port_mismatch")
        slot = slots.slots.get(obligation.port.slot_id)
        if (
            slot is None
            or slot.scope != SlotScope.PER_AGENT
            or slot.value_type != SlotValueType.DECIMAL
            or slot.state_path != obligation.port.state_path
            or slot.dtype != obligation.port.physical_encoding.dtype
            or slot.shape != ["n_agents"]
        ):
            raise ValueError("registered_sql_state_vector_slot_profile_mismatch")
        ports[row.binding_id] = obligation.port

    axis_refs = tuple(artifact_ref_identity_key(port.entity_axis_ref) for port in ports.values())
    if not axis_refs or len(set(axis_refs)) != 1:
        raise ValueError("registered_sql_state_vector_axis_reference_mismatch")
    axis_ref = next(port.entity_axis_ref for port in ports.values())
    axis_manifest, axis, _, _ = reader.read_typed_model(SelectedEntityAxis, axis_ref)
    if axis_manifest.artifact_schema != SelectedEntityAxis.ARTIFACT_SCHEMA:
        raise ValueError("registered_sql_state_vector_axis_schema_mismatch")
    if any(member.kind != "integer" or type(member.value) is not int for member in axis.members):
        raise ValueError("registered_sql_state_vector_axis_integer_members_required")
    axis_ids = tuple(member.value for member in axis.members)
    aligned = align_registered_sql_state_vector_rows_to_axis(payload, rules, axis_ids)
    verify_registered_sql_state_vector_axis(aligned, ports, axis, axis_ref=axis_ref)

    input_slot_by_binding = _selected_sql_method_inputs(graph, call.occurrence.node_id, ports)
    captured_by_slot = {item.slot_id: item for item in call.input_values}
    if len(captured_by_slot) != len(call.input_values) or set(
        input_slot_by_binding.values()
    ) != set(captured_by_slot):
        raise ValueError("registered_sql_state_vector_capture_inventory_mismatch")

    with np.load(BytesIO(encoded), allow_pickle=False) as arrays:
        if "agents.agent_id" not in arrays:
            raise ValueError("registered_sql_state_vector_state_axis_missing")
        state_ids = np.asarray(arrays["agents.agent_id"])
        expected_ids = np.asarray(axis_ids, dtype=np.int32)
        if (
            state_ids.dtype != expected_ids.dtype
            or state_ids.shape != expected_ids.shape
            or state_ids.tobytes(order="C") != expected_ids.tobytes(order="C")
        ):
            raise ValueError("registered_sql_state_vector_state_axis_mismatch")
        for row in rows:
            port = ports[row.binding_id]
            path = port.state_path
            if path is None or path not in arrays:
                raise ValueError("registered_sql_state_vector_state_path_missing")
            state_values = np.asarray(arrays[path])
            aligned.verify_materialized_values(row.binding_id, port, state_values)
            captured = captured_by_slot[input_slot_by_binding[row.binding_id]]
            captured_values = np.asarray(captured.values, dtype=state_values.dtype).reshape(
                captured.shape
            )
            if (
                state_values.shape != (axis.cardinality,)
                or captured.dtype != state_values.dtype.str
                or captured.shape != state_values.shape
                or captured_values.tobytes(order="C") != state_values.tobytes(order="C")
            ):
                raise ValueError("registered_sql_state_vector_dispatch_value_mismatch")


def read_registered_sql_source_use(
    *,
    store: ArtifactStore,
    control: ControlPlaneService,
    run: IndexedRunRecord,
    simulation_ref: ArtifactRef,
    _aggregate_read_budget: _ProjectionReadBudget | None = None,
    _candidate_notes_collector: list[str] | None = None,
) -> ExAnteSourceUseDebugView:
    """Recompute one profile and query the installed C105 owner at every read.

    The shared counter covers selected CAS transfers and strict terminal-trace
    bytes. C105 owner-state root/trie, CAS ownership-index and guard metadata,
    database, external SQL, and other OS I/O remain outside that counter; this
    is not a whole-request I/O bound.
    """
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        _admit_execution_source_candidate,
        _BoundedExecutionSourceReader,
        _MethodMetricSourceTuple,
        _ProjectionReadBudget,
    )

    tenant, cell = run.details.tenant_id, run.details.cell_id
    scope = get_current_access_scope_or_none()
    if (
        not isinstance(scope, AccessScope)
        or not tenant
        or not cell
        or (scope.tenant_id, scope.cell_id) != (tenant, cell)
    ):
        return _unknown("registered_sql_caller_scope_not_established")
    owner = control._decision_validity_service
    if not tenant or not cell or owner is None or owner._store is not store:
        return _unknown("registered_sql_owner_or_scope_not_established")
    aggregate_budget = _aggregate_read_budget or _ProjectionReadBudget()
    try:
        _require_runtime_ambient_ownership(store)
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            selection = _selected_terminal_graph_execution(
                store,
                control=control,
                run=run,
                simulation_ref=simulation_ref,
                tenant=tenant,
                cell=cell,
                budget=aggregate_budget,
            )
            calls: list[Any] = []
            score = control.read_current_completed_ex_ante_candidate_score(
                run_id=run.run_id,
                tenant_id=tenant,
                cell_id=cell,
                require_restricted_exante_call_witness=True,
                restricted_exante_call_collector=calls,
                aggregate_read_budget=aggregate_budget,
            )
            if score.status != "selected" or len(calls) != 1:
                raise ValueError("registered_sql_method_replay_not_established")
            call = calls[0]
            source = _MethodMetricSourceTuple(
                job_id=selection.job_id,
                run_id=selection.run_id,
                attempt=selection.attempt,
                method_result_ref=None,
                simulation_result_ref=selection.simulation_result_ref,
                method_execution_bundle_ref=selection.method_execution_bundle_ref,
                method_metric_binding_set_ref=selection.method_metric_binding_set_ref,
            )
            budget = _ProjectionReadBudget(parent=aggregate_budget)
            bases: list[Any] = []
            _admit_execution_source_candidate(
                cast("Any", store),
                source_tuple=source,
                read_budget=budget,
                comparison_basis_collector=bases,
            )
            if len(bases) != 1 or bases[0].registered_sql_admission_ref is None:
                raise ValueError("registered_sql_selected_basis_missing")
            basis = bases[0]
            reader = _BoundedExecutionSourceReader(cast("Any", store), budget)
            _, graph, _, _ = reader.read_typed_model(ProgramGraph, basis.program_graph_ref)
            _, bundle, _, _ = reader.read_typed_model(
                MethodExecutionBundle, selection.method_execution_bundle_ref
            )
            if (
                not _is_supported_restricted_execution_bundle(
                    graph=graph,
                    bundle=bundle,
                    method_occurrence=call.occurrence,
                )
                or call.occurrence.dispatch is None
                or call.occurrence.dispatch.input_state_source_ref is None
                or not _same(
                    call.occurrence.dispatch.input_state_source_ref,
                    basis.base_state_snapshot_ref,
                )
            ):
                raise ValueError("registered_sql_restricted_graph_not_established")
            _reconcile_selected_sql_inputs(
                store,
                basis=basis,
                graph=graph,
                call=call,
                budget=budget,
                candidate_notes_collector=_candidate_notes_collector,
            )
            source_ref = basis.registered_sql_admission_ref
            carrier = _registered_source_carrier(
                reader,
                control=control,
                source_ref=source_ref,
                basis=basis,
                tenant=tenant,
                cell=cell,
            )
            projection = owner.read_source_current_use(
                (carrier,),
                require_selected=False,
                read_budget=_ProjectionReadBudget(parent=aggregate_budget),
            )
            _require_established_current_use(projection, carrier)
            # The exact restricted execution basis must be independently
            # re-entered for this one source-use consumer. It grants no numeric,
            # legal, publication, or unrelated scorecard authority.
            from polisyos.runtime.quality.owned_execution_identity import (
                assert_debug_execution_input_identity,
                issue_debug_execution_input_identity,
            )

            closure, verified = issue_debug_execution_input_identity(
                control=control,
                run_id=run.run_id,
                simulation_ref=simulation_ref,
                aggregate_read_budget=aggregate_budget,
            )
            assert_debug_execution_input_identity(closure, verified)
            # The source could be withdrawn during bounded identity replay.
            # Re-read its current owner generation at the final emission point.
            current_projection = owner.read_source_current_use(
                (carrier,),
                require_selected=False,
                read_budget=_ProjectionReadBudget(parent=aggregate_budget),
            )
            if current_projection.model_dump(exclude={"checked_at"}) != projection.model_dump(
                exclude={"checked_at"}
            ):
                raise ValueError("registered_sql_current_use_changed_during_identity_replay")
            if (
                control.get_method_execution_selection(
                    run_id=run.run_id,
                    tenant_id=tenant,
                    cell_id=cell,
                    aggregate_read_budget=aggregate_budget,
                )
                != selection
            ):
                raise ValueError("registered_sql_selection_changed_during_read")
            if not aggregate_budget.source_usage_established:
                raise ValueError("registered_sql_source_transfer_usage_not_established")
            return ExAnteSourceUseDebugView(
                status=projection.status,
                method_replay_status="verified",
                source_basis_ref=source_ref,
                method_execution_bundle_ref=selection.method_execution_bundle_ref,
                input_capture_ref=call.input_capture_ref,
                owner_current_use=projection,
                recomputed_mean_change=(
                    float(call.output_payload.value) if projection.status == "current" else None
                ),
            )
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return _unknown("registered_sql_source_use_not_established")


def _read_registered_graph_occurrences(
    reader: _BoundedExecutionSourceReader,
    *,
    basis: FoundryExecutionInputBasis,
    selection: GraphMethodExecutionSelection,
    projection: SourceCurrentUseProjection,
) -> tuple[RegisteredSQLGraphOccurrenceUse, ...]:
    """Join the bound SQL scalar and verified method transfers to actual dispatch."""
    import numpy as np

    from polisyos.core.contracts import ResolvedInputBindingManifest
    from polisyos.core.registry import load_registry_bundle_content
    from polisyos.foundry.data_plane import (
        read_selected_method_output_value,
        selected_tensor_value_sha256,
    )
    from polisyos.foundry.execute import get_state_path, load_state_snapshot

    _, bindings, _, _ = reader.read_typed_model(FoundryInputBindings, basis.input_bindings_ref)
    _, graph, _, _ = reader.read_typed_model(ProgramGraph, basis.program_graph_ref)
    _, plan, _, _ = reader.read_typed_model(ExecPlan, basis.exec_plan_ref)
    _, bundle, _, _ = reader.read_typed_model(
        MethodExecutionBundle, selection.method_execution_bundle_ref
    )
    if (
        basis.execution_mode != "single_step"
        or basis.effective_step != 0
        or basis.parameter_override_bundle_ref is not None
        or basis.actuation_selection_ref is not None
        or basis.observed_range_bundle_ref is not None
        or not _same(basis.runtime_registry_ref, basis.binding_registry_ref)
        or not _same(basis.runtime_registry_ref, basis.compile_registry_ref)
        or not _same(basis.base_state_snapshot_ref, bindings.bound_state_snapshot_ref)
        or bindings.schema_version != "1.3"
        or bindings.resolved_binding_manifest_ref is None
        or len(bindings.rules) != 1
        or graph.schema_version != "0.3"
        or bundle.schema_version not in {"1.3", "1.4"}
        or not _same(bundle.method_metric_binding_set_ref, selection.method_metric_binding_set_ref)
    ):
        raise ValueError("registered_sql_graph_source_profile_not_supported")
    _, resolved, _, _ = reader.read_typed_model(
        ResolvedInputBindingManifest, bindings.resolved_binding_manifest_ref
    )
    (bound_rule,) = bindings.rules
    if (
        resolved.schema_version != "1.0"
        or len(resolved.measurements) != 1
        or resolved.retained_binding_ids
        or resolved.measurements[0].binding_id != bound_rule.binding_id
        or resolved.measurements[0].source_path != bound_rule.source_path
    ):
        raise ValueError("registered_sql_graph_single_scalar_binding_required")

    nodes = {node.node_id: node for node in graph.nodes}
    ordered = [nodes[node_id] for node_id in plan.order]
    method_nodes = ordered[:-2]
    operations = ordered[-2:]
    if (
        len(ordered) != len(nodes)
        or len({node.node_id for node in ordered}) != len(nodes)
        or not method_nodes
        or any(
            node.node_kind != "method"
            or node.outputs
            or node.params_ref is not None
            or node.method_params
            or node.input_ports is None
            for node in method_nodes
        )
        or any(node.node_kind != "op" or node.op is None for node in operations)
        or [(node.op.op_kind, node.op.params) for node in operations if node.op is not None]
        != [("merge_state", {}), ("check_constraints", {"constraint_ids": []})]
        or len(bundle.occurrences) != len(ordered)
        or len({row.invocation_id for row in bundle.occurrences}) != 1
        or any(
            row.node_id != node.node_id
            or row.node_kind != node.node_kind
            or row.plan_index != index
            or row.status != "succeeded"
            for index, (node, row) in enumerate(zip(ordered, bundle.occurrences, strict=True))
        )
    ):
        raise ValueError("registered_sql_graph_occurrences_not_closed")

    semantic_reader = reader.semantic_input_reader()
    semantic_store = cast("Any", semantic_reader)
    registry = load_registry_bundle_content(semantic_store, basis.runtime_registry_ref)
    bound_path = registry.slot_registry.slots[bound_rule.target_slot_id].state_path
    if bound_path is None:
        raise ValueError("registered_sql_graph_bound_state_path_missing")
    state = load_state_snapshot(semantic_store, snapshot_ref=basis.base_state_snapshot_ref)
    stock = np.asarray(get_state_path(state, bound_path))
    if stock.shape != () or stock.dtype.kind != "f" or not np.isfinite(stock.item()):
        raise ValueError("registered_sql_graph_bound_stock_not_scalar")
    stock_digest = selected_tensor_value_sha256(stock.dtype, stock.shape, stock.tobytes(order="C"))
    output_limits = CoreJsonReadLimits(1024 * 1024, 24, 32768, 64 * 1024)
    parent_occurrences: dict[str, set[str]] = {}
    for transfer in bundle.method_output_consumptions or ():
        parent_occurrences.setdefault(transfer.consumer_occurrence_id, set()).add(
            transfer.producer_occurrence_id
        )

    affected_ids: set[str] = set()
    observed_ids: set[str] = set()
    rows: list[RegisteredSQLGraphOccurrenceUse] = []
    for node, occurrence in zip(method_nodes, bundle.occurrences[: len(method_nodes)], strict=True):
        dispatch = occurrence.dispatch
        input_ports = node.input_ports
        parents = parent_occurrences.get(occurrence.occurrence_id, set())
        if (
            dispatch is None
            or input_ports is None
            or dispatch.outcome != "succeeded"
            or dispatch.step != basis.effective_step
            or dispatch.input_state_source_ref is None
            or not _same(dispatch.input_state_source_ref, basis.base_state_snapshot_ref)
            or dispatch.signature_input_inventory_observed_count != len(input_ports)
            or set(dispatch.signature_input_slot_ids) != set(input_ports)
            or {item.slot_id for item in dispatch.input_slot_values} != set(input_ports)
            or len(dispatch.input_slot_values) != len(input_ports)
            or any(item.status != "captured" for item in dispatch.input_slot_values)
            or not parents.issubset(observed_ids)
        ):
            raise ValueError("registered_sql_graph_dispatch_inputs_not_established")
        direct = False
        for item in dispatch.input_slot_values:
            source = input_ports[item.slot_id]
            if source.source_kind == "method_output":
                continue
            registered_path = registry.slot_registry.slots[source.slot_id].state_path
            if (
                registered_path != bound_path
                or item.runtime_shape != stock.shape
                or item.runtime_dtype != stock.dtype.str
                or item.value_sha256 != stock_digest
            ):
                raise ValueError("registered_sql_graph_argument_binding_mismatch")
            direct = True
        observed_ids.add(occurrence.occurrence_id)
        if direct or affected_ids.intersection(parents):
            affected_ids.add(occurrence.occurrence_id)
        affected = occurrence.occurrence_id in affected_ids
        available = projection.status == "current" or not affected
        output_rows = []
        for output in occurrence.output_slots:
            if output.status != "captured" or output.output_ref is None:
                raise ValueError("registered_sql_graph_output_capture_missing")
            value = read_selected_method_output_value(
                semantic_store, output.output_ref, limits=output_limits
            )
            payload = value.payload
            if (
                payload.occurrence_id != occurrence.occurrence_id
                or payload.node_id != node.node_id
                or payload.output_slot_id != output.slot_id
            ):
                raise ValueError("registered_sql_graph_output_occurrence_mismatch")
            output_rows.append(
                RegisteredSQLGraphOutputUse(
                    slot_id=output.slot_id,
                    historical_output_ref=output.output_ref,
                    available_candidate_value=float(value.value.item()) if available else None,
                )
            )
        rows.append(
            RegisteredSQLGraphOccurrenceUse(
                occurrence_id=occurrence.occurrence_id,
                node_id=node.node_id,
                dependency=(
                    "direct"
                    if direct
                    else "transitive"
                    if affected
                    else "independent_of_selected_source"
                ),
                status="available" if available else "source_withdrawn",
                outputs=tuple(output_rows),
            )
        )
    return tuple(rows)


def _selected_sql_state_vector_profile(
    *,
    store: ArtifactStore,
    control: ControlPlaneService,
    run: IndexedRunRecord,
    simulation_ref: ArtifactRef,
    budget: _ProjectionReadBudget,
) -> bool:
    """Select the v5 keyed-vector consumer from actual persisted lineage."""
    from polisyos.core.contracts import ResolvedInputBindingManifest
    from polisyos.foundry.data_plane.bindings import require_resolved_input_binding_manifest_edge
    from polisyos.foundry.execute import admit_execution_source_bounded
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        _BoundedExecutionSourceReader,
    )

    tenant, cell = run.details.tenant_id, run.details.cell_id
    if not tenant or not cell:
        raise ValueError("registered_sql_selected_profile_scope_missing")
    scope = get_current_access_scope_or_none()
    owner = control._decision_validity_service
    if (
        not isinstance(scope, AccessScope)
        or (scope.tenant_id, scope.cell_id) != (tenant, cell)
        or owner is None
        or owner._store is not store
    ):
        raise ValueError("registered_sql_selected_profile_owner_or_scope_not_established")
    _require_runtime_ambient_ownership(store)
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        selection = _selected_terminal_graph_execution(
            store,
            control=control,
            run=run,
            simulation_ref=simulation_ref,
            tenant=tenant,
            cell=cell,
            budget=budget,
        )
        reader = _BoundedExecutionSourceReader(cast("Any", store), budget)
        before = budget.observed_bytes
        admission = admit_execution_source_bounded(
            store,
            SimulationResultRef.model_validate(selection.simulation_result_ref.model_dump()),
            reader=reader,
        )
        if (
            admission.mode != "single_step_basis"
            or admission.basis is None
            or admission.source_read_bytes != budget.observed_bytes - before
            or admission.basis.registered_sql_admission_ref is None
        ):
            raise ValueError("registered_sql_selected_profile_basis_not_established")
        basis = admission.basis
        bindings_manifest, bindings, _, _ = reader.read_typed_model(
            FoundryInputBindings, basis.input_bindings_ref
        )
        if (
            bindings.schema_version != "1.3"
            or bindings.resolved_binding_manifest_ref is None
            or not _same(bindings.registered_sql_admission_ref, basis.registered_sql_admission_ref)
            or not _same(bindings.data_snapshot_ref, basis.data_snapshot_ref)
        ):
            return False
        require_resolved_input_binding_manifest_edge(bindings, bindings_manifest)
        resolved_manifest, resolved, _, _ = reader.read_typed_model(
            ResolvedInputBindingManifest, bindings.resolved_binding_manifest_ref
        )
        if resolved.schema_version != "5.0":
            return False
        if resolved_manifest.artifact_schema != SchemaInfo(
            name=ResolvedInputBindingManifest.ARTIFACT_SCHEMA_NAME, version="5.0"
        ) or not _same(resolved.data_snapshot_ref, basis.data_snapshot_ref):
            raise ValueError("registered_sql_state_vector_manifest_profile_mismatch")
        resolved.require_lineage(resolved_manifest)
        if not set(_REGISTERED_SQL_STATE_VECTOR_CANDIDATE_NOTES).issubset(bindings.notes):
            raise ValueError("registered_sql_state_vector_candidate_limits_not_established")
        return True


def read_registered_sql_debug_projection(
    *,
    store: ArtifactStore,
    control: ControlPlaneService,
    run: IndexedRunRecord,
    simulation_ref: ArtifactRef,
    simulation_notes: tuple[str, ...],
) -> tuple[
    ExAnteSourceUseDebugView | None,
    RegisteredSQLGraphSourceUseDebugView | None,
    tuple[str, ...],
]:
    """Route one bounded SQL debug read by the selected persisted input profile.

    Complete legacy SQL-measurement limitations route to the graph-scalar
    projection, except when exact v1.3/v5 SQL-vector lineage selects the
    restricted ex-ante reader. A partial limitation set cannot select either
    consumer because it may describe a mixed or incomplete product.
    """
    from polisyos.core.contracts.variable_binding import REGISTERED_SQL_MEASUREMENT_LIMITATIONS
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        _ProjectionReadBudget,
    )

    expected = {
        f"semantic_input_limitation:{code}" for code in REGISTERED_SQL_MEASUREMENT_LIMITATIONS
    }
    present = expected.intersection(simulation_notes)
    if present and present != expected:
        return (
            _unknown("registered_sql_mixed_limitation_profile_not_established"),
            None,
            (),
        )
    if not present:
        candidate_notes: list[str] = []
        source_use = read_registered_sql_source_use(
            store=store,
            control=control,
            run=run,
            simulation_ref=simulation_ref,
            _candidate_notes_collector=candidate_notes,
        )
        return (
            source_use,
            None,
            tuple(candidate_notes),
        )

    budget = _ProjectionReadBudget()
    try:
        vector_profile = _selected_sql_state_vector_profile(
            store=store,
            control=control,
            run=run,
            simulation_ref=simulation_ref,
            budget=budget,
        )
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None, _unknown_graph("registered_sql_selected_profile_not_established"), ()
    if vector_profile:
        candidate_notes = []
        source_use = read_registered_sql_source_use(
            store=store,
            control=control,
            run=run,
            simulation_ref=simulation_ref,
            _aggregate_read_budget=budget,
            _candidate_notes_collector=candidate_notes,
        )
        return (
            source_use,
            None,
            tuple(candidate_notes),
        )
    return (
        None,
        read_registered_sql_graph_source_use(
            store=store,
            control=control,
            run=run,
            simulation_ref=simulation_ref,
            _aggregate_read_budget=budget,
        ),
        (),
    )


def read_registered_sql_graph_source_use(
    *,
    store: ArtifactStore,
    control: ControlPlaneService,
    run: IndexedRunRecord,
    simulation_ref: ArtifactRef,
    _aggregate_read_budget: _ProjectionReadBudget | None = None,
) -> RegisteredSQLGraphSourceUseDebugView:
    """Read current applicability for one bounded SQL-backed candidate graph result."""
    from polisyos.foundry.execute import admit_execution_source_bounded
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        _BoundedExecutionSourceReader,
        _ProjectionReadBudget,
    )

    tenant, cell = run.details.tenant_id, run.details.cell_id
    scope = get_current_access_scope_or_none()
    owner = control._decision_validity_service
    if (
        not isinstance(scope, AccessScope)
        or not tenant
        or not cell
        or (scope.tenant_id, scope.cell_id) != (tenant, cell)
        or owner is None
        or owner._store is not store
    ):
        return RegisteredSQLGraphSourceUseDebugView(
            status="unknown", limitations=("registered_sql_graph_caller_scope_not_established",)
        )
    budget = _aggregate_read_budget or _ProjectionReadBudget()
    try:
        _require_runtime_ambient_ownership(store)
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            selection = _selected_terminal_graph_execution(
                store,
                control=control,
                run=run,
                simulation_ref=simulation_ref,
                tenant=tenant,
                cell=cell,
                budget=budget,
            )
            reader = _BoundedExecutionSourceReader(cast("Any", store), budget)
            selected = SimulationResultRef.model_validate(simulation_ref.model_dump())
            before = budget.observed_bytes
            admission = admit_execution_source_bounded(store, selected, reader=reader)
            basis = admission.basis
            if (
                admission.mode != "single_step_basis"
                or admission.source_read_bytes != budget.observed_bytes - before
                or basis is None
                or basis.registered_sql_admission_ref is None
            ):
                raise ValueError("registered_sql_graph_execution_admission_not_established")
            manifest, _ = reader.read_selected_manifest(simulation_ref)
            if [edge for edge in manifest.inputs if edge.role == "method_execution"] != [
                input_ref_from_artifact_ref(
                    selection.method_execution_bundle_ref, role="method_execution"
                )
            ]:
                raise ValueError("registered_sql_graph_selected_bundle_mismatch")
            source_ref = basis.registered_sql_admission_ref
            carrier = _registered_source_carrier(
                reader,
                control=control,
                source_ref=source_ref,
                basis=basis,
                tenant=tenant,
                cell=cell,
            )
            projection = owner.read_source_current_use(
                (carrier,), require_selected=False, read_budget=_ProjectionReadBudget(parent=budget)
            )
            _require_established_current_use(projection, carrier)
            occurrences = _read_registered_graph_occurrences(
                reader, basis=basis, selection=selection, projection=projection
            )
            current = owner.read_source_current_use(
                (carrier,), require_selected=False, read_budget=_ProjectionReadBudget(parent=budget)
            )
            if (
                current.model_dump(exclude={"checked_at"})
                != projection.model_dump(exclude={"checked_at"})
                or control.get_method_execution_selection(
                    run_id=run.run_id,
                    tenant_id=tenant,
                    cell_id=cell,
                    aggregate_read_budget=budget,
                )
                != selection
                or not budget.source_usage_established
            ):
                raise ValueError("registered_sql_graph_source_use_changed_during_read")
            return RegisteredSQLGraphSourceUseDebugView(
                status=projection.status,
                source_basis_ref=source_ref,
                method_execution_bundle_ref=selection.method_execution_bundle_ref,
                owner_current_use=projection,
                occurrences=occurrences,
            )
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return RegisteredSQLGraphSourceUseDebugView(
            status="unknown", limitations=("registered_sql_graph_source_use_not_established",)
        )
