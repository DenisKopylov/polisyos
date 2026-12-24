"""Public compile graph module API."""

from __future__ import annotations

from collections.abc import Iterable
from graphlib import TopologicalSorter
from typing import Any

from polisyos.core.artifacts import ArtifactRef, artifact_ref_identity_key
from polisyos.core.contracts import (
    ExecutionPlan,
    LoweredIRRef,
    LoweredMechanism,
    MethodInputPortSource,
    ProgramEdge,
    ProgramGraph,
    ProgramNode,
    ProgramOp,
)
from polisyos.core.registry import RegistryBundleContent, load_registry_bundle_content
from polisyos.foundry.methods import get_registry, resolve_selected_method_entry
from polisyos.foundry.methods.base import MethodKind, SideEffectProfile
from polisyos.ir.kernel.slots import SlotRegistry

from .method_dataflow import MethodDataflowResolution, resolve_method_output_input_bindings

COMPOSITION_RELATIONS = frozenset({"ordered_before", "execution_precondition"})


def build_program_graph(
    store: Any,
    *,
    ir_ref: ArtifactRef,
    lowered_ir_ref: LoweredIRRef,
    mechanisms: Iterable[LoweredMechanism],
    constraint_ids: list[str],
    method_plan: ExecutionPlan | None = None,
    method_dataflow_resolution: MethodDataflowResolution | None = None,
    ordered_composition: bool = False,
) -> tuple[ProgramGraph, dict[str, ArtifactRef]]:
    """Build program graph."""
    nodes: list[ProgramNode] = []
    edges: list[ProgramEdge] = []
    params_refs: dict[str, ArtifactRef] = {}

    existing: set[str] = set()
    mechanism_items = sorted(mechanisms, key=lambda item: item.binding_id)
    for mechanism in mechanism_items:
        params_ref = mechanism.effective_params_ref
        primary_id = (
            mechanism.intervention_ids[0] if mechanism.intervention_ids else mechanism.binding_id
        )

        mask_id = _unique_node_id(f"op.mask.{primary_id}", existing)
        existing.add(mask_id)
        apply_id = _unique_node_id(primary_id, existing)
        existing.add(apply_id)

        nodes.append(
            ProgramNode(
                node_id=mask_id,
                node_kind="op",
                op=ProgramOp(
                    op_kind="make_mask",
                    params={
                        "binding_id": mechanism.binding_id,
                        "intervention_ids": list(mechanism.intervention_ids),
                        "selector": _model_dump(mechanism.target_selector),
                    },
                ),
            )
        )
        nodes.append(
            ProgramNode(
                node_id=apply_id,
                node_kind="op",
                mechanism_type=mechanism.mechanism_id,
                params_ref=params_ref,
                op=ProgramOp(
                    op_kind="apply_mechanism",
                    params={
                        "mask_id": mask_id,
                        "binding_id": mechanism.binding_id,
                        "selected_fidelity": mechanism.selected_fidelity,
                    },
                ),
                inputs=list(mechanism.inputs),
                outputs=list(mechanism.outputs),
            )
        )
        edges.append(ProgramEdge(src=mask_id, dst=apply_id, relation="depends_on"))
        if params_ref is not None:
            params_refs[apply_id] = params_ref

    method_node_ids: set[str] = set()
    planned_method_edges: set[tuple[str, str]] = set()
    uses_mapped_method_inputs = method_plan is not None and any(
        source.input_ports is not None for source in method_plan.method_dag
    )
    registry_content: RegistryBundleContent | None = None
    method_dataflow = method_dataflow_resolution
    normalized_method_plan = (
        None if method_plan is None else method_plan.with_normalized_method_edges()
    )
    if normalized_method_plan is not None:
        for source in normalized_method_plan.method_dag:
            if (
                source.execution_strategy is not None
                or source.backend_target is not None
                or source.is_nuisance
                or source.dataset_ref is not None
                or source.skip_if_failed
            ):
                # The current ProgramGraph ABI has no execution representation
                # for these controls. Refuse before dataflow resolution or
                # graph lowering so no v1.4 meaning can be silently discarded.
                raise ValueError("execution_plan_method_compiler_controls_not_executable")
            # Dataflow resolution also requires pure methods, but its generic
            # signature-identity error obscures this specific lowerer boundary.
            # Preserve the existing typed refusal before that earlier check.
            entry = resolve_selected_method_entry(
                source.method_fqn,
                version=source.method_version,
                registry=get_registry(),
            )
            if entry is not None and entry.signature.kind is not MethodKind.PURE:
                raise ValueError("execution_plan_method_kind_unsupported")
    if uses_mapped_method_inputs:
        registry_content = _selected_registry_bundle_content(store, lowered_ir_ref)
        if method_plan is None:
            raise ValueError("execution_plan_method_input_plan_missing")
    if normalized_method_plan is not None and method_dataflow is None:
        method_dataflow = resolve_method_output_input_bindings(
            normalized_method_plan,
            registry=get_registry(),
            registry_content=registry_content if uses_mapped_method_inputs else None,
            allow_method_output=True,
        )
    if method_plan is not None:
        method_nodes, method_edges = _method_plan_graph_nodes(
            normalized_method_plan if normalized_method_plan is not None else method_plan,
            existing,
            existing_nodes=nodes,
            registry_content=registry_content,
            use_mapped_method_inputs=uses_mapped_method_inputs,
            method_dataflow=method_dataflow,
        )
        method_node_ids = {node.node_id for node in method_nodes}
        planned_method_edges = {(edge.src, edge.dst) for edge in method_edges}
        nodes.extend(method_nodes)
        edges.extend(method_edges)

    method_read_slots = [
        set(node.inputs) - set(node.outputs) for node in nodes if node.node_kind == "method"
    ]
    has_intervention_method_slot_transfer = any(
        mechanism.outputs and any(method_read_slots) for mechanism in mechanism_items
    )
    if has_intervention_method_slot_transfer and registry_content is None:
        registry_content = _selected_registry_bundle_content(store, lowered_ir_ref)
    slot_registry = None if registry_content is None else registry_content.slot_registry
    slot_edges = _slot_dependency_edges(nodes, slot_registry=slot_registry)
    if method_plan is not None:
        mechanism_node_ids = {
            node.node_id
            for node in nodes
            if node.node_kind == "mechanism"
            or (
                node.node_kind == "op"
                and node.op is not None
                and node.op.op_kind == "apply_mechanism"
            )
        }
        for edge in slot_edges:
            if edge.src in method_node_ids or edge.dst in method_node_ids:
                if edge.src in method_node_ids and edge.dst in method_node_ids:
                    if (edge.src, edge.dst) not in planned_method_edges:
                        raise ValueError("execution_plan_method_slot_dependency_not_declared")
                elif edge.src not in mechanism_node_ids or edge.dst not in method_node_ids:
                    raise ValueError("execution_plan_method_slot_dependency_not_declared")
    if slot_edges:
        edge_keys = {(edge.src, edge.dst, edge.relation) for edge in edges}
        for edge in slot_edges:
            key = (edge.src, edge.dst, edge.relation)
            if key in edge_keys:
                continue
            edge_keys.add(key)
            edges.append(edge)

    if ordered_composition:
        edges.extend(composition_edges(nodes, mechanism_items))
    op_nodes, op_edges = _build_op_nodes(nodes, constraint_ids)
    nodes.extend(op_nodes)
    edges.extend(op_edges)

    entrypoints = _entrypoints(nodes, edges)
    graph = ProgramGraph(
        schema_version="0.3" if uses_mapped_method_inputs else "0.2",
        ir_ref=ir_ref,
        lowered_ir_ref=lowered_ir_ref,
        nodes=nodes,
        edges=edges,
        entrypoints=entrypoints,
        notes=[],
    )
    return graph, params_refs


