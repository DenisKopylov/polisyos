"""Select whole compiled policy actuations without changing world-model calls."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from polisyos.core.artifacts import (
    ArtifactManifest,
    ArtifactRef,
    CoreJSONArtifactStore,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    ExecPlan,
    FoundryExecutionInputBasis,
    FoundryInputBindings,
    LoweredIR,
    ProgramGraph,
    ProgramGraphActuationSelectionRef,
)
from polisyos.foundry.compile.actuation import (
    PolicyActuationBindingGroup,
    resolve_program_graph_policy_binding_groups,
    validate_policy_actuation_payload,
)
from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
    validate_lowered_mechanism_payload_profile,
)


@dataclass(frozen=True, slots=True)
class ProgramGraphActuationResolution:
    """Reconciled policy activation and the complete ordered node denominator."""

    selection_ref: ProgramGraphActuationSelectionRef | None
    selected_intervention_ids: tuple[str, ...] | None
    active_apply_node_ids: tuple[str, ...]
    inactive_apply_node_ids: tuple[str, ...]
    node_execution: tuple[tuple[str, Literal["execute", "skip"]], ...]
    binding_groups: tuple[PolicyActuationBindingGroup, ...]


def _core_ref(ref: ArtifactRef) -> ArtifactRef:
    """Preserve all selected identity fields at Core's exact base-ref seam."""
    return ArtifactRef.model_validate(ref.model_dump(mode="json"))


