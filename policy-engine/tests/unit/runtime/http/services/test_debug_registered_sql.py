"""The fresh SQL profile recognizes the actual compiler closure and refuses extra reads."""

from __future__ import annotations

from types import SimpleNamespace

import polisyos.runtime.http.services.debug_registered_sql as debug_sql
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagNode
from polisyos.core.contracts.foundry import LoweredIRRef, ProgramEdge, ProgramNode, ProgramOp
from polisyos.core.contracts.variable_binding import REGISTERED_SQL_MEASUREMENT_LIMITATIONS
from polisyos.core.security import AccessScope, reset_current_access_scope, set_current_access_scope
from polisyos.foundry.compile._graph import build_program_graph
from polisyos.foundry.methods.catalog.policy.evaluation import ExAnteSimulationEstimator
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.runtime.http.services.debug_registered_sql import (
    _is_supported_restricted_execution_bundle,
    _is_supported_restricted_graph,
    read_registered_sql_debug_projection,
    read_registered_sql_source_use,
)


def _actual_compiler_graph(
    *, method_node_id: str = "ex_ante_node", reads: tuple[str, ...] = ("baseline", "scenario")
):
    MethodRegistry.get_instance().register(ExAnteSimulationEstimator, override=True)
    signature = ExAnteSimulationEstimator.signature
    plan = ExecutionPlan(
        plan_id="selected-ex-ante",
        method_dag=[
            MethodDagNode(
                node_id=method_node_id,
                method_fqn=signature.fqn,
                method_version=signature.version,
                backend=signature.execution_backend.value,
                params={"poverty_line": None},
                reads_slots=list(reads),
                writes_slots=["result"],
            )
        ],
    )
    graph, _ = build_program_graph(
        None,
        ir_ref=ArtifactRef(
            artifact_id="sha256:" + "a" * 64,
            kind="ir.trinity_bundle",
            media_type="application/json",
        ),
        lowered_ir_ref=LoweredIRRef(
            artifact_id="sha256:" + "b" * 64,
            kind="foundry.lowered_ir",
            media_type="application/json",
        ),
        mechanisms=[],
        constraint_ids=[],
        method_plan=plan,
    )
    return graph


def test_actual_compiler_housekeeping_is_supported() -> None:
    for method_node_id in ("ex_ante_node", "op.merge_state", "op.check_constraints"):
        for reads in (("baseline", "scenario"), ("scenario", "baseline")):
            graph = _actual_compiler_graph(method_node_id=method_node_id, reads=reads)
            assert graph.nodes[0].inputs == list(reads)
            assert _is_supported_restricted_graph(graph, method_node_id=method_node_id)


def test_actual_compiler_graph_with_unsupported_dependency_is_refused() -> None:
    graph = _actual_compiler_graph()
    method, merge, check = graph.nodes
    changed_check = check.model_copy(
        update={"op": ProgramOp(op_kind="check_constraints", params={"constraint_ids": ["x"]})}
    )
    extra = ProgramNode(node_id="hidden", node_kind="op", op=ProgramOp(op_kind="read_view"))
    adversaries = {
        "hidden_read": graph.model_copy(
            update={
                "nodes": [
                    method.model_copy(update={"inputs": ["baseline", "scenario", "hidden"]}),
                    merge,
                    check,
                ]
            }
        ),
        "duplicate_read": graph.model_copy(
            update={
                "nodes": [
                    method.model_copy(update={"inputs": ["baseline", "baseline"]}),
                    merge,
                    check,
                ]
            }
        ),
        "constraint": graph.model_copy(update={"nodes": [method, merge, changed_check]}),
        "extra_operation": graph.model_copy(update={"nodes": [method, merge, check, extra]}),
        "omitted_edge": graph.model_copy(
            update={"edges": [ProgramEdge(src="op.merge_state", dst="op.check_constraints")]}
        ),
        "reordered_nodes": graph.model_copy(update={"nodes": [method, check, merge]}),
    }

    for name, changed in adversaries.items():
        assert not _is_supported_restricted_graph(changed, method_node_id="ex_ante_node"), name


def test_actual_compiler_occurrence_inventory_requires_one_verified_full_invocation() -> None:
    graph = _actual_compiler_graph()
    invocation_id = "graph-invocation.000001"

    def make_bundle(*, statuses=("succeeded", "succeeded", "succeeded"), invocation_ids=None):
        invocation_ids = invocation_ids or (invocation_id,) * len(graph.nodes)
        occurrences = [
            SimpleNamespace(
                occurrence_id=f"{invocation_ids[index]}:{index}:{node.node_id}",
                invocation_id=invocation_ids[index],
                plan_index=index,
                node_id=node.node_id,
                node_kind=node.node_kind,
                status=statuses[index],
                restricted_call_witness=(
                    SimpleNamespace(status="verified") if index == 0 else None
                ),
            )
            for index, node in enumerate(graph.nodes)
        ]
        return SimpleNamespace(occurrences=occurrences), occurrences[0]

    bundle, method_occurrence = make_bundle()
    assert _is_supported_restricted_execution_bundle(
        graph=graph,
        bundle=bundle,
        method_occurrence=method_occurrence,
    )

    failed_housekeeping, selected_method = make_bundle(
        statuses=("succeeded", "failed", "succeeded")
    )
    second_run, _ = make_bundle(invocation_ids=("graph-invocation.000002",) * 3)
    second_invocation = SimpleNamespace(occurrences=[*bundle.occurrences, *second_run.occurrences])
    unverified_method, selected_unverified_method = make_bundle()
    selected_unverified_method.restricted_call_witness = SimpleNamespace(status="not_established")
    omitted_housekeeping, selected_omitted_method = make_bundle()
    omitted_housekeeping.occurrences.pop()
    legacy_single_method = SimpleNamespace(occurrences=[method_occurrence])

    adversaries = {
        "failed_housekeeping": (failed_housekeeping, selected_method),
        "second_invocation": (second_invocation, method_occurrence),
        "unverified_method": (unverified_method, selected_unverified_method),
        "omitted_housekeeping": (omitted_housekeeping, selected_omitted_method),
        "legacy_single_method": (legacy_single_method, method_occurrence),
    }
    for name, (candidate, selected) in adversaries.items():
        assert not _is_supported_restricted_execution_bundle(
            graph=graph,
            bundle=candidate,
            method_occurrence=selected,
        ), name


