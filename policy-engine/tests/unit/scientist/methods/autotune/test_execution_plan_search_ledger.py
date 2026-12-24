from __future__ import annotations

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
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
    build_execution_plan_generation_context,
    build_execution_plan_search_ledger,
    default_execution_plan_policy,
    execution_plan_search_candidate_id,
)
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    SearchLoopSpec,
    load_model_artifact,
    persist_benchmark_suite,
)
from polisyos.scientist.methods.autotune.registry import ChampionRegistry
from polisyos.scientist.methods.autotune.runtime import (
    PydanticMutationCodec,
    SearchLoopRunner,
    SequenceCandidateGenerator,
)


def _ref(ref_cls, kind: str, suffix: str):
    return ref_cls.model_validate(
        ArtifactRef(
            artifact_id="sha256:" + suffix * 64,
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256="sha256:" + "f" * 64,
        ).model_dump(mode="python")
    )


def _basis():
    plan = ExecutionPlan(plan_id="plan-search", run_id="run-search")
    plan_ref = _ref(ExecutionPlanRef, "scientist.execution_plan", "1")
    catalog = MethodCatalogSnapshot(snapshot_id="catalog-search", run_id="run-search")
    catalog_ref = _ref(
        MethodCatalogSnapshotRef,
        "foundry.method_catalog_snapshot",
        "2",
    )
    preflight = PreflightReport(plan_ref=plan_ref, catalog_snapshot_ref=catalog_ref)
    preflight_ref = _ref(PreflightReportRef, "scientist.preflight_report", "3")
    return plan, plan_ref, catalog, catalog_ref, preflight, preflight_ref


def _configs() -> tuple[ExecutionPlanSearchConfig, ExecutionPlanSearchConfig]:
    return (
        ExecutionPlanSearchConfig(params={"ridge": 0.1}),
        ExecutionPlanSearchConfig(params={"ridge": 1.0}),
    )


def test_budget_stops_keep_the_full_denominator_and_open_frontier() -> None:
    plan, plan_ref, catalog, catalog_ref, preflight, preflight_ref = _basis()
    first, second = _configs()
    first_id = execution_plan_search_candidate_id(first)
    second_id = execution_plan_search_candidate_id(second)
    evaluation_ref = _ref(ArtifactRef, "scientist.autotune.execution_plan.evaluation", "4")
    ledger = build_execution_plan_search_ledger(
        ledger_id="search-open",
        run_id="run-search",
        candidate_configs=[first, second],
        candidate_outcomes={
            first_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                evaluation_ref=evaluation_ref,
            )
        },
        base_execution_plan=plan,
        base_execution_plan_ref=plan_ref,
        catalog_snapshot=catalog,
        catalog_snapshot_ref=catalog_ref,
        preflight_report=preflight,
        preflight_report_ref=preflight_ref,
        seed=7,
        evaluation_budget=1,
        selected_candidate_id=first_id,
        stop_reason="evaluation_budget_reached",
    )

    assert ledger.candidate_ids == (first_id, second_id)
    assert ledger.evaluated_candidate_ids == (first_id,)
    assert ledger.frontier_candidate_ids == (second_id,)
    assert ledger.completion_status == "open"
    assert ledger.selection_status == "best_so_far"
    assert ledger.authority_purpose == "candidate_search_trace"
    assert "unbounded_optimality" in ledger.may_not_use_for


def test_exhaustion_requires_a_pinned_finite_basis_and_empty_frontier() -> None:
    plan, plan_ref, catalog, catalog_ref, preflight, preflight_ref = _basis()
    first, second = _configs()
    first_id = execution_plan_search_candidate_id(first)
    second_id = execution_plan_search_candidate_id(second)
    first_eval = _ref(ArtifactRef, "scientist.autotune.execution_plan.evaluation", "4")
    complete = build_execution_plan_search_ledger(
        ledger_id="search-complete",
        run_id="run-search",
        candidate_configs=[first, second],
        candidate_outcomes={
            first_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                evaluation_ref=first_eval,
            ),
            second_id: ExecutionPlanSearchCandidateOutcome(
                status="rejected",
                reason="preflight_contract_mismatch",
            ),
        },
        base_execution_plan=plan,
        base_execution_plan_ref=plan_ref,
        catalog_snapshot=catalog,
        catalog_snapshot_ref=catalog_ref,
        preflight_report=preflight,
        preflight_report_ref=preflight_ref,
        seed=7,
        evaluation_budget=1,
        selected_candidate_id=first_id,
        stop_reason="finite_space_exhausted",
    )
    reduced_budget = build_execution_plan_search_ledger(
        ledger_id="search-open",
        run_id="run-search",
        candidate_configs=[first, second],
        candidate_outcomes={},
        base_execution_plan=plan,
        base_execution_plan_ref=plan_ref,
        catalog_snapshot=catalog,
        catalog_snapshot_ref=catalog_ref,
        preflight_report=preflight,
        preflight_report_ref=preflight_ref,
        seed=7,
        evaluation_budget=0,
        stop_reason="evaluation_budget_reached",
    )

    assert complete.completion_status == "complete_finite_space"
    assert complete.frontier_candidate_ids == ()
    assert complete.selection_status == "selected_after_complete_search"
    assert reduced_budget.completion_status == "open"
    assert reduced_budget.frontier_candidate_ids == (first_id, second_id)
    assert reduced_budget.search_space_fingerprint == complete.search_space_fingerprint
    assert reduced_budget.trace_fingerprint != complete.trace_fingerprint