def _require_selected_ref(ref: ArtifactRef, kind: str) -> None:
    if (
        not isinstance(ref, ArtifactRef)
        or ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("program_graph_actuation_selected_source_required")


def _require_edge(manifest: ArtifactManifest, role: str, ref: ArtifactRef) -> None:
    if [edge for edge in manifest.inputs if edge.role == role] != [
        input_ref_from_artifact_ref(ref, role=role)
    ]:
        raise ValueError("program_graph_actuation_source_edge_mismatch")


def _load_program(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef,
    exec_plan_ref: ArtifactRef,
) -> tuple[ProgramGraph, ExecPlan, tuple[str, ...]]:
    from polisyos.foundry.compile._graph import build_exec_order

    _require_selected_ref(program_ref, ProgramGraph.ARTIFACT_KIND)
    _require_selected_ref(exec_plan_ref, ExecPlan.ARTIFACT_KIND)
    graph = validate_core_model_json_artifact(ProgramGraph, store, _core_ref(program_ref))
    plan = validate_core_model_json_artifact(ExecPlan, store, _core_ref(exec_plan_ref))
    if artifact_ref_identity_key(plan.program_ref) != artifact_ref_identity_key(program_ref):
        raise ValueError("program_graph_actuation_execution_plan_mismatch")
    _require_edge(store.get_manifest(exec_plan_ref), "program_graph", program_ref)
    order = tuple(plan.order)
    if (
        len(graph.nodes) > 256
        or len(order) != len(graph.nodes)
        or len(order) != len(set(order))
        or order != tuple(build_exec_order(graph))
    ):
        raise ValueError("program_graph_actuation_execution_order_mismatch")
    return graph, plan, order


def _load_binding_groups(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef,
    graph: ProgramGraph,
) -> tuple[PolicyActuationBindingGroup, ...]:
    lowered_ref = graph.lowered_ir_ref
    if lowered_ref is None:
        raise ValueError("program_graph_actuation_lowered_ir_missing")
    _require_selected_ref(lowered_ref, "foundry.lowered_ir")
    _require_selected_ref(graph.ir_ref, "ir.trinity_bundle")
    graph_manifest = store.get_manifest(program_ref)
    _require_edge(graph_manifest, "ir", graph.ir_ref)
    _require_edge(graph_manifest, "lowered_ir", lowered_ref)
    lowered_manifest = store.get_manifest(lowered_ref)
    if lowered_manifest.artifact_schema != SchemaInfo(
        name="polisyos.foundry.LoweredIR", version="0.2.0"
    ):
        raise ValueError("program_graph_actuation_lowered_ir_profile_unsupported")
    _require_edge(lowered_manifest, "ir", graph.ir_ref)
    graph_registry = [edge for edge in graph_manifest.inputs if edge.role == "registry_bundle"]
    lowered_registry = [edge for edge in lowered_manifest.inputs if edge.role == "registry_bundle"]
    if (
        len(graph_registry) != 1
        or len(lowered_registry) != 1
        or graph_registry[0].manifest_profile_sha256 is None
        or lowered_registry[0].manifest_profile_sha256 is None
        or graph_registry[0] != lowered_registry[0]
    ):
        raise ValueError("program_graph_actuation_registry_source_mismatch")
    lowered = LoweredIR.model_validate(load_core_json_artifact(store, _core_ref(lowered_ref)))
    if artifact_ref_identity_key(lowered.ir_ref) != artifact_ref_identity_key(graph.ir_ref):
        raise ValueError("program_graph_actuation_lowered_ir_source_mismatch")
    groups = resolve_program_graph_policy_binding_groups(graph, lowered)
    # Reopen the actual compiled payloads. References alone do not demonstrate
    # that the materialized schedule/selector belongs to the selected row.
    for row, group in zip(lowered.mechanisms, groups, strict=True):
        ref = group.effective_params_ref
        _require_selected_ref(ref, "foundry.lowered_mechanism_payload")
        _require_edge(graph_manifest, f"params:{group.apply_node_id}", ref)
        manifest = store.get_manifest(ref)
        _require_edge(manifest, "ir", graph.ir_ref)
        payload = load_core_json_artifact(store, _core_ref(ref))
        validate_policy_actuation_payload(row, payload)
        validate_lowered_mechanism_payload_profile(payload, manifest.artifact_schema)
    return groups


def _resolve_selection(
    *,
    selection_ref: ProgramGraphActuationSelectionRef | None,
    selected_intervention_ids: tuple[str, ...] | None,
    graph: ProgramGraph,
    order: tuple[str, ...],
    groups: tuple[PolicyActuationBindingGroup, ...],
) -> ProgramGraphActuationResolution:
    selected = None if selected_intervention_ids is None else set(selected_intervention_ids)
    declared = {item for group in groups for item in group.intervention_ids}
    if selected is not None and not selected <= declared:
        raise ValueError("program_graph_actuation_unknown_intervention")
    active: set[str] = set()
    inactive: set[str] = set()
    for group in groups:
        members = set(group.intervention_ids)
        chosen = members if selected is None else members & selected
        if chosen and chosen != members:
            raise ValueError("program_graph_actuation_partial_binding_group")
        (active if chosen else inactive).add(group.apply_node_id)
    if selected is None:
        # Legacy callers preserve all existing compiled applies. No explicit
        # policy-row eligibility is inferred for an unselected legacy graph.
        active.update(
            node.node_id
            for node in graph.nodes
            if node.node_kind == "op"
            and node.op is not None
            and node.op.op_kind == "apply_mechanism"
        )
    return ProgramGraphActuationResolution(
        selection_ref=selection_ref,
        selected_intervention_ids=selected_intervention_ids,
        active_apply_node_ids=tuple(node_id for node_id in order if node_id in active),
        inactive_apply_node_ids=tuple(node_id for node_id in order if node_id in inactive),
        node_execution=tuple(
            (node_id, "skip" if node_id in inactive else "execute") for node_id in order
        ),
        binding_groups=groups,
    )


def create_program_graph_actuation_selection(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef,
    exec_plan_ref: ArtifactRef,
    selected_intervention_ids: tuple[str, ...],
) -> ProgramGraphActuationSelectionRef:
    """Persist an exact whole-row policy selection; an empty tuple is baseline.

    Args:
        store: Canonical source reader and selected-profile artifact writer.
        program_ref: Selected compiled graph.
        exec_plan_ref: Selected plan for that graph.
        selected_intervention_ids: Sorted unique complete intervention groups.

    Returns:
        The selected candidate-only actuation artifact reference.

    Raises:
        ValueError: If the complete compiler inventory or selection disagrees.
    """
    from polisyos.core.contracts import ProgramGraphActuationSelection

    graph, _, order = _load_program(store, program_ref=program_ref, exec_plan_ref=exec_plan_ref)
    groups = _load_binding_groups(store, program_ref=program_ref, graph=graph)
    selection = ProgramGraphActuationSelection(
        program_graph_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        lowered_ir_ref=graph.lowered_ir_ref,
        selected_intervention_ids=selected_intervention_ids,
    )
    _resolve_selection(
        selection_ref=None,
        selected_intervention_ids=selection.selected_intervention_ids,
        graph=graph,
        order=order,
        groups=groups,
    )
    ref = store.put_json(
        selection,
        PutOptions(
            kind=selection.ARTIFACT_KIND,
            media_type=selection.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=selection.ARTIFACT_SCHEMA_NAME, version=selection.ARTIFACT_SCHEMA_VERSION
            ),
            inputs=[
                input_ref_from_artifact_ref(source, role=role)
                for role, source in (
                    ("program_graph", program_ref),
                    ("exec_plan", exec_plan_ref),
                    ("lowered_ir", selection.lowered_ir_ref),
                )
            ],
        ),
        return_selected_profile=True,
    )
    return ProgramGraphActuationSelectionRef.model_validate(ref.model_dump(mode="python"))


