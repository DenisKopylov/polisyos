from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef, ProducerInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, fingerprint
from polisyos.core.contracts.execution_plan import (
    ExecutionPlan,
    ExecutionPlanRef,
    MethodCatalogSnapshot,
    MethodCatalogSnapshotRef,
    MethodDagNode,
    NormalizedMethodDependencies,
    PreflightReport,
    PreflightReportRef,
)
from polisyos.core.contracts.foundry import (
    ExecPlanRef,
    MethodExecutionBundle,
    MethodExecutionBundleRef,
    MethodExecutionDispatchRecord,
    MethodExecutionOccurrence,
    MethodMetricBindingSetRef,
    ProgramGraph,
    ProgramGraphRef,
)
from polisyos.foundry.compile.manifest_inputs import program_graph_input_refs
from polisyos.scientist.methods.research_dag.comparison import compare_research_trajectories
from polisyos.scientist.methods.research_dag.invalidation import (
    SourceInvalidationEvent,
    propagate_source_invalidation,
)
from polisyos.scientist.methods.research_dag.models import ResearchDAGArtifact
from polisyos.scientist.methods.research_dag.persistence import (
    load_research_dag,
    persist_research_dag,
    research_dag_inputs,
)
from polisyos.scientist.methods.research_dag.projections import (
    project_method_execution_bundle_to_research_dag,
)
from polisyos.scientist.methods.research_dag.replay import ReplayMode, plan_research_replay


def _ref(kind: str, suffix: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + suffix * 64,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "f" * 64,
    )


def _content_bound_ref(ref_type, kind: str, payload):
    return ref_type.model_validate(
        ArtifactRef(
            artifact_id=fingerprint(
                payload.model_dump(mode="json"),
                prefix=True,
                canon_spec=CanonSpec(forbid_floats=False),
            ),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256="sha256:" + "f" * 64,
        ).model_dump(mode="python")
    )


def _projection_case(
    *,
    actual_method_fqn: str = "test.metric",
    occurrence_status: str = "planned",
):
    plan = ExecutionPlan(
        plan_id="plan_branch",
        run_id="run_branch",
        method_dag=[
            MethodDagNode(
                node_id="method.one",
                method_fqn="test.metric",
                method_version="1.0.0",
            )
        ],
    )
    catalog = MethodCatalogSnapshot(snapshot_id="catalog_branch", run_id="run_branch")
    plan_ref = _content_bound_ref(ExecutionPlanRef, "scientist.execution_plan", plan)
    catalog_ref = _content_bound_ref(
        MethodCatalogSnapshotRef,
        "foundry.method_catalog_snapshot",
        catalog,
    )
    resolution_basis = {
        "plan_hash": plan.stable_hash(),
        "catalog_hash": catalog.stable_hash(),
        "edges": [],
        "input_bindings": [],
        "output_bindings": [],
        "execution_order": ["method.one"],
    }
    dependencies = NormalizedMethodDependencies(
        plan_hash=plan.stable_hash(),
        catalog_hash=catalog.stable_hash(),
        execution_order=("method.one",),
        resolution_hash=fingerprint(
            resolution_basis,
            canon_spec=CanonSpec(forbid_floats=False),
        ),
    )
    preflight = PreflightReport(
        schema_version="1.1",
        plan_ref=plan_ref,
        catalog_snapshot_ref=catalog_ref,
        normalized_method_dependencies=dependencies,
        ready_to_run=True,
    )
    preflight_ref = _content_bound_ref(PreflightReportRef, "scientist.preflight_report", preflight)
    started_at = datetime(2026, 12, 1, tzinfo=UTC) if occurrence_status == "succeeded" else None
    occurrence = MethodExecutionOccurrence(
        occurrence_id="graph-invocation.000001:0:method.one",
        invocation_id="graph-invocation.000001",
        plan_index=0,
        node_id="method.one",
        node_kind="method",
        status=occurrence_status,
        method_fqn=actual_method_fqn,
        method_version="1.0.0",
        method_abi_digest="a" * 64,
        method_abi_digest_algorithm="blake2b",
        dispatch=MethodExecutionDispatchRecord(
            outcome="not_run" if occurrence_status == "planned" else "succeeded",
            started_at=started_at,
            completed_at=(started_at + timedelta(seconds=1)) if started_at is not None else None,
            input_state_status="not_started",
            parameter_resolution_status="captured",
            parameter_inventory_observed_count=0,
            parameter_inventory_limit=32,
            seed_status="not_started",
            rng_state_status="not_started",
            backend_identity_status="not_started",
            backend_trace_status="not_started",
            fallback_status="not_started",
        ),
    )
    bundle = MethodExecutionBundle(
        program_graph_ref=ProgramGraphRef.model_validate(
            _ref("foundry.program_graph", "4").model_dump(mode="python")
        ),
        exec_plan_ref=ExecPlanRef.model_validate(
            _ref("foundry.exec_plan", "5").model_dump(mode="python")
        ),
        method_metric_binding_set_ref=MethodMetricBindingSetRef.model_validate(
            _ref("foundry.method_metric_binding_set", "6").model_dump(mode="python")
        ),
        occurrences=[occurrence],
    )
    bundle_ref = _content_bound_ref(
        MethodExecutionBundleRef,
        "foundry.method_execution_bundle",
        bundle,
    )
    return plan, catalog, preflight, bundle, plan_ref, catalog_ref, preflight_ref, bundle_ref