def test_added_candidate_changes_the_space_and_cannot_inherit_exhaustion() -> None:
    plan, plan_ref, catalog, catalog_ref, preflight, preflight_ref = _basis()
    first, second = _configs()
    complete = build_execution_plan_search_ledger(
        ledger_id="search-complete",
        run_id="run-search",
        candidate_configs=[first, second],
        candidate_outcomes={
            execution_plan_search_candidate_id(first): ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                evaluation_ref=_ref(
                    ArtifactRef,
                    "scientist.autotune.execution_plan.evaluation",
                    "4",
                ),
            ),
            execution_plan_search_candidate_id(second): ExecutionPlanSearchCandidateOutcome(
                status="rejected",
                reason="preflight_contract_mismatch",
            ),
        },
        base_execution_plan=plan,
        base_execution_plan_ref=plan_ref,
        catalog_snapshot=catalog,
        catalog_snapshot_ref=catalog_ref,
        preflight_report=preflight,
        preflight_report_ref=preflight_ref,
        seed=7,
        evaluation_budget=1,
        selected_candidate_id=execution_plan_search_candidate_id(first),
        stop_reason="finite_space_exhausted",
    )
    added = ExecutionPlanSearchConfig(params={"ridge": 10.0})
    expanded = build_execution_plan_search_ledger(
        ledger_id="search-expanded",
        run_id="run-search",
        candidate_configs=[first, second, added],
        candidate_outcomes={},
        base_execution_plan=plan,
        base_execution_plan_ref=plan_ref,
        catalog_snapshot=catalog,
        catalog_snapshot_ref=catalog_ref,
        preflight_report=preflight,
        preflight_report_ref=preflight_ref,
        seed=7,
        evaluation_budget=1,
        stop_reason="evaluation_budget_reached",
    )

    assert expanded.search_space_fingerprint != complete.search_space_fingerprint
    assert expanded.completion_status == "open"
    assert expanded.frontier_candidate_ids == expanded.candidate_ids


def test_outcomes_outside_the_declared_denominator_are_rejected() -> None:
    with pytest.raises(ValueError, match="outcome_outside_denominator"):
        build_execution_plan_search_ledger(
            ledger_id="search-invalid",
            run_id="run-search",
            candidate_configs=[ExecutionPlanSearchConfig()],
            candidate_outcomes={
                "sha256:" + "a" * 64: ExecutionPlanSearchCandidateOutcome(status="frontier")
            },
        )


def test_generation_context_exposes_the_declared_candidate_denominator() -> None:
    config = ExecutionPlanSearchConfig(params={"ridge": 0.1})
    context = build_execution_plan_generation_context(
        history=[],
        current_best=None,
        context={"baseline_execution_plan_config": config},
    )

    assert context["execution_plan_search_candidate_configs"] == [config]
    assert context["execution_plan_topology_mutation_count"] == 0


def test_unpinned_basis_cannot_claim_finite_space_exhaustion() -> None:
    candidate = ExecutionPlanSearchConfig()
    candidate_id = execution_plan_search_candidate_id(candidate)
    with pytest.raises(ValueError, match="exhaustion_not_proven"):
        build_execution_plan_search_ledger(
            ledger_id="search-unpinned",
            run_id="run-search",
            candidate_configs=[candidate],
            candidate_outcomes={
                candidate_id: ExecutionPlanSearchCandidateOutcome(
                    status="evaluated",
                    evaluation_ref=_ref(
                        ArtifactRef,
                        "scientist.autotune.execution_plan.evaluation",
                        "5",
                    ),
                )
            },
            seed=7,
            evaluation_budget=1,
            selected_candidate_id=candidate_id,
            stop_reason="finite_space_exhausted",
        )


