"""Fresh bounded registered SQL source-use projections for selected Foundry results."""

from __future__ import annotations

import hashlib
from io import BytesIO
from typing import TYPE_CHECKING, Any, cast

from polisyos.core.artifacts import ArtifactRef, CoreJsonReadLimits, SchemaInfo
from polisyos.core.artifacts.canonical_profile import read_core_manifest_profile_bounded
from polisyos.core.artifacts.manifest import (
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
    call: _VerifiedRestrictedExAnteCall,
    budget: _ProjectionReadBudget,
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
    _, bindings, _, _ = reader.read_typed_model(FoundryInputBindings, basis.input_bindings_ref)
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


def read_registered_sql_source_use(
    *,
    store: ArtifactStore,
    control: ControlPlaneService,
    run: IndexedRunRecord,
    simulation_ref: ArtifactRef,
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
    aggregate_budget = _ProjectionReadBudget()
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
            _reconcile_selected_sql_inputs(store, basis=basis, call=call, budget=budget)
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

    from polisyos.core.contracts.semantic_input_binding import ResolvedInputBindingManifest
    from polisyos.core.registry.loader import load_registry_bundle_content
    from polisyos.foundry.data_plane.method_output_values import read_selected_method_output_value
    from polisyos.foundry.data_plane.selected_tensors import selected_tensor_value_sha256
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
        or bundle.schema_version != "1.3"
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


def read_registered_sql_graph_source_use(
    *,
    store: ArtifactStore,
    control: ControlPlaneService,
    run: IndexedRunRecord,
    simulation_ref: ArtifactRef,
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
    budget = _ProjectionReadBudget()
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