def _project(case, *, artifact_store=None):
    plan, catalog, preflight, bundle, plan_ref, catalog_ref, preflight_ref, bundle_ref = case
    return project_method_execution_bundle_to_research_dag(
        run_id="run_branch",
        workflow_id="scientist_policy_design",
        execution_plan=plan,
        execution_plan_ref=plan_ref,
        catalog_snapshot=catalog,
        catalog_snapshot_ref=catalog_ref,
        preflight_report=preflight,
        preflight_report_ref=preflight_ref,
        method_execution_bundle=bundle,
        method_execution_bundle_ref=bundle_ref,
        artifact_store=artifact_store,
    )


def _put_selected(store, payload, kind: str, *, version: str = "1.0.0", inputs=None):
    model_dump = getattr(payload, "model_dump", None)
    canonical_payload = model_dump(mode="json") if callable(model_dump) else payload
    return store.put_json(
        canonical_payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=ProducerInfo(component="test.scientist.research_dag", version=version),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _stored_projection_case(
    store: FileSystemCAS,
    *,
    occurrence_status: str = "succeeded",
    use_alternate_graph_plan_profile: bool = False,
):
    plan = ExecutionPlan(
        plan_id="plan_branch",
        run_id="run_branch",
        method_dag=[
            MethodDagNode(node_id="method.one", method_fqn="test.metric", method_version="1.0.0")
        ],
    )
    catalog = MethodCatalogSnapshot(snapshot_id="catalog_branch", run_id="run_branch")
    plan_ref = ExecutionPlanRef.model_validate(
        _put_selected(store, plan, "scientist.execution_plan").model_dump(mode="python")
    )
    catalog_ref = MethodCatalogSnapshotRef.model_validate(
        _put_selected(store, catalog, "foundry.method_catalog_snapshot").model_dump(mode="python")
    )
    resolution_basis = {
        "plan_hash": plan.stable_hash(),
        "catalog_hash": catalog.stable_hash(),
        "edges": [],
        "input_bindings": [],
        "output_bindings": [],
        "execution_order": ["method.one"],
    }
    dependencies = NormalizedMethodDependencies(
        plan_hash=plan.stable_hash(),
        catalog_hash=catalog.stable_hash(),
        execution_order=("method.one",),
        resolution_hash=fingerprint(
            resolution_basis,
            canon_spec=CanonSpec(forbid_floats=False),
        ),
    )
    preflight = PreflightReport(
        schema_version="1.1",
        plan_ref=plan_ref,
        catalog_snapshot_ref=catalog_ref,
        normalized_method_dependencies=dependencies,
        ready_to_run=True,
    )
    preflight_ref = PreflightReportRef.model_validate(
        _put_selected(store, preflight, "scientist.preflight_report").model_dump(mode="python")
    )

    graph_plan_ref = plan_ref
    if use_alternate_graph_plan_profile:
        alternate_plan_ref = ExecutionPlanRef.model_validate(
            _put_selected(
                store,
                plan,
                "scientist.execution_plan",
                version="2.0.0",
            ).model_dump(mode="python")
        )
        assert alternate_plan_ref.artifact_id == plan_ref.artifact_id
        assert alternate_plan_ref.manifest_profile_sha256 != plan_ref.manifest_profile_sha256
        graph_plan_ref = alternate_plan_ref

    policy_ref = _put_selected(store, {"policy": "candidate"}, "ir.trinity_bundle")
    graph_inputs = program_graph_input_refs(
        policy_ref=policy_ref,
        registry_bundle_ref=None,
        link_report_ref=None,
        lowered_ir_ref=None,
        params_refs={},
        method_execution_plan_ref=graph_plan_ref,
        preflight_report_ref=preflight_ref,
    )
    graph = ProgramGraph(ir_ref=policy_ref)
    program_graph_ref = ProgramGraphRef.model_validate(
        _put_selected(
            store,
            graph,
            "foundry.program_graph",
            inputs=graph_inputs,
        ).model_dump(mode="python")
    )
    started_at = datetime(2026, 12, 1, tzinfo=UTC)
    occurrence = MethodExecutionOccurrence(
        occurrence_id="graph-invocation.000001:0:method.one",
        invocation_id="graph-invocation.000001",
        plan_index=0,
        node_id="method.one",
        node_kind="method",
        status=occurrence_status,
        method_fqn="test.metric",
        method_version="1.0.0",
        method_abi_digest="a" * 64,
        method_abi_digest_algorithm="blake2b",
        dispatch=MethodExecutionDispatchRecord(
            outcome="succeeded" if occurrence_status == "succeeded" else "not_run",
            started_at=started_at if occurrence_status == "succeeded" else None,
            completed_at=started_at + timedelta(seconds=1)
            if occurrence_status == "succeeded"
            else None,
            input_state_status="not_started",
            parameter_resolution_status="captured",
            parameter_inventory_observed_count=0,
            parameter_inventory_limit=32,
            seed_status="not_started",
            rng_state_status="not_started",
            backend_identity_status="not_started",
            backend_trace_status="not_started",
            fallback_status="not_started",
        ),
    )
    bundle = MethodExecutionBundle(
        program_graph_ref=program_graph_ref,
        exec_plan_ref=ExecPlanRef.model_validate(
            _ref("foundry.exec_plan", "5").model_dump(mode="python")
        ),
        method_metric_binding_set_ref=MethodMetricBindingSetRef.model_validate(
            _ref("foundry.method_metric_binding_set", "6").model_dump(mode="python")
        ),
        occurrences=[occurrence],
    )
    bundle_ref = MethodExecutionBundleRef.model_validate(
        _put_selected(store, bundle, "foundry.method_execution_bundle").model_dump(mode="python")
    )
    return plan, catalog, preflight, bundle, plan_ref, catalog_ref, preflight_ref, bundle_ref


def test_method_branch_projection_preserves_plan_and_marks_unexecuted_occurrence() -> None:
    dag = _project(_projection_case())

    audit = dag.method_branch_audits[0]
    method_node = next(node for node in dag.nodes if node.node_type.value == "method_execution")
    assert audit.audit_status == "partial"
    assert audit.target_binding_status == "not_established"
    assert audit.execution_plan_binding_status == "not_established"
    assert "program_graph_manifest_reader_not_supplied" in audit.limitations
    assert audit.execution_order == ("method.one",)
    assert audit.occurrences[0].execution_status == "planned"
    assert "method_occurrence_not_executed:method.one" in audit.limitations
    assert method_node.metadata["method_identity_status"] == "matched"
    assert method_node.metadata["target_binding_status"] == "not_established"


def test_legacy_research_dag_without_branch_audit_still_loads() -> None:
    current = _project(_projection_case())
    legacy_payload = current.model_copy(
        update={"schema_version": "1.0", "method_branch_audits": []}
    ).model_dump(mode="json")

    loaded = ResearchDAGArtifact.model_validate(legacy_payload)

    assert loaded.schema_version == "1.0"
    assert loaded.method_branch_audits == []


def test_method_branch_projection_exposes_method_identity_mismatch() -> None:
    dag = _project(_projection_case(actual_method_fqn="test.other"))

    audit = dag.method_branch_audits[0]
    method_node = next(node for node in dag.nodes if node.node_type.value == "method_execution")
    assert audit.audit_status == "partial"
    assert "method_identity_mismatch:method.one" in audit.limitations
    assert audit.occurrences[0].method_identity_status == "mismatch"
    assert audit.occurrences[0].observed_method_identities == ("test.other@1.0.0",)
    assert method_node.metadata["method_identity_status"] == "mismatch"


def test_method_branch_projection_reconciles_manifest_bound_execution_but_keeps_target_unbound(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    dag = _project(
        _stored_projection_case(store, occurrence_status="succeeded"),
        artifact_store=store,
    )

    audit = dag.method_branch_audits[0]
    assert audit.audit_status == "reconciled"
    assert audit.occurrences[0].execution_status == "succeeded"
    assert audit.execution_plan_binding_status == "reconciled"
    assert audit.target_binding_status == "not_established"
    assert "target_binding_not_established" in audit.limitations


def test_persisted_method_branch_audit_cold_reprojects_from_selected_sources(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    dag = _project(_stored_projection_case(store), artifact_store=store)
    dag_ref = persist_research_dag(store, dag)

    loaded = load_research_dag(store, dag_ref)
    assert loaded.method_branch_audits == dag.method_branch_audits


def test_persisted_method_branch_audit_rejects_status_substitution(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    dag = _project(_stored_projection_case(store), artifact_store=store)
    audit = dag.method_branch_audits[0]
    substituted_audit = audit.model_copy(
        update={
            "audit_status": "partial",
            "limitations": tuple(sorted((*audit.limitations, "audit_status_substituted"))),
        }
    )
    substituted_dag = dag.model_copy(update={"method_branch_audits": [substituted_audit]})
    dag_ref = persist_research_dag(store, substituted_dag)

    with pytest.raises(ValueError, match="research_dag_method_branch_projection_mismatch"):
        load_research_dag(store, dag_ref)


@pytest.mark.parametrize(
    "source_field",
    [
        ("execution_plan_ref",),
        ("catalog_snapshot_ref",),
        ("preflight_report_ref",),
        ("method_execution_bundle_ref",),
    ],
)
def test_persisted_method_branch_audit_rejects_stale_selected_source_profile(
    tmp_path,
    source_field: tuple[str],
) -> None:
    (source_field,) = source_field
    store = FileSystemCAS(tmp_path / "cas")
    dag = _project(_stored_projection_case(store), artifact_store=store)
    audit = dag.method_branch_audits[0]
    source_ref = getattr(audit, source_field)
    stale_ref = source_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64})
    substituted_audit = audit.model_copy(update={source_field: stale_ref})
    substituted_dag = dag.model_copy(update={"method_branch_audits": [substituted_audit]})
    dag_ref = persist_research_dag(store, substituted_dag)

    with pytest.raises(ValueError):
        load_research_dag(store, dag_ref)


def test_wrong_program_graph_plan_profile_cannot_reconcile_unchanged_occurrence_rows(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    valid = _project(_stored_projection_case(store), artifact_store=store)
    swapped = _project(
        _stored_projection_case(store, use_alternate_graph_plan_profile=True),
        artifact_store=store,
    )

    valid_audit = valid.method_branch_audits[0]
    swapped_audit = swapped.method_branch_audits[0]
    assert swapped_audit.occurrences == valid_audit.occurrences
    assert swapped_audit.execution_plan_binding_status == "not_established"
    assert swapped_audit.audit_status == "partial"
    assert "program_graph_plan_or_preflight_lineage_mismatch" in swapped_audit.limitations


def test_method_branch_projection_rejects_same_ref_with_substituted_bundle_content() -> None:
    original = _projection_case()
    substituted = _projection_case(actual_method_fqn="test.other")
    plan, catalog, preflight, _, plan_ref, catalog_ref, preflight_ref, bundle_ref = original
    bundle = substituted[3]

    with pytest.raises(
        ValueError, match="method execution bundle ref does not match artifact content"
    ):
        project_method_execution_bundle_to_research_dag(
            run_id="run_branch",
            workflow_id="scientist_policy_design",
            execution_plan=plan,
            execution_plan_ref=plan_ref,
            catalog_snapshot=catalog,
            catalog_snapshot_ref=catalog_ref,
            preflight_report=preflight,
            preflight_report_ref=preflight_ref,
            method_execution_bundle=bundle,
            method_execution_bundle_ref=bundle_ref,
        )


def test_method_branch_audit_refs_are_replay_and_persistence_inputs() -> None:
    dag = _project(_projection_case())
    audit = dag.method_branch_audits[0]

    plan = plan_research_replay(
        dag,
        dag_ref=ArtifactRef(
            artifact_id="sha256:" + "8" * 64,
            kind="scientist.research_dag",
            media_type="application/json",
            manifest_profile_sha256="sha256:" + "e" * 64,
        ),
        mode=ReplayMode.PINNED_INPUT_REPLAY,
    )
    input_rows = research_dag_inputs(method_branch_audits=dag.method_branch_audits)

    expected_refs = {
        (str(ref.artifact_id), ref.manifest_profile_sha256) for ref in audit.artifact_refs()
    }
    replay_refs = {
        (str(ref.artifact_id), ref.manifest_profile_sha256) for ref in plan.required_artifact_refs
    }
    persisted_refs = {(str(row.artifact_id), row.manifest_profile_sha256) for row in input_rows}
    assert expected_refs <= replay_refs
    assert expected_refs <= persisted_refs
    assert plan.method_branch_assessments[0].status == "unavailable"
    assert plan.replay_status == "legacy_minimal"


def test_method_branch_source_invalidation_marks_its_audit() -> None:
    dag = _project(_projection_case())
    audit = dag.method_branch_audits[0]
    bundle_ref = audit.method_execution_bundle_ref

    impact = propagate_source_invalidation(
        dag,
        SourceInvalidationEvent(
            event_id="invalidate_method_bundle",
            source_ref=bundle_ref,
            invalidation_type="stale",
            reason="The captured execution bundle was withdrawn from current use.",
        ),
    )

    assert impact.affected_method_branch_audit_ids == [audit.audit_id]
    assert impact.affected_node_ids


def test_method_branch_comparison_reports_changed_occurrence_binding() -> None:
    old = _project(_projection_case())
    new = _project(_projection_case(actual_method_fqn="test.other"))

    report = compare_research_trajectories(old, new)

    assert report.added_method_branch_audit_ids
    assert report.removed_method_branch_audit_ids
    assert "Method branch audit changed" in report.explanation