def test_source_use_requires_the_callers_exact_ambient_tenant_and_cell() -> None:
    run = SimpleNamespace(details=SimpleNamespace(tenant_id="tenant-a", cell_id="cell-a"))
    denied_scopes = (
        None,
        AccessScope.for_service(tenant_id="tenant-a", cell_id="cell-b", spiffe_id="spiffe://b"),
        AccessScope.for_service(tenant_id="tenant-b", cell_id="cell-a", spiffe_id="spiffe://b"),
    )
    for scope in denied_scopes:
        token = set_current_access_scope(scope)
        try:
            result = read_registered_sql_source_use(
                store=object(), control=object(), run=run, simulation_ref=object()
            )
        finally:
            reset_current_access_scope(token)
        assert result.status == "unknown"
        assert result.limitations == ("registered_sql_caller_scope_not_established",)


def _complete_sql_measurement_notes() -> tuple[str, ...]:
    return tuple(
        f"semantic_input_limitation:{code}" for code in REGISTERED_SQL_MEASUREMENT_LIMITATIONS
    )


def test_debug_dispatch_refuses_partial_sql_limitation_notes() -> None:
    notes = _complete_sql_measurement_notes()[:-1]
    source_use, graph_use, source_use_notes = read_registered_sql_debug_projection(
        store=object(),
        control=object(),
        run=SimpleNamespace(details=SimpleNamespace(tenant_id="tenant-a", cell_id="cell-a")),
        simulation_ref=object(),
        simulation_notes=notes,
    )

    assert source_use is not None
    assert source_use.status == "unknown"
    assert source_use.limitations == ("registered_sql_mixed_limitation_profile_not_established",)
    assert graph_use is None
    assert source_use_notes == ()


def test_debug_dispatch_routes_exact_vector_profile_to_exante_reader(monkeypatch) -> None:
    source_use = object()
    calls = []

    def use_exante(**kwargs):
        calls.append(kwargs)
        if kwargs.get("_aggregate_read_budget") is not None:
            kwargs["_candidate_notes_collector"].extend(
                debug_sql._REGISTERED_SQL_STATE_VECTOR_CANDIDATE_NOTES
            )
        return source_use

    monkeypatch.setattr(debug_sql, "_selected_sql_state_vector_profile", lambda **_: True)
    monkeypatch.setattr(debug_sql, "read_registered_sql_source_use", use_exante)
    monkeypatch.setattr(
        debug_sql,
        "read_registered_sql_graph_source_use",
        lambda **_: (_ for _ in ()).throw(AssertionError("vector profile used graph reader")),
    )
    result, graph_use, source_use_notes = read_registered_sql_debug_projection(
        store=object(),
        control=object(),
        run=object(),
        simulation_ref=object(),
        simulation_notes=_complete_sql_measurement_notes(),
    )

    assert result is source_use
    assert graph_use is None
    assert source_use_notes == debug_sql._REGISTERED_SQL_STATE_VECTOR_CANDIDATE_NOTES
    assert len(calls) == 1
    assert calls[0]["_aggregate_read_budget"] is not None


def test_debug_dispatch_preserves_legacy_graph_and_unkeyed_routes(monkeypatch) -> None:
    graph_use = object()
    exante_use = object()
    graph_calls = []
    exante_calls = []

    def use_graph(**kwargs):
        graph_calls.append(kwargs)
        return graph_use

    def use_exante(**kwargs):
        exante_calls.append(kwargs)
        return exante_use

    monkeypatch.setattr(debug_sql, "_selected_sql_state_vector_profile", lambda **_: False)
    monkeypatch.setattr(debug_sql, "read_registered_sql_graph_source_use", use_graph)
    monkeypatch.setattr(debug_sql, "read_registered_sql_source_use", use_exante)
    complete, no_limitations, complete_notes = read_registered_sql_debug_projection(
        store=object(),
        control=object(),
        run=object(),
        simulation_ref=object(),
        simulation_notes=_complete_sql_measurement_notes(),
    )
    unkeyed, no_graph, unkeyed_notes = read_registered_sql_debug_projection(
        store=object(),
        control=object(),
        run=object(),
        simulation_ref=object(),
        simulation_notes=(),
    )

    assert complete is None
    assert no_limitations is graph_use
    assert unkeyed is exante_use
    assert no_graph is None
    assert complete_notes == unkeyed_notes == ()
    assert len(graph_calls) == 1
    assert len(exante_calls) == 1
