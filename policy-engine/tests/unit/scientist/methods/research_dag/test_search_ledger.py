from __future__ import annotations

import pytest

from polisyos.core.artifacts.manifest import ProducerInfo, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.execution_plan import (
    ExecutionPlan,
    ExecutionPlanRef,
    MethodCatalogSnapshot,
    MethodCatalogSnapshotRef,
    PreflightReport,
    PreflightReportRef,
)
from polisyos.scientist.methods.autotune.execution_plan import (
    ExecutionPlanSearchCandidateOutcome,
    ExecutionPlanSearchConfig,
    build_execution_plan_search_ledger,
    execution_plan_search_candidate_id,
)
from polisyos.scientist.methods.research_dag.builder import ResearchDAGBuilder
from polisyos.scientist.methods.research_dag.models import ResearchNodeType
from polisyos.scientist.methods.research_dag.persistence import (
    load_execution_plan_search_ledger,
    load_research_dag,
    persist_execution_plan_search_ledger,
    persist_research_dag,
)
from polisyos.scientist.methods.research_dag.projections import (
    project_execution_plan_search_ledger_to_research_audit,
)
from polisyos.scientist.methods.research_dag.replay import (
    ReplayMode,
    plan_research_replay,
    replay_research_path,
)


def _put_selected(store, payload, kind: str, schema_name: str, version: str = "1.0"):
    model_dump = getattr(payload, "model_dump", None)
    value = model_dump(mode="json") if callable(model_dump) else payload
    return store.put_json(
        value,
        PutOptions(
            kind=kind,
            media_type="application/json",
            producer=ProducerInfo(component="test.search_ledger", version="1.0"),
            schema=SchemaInfo(name=schema_name, version=version),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _stored_trace(store: FileSystemCAS):
    plan = ExecutionPlan(plan_id="plan-search", run_id="run-search")
    plan_ref = ExecutionPlanRef.model_validate(
        _put_selected(
            store,
            plan,
            "scientist.execution_plan",
            "test.ExecutionPlan",
        ).model_dump(mode="python")
    )
    catalog = MethodCatalogSnapshot(snapshot_id="catalog-search", run_id="run-search")
    catalog_ref = MethodCatalogSnapshotRef.model_validate(
        _put_selected(
            store,
            catalog,
            "foundry.method_catalog_snapshot",
            "test.MethodCatalogSnapshot",
        ).model_dump(mode="python")
    )
    preflight = PreflightReport(plan_ref=plan_ref, catalog_snapshot_ref=catalog_ref)
    preflight_ref = PreflightReportRef.model_validate(
        _put_selected(
            store,
            preflight,
            "scientist.preflight_report",
            "test.PreflightReport",
        ).model_dump(mode="python")
    )
    first = ExecutionPlanSearchConfig(params={"ridge": 0.1})
    second = ExecutionPlanSearchConfig(params={"ridge": 1.0})
    first_id = execution_plan_search_candidate_id(first)
    second_id = execution_plan_search_candidate_id(second)
    candidate_ref = _put_selected(
        store,
        first,
        "scientist.autotune.execution_plan.candidate",
        "test.ExecutionPlanSearchConfig",
    )
    evaluation_ref = _put_selected(
        store,
        {"candidate_ref": candidate_ref.model_dump(mode="json"), "measured": True},
        "scientist.autotune.execution_plan.evaluation",
        "test.BenchmarkEvaluation",
    )
    ledger = build_execution_plan_search_ledger(
        ledger_id="search-final",
        run_id="run-search",
        candidate_configs=[first, second],
        candidate_outcomes={
            first_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                candidate_ref=candidate_ref,
                evaluation_ref=evaluation_ref,
            )
        },
        base_execution_plan=plan,
        base_execution_plan_ref=plan_ref,
        catalog_snapshot=catalog,
        catalog_snapshot_ref=catalog_ref,
        preflight_report=preflight,
        preflight_report_ref=preflight_ref,
        seed=17,
        evaluation_budget=1,
        selected_candidate_id=first_id,
        stop_reason="evaluation_budget_reached",
    )
    return ledger, first_id, second_id


def test_search_ledger_fresh_read_reconciles_machine_projection_and_replay(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ledger, first_id, second_id = _stored_trace(store)
    ledger_ref = persist_execution_plan_search_ledger(store, ledger)
    assert load_execution_plan_search_ledger(store, ledger_ref) == ledger

    audit = project_execution_plan_search_ledger_to_research_audit(
        ledger,
        search_ledger_ref=ledger_ref,
        workflow_id="scientist_policy_design",
    )
    builder = ResearchDAGBuilder(run_id="run-search", workflow_id="scientist_policy_design")
    builder.add_node(
        node_type=ResearchNodeType.PLAN,
        producer="test.search_ledger",
        summary="Record bounded execution-plan candidate search.",
    )
    base_dag = builder.artifact()
    dag_payload = base_dag.model_dump(mode="json")
    dag_payload["schema_version"] = "1.2"
    dag_payload["search_ledger_audits"] = [audit.model_dump(mode="json")]
    dag = type(base_dag).model_validate(dag_payload)
    dag_ref = persist_research_dag(store, dag)
    loaded = load_research_dag(store, dag_ref)

    assert loaded == dag
    assert loaded.search_ledger_audits[0].candidate_rows[0].candidate_id == first_id
    assert loaded.search_ledger_audits[0].frontier_candidate_ids == (second_id,)
    assessment = replay_research_path(loaded).search_ledger_assessments[0]
    assert assessment.status == "receipt_only"
    assert assessment.completion_status == "open"
    assert assessment.selection_status == "best_so_far"
    assert assessment.frontier_candidate_ids == [second_id]
    replay_plan = plan_research_replay(
        loaded,
        dag_ref=dag_ref,
        mode=ReplayMode.AUDIT_RECONSTRUCTION,
    )
    assert ledger_ref in replay_plan.required_artifact_refs


def test_fresh_dag_reader_rejects_removed_candidate_in_projection(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ledger, _, _ = _stored_trace(store)
    ledger_ref = persist_execution_plan_search_ledger(store, ledger)
    audit = project_execution_plan_search_ledger_to_research_audit(
        ledger,
        search_ledger_ref=ledger_ref,
        workflow_id="scientist_policy_design",
    )
    builder = ResearchDAGBuilder(run_id="run-search", workflow_id="scientist_policy_design")
    builder.add_node(
        node_type=ResearchNodeType.PLAN,
        producer="test.search_ledger",
        summary="Record bounded execution-plan candidate search.",
    )
    base_dag = builder.artifact()
    dag_payload = base_dag.model_dump(mode="json")
    dag_payload["schema_version"] = "1.2"
    audit_payload = audit.model_dump(mode="json")
    audit_payload["candidate_rows"] = audit_payload["candidate_rows"][:1]
    audit_payload["frontier_candidate_ids"] = []
    dag_payload["search_ledger_audits"] = [audit_payload]
    tampered_dag = type(base_dag).model_validate(dag_payload)
    tampered_ref = persist_research_dag(store, tampered_dag)

    with pytest.raises(ValueError, match="research_dag_search_ledger_projection_mismatch"):
        load_research_dag(store, tampered_ref)