def composition_edges(
    nodes: Iterable[ProgramNode], mechanisms: Iterable[LoweredMechanism]
) -> list[ProgramEdge]:
    """Derive order and execution prerequisites from the lowered native actions."""
    nodes = tuple(nodes)
    mechanisms = tuple(mechanisms)
    sources = {
        artifact_ref_identity_key(row.effective_params_ref): row
        for row in mechanisms
        if row.effective_params_ref is not None
    }
    if len(sources) != len(mechanisms):
        raise ValueError("ordered_composition_mechanism_refs_not_distinct")
    by_intervention: dict[str, tuple[ProgramNode, ProgramNode, LoweredMechanism]] = {}
    by_node_id = {node.node_id: node for node in nodes}
    for node in nodes:
        if node.op is None or node.op.op_kind != "apply_mechanism":
            continue
        applied = (
            None
            if node.params_ref is None
            else sources.get(artifact_ref_identity_key(node.params_ref))
        )
        mask = by_node_id.get(str(node.op.params.get("mask_id")))
        if (
            applied is None
            or len(applied.intervention_ids) != 1
            or applied.intervention_ids[0] in by_intervention
            or node.mechanism_type != applied.mechanism_id
            or node.op.params.get("binding_id") != applied.binding_id
            or node.inputs != applied.inputs
            or node.outputs != applied.outputs
            or mask is None
            or mask.op is None
            or mask.op.op_kind != "make_mask"
            or mask.op.params.get("intervention_ids") != applied.intervention_ids
            or mask.op.params.get("selector") != applied.target_selector
        ):
            raise ValueError("ordered_composition_mechanism_projection_mismatch")
        by_intervention[applied.intervention_ids[0]] = (node, mask, applied)
    if len(by_intervention) != len(sources):
        raise ValueError("ordered_composition_mechanism_denominator_mismatch")

    edges: set[tuple[str, str, str]] = set()
    prioritized = [
        (node.node_id, mask.node_id, row.priority)
        for node, mask, row in by_intervention.values()
        if row.priority is not None
    ]
    for source, _, source_priority in prioritized:
        for target, target_mask, target_priority in prioritized:
            if source_priority < target_priority:
                edges.add((source, target, "ordered_before"))
                edges.add((source, target_mask, "ordered_before"))
    for node, mask, row in by_intervention.values():
        for predecessor in row.execution_prerequisites:
            if predecessor not in by_intervention:
                raise ValueError("ordered_composition_predecessor_unavailable")
            prior, _, _ = by_intervention[predecessor]
            edges.add((prior.node_id, node.node_id, "execution_precondition"))
            edges.add((prior.node_id, mask.node_id, "ordered_before"))
    return [ProgramEdge(src=src, dst=dst, relation=role) for src, dst, role in sorted(edges)]


