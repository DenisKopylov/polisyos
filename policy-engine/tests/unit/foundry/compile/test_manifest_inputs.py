"""Verify compiler input lineage against exact CAS manifest selections."""

from __future__ import annotations

from pathlib import Path

from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, ProducerInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.execution_plan import ExecutionPlanRef, PreflightReportRef
from polisyos.foundry.compile.manifest_inputs import (
    execution_plan_input_refs,
    program_graph_input_refs,
)


def _put_selected_input(
    store: FileSystemCAS, kind: str, *, name: str = "", version: str = "1.0.0"
) -> ArtifactRef:
    return store.put_json(
        {"kind": kind, "name": name},
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=ProducerInfo(component="test.foundry.compiler", version=version),
        ),
        return_selected_profile=True,
    )


def _assert_selected_edges(
    edges: list[InputRef], expected: tuple[tuple[str, ArtifactRef], ...]
) -> None:
    assert all(ref.manifest_profile_sha256 is not None for _, ref in expected)
    assert [(edge.role, edge.artifact_id, edge.manifest_profile_sha256) for edge in edges] == [
        (role, ref.artifact_id, ref.manifest_profile_sha256) for role, ref in expected
    ]


def test_exec_plan_edges_preserve_required_and_optional_selected_inputs(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    graph = _put_selected_input(store, "foundry.program_graph")
    treasury = _put_selected_input(store, "foundry.treasury_plan")
    bindings = _put_selected_input(store, "foundry.method_metric_binding_set")
    required = (("program_graph", graph), ("treasury_plan", treasury))

    without_bindings = execution_plan_input_refs(
        program_graph_ref=graph,
        treasury_plan_ref=treasury,
        method_metric_binding_set_ref=None,
    )
    with_bindings = execution_plan_input_refs(
        program_graph_ref=graph,
        treasury_plan_ref=treasury,
        method_metric_binding_set_ref=bindings,
    )

    _assert_selected_edges(without_bindings, required)
    _assert_selected_edges(with_bindings, (*required, ("method_metric_bindings", bindings)))


def test_program_graph_edges_bind_only_the_selected_plan_profile(tmp_path: Path) -> None:
    root = tmp_path / "cas"
    store = FileSystemCAS(root)
    policy = _put_selected_input(store, "ir.trinity_bundle")
    registry = _put_selected_input(store, "core.registry_bundle")
    link = _put_selected_input(store, "compiler.link_report")
    lowered = _put_selected_input(store, "foundry.lowered_ir")
    alpha = _put_selected_input(store, "foundry.lowered_mechanism_payload", name="alpha")
    omega = _put_selected_input(store, "foundry.lowered_mechanism_payload", name="omega")
    plan = _put_selected_input(store, "scientist.execution_plan")
    alternate_plan = _put_selected_input(store, "scientist.execution_plan", version="2.0.0")
    preflight = _put_selected_input(store, "scientist.preflight_report")
    assert plan.artifact_id == alternate_plan.artifact_id
    assert plan.manifest_profile_sha256 != alternate_plan.manifest_profile_sha256

    without_optional = program_graph_input_refs(
        policy_ref=policy,
        registry_bundle_ref=None,
        link_report_ref=None,
        lowered_ir_ref=None,
        params_refs={},
    )
    _assert_selected_edges(without_optional, (("ir", policy),))

    base_roles = (
        ("ir", policy),
        ("registry_bundle", registry),
        ("link_report", link),
        ("lowered_ir", lowered),
    )
    param_roles = (("params:alpha", alpha), ("params:omega", omega))
    views = []
    for selected in (plan, alternate_plan):
        edges = program_graph_input_refs(
            policy_ref=policy,
            registry_bundle_ref=registry,
            link_report_ref=link,
            lowered_ir_ref=lowered,
            params_refs={"omega": omega, "alpha": alpha},
            method_execution_plan_ref=ExecutionPlanRef.model_validate(selected.model_dump()),
            preflight_report_ref=PreflightReportRef.model_validate(preflight.model_dump()),
        )
        _assert_selected_edges(
            edges,
            (
                *base_roles,
                ("execution_plan_source", selected),
                ("preflight_report", preflight),
                *param_roles,
            ),
        )
        views.append(
            store.put_json(
                {"graph": "same payload"},
                PutOptions(
                    kind="foundry.program_graph", media_type="application/json", inputs=edges
                ),
                return_selected_profile=True,
            )
        )

    original, alternate = views
    assert original.artifact_id == alternate.artifact_id
    assert original.manifest_profile_sha256 != alternate.manifest_profile_sha256
    reopened = FileSystemCAS(root)
    _assert_selected_edges(
        reopened.get_manifest(original).inputs,
        (
            *base_roles,
            ("execution_plan_source", plan),
            ("preflight_report", preflight),
            *param_roles,
        ),
    )
    _assert_selected_edges(
        reopened.get_manifest(alternate).inputs,
        (
            *base_roles,
            ("execution_plan_source", alternate_plan),
            ("preflight_report", preflight),
            *param_roles,
        ),
    )