def resolve_program_graph_actuation(
    store: CoreJSONArtifactStore,
    *,
    program_ref: ArtifactRef,
    exec_plan_ref: ArtifactRef,
    actuation_selection_ref: ProgramGraphActuationSelectionRef | None,
) -> ProgramGraphActuationResolution:
    """Replay the selected actuation and complete execution/skip inventory.

    Args:
        store: Canonical artifact source reader.
        program_ref: Exact selected graph used for preparation or execution.
        exec_plan_ref: Exact selected execution plan.
        actuation_selection_ref: Explicit activation artifact, or legacy-all.

    Returns:
        Reconciled source groups and all ordered executable/skipped node IDs.

    Raises:
        ValueError: If a source, manifest edge, group, or selection is invalid.
    """
    from polisyos.core.contracts import ProgramGraphActuationSelection

    graph, _, order = _load_program(store, program_ref=program_ref, exec_plan_ref=exec_plan_ref)
    if actuation_selection_ref is None:
        return _resolve_selection(
            selection_ref=None,
            selected_intervention_ids=None,
            graph=graph,
            order=order,
            groups=(),
        )
    _require_selected_ref(actuation_selection_ref, ProgramGraphActuationSelection.ARTIFACT_KIND)
    selection = validate_core_model_json_artifact(
        ProgramGraphActuationSelection, store, _core_ref(actuation_selection_ref)
    )
    if graph.lowered_ir_ref is None or any(
        artifact_ref_identity_key(actual) != artifact_ref_identity_key(expected)
        for actual, expected in (
            (selection.program_graph_ref, program_ref),
            (selection.exec_plan_ref, exec_plan_ref),
            (selection.lowered_ir_ref, graph.lowered_ir_ref),
        )
    ):
        raise ValueError("program_graph_actuation_selection_source_mismatch")
    manifest = store.get_manifest(actuation_selection_ref)
    expected_inputs = [
        input_ref_from_artifact_ref(source, role=role)
        for role, source in (
            ("program_graph", program_ref),
            ("exec_plan", exec_plan_ref),
            ("lowered_ir", graph.lowered_ir_ref),
        )
    ]
    if manifest.inputs != expected_inputs:
        raise ValueError("program_graph_actuation_selection_inventory_mismatch")
    groups = _load_binding_groups(store, program_ref=program_ref, graph=graph)
    return _resolve_selection(
        selection_ref=actuation_selection_ref,
        selected_intervention_ids=selection.selected_intervention_ids,
        graph=graph,
        order=order,
        groups=groups,
    )