def _method_plan_graph_nodes(
    plan: ExecutionPlan,
    existing_node_ids: set[str],
    *,
    existing_nodes: list[ProgramNode],
    registry_content: RegistryBundleContent | None = None,
    use_mapped_method_inputs: bool = False,
    method_dataflow: MethodDataflowResolution | None = None,
) -> tuple[list[ProgramNode], list[ProgramEdge]]:
    """Adapt the whole supported method DAG to the existing graph ABI or refuse it."""
    if use_mapped_method_inputs and registry_content is None:
        raise ValueError("execution_plan_method_selected_registry_unavailable")
    if use_mapped_method_inputs and method_dataflow is None:
        raise ValueError("execution_plan_method_dataflow_resolution_unavailable")
    if any(source.input_ports is not None for source in plan.method_dag) and not (
        use_mapped_method_inputs
    ):
        raise ValueError("execution_plan_method_input_ports_not_supported")
    method_ids = [node.node_id for node in plan.method_dag]
    if len(method_ids) != len(set(method_ids)):
        raise ValueError("execution_plan_method_node_ids_not_unique")
    if existing_node_ids.intersection(method_ids):
        raise ValueError("execution_plan_method_node_id_collides_with_compiled_graph")
    method_id_set = set(method_ids)
    registry = get_registry()
    program_nodes: list[ProgramNode] = []
    dependencies: set[tuple[str, str]] = set()
    return_slots_by_node: dict[str, set[str]] = {}
    read_slots_by_node: dict[str, set[str]] = {}
    for source in plan.method_dag:
        if source.incompatibilities or source.deprecations:
            raise ValueError("execution_plan_method_status_fields_unsupported")
        try:
            entry = resolve_selected_method_entry(
                source.method_fqn, version=source.method_version, registry=registry
            )
        except ValueError as exc:
            raise ValueError("execution_plan_method_version_mismatch") from exc
        signature = entry.signature if entry is not None else None
        if signature is None:
            raise ValueError("execution_plan_method_exact_signature_unavailable")
        if signature.kind is not MethodKind.PURE:
            raise ValueError("execution_plan_method_kind_unsupported")
        if source.method_version is None or source.method_version != signature.version:
            raise ValueError("execution_plan_method_version_mismatch")
        if source.backend is None or source.backend != signature.execution_backend.value:
            raise ValueError("execution_plan_method_backend_mismatch")
        input_slots = [slot.name for slot in signature.input_slots]
        output_slots = [slot.name for slot in signature.output_slots]
        if (
            len(source.reads_slots) != len(set(source.reads_slots))
            or set(source.reads_slots) != set(input_slots)
            or len(source.writes_slots) != len(set(source.writes_slots))
            or set(source.writes_slots) != set(output_slots)
        ):
            raise ValueError("execution_plan_method_slots_mismatch")
        parameter_names = {parameter.name for parameter in signature.parameters}
        if any(type(name) is not str for name in source.params):
            raise ValueError("execution_plan_method_parameter_names_invalid")
        if set(source.params) - parameter_names:
            raise ValueError("execution_plan_method_unknown_parameter")
        method_input_ports: dict[str, MethodInputPortSource] | None = None
        program_inputs = list(source.reads_slots)
        if use_mapped_method_inputs:
            if method_dataflow is None:
                raise ValueError("execution_plan_method_dataflow_resolution_unavailable")
            method_input_ports = dict(method_dataflow.input_sources[source.node_id])
            program_inputs = list(method_dataflow.registry_inputs[source.node_id])
        if source.state_writes and (
            entry is None
            or entry.metadata.side_effect_profile is not SideEffectProfile.PATCH_EMISSION
        ):
            raise ValueError("execution_plan_method_state_writes_require_patch_emission")
        patch_target_ids: list[str] = []
        for contract in signature.patch_targets:
            target_id = source.params.get(contract.target_parameter)
            if type(target_id) is not str or not target_id or target_id != target_id.strip():
                raise ValueError("execution_plan_method_patch_target_parameter_unbound")
            patch_target_ids.append(target_id)
        if len(patch_target_ids) != len(set(patch_target_ids)):
            raise ValueError("execution_plan_method_patch_targets_not_unique")
        if set(source.state_writes or ()) != set(patch_target_ids):
            raise ValueError("execution_plan_method_patch_targets_mismatch")
        if len(source.depends_on) != len(set(source.depends_on)):
            raise ValueError("execution_plan_method_dependencies_not_unique")
        dependencies.update((dependency, source.node_id) for dependency in source.depends_on)
        return_slots_by_node[source.node_id] = set(output_slots)
        read_slots_by_node[source.node_id] = set(source.reads_slots)
        program_nodes.append(
            ProgramNode(
                node_id=source.node_id,
                node_kind="method",
                method_fqn=signature.fqn,
                method_version=signature.version,
                method_params=dict(source.params),
                inputs=program_inputs,
                # Method return names stay in writes_slots and are captured by the selected
                # metric binding. Only the separately declared state_writes enter the graph
                # patch namespace; an absent declaration preserves the legacy empty output set.
                outputs=list(source.state_writes or []),
                **({"input_ports": method_input_ports} if method_input_ports is not None else {}),
            )
        )
    explicit_edges: set[tuple[str, str]] = set()
    for source in plan.method_edges:
        if source.relation != "depends_on":
            raise ValueError("execution_plan_method_edge_relation_unsupported")
        edge_key = (source.src, source.dst)
        if edge_key in explicit_edges:
            raise ValueError("execution_plan_method_edges_not_unique")
        explicit_edges.add(edge_key)
    dependencies.update(explicit_edges)
    if method_dataflow is not None:
        dependencies.update(method_dataflow.dependency_edges)
    if any(
        source not in method_id_set or target not in method_id_set
        for source, target in dependencies
    ):
        raise ValueError("execution_plan_method_dependency_endpoint_missing")
    if not use_mapped_method_inputs:
        # Legacy Graph 0.2 carries only identity registry-slot joins. Keep its
        # conservative return-name overlap refusal unchanged; Graph 0.3 has an
        # explicit source arm and never infers method dataflow from slot names.
        all_return_slots = (
            set().union(*return_slots_by_node.values()) if return_slots_by_node else set()
        )
        all_method_reads = (
            set().union(*read_slots_by_node.values()) if read_slots_by_node else set()
        )
        if all_return_slots.intersection(all_method_reads):
            raise ValueError("execution_plan_method_return_slot_consumer_unsupported")

        dependents: dict[str, set[str]] = {node_id: set() for node_id in method_ids}
        for source, target in dependencies:
            dependents[source].add(target)
        for producer_id, produced_slots in return_slots_by_node.items():
            if not produced_slots:
                continue
            pending = list(dependents[producer_id])
            visited: set[str] = set()
            while pending:
                consumer_id = pending.pop()
                if consumer_id in visited:
                    continue
                visited.add(consumer_id)
                if read_slots_by_node[consumer_id]:
                    raise ValueError("execution_plan_method_return_slot_consumer_unsupported")
                pending.extend(dependents[consumer_id])

        graph_method_nodes = [
            node
            for node in existing_nodes
            if node.node_kind == "mechanism"
            or (
                node.node_kind == "op"
                and node.op is not None
                and node.op.op_kind in {"apply_mechanism", "apply_method"}
            )
        ]
        graph_inputs = {slot for node in graph_method_nodes for slot in node.inputs}
        if all_return_slots.intersection(graph_inputs):
            raise ValueError("execution_plan_method_return_slot_consumer_unsupported")

    sorter = TopologicalSorter()
    for method_id in method_ids:
        sorter.add(method_id)
    for source, target in dependencies:
        sorter.add(target, source)
    try:
        tuple(sorter.static_order())
    except Exception as exc:
        raise ValueError("execution_plan_method_dependency_cycle") from exc
    program_edges = [
        ProgramEdge(src=source, dst=target, relation="depends_on")
        for source, target in sorted(dependencies)
    ]
    return program_nodes, program_edges