class _ExecutionPlanEvaluator:
    def evaluate(self, candidate_ref, suite_ref, context):
        del suite_ref
        config = load_model_artifact(context["store"], candidate_ref, ExecutionPlanSearchConfig)
        score = float(config.params["score"])
        return BenchmarkEvaluation(
            loop_id="execution_plan",
            suite_id="search-ledger-suite",
            candidate_ref=candidate_ref,
            selection_metrics={"composite_score": score},
            holdout_metrics={"composite_score": score},
            sample_counts={"selection": 1, "holdout": 1},
            guardrails={
                "no_new_blockers": True,
                "governance_not_degraded": True,
                "compatibility_ok": True,
            },
            promotable=True,
            runtime_split_type=BenchmarkSplit.HOLDOUT,
        )


def test_runner_persists_observed_ledger_and_cold_read_rejects_substitution(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.scientist.methods.autotune import runtime as runtime_module
    from polisyos.scientist.methods.research_dag.models import ResearchDAGArtifact
    from polisyos.scientist.methods.research_dag.persistence import (
        load_execution_plan_search_ledger,
        load_research_dag,
        persist_execution_plan_search_ledger,
        persist_research_dag,
    )

    observed_errors: list[Exception] = []
    persist_search_ledger = runtime_module._persist_execution_plan_search_ledger

    def _capture_search_ledger_error(*args, **kwargs):
        try:
            return persist_search_ledger(*args, **kwargs)
        except Exception as exc:
            observed_errors.append(exc)
            raise

    monkeypatch.setattr(
        runtime_module,
        "_persist_execution_plan_search_ledger",
        _capture_search_ledger_error,
    )

    store = FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="search-ledger-suite", suite_version="1.0"),
    )
    first = ExecutionPlanSearchConfig(params={"score": 1.0})
    second = ExecutionPlanSearchConfig(params={"score": 2.0})
    spec = SearchLoopSpec(
        loop_id="execution_plan",
        mutation_codec=PydanticMutationCodec(ExecutionPlanSearchConfig),
        candidate_generator=SequenceCandidateGenerator([first, second, first]),
        benchmark_evaluator=_ExecutionPlanEvaluator(),
        promotion_policy=default_execution_plan_policy(),
    )

    result = SearchLoopRunner(store=store, registry=registry).run(
        spec,
        suite_ref=suite_ref,
        max_iterations=3,
    )

    projection = result.telemetry["execution_plan_search_ledger"]
    assert projection["status"] == "cold_read_verified", [str(error) for error in observed_errors]
    ledger_ref = ArtifactRef.model_validate(projection["ref"])
    ledger = load_execution_plan_search_ledger(store, ledger_ref)
    audit_projection = result.telemetry["execution_plan_search_audit"]
    assert audit_projection["status"] == "cold_read_verified", [
        str(error) for error in observed_errors
    ]
    audit_ref = ArtifactRef.model_validate(audit_projection["ref"])
    research_dag = load_research_dag(store, audit_ref)
    assert research_dag.schema_version == "1.2"
    assert research_dag.run_id == result.search_id
    assert len(research_dag.search_ledger_audits) == 1
    search_audit = research_dag.search_ledger_audits[0]
    assert search_audit.search_ledger_ref == ledger_ref
    assert tuple(row.candidate_id for row in search_audit.candidate_rows) == ledger.candidate_ids
    assert list(search_audit.frontier_candidate_ids) == list(ledger.frontier_candidate_ids)
    assert audit_projection["frontier_candidate_ids"] == list(ledger.frontier_candidate_ids)

    tampered_payload = research_dag.model_dump(mode="json")
    tampered_audit = tampered_payload["search_ledger_audits"][0]
    tampered_audit["candidate_rows"] = tampered_audit["candidate_rows"][:1]
    tampered_audit["frontier_candidate_ids"] = []
    tampered_dag = ResearchDAGArtifact.model_validate(tampered_payload)
    tampered_ref = persist_research_dag(store, tampered_dag)
    with pytest.raises(ValueError, match="research_dag_search_ledger_projection_mismatch"):
        load_research_dag(store, tampered_ref)
    assert ledger.candidate_denominator_scope == "observed_only"
    assert ledger.finite_space_declared is False
    assert ledger.completion_status == "not_established"
    assert ledger.stop_reason == "evaluation_budget_reached"
    assert ledger.candidate_ids == (
        execution_plan_search_candidate_id(first),
        execution_plan_search_candidate_id(second),
    )
    assert ledger.selection_status == "not_available"
    assert all(
        row.candidate_ref is not None
        and row.candidate_ref.manifest_profile_sha256 is not None
        and row.evaluation_ref is not None
        and row.evaluation_ref.manifest_profile_sha256 is not None
        for row in ledger.candidate_records
    )
    assert (
        sum(
            row.evaluation_count or 0
            for row in ledger.candidate_records
            if row.status == "evaluated"
        )
        == 3
    )
    assert ledger.candidate_records[0].evaluation_count == 2
    assert len(ledger.candidate_records[0].additional_evaluation_refs) == 0

    first_id, second_id = ledger.candidate_ids
    wrong_ref = ledger.candidate_records[1].candidate_ref
    assert wrong_ref is not None
    bad_ledger = build_execution_plan_search_ledger(
        ledger_id="search-substitution",
        run_id="run-substitution",
        candidate_configs=[first, second],
        candidate_outcomes={
            first_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                candidate_ref=wrong_ref,
                evaluation_ref=ledger.candidate_records[0].evaluation_ref,
            ),
            second_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                candidate_ref=ledger.candidate_records[1].candidate_ref,
                evaluation_ref=ledger.candidate_records[1].evaluation_ref,
            ),
        },
        evaluation_budget=3,
        candidate_denominator_scope="observed_only",
        stop_reason="evaluation_budget_reached",
    )
    bad_ref = persist_execution_plan_search_ledger(store, bad_ledger)
    with pytest.raises(ValueError, match="candidate_content_mismatch"):
        load_execution_plan_search_ledger(store, bad_ref)

    first_record, second_record = ledger.candidate_records
    assert first_record.candidate_ref is not None
    assert second_record.evaluation_ref is not None
    bad_evaluation_ledger = build_execution_plan_search_ledger(
        ledger_id="search-evaluation-substitution",
        run_id="run-evaluation-substitution",
        candidate_configs=[first, second],
        candidate_outcomes={
            first_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                candidate_ref=first_record.candidate_ref,
                evaluation_ref=second_record.evaluation_ref,
            ),
            second_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                candidate_ref=second_record.candidate_ref,
                evaluation_ref=second_record.evaluation_ref,
            ),
        },
        evaluation_budget=3,
        candidate_denominator_scope="observed_only",
        stop_reason="evaluation_budget_reached",
    )
    bad_evaluation_ref = persist_execution_plan_search_ledger(store, bad_evaluation_ledger)
    with pytest.raises(ValueError, match="evaluation_candidate_content_mismatch"):
        load_execution_plan_search_ledger(store, bad_evaluation_ref)

    derived_candidate_ledger = build_execution_plan_search_ledger(
        ledger_id="search-candidate-from-evaluation",
        run_id="run-candidate-from-evaluation",
        candidate_configs=[first, second],
        candidate_outcomes={
            first_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                evaluation_count=2,
                evaluation_ref=ledger.candidate_records[0].evaluation_ref,
            ),
            second_id: ExecutionPlanSearchCandidateOutcome(
                status="frontier",
                reason="evaluation_budget_reached",
            ),
        },
        evaluation_budget=3,
        candidate_denominator_scope="observed_only",
        selected_candidate_id=first_id,
        stop_reason="evaluation_budget_reached",
    )
    derived_candidate_ref = persist_execution_plan_search_ledger(
        store,
        derived_candidate_ledger,
    )
    assert (
        load_execution_plan_search_ledger(store, derived_candidate_ref) == derived_candidate_ledger
    )

    missing_row_ref_ledger = build_execution_plan_search_ledger(
        ledger_id="search-candidate-substitution-without-row-ref",
        run_id="run-candidate-substitution-without-row-ref",
        candidate_configs=[first, second],
        candidate_outcomes={
            first_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                evaluation_ref=ledger.candidate_records[1].evaluation_ref,
            ),
            second_id: ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                evaluation_ref=ledger.candidate_records[1].evaluation_ref,
            ),
        },
        evaluation_budget=3,
        candidate_denominator_scope="observed_only",
        stop_reason="evaluation_budget_reached",
    )
    missing_row_ref = persist_execution_plan_search_ledger(store, missing_row_ref_ledger)
    with pytest.raises(ValueError, match="evaluation_candidate_content_mismatch"):
        load_execution_plan_search_ledger(store, missing_row_ref)