def _require_single_actuation_mask_lifecycle(
    graph: ProgramGraph,
    order: tuple[str, ...],
    *,
    apply_node_id: str,
    mask_node_id: str,
    inactive_apply_node_ids: tuple[str, ...],
) -> None:
    """Require a clean selector prestate and a single final state merge."""
    nodes = {node.node_id: node for node in graph.nodes}
    if apply_node_id not in order or mask_node_id not in order:
        raise ValueError("program_graph_actuation_rows_mask_order_not_established")
    mask_index = order.index(mask_node_id)
    apply_index = order.index(apply_node_id)
    if mask_index >= apply_index:
        raise ValueError("program_graph_actuation_rows_mask_order_not_established")
    inactive = set(inactive_apply_node_ids)
    read_only_ops = {"make_mask", "read_view", "check_constraints"}
    for node_id in order[:mask_index]:
        node = nodes[node_id]
        if node_id in inactive:
            if node.node_kind != "op" or node.op is None or node.op.op_kind != "apply_mechanism":
                raise ValueError("program_graph_actuation_rows_inactive_node_mismatch")
            continue
        if node.node_kind != "op" or node.op is None or node.op.op_kind not in read_only_ops:
            raise ValueError("program_graph_actuation_rows_mutating_prefix_not_established")
    for node_id in order[mask_index + 1 : apply_index]:
        node = nodes[node_id]
        if node_id in inactive:
            if node.node_kind != "op" or node.op is None or node.op.op_kind != "apply_mechanism":
                raise ValueError("program_graph_actuation_rows_inactive_node_mismatch")
            continue
        if node.node_kind != "op" or node.op is None or node.op.op_kind not in read_only_ops:
            raise ValueError("program_graph_actuation_rows_mutating_between_mask_and_apply")

    final_merge_seen = False
    for node_id in order[apply_index + 1 :]:
        node = nodes[node_id]
        if node_id in inactive:
            if node.node_kind != "op" or node.op is None or node.op.op_kind != "apply_mechanism":
                raise ValueError("program_graph_actuation_rows_inactive_node_mismatch")
            continue
        if node.node_kind == "op" and node.op is not None and node.op.op_kind == "merge_state":
            if final_merge_seen:
                raise ValueError("program_graph_actuation_rows_repeated_final_merge")
            final_merge_seen = True
            continue
        if node.node_kind == "op" and node.op is not None and node.op.op_kind in read_only_ops:
            continue
        raise ValueError("program_graph_actuation_rows_mutating_suffix_not_established")