def build_exec_order(program_graph: ProgramGraph) -> list[str]:
    """Build exec order."""
    if not program_graph.edges:
        return sorted(node.node_id for node in program_graph.nodes)

    sorter = TopologicalSorter()
    node_ids = sorted(node.node_id for node in program_graph.nodes)
    for node_id in node_ids:
        sorter.add(node_id)
    for edge in sorted(program_graph.edges, key=lambda item: (item.src, item.dst, item.relation)):
        sorter.add(edge.dst, edge.src)
    try:
        return list(sorter.static_order())
    except Exception as exc:  # pragma: no cover - defensive
        raise ValueError(f"ProgramGraph has cycles: {exc}") from exc


def _entrypoints(nodes: list[ProgramNode], edges: list[ProgramEdge]) -> list[str]:
    if not nodes:
        return []
    incoming: dict[str, int] = {node.node_id: 0 for node in nodes}
    for edge in edges:
        incoming[edge.dst] = incoming.get(edge.dst, 0) + 1
    return sorted([node_id for node_id, count in incoming.items() if count == 0])


def _unique_node_id(base_id: str, existing: set[str]) -> str:
    if base_id not in existing:
        return base_id
    suffix = 2
    while f"{base_id}_{suffix}" in existing:
        suffix += 1
    return f"{base_id}_{suffix}"


def _selected_slot_registry(store: Any, lowered_ir_ref: LoweredIRRef) -> SlotRegistry:
    """Load the slot registry through the exact LoweredIR lineage view."""
    return _selected_registry_bundle_content(store, lowered_ir_ref).slot_registry


def _selected_registry_bundle_content(
    store: Any,
    lowered_ir_ref: LoweredIRRef,
) -> RegistryBundleContent:
    """Load the registry content through the exact selected LoweredIR view."""
    if lowered_ir_ref.manifest_profile_sha256 is None:
        raise ValueError(
            "execution_plan_method_lowered_ir_selected_profile_required_for_intervention_method_transfer"
        )
    manifest = store.get_manifest(lowered_ir_ref)
    if manifest.kind != "foundry.lowered_ir":
        raise ValueError("lowered_ir_selected_manifest_kind_mismatch")
    registry_inputs = [item for item in manifest.inputs if item.role == "registry_bundle"]
    if len(registry_inputs) != 1:
        raise ValueError("lowered_ir_requires_one_registry_bundle_input")
    registry_input = registry_inputs[0]
    if registry_input.manifest_profile_sha256 is None:
        raise ValueError(
            "execution_plan_method_registry_bundle_selected_profile_required_for_intervention_method_transfer"
        )
    registry_ref = ArtifactRef(
        artifact_id=registry_input.artifact_id,
        kind="core.registry_bundle",
        media_type="application/json",
        manifest_profile_sha256=registry_input.manifest_profile_sha256,
    )
    return load_registry_bundle_content(store, registry_ref)