def recompute_single_actuation_rows(
    store: CoreJSONArtifactStore,
    basis: FoundryExecutionInputBasis,
    *,
    node_id: str,
    plan_index: int,
) -> tuple[int, ...]:
    """Recompute one selected apply node's row mask from its bound opening state.

    The function only supports an explicit, single-step actuation selection at
    step zero. It reopens the exact basis, registry, graph, plan, selection,
    compiler binding, and opening snapshot. A state-changing node before the
    linked mask or between that mask and its apply makes the native mask path
    unestablished and is refused. After the selected apply, one final merge
    and read-only operations are allowed. Inactive actuation nodes are safe
    because the selected execution ledger skips them.

    Args:
        store: Canonical read-only source for the selected Foundry artifacts.
        basis: Execution basis returned by admission of the native result.
        node_id: Selected compiled apply node whose native rows are requested.
        plan_index: Exact position of the apply node in the selected plan.

    Returns:
        Sorted, distinct row indices addressed by the recomputed selector.

    Raises:
        TypeError: If the source basis or invocation locator is not typed.
        ValueError: If the basis, source graph, selector scope, or prestate is
            incomplete, unsupported, or inconsistent.
    """
    import numpy as np
    from pydantic import TypeAdapter

    from polisyos.core.registry import load_registry_bundle_payload
    from polisyos.foundry.execute._internal.ops import evaluate_selector
    from polisyos.foundry.execute._internal.snapshots import load_state_snapshot
    from polisyos.ir.governance.selector_expr import SelectorExpr
    from polisyos.ir.kernel import SelectorFieldRegistry, SlotScope

    if type(basis) is not FoundryExecutionInputBasis:
        raise TypeError("program_graph_actuation_rows_basis_untyped")
    if type(node_id) is not str or not node_id or node_id != node_id.strip():
        raise TypeError("program_graph_actuation_rows_node_id_untyped")
    if type(plan_index) is not int or plan_index < 0:
        raise TypeError("program_graph_actuation_rows_plan_index_untyped")
    basis = FoundryExecutionInputBasis.model_validate_json(basis.model_dump_json())
    selection_ref = basis.actuation_selection_ref
    if (
        basis.schema_version != "1.4"
        or basis.execution_mode != "single_step"
        or basis.effective_step != 0
        or basis.semantic_horizon_step is not None
        or basis.feedback_execution_context is not None
        or selection_ref is None
        or basis.request.schema_version != "1.1"
        or basis.request.actuation_selection_ref is None
        or artifact_ref_identity_key(basis.request.actuation_selection_ref)
        != artifact_ref_identity_key(selection_ref)
        or basis.request.feedback_config_ref is not None
        or basis.parameter_override_bundle_ref is not None
        or basis.parameter_overrides is not None
        or basis.request.parameter_override_bundle_ref is not None
        or basis.observed_range_bundle_ref is not None
        or basis.request.observed_range_bundle_ref is not None
    ):
        raise ValueError("program_graph_actuation_rows_basis_profile_not_established")
    if (
        artifact_ref_identity_key(basis.request.exec_plan_ref)
        != artifact_ref_identity_key(basis.exec_plan_ref)
        or artifact_ref_identity_key(basis.request.input_bindings_ref)
        != artifact_ref_identity_key(basis.input_bindings_ref)
        or basis.request.registry_bundle_ref is None
        or artifact_ref_identity_key(basis.request.registry_bundle_ref)
        != artifact_ref_identity_key(basis.runtime_registry_ref)
        or artifact_ref_identity_key(basis.base_state_snapshot_ref)
        != artifact_ref_identity_key(basis.bound_state_snapshot_ref)
    ):
        raise ValueError("program_graph_actuation_rows_basis_source_mismatch")
    for selected, kind in (
        (basis.exec_plan_ref, ExecPlan.ARTIFACT_KIND),
        (basis.program_graph_ref, ProgramGraph.ARTIFACT_KIND),
        (basis.input_bindings_ref, FoundryInputBindings.ARTIFACT_KIND),
        (basis.base_state_snapshot_ref, "foundry.state_snapshot"),
        (basis.runtime_registry_ref, "core.registry_bundle"),
        (selection_ref, "foundry.program_graph_actuation_selection"),
    ):
        _require_selected_ref(selected, kind)

    bindings = validate_core_model_json_artifact(
        FoundryInputBindings, store, _core_ref(basis.input_bindings_ref)
    )
    if (
        artifact_ref_identity_key(bindings.data_snapshot_ref)
        != artifact_ref_identity_key(basis.data_snapshot_ref)
        or artifact_ref_identity_key(bindings.bound_state_snapshot_ref)
        != artifact_ref_identity_key(basis.bound_state_snapshot_ref)
        or artifact_ref_identity_key(bindings.registry_bundle_ref)
        != artifact_ref_identity_key(basis.binding_registry_ref)
    ):
        raise ValueError("program_graph_actuation_rows_bound_input_mismatch")
    bindings_manifest = store.get_manifest(basis.input_bindings_ref)
    for role, source in (
        ("input.data_snapshot_ref", bindings.data_snapshot_ref),
        ("input.registry_bundle_ref", bindings.registry_bundle_ref),
        ("artifact.bound_state_snapshot_ref", bindings.bound_state_snapshot_ref),
    ):
        _require_edge(bindings_manifest, role, source)

    runtime_members = load_registry_bundle_payload(store, basis.runtime_registry_ref)
    if runtime_members.model_dump(mode="json") != basis.runtime_registry_members.model_dump(
        mode="json"
    ):
        raise ValueError("program_graph_actuation_rows_runtime_registry_mismatch")
    selector_registry_ref = runtime_members.selector_field_registry
    selector_registry = None
    runtime_manifest = store.get_manifest(basis.runtime_registry_ref)
    selector_edges = [
        edge for edge in runtime_manifest.inputs if edge.role == "selector_field_registry"
    ]
    if selector_registry_ref is None:
        if selector_edges:
            raise ValueError("program_graph_actuation_rows_selector_registry_edge_unexpected")
    else:
        _require_selected_ref(selector_registry_ref, "ir.selector_field_registry")
        _require_edge(runtime_manifest, "selector_field_registry", selector_registry_ref)
        selector_registry = validate_core_model_json_artifact(
            SelectorFieldRegistry, store, _core_ref(selector_registry_ref)
        )

    graph, plan, order = _load_program(
        store, program_ref=basis.program_graph_ref, exec_plan_ref=basis.exec_plan_ref
    )
    if plan_index >= len(order) or order[plan_index] != node_id:
        raise ValueError("program_graph_actuation_rows_plan_position_mismatch")
    resolution = resolve_program_graph_actuation(
        store,
        program_ref=basis.program_graph_ref,
        exec_plan_ref=basis.exec_plan_ref,
        actuation_selection_ref=selection_ref,
    )
    if (
        resolution.selected_intervention_ids is None
        or len(resolution.selected_intervention_ids) != 1
        or resolution.active_apply_node_ids != (node_id,)
    ):
        raise ValueError("program_graph_actuation_rows_single_selection_required")
    groups = tuple(group for group in resolution.binding_groups if group.apply_node_id == node_id)
    if len(groups) != 1 or groups[0].intervention_ids != resolution.selected_intervention_ids:
        raise ValueError("program_graph_actuation_rows_binding_group_mismatch")
    nodes = {node.node_id: node for node in graph.nodes}
    apply_node = nodes.get(node_id)
    group = groups[0]
    mask_node = nodes.get(group.mask_node_id)
    if (
        apply_node is None
        or apply_node.node_kind != "op"
        or apply_node.op is None
        or apply_node.op.op_kind != "apply_mechanism"
        or mask_node is None
        or mask_node.node_kind != "op"
        or mask_node.op is None
        or mask_node.op.op_kind != "make_mask"
        or mask_node.node_id not in order[:plan_index]
        or apply_node.op.params.get("mask_id") != mask_node.node_id
        or "selector" not in mask_node.op.params
    ):
        raise ValueError("program_graph_actuation_rows_mask_source_mismatch")

    _require_single_actuation_mask_lifecycle(
        graph,
        order,
        apply_node_id=node_id,
        mask_node_id=group.mask_node_id,
        inactive_apply_node_ids=resolution.inactive_apply_node_ids,
    )

    state = load_state_snapshot(store, snapshot_ref=basis.base_state_snapshot_ref)
    selector = TypeAdapter(SelectorExpr).validate_python(mask_node.op.params["selector"])
    mask, scope = evaluate_selector(selector, state, selector_field_registry=selector_registry)
    if scope == SlotScope.PER_AGENT:
        population = getattr(state, "agents", None)
        fallback = "income"
    elif scope == SlotScope.PER_FIRM:
        population = getattr(state, "firms", None)
        fallback = "capital"
    else:
        raise ValueError("program_graph_actuation_rows_entity_scope_not_established")
    if population is None:
        raise ValueError("program_graph_actuation_rows_native_roster_missing")
    size = getattr(population, "size", None)
    if size is None:
        values = getattr(population, fallback, None)
        shape = getattr(values, "shape", None)
        if not shape:
            raise ValueError("program_graph_actuation_rows_native_roster_missing")
        size = shape[0]
    if type(size) is not int or size < 0:
        try:
            size = int(size)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("program_graph_actuation_rows_native_roster_invalid") from exc
        if size < 0:
            raise ValueError("program_graph_actuation_rows_native_roster_invalid")
    array = np.asarray(mask)
    if array.dtype.kind != "b" or array.ndim != 1 or array.shape != (size,):
        raise ValueError("program_graph_actuation_rows_mask_shape_mismatch")
    rows = tuple(int(row) for row in np.flatnonzero(array))
    if rows != tuple(sorted(set(rows))) or any(row < 0 or row >= size for row in rows):
        raise ValueError("program_graph_actuation_rows_mask_membership_invalid")
    return rows