def _slot_dependency_edges(
    nodes: list[ProgramNode], *, slot_registry: SlotRegistry | None = None
) -> list[ProgramEdge]:
    def _is_mechanism_node(node: ProgramNode) -> bool:
        if node.node_kind in {"mechanism", "method"}:
            return True
        return bool(node.op and node.op.op_kind in {"apply_mechanism", "apply_method"})

    mech_nodes = [node for node in nodes if _is_mechanism_node(node)]
    edge_keys: set[tuple[str, str]] = set()
    edges: list[ProgramEdge] = []
    state_path_by_slot = (
        {slot_id: spec.state_path for slot_id, spec in slot_registry.slots.items()}
        if slot_registry is not None
        else {}
    )
    for writer in mech_nodes:
        if not writer.outputs:
            continue
        writer_slots = set(writer.outputs)
        writer_paths = {
            state_path_by_slot[slot_id]
            for slot_id in writer_slots
            if state_path_by_slot.get(slot_id) is not None
        }
        for reader in mech_nodes:
            if writer.node_id == reader.node_id or not reader.inputs:
                continue
            reader_slots = set(reader.inputs) - set(reader.outputs)
            reader_paths = {
                state_path_by_slot[slot_id]
                for slot_id in reader_slots
                if state_path_by_slot.get(slot_id) is not None
            }
            if writer_slots.intersection(reader_slots) or writer_paths.intersection(reader_paths):
                key = (writer.node_id, reader.node_id)
                if key in edge_keys:
                    continue
                edge_keys.add(key)
                edges.append(
                    ProgramEdge(src=writer.node_id, dst=reader.node_id, relation="depends_on")
                )
    edges.sort(key=lambda edge: (edge.src, edge.dst, edge.relation))
    return edges


def _build_op_nodes(
    nodes: list[ProgramNode], constraint_ids: list[str]
) -> tuple[list[ProgramNode], list[ProgramEdge]]:
    existing = {node.node_id for node in nodes}
    merge_id = _unique_node_id("op.merge_state", existing)
    existing.add(merge_id)
    check_id = _unique_node_id("op.check_constraints", existing)

    op_nodes = [
        ProgramNode(
            node_id=merge_id,
            node_kind="op",
            mechanism_type=None,
            op=ProgramOp(op_kind="merge_state"),
        ),
        ProgramNode(
            node_id=check_id,
            node_kind="op",
            mechanism_type=None,
            op=ProgramOp(op_kind="check_constraints", params={"constraint_ids": constraint_ids}),
        ),
    ]

    op_edges: list[ProgramEdge] = []
    for node in nodes:
        if node.node_kind == "method":
            op_edges.append(ProgramEdge(src=node.node_id, dst=merge_id, relation="depends_on"))
        if (
            node.node_kind == "op"
            and node.op
            and node.op.op_kind
            in {
                "apply_mechanism",
                "apply_method",
            }
        ):
            op_edges.append(ProgramEdge(src=node.node_id, dst=merge_id, relation="depends_on"))
    op_edges.append(ProgramEdge(src=merge_id, dst=check_id, relation="depends_on"))
    return op_nodes, op_edges


def _model_dump(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value
