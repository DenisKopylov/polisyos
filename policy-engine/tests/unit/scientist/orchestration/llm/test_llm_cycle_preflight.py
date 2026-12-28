from __future__ import annotations

import importlib.util
from collections.abc import Iterator

import pytest

from polisyos.core.artifacts import read_core_json_artifact, resolve_manifest_by_profile
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.execution_plan import (
    BudgetSpec,
    EvaluatorObjection,
    EvaluatorReport,
    ExecutionPlan,
    IterationDecisionRecord,
    IterationResumePageCursor,
    IterationResumeReadProfile,
    IterationState,
    MethodDagNode,
    PreflightReport,
    ReproducibilityManifest,
)
from polisyos.core.contracts.resource_policy import resolve_limit
from polisyos.foundry.methods import MethodRegistry
from polisyos.foundry.methods.catalog.causal import ensure_causal_methods_registered
from polisyos.foundry.methods.catalog.causal.treatment_effects import AIPWEstimator
from polisyos.foundry.methods.catalog.snapshot import build_method_catalog_snapshot
from polisyos.scientist.orchestration.llm.cycle import (
    assess_iteration_resume,
    evaluate_iteration,
    load_iteration_resume_assessment,
    persist_evaluator_report,
    persist_execution_plan,
    persist_iteration_state,
    persist_preflight_report,
    persist_reproducibility_manifest,
    preflight_execution_plan,
    read_iteration_resume_page,
)

_Y0_INSTALLED = importlib.util.find_spec("y0") is not None


def test_persist_execution_plan_returns_exact_write_selected_profile(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    plan = ExecutionPlan(plan_id="plan_selected_profile", run_id="run_selected_profile")

    ref = persist_execution_plan(store, plan)

    assert ref.manifest_profile_sha256 is not None
    manifest = resolve_manifest_by_profile(store, ref.artifact_id, ref.manifest_profile_sha256)
    assert manifest.kind == "scientist.execution_plan"
    assert manifest.artifact_schema is not None
    assert manifest.artifact_schema.name == "polisyos.core.ExecutionPlan"

    class MalformedSelectedWriter:
        def put_json(self, obj, opts, canon_spec=None, *, return_selected_profile=False):
            del obj, opts, canon_spec
            assert return_selected_profile is True
            return ref.model_copy(update={"manifest_profile_sha256": None})

    with pytest.raises(ValueError, match="execution_plan_selected_write_ref_incomplete"):
        persist_execution_plan(MalformedSelectedWriter(), plan)  # type: ignore[arg-type]


def test_persist_execution_plan_refuses_writer_without_selected_profile_api() -> None:
    class ProfilelessWriter:
        def put_json(self, obj, opts, canon_spec=None):
            del obj, opts, canon_spec
            pytest.fail("selected-profile writer support must be checked before writing")

    plan = ExecutionPlan(plan_id="plan_profileless_writer", run_id="run_profileless_writer")

    with pytest.raises(
        NotImplementedError,
        match="artifact_store_return_selected_profile_unsupported",
    ):
        persist_execution_plan(ProfilelessWriter(), plan)  # type: ignore[arg-type]


def test_cycle_artifact_writers_bind_owner_and_preserve_selected_views(tmp_path) -> None:
    from polisyos.core.artifacts import (
        ArtifactOwnershipError,
        artifact_manifest_profile_sha256,
        input_ref_from_artifact_ref,
    )
    from polisyos.core.artifacts.backends.config import (
        with_ambient_ownership_enforcement_if_supported,
    )
    from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo
    from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
    from polisyos.core.security.tenant_context import tenant_scope

    store = with_ambient_ownership_enforcement_if_supported(FileSystemCAS(tmp_path / "owned-cas"))
    owner = ArtifactTenantContextInfo(tenant_id="tenant-cycle", cell_id="cell-cycle")
    foreign = ArtifactTenantContextInfo(tenant_id="tenant-other", cell_id="cell-other")
    with tenant_scope(None, tenant_id=foreign.tenant_id, cell_id=foreign.cell_id):
        foreign_ref = store.put_json(
            {"source": "foreign"},
            ArtifactWriteOptions(
                kind="runtime.cycle.test_input",
                media_type="application/json",
                tenant_context=foreign,
            ),
            return_selected_profile=True,
        )

    with tenant_scope(None, tenant_id=owner.tenant_id, cell_id=owner.cell_id):
        refs = (
            persist_execution_plan(
                store, ExecutionPlan(plan_id="owned-plan", run_id="owned-run"), tenant_context=owner
            ),
            persist_preflight_report(store, PreflightReport(), tenant_context=owner),
            persist_evaluator_report(
                store, EvaluatorReport(verdict="STOP_BUDGET"), tenant_context=owner
            ),
            persist_iteration_state(
                store, IterationState(run_id="owned-run"), tenant_context=owner
            ),
            persist_reproducibility_manifest(
                store, ReproducibilityManifest(run_id="owned-run"), tenant_context=owner
            ),
        )
        for ref in refs:
            assert ref.manifest_profile_sha256 is not None
            manifest = store.get_manifest(ref)
            assert manifest.tenant_context == owner
            assert manifest.kind == ref.kind
            assert manifest.media_type == ref.media_type
            assert artifact_manifest_profile_sha256(manifest) == ref.manifest_profile_sha256
        with pytest.raises(ArtifactOwnershipError):
            persist_execution_plan(
                store,
                ExecutionPlan(plan_id="foreign-input-plan", run_id="owned-run"),
                inputs=[input_ref_from_artifact_ref(foreign_ref, role="foreign_input")],
                tenant_context=owner,
            )


def test_iteration_state_preserves_limited_decision_history_and_requires_exact_sources(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "iteration-history-cas")
    original_iteration_profile = resolve_limit(
        operation="nl.iterations",
        unit="iterations",
        constraints={"deployment": 4, "protocol": 10},
        requested=6,
    )
    original_parallel_profile = resolve_limit(
        operation="nl.parallel",
        unit="models",
        constraints={"deployment": 8, "protocol": 16},
        requested=4,
    )
    refreshed_iteration_profile = resolve_limit(
        operation="nl.iterations",
        unit="iterations",
        constraints={"deployment": 5, "protocol": 10},
        requested=10,
    )
    refreshed_parallel_profile = resolve_limit(
        operation="nl.parallel",
        unit="models",
        constraints={"deployment": 6, "protocol": 16},
        requested=8,
    )
    mismatched_original_iteration_profile = resolve_limit(
        operation="nl.iterations",
        unit="iterations",
        constraints={"deployment": 7, "protocol": 10},
        requested=6,
    )
    report_ref = persist_evaluator_report(
        store,
        EvaluatorReport(
            run_id="run_iteration_history",
            iteration=4,
            objective_fingerprint="c" * 64,
            verdict="REPLAN_METHOD",
            reasons=["issue_count:1"],
            objections=[
                EvaluatorObjection(
                    objection_id="history-objection",
                    category="consistency",
                    severity="warning",
                    message="Keep this objection available after resume.",
                )
            ],
        ),
    )
    state = IterationState(
        run_id="run_iteration_history",
        iteration=4,
        lifecycle_state="stopped_iteration_limit",
        stop_reason="iteration_limit",
        last_verdict="REPLAN_METHOD",
        evaluator_report_ref=report_ref,
        decision_history=[
            IterationDecisionRecord(
                iteration=4,
                evaluator_report_ref=report_ref,
                verdict="REPLAN_METHOD",
                issue_count=1,
                objection_ids=["history-objection"],
                disposition="iteration_limit_reached",
            )
        ],
        objective_fingerprint="c" * 64,
        requested_max_iterations=6,
        plan_max_iterations=6,
        effective_max_iterations=4,
        requested_max_parallel_models=4,
        effective_max_parallel_models=4,
        iteration_limit_profile=original_iteration_profile,
        parallel_models_limit_profile=original_parallel_profile,
        resume_iteration=5,
    )

    state_ref = persist_iteration_state(store, state)
    state_manifest = store.get_manifest(state_ref)
    report_key = (str(report_ref.artifact_id), str(report_ref.manifest_profile_sha256))
    limited = assess_iteration_resume(
        state,
        current_objective_fingerprint="c" * 64,
        available_decision_profile_refs=set(),
        trusted_original_iteration_limit_profile=original_iteration_profile,
        trusted_original_parallel_models_limit_profile=original_parallel_profile,
        refreshed_iteration_limit_profile=refreshed_iteration_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_profile,
    )
    resumable = assess_iteration_resume(
        state,
        current_objective_fingerprint="c" * 64,
        available_decision_profile_refs={report_key},
        trusted_original_iteration_limit_profile=original_iteration_profile,
        trusted_original_parallel_models_limit_profile=original_parallel_profile,
        refreshed_iteration_limit_profile=refreshed_iteration_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_profile,
    )
    capacity_still_exhausted = assess_iteration_resume(
        state,
        current_objective_fingerprint="c" * 64,
        available_decision_profile_refs={report_key},
        trusted_original_iteration_limit_profile=original_iteration_profile,
        trusted_original_parallel_models_limit_profile=original_parallel_profile,
        refreshed_iteration_limit_profile=original_iteration_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_profile,
    )
    forked = assess_iteration_resume(
        state,
        current_objective_fingerprint="d" * 64,
        available_decision_profile_refs={report_key},
        trusted_original_iteration_limit_profile=original_iteration_profile,
        trusted_original_parallel_models_limit_profile=original_parallel_profile,
        refreshed_iteration_limit_profile=refreshed_iteration_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_profile,
    )
    unverified_historical_profile = assess_iteration_resume(
        state,
        current_objective_fingerprint="c" * 64,
        available_decision_profile_refs={report_key},
        trusted_original_iteration_limit_profile=mismatched_original_iteration_profile,
        trusted_original_parallel_models_limit_profile=original_parallel_profile,
        refreshed_iteration_limit_profile=refreshed_iteration_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_profile,
    )
    resumed_by_new_store = load_iteration_resume_assessment(
        FileSystemCAS(tmp_path / "iteration-history-cas"),
        state_ref,
        current_objective_fingerprint="c" * 64,
        trusted_original_iteration_limit_profile=original_iteration_profile,
        trusted_original_parallel_models_limit_profile=original_parallel_profile,
        refreshed_iteration_limit_profile=refreshed_iteration_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_profile,
    )
    mismatched_entry = state.decision_history[0].model_copy(
        update={"objection_ids": ["different-objection"]}
    )
    mismatched_state_ref = persist_iteration_state(
        store,
        state.model_copy(update={"decision_history": [mismatched_entry]}),
    )
    mismatched_source = load_iteration_resume_assessment(
        store,
        mismatched_state_ref,
        current_objective_fingerprint="c" * 64,
        trusted_original_iteration_limit_profile=original_iteration_profile,
        trusted_original_parallel_models_limit_profile=original_parallel_profile,
        refreshed_iteration_limit_profile=refreshed_iteration_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_profile,
    )
    unbound_state_ref = persist_iteration_state(store, state, inputs=[])
    unbound_history = load_iteration_resume_assessment(
        store,
        unbound_state_ref,
        current_objective_fingerprint="c" * 64,
        trusted_original_iteration_limit_profile=original_iteration_profile,
        trusted_original_parallel_models_limit_profile=original_parallel_profile,
        refreshed_iteration_limit_profile=refreshed_iteration_profile,
        refreshed_parallel_models_limit_profile=refreshed_parallel_profile,
    )

    assert [item.role for item in state_manifest.inputs] == ["evaluator_iteration_4"]
    assert limited.status == "limited"
    assert limited.next_iteration == 5
    assert limited.missing_decision_refs == [report_ref]
    assert resumable.status == "resumable"
    assert resumable.next_iteration == 5
    assert resumable.effective_max_iterations == 5
    assert resumable.effective_max_parallel_models == 6
    assert capacity_still_exhausted.status == "limited"
    assert capacity_still_exhausted.reasons == ["refreshed_iteration_capacity_exhausted"]
    assert forked.status == "new_revision_required"
    assert unverified_historical_profile.status == "limited"
    assert unverified_historical_profile.reasons == ["historical_resource_profile_not_reconciled"]
    assert resumed_by_new_store.status == "resumable"
    assert resumed_by_new_store.next_iteration == 5
    assert mismatched_source.status == "limited"
    assert mismatched_source.missing_decision_refs == [report_ref]
    assert unbound_history.status == "limited"
    assert unbound_history.reasons == ["iteration_state_manifest_lineage_unverified"]


@pytest.mark.parametrize("turns", [2, 7], ids=["two-turn-history", "seven-turn-history"])
def test_iteration_history_survives_windowed_resume_on_another_executor(
    tmp_path, turns: int
) -> None:
    root = tmp_path / f"iteration-history-{turns}"
    writer = FileSystemCAS(root)
    original_iterations = resolve_limit(
        operation="nl.iterations",
        unit="iterations",
        constraints={"deployment": turns, "protocol": 16},
        requested=turns + 2,
    )
    original_parallel = resolve_limit(
        operation="nl.parallel",
        unit="models",
        constraints={"deployment": 4, "protocol": 16},
        requested=2,
    )
    refreshed_iterations = resolve_limit(
        operation="nl.iterations",
        unit="iterations",
        constraints={"deployment": turns + 2, "protocol": 16},
        requested=turns + 2,
    )
    refreshed_parallel = resolve_limit(
        operation="nl.parallel",
        unit="models",
        constraints={"deployment": 6, "protocol": 16},
        requested=4,
    )
    parent_ref = persist_iteration_state(
        writer,
        IterationState(
            run_id=f"run_long_dialog_{turns}",
            objective_fingerprint="a" * 64,
            requested_max_iterations=turns + 2,
            plan_max_iterations=turns + 2,
            effective_max_iterations=turns,
            requested_max_parallel_models=2,
            effective_max_parallel_models=2,
            iteration_limit_profile=original_iterations,
            parallel_models_limit_profile=original_parallel,
        ),
    )
    decisions: list[IterationDecisionRecord] = []
    evaluator_refs = []
    latest_state = None
    for turn in range(1, turns + 1):
        objections = []
        if turn == 1:
            objections.append(
                EvaluatorObjection(
                    objection_id="early-refusal",
                    category="alignment",
                    severity="blocker",
                    message="Do not treat an unsupported source as established evidence.",
                    location="problem_frame.data_needs[0]",
                )
            )
        if turn == turns:
            objections.append(
                EvaluatorObjection(
                    objection_id="last-objection",
                    category="consistency",
                    severity="warning",
                    message="Recheck the unresolved assumption before concluding.",
                    location="policy_spec.interventions[0]",
                )
            )
        report = EvaluatorReport(
            schema_version="1.1",
            run_id=f"run_long_dialog_{turns}",
            iteration=turn,
            objective_fingerprint="a" * 64,
            verdict="REPLAN_METHOD",
            reasons=[f"issue_count:{len(objections)}"],
            notes=(
                ["budget_changed_on_turn_6"]
                if turn == 6
                else ["original_objective_restored_on_turn_7"]
                if turn == 7
                else []
            ),
            objections=objections,
            budget_snapshot=BudgetSpec(
                max_iterations=turns + 2,
                run_budget_usd=12.0 if turn >= 6 else 8.0,
                per_model_budget_usd=3.0 if turn >= 6 else 2.0,
            ),
        )
        report_ref = persist_evaluator_report(writer, report)
        evaluator_refs.append(report_ref)
        decisions.append(
            IterationDecisionRecord(
                iteration=turn,
                evaluator_report_ref=report_ref,
                verdict="REPLAN_METHOD",
                issue_count=len(objections),
                objection_ids=[item.objection_id for item in objections],
                disposition="iteration_limit_reached" if turn == turns else "replan_required",
            )
        )
        latest_state = IterationState(
            run_id=f"run_long_dialog_{turns}",
            iteration=turn,
            lifecycle_state="stopped_iteration_limit" if turn == turns else "replanning",
            stop_reason="iteration_limit" if turn == turns else None,
            last_verdict="REPLAN_METHOD",
            evaluator_report_ref=report_ref,
            decision_history=list(decisions),
            objective_fingerprint="a" * 64,
            requested_max_iterations=turns + 2,
            plan_max_iterations=turns + 2,
            effective_max_iterations=turns,
            requested_max_parallel_models=2,
            effective_max_parallel_models=2,
            iteration_limit_profile=original_iterations,
            parallel_models_limit_profile=original_parallel,
            resume_iteration=turn + 1 if turn == turns else None,
            parent_state_ref=parent_ref,
        )
        parent_ref = persist_iteration_state(writer, latest_state)
    assert latest_state is not None

    # A derived summary can lose an early link; recover it from its exact parent.
    compressed_summary = latest_state.model_copy(
        update={
            "decision_history": [
                item for item in latest_state.decision_history if item.iteration != 1
            ]
        }
    )
    compressed_ref = persist_iteration_state(writer, compressed_summary)
    reader = FileSystemCAS(root)
    resumed = load_iteration_resume_assessment(
        reader,
        compressed_ref,
        current_objective_fingerprint="a" * 64,
        trusted_original_iteration_limit_profile=original_iterations,
        trusted_original_parallel_models_limit_profile=original_parallel,
        refreshed_iteration_limit_profile=refreshed_iterations,
        refreshed_parallel_models_limit_profile=refreshed_parallel,
        history_window_size=2,
    )
    early_report = read_core_json_artifact(reader, evaluator_refs[0]).value

    assert resumed.status == "resumable"
    assert resumed.recovered_from_parent is True
    assert [item.iteration for item in resumed.recovered_decision_history] == list(
        range(1, turns + 1)
    )
    assert len(resumed.working_context) == min(turns, 2)
    assert resumed.working_context[-1].objections[-1].objection_id == "last-objection"
    assert resumed.working_context[-1].objective_fingerprint == "a" * 64
    assert resumed.outstanding_objections[0].objection.objection_id == "early-refusal"
    assert early_report["objections"][0]["objection_id"] == "early-refusal"
    if turns == 7:
        turn_five = EvaluatorReport.model_validate(
            read_core_json_artifact(reader, evaluator_refs[4]).value
        )
        turn_six = EvaluatorReport.model_validate(
            read_core_json_artifact(reader, evaluator_refs[5]).value
        )
        turn_seven = EvaluatorReport.model_validate(
            read_core_json_artifact(reader, evaluator_refs[6]).value
        )
        assert turn_five.budget_snapshot is not None
        assert turn_six.budget_snapshot is not None
        assert turn_seven.budget_snapshot is not None
        assert turn_five.budget_snapshot.run_budget_usd == 8.0
        assert turn_six.budget_snapshot.run_budget_usd == 12.0
        assert turn_seven.budget_snapshot.run_budget_usd == 12.0
        assert resumed.working_context[0].budget_snapshot == turn_six.budget_snapshot
        assert resumed.working_context[1].budget_snapshot == turn_seven.budget_snapshot
    changed_goal = load_iteration_resume_assessment(
        reader,
        compressed_ref,
        current_objective_fingerprint="b" * 64,
        trusted_original_iteration_limit_profile=original_iterations,
        trusted_original_parallel_models_limit_profile=original_parallel,
        refreshed_iteration_limit_profile=refreshed_iterations,
        refreshed_parallel_models_limit_profile=refreshed_parallel,
        history_window_size=2,
    )
    assert changed_goal.status == "new_revision_required"
    restored_goal = load_iteration_resume_assessment(
        reader,
        compressed_ref,
        current_objective_fingerprint="a" * 64,
        trusted_original_iteration_limit_profile=original_iterations,
        trusted_original_parallel_models_limit_profile=original_parallel,
        refreshed_iteration_limit_profile=refreshed_iterations,
        refreshed_parallel_models_limit_profile=refreshed_parallel,
        history_window_size=2,
    )
    assert restored_goal.status == "resumable"
    assert restored_goal.outstanding_objections[0].objection.objection_id == "early-refusal"

    if turns == 2:
        complete_with_parent = persist_iteration_state(
            writer,
            latest_state.model_copy(update={"parent_state_ref": parent_ref}),
        )
        parent_blob, _parent_manifest = writer._paths(parent_ref.artifact_id)
        parent_blob.unlink()
        complete_without_parent = load_iteration_resume_assessment(
            reader,
            complete_with_parent,
            current_objective_fingerprint="a" * 64,
            trusted_original_iteration_limit_profile=original_iterations,
            trusted_original_parallel_models_limit_profile=original_parallel,
            refreshed_iteration_limit_profile=refreshed_iterations,
            refreshed_parallel_models_limit_profile=refreshed_parallel,
            history_window_size=2,
        )
        assert complete_without_parent.status == "resumable"
        assert [item.iteration for item in complete_without_parent.recovered_decision_history] == [
            1,
            2,
        ]

    if turns == 7:
        blob_path, _manifest_path = writer._paths(evaluator_refs[0].artifact_id)
        blob_path.unlink()
        lost_source = load_iteration_resume_assessment(
            FileSystemCAS(root),
            compressed_ref,
            current_objective_fingerprint="a" * 64,
            trusted_original_iteration_limit_profile=original_iterations,
            trusted_original_parallel_models_limit_profile=original_parallel,
            refreshed_iteration_limit_profile=refreshed_iterations,
            refreshed_parallel_models_limit_profile=refreshed_parallel,
            history_window_size=2,
        )
        assert lost_source.status == "limited"
        assert evaluator_refs[0] in lost_source.missing_decision_refs


def test_large_resume_projection_pages_history_and_preserves_early_objections(tmp_path) -> None:
    store_root = tmp_path / "large-iteration-history"
    writer = FileSystemCAS(store_root)
    run_id = "run_large_dialog_projection"
    turns = 20
    objective = "c" * 64
    original_iterations = resolve_limit(
        operation="nl.iterations",
        unit="iterations",
        constraints={"deployment": turns, "protocol": 64},
        requested=turns + 2,
    )
    original_parallel = resolve_limit(
        operation="nl.parallel",
        unit="models",
        constraints={"deployment": 4, "protocol": 64},
        requested=2,
    )
    refreshed_iterations = resolve_limit(
        operation="nl.iterations",
        unit="iterations",
        constraints={"deployment": turns + 2, "protocol": 64},
        requested=turns + 2,
    )
    refreshed_parallel = resolve_limit(
        operation="nl.parallel",
        unit="models",
        constraints={"deployment": 6, "protocol": 64},
        requested=4,
    )
    decisions: list[IterationDecisionRecord] = []
    report_refs = []
    for turn in range(1, turns + 1):
        objections = (
            [
                EvaluatorObjection(
                    objection_id=("early-blocker" if turn == 1 else f"objection-{turn}"),
                    category="evidence_gap",
                    severity="blocker" if turn == 1 else "warning",
                    message=f"Review retained finding from iteration {turn}.",
                    location=f"policy.claims[{turn - 1}]",
                )
            ]
            if turn <= 9
            else []
        )
        report = EvaluatorReport(
            schema_version="1.1",
            run_id=run_id,
            iteration=turn,
            objective_fingerprint=objective,
            verdict="REPLAN_METHOD",
            reasons=[f"issue_count:{len(objections)}"],
            objections=objections,
        )
        report_ref = persist_evaluator_report(writer, report)
        report_refs.append(report_ref)
        decisions.append(
            IterationDecisionRecord(
                iteration=turn,
                evaluator_report_ref=report_ref,
                verdict="REPLAN_METHOD",
                issue_count=len(objections),
                objection_ids=[item.objection_id for item in objections],
                disposition="iteration_limit_reached" if turn == turns else "replan_required",
            )
        )
    final_state = IterationState(
        run_id=run_id,
        iteration=turns,
        lifecycle_state="stopped_iteration_limit",
        stop_reason="iteration_limit",
        last_verdict="REPLAN_METHOD",
        evaluator_report_ref=report_refs[-1],
        decision_history=decisions,
        objective_fingerprint=objective,
        requested_max_iterations=turns + 2,
        plan_max_iterations=turns + 2,
        effective_max_iterations=turns,
        requested_max_parallel_models=2,
        effective_max_parallel_models=2,
        iteration_limit_profile=original_iterations,
        parallel_models_limit_profile=original_parallel,
        resume_iteration=turns + 1,
    )
    state_ref = persist_iteration_state(writer, final_state)
    read_profile = IterationResumeReadProfile(history_window_size=2, page_size=4)
    late_blob, _late_manifest = writer._paths(report_refs[-1].artifact_id)
    late_report_bytes = late_blob.read_bytes()
    late_blob.unlink()

    projected = load_iteration_resume_assessment(
        FileSystemCAS(store_root),
        state_ref,
        current_objective_fingerprint=objective,
        trusted_original_iteration_limit_profile=original_iterations,
        trusted_original_parallel_models_limit_profile=original_parallel,
        refreshed_iteration_limit_profile=refreshed_iterations,
        refreshed_parallel_models_limit_profile=refreshed_parallel,
        history_window_size=read_profile.history_window_size,
        history_page_size=read_profile.page_size,
        history_read_profile=read_profile,
    )

    assert projected.status == "limited"
    assert projected.selected_state_ref == state_ref
    assert projected.history_source_scan_complete is True
    assert projected.outstanding_objections_sources_complete is False
    assert projected.missing_decision_refs == [report_refs[-1]]
    assert projected.missing_decision_refs_total == 1
    assert projected.decision_history_total == turns
    assert len(projected.recovered_decision_history) == 4
    assert projected.decision_history_remaining == turns - 4
    assert projected.outstanding_objections[0].objection.objection_id == "early-blocker"
    assert projected.outstanding_objections_verified_total == 9
    assert projected.outstanding_objections_remaining == 5
    assert projected.earlier_unresolved_objections_verified_total == 9
    assert projected.earlier_unresolved_objections_possible is True
    assert projected.earlier_objection_sources_complete is True
    assert projected.outstanding_objections_continuation is not None
    assert projected.decision_history_continuation is not None
    assert (
        projected.decision_history_continuation.reader
        == "polisyos.scientist.orchestration.llm.cycle.read_iteration_resume_page.v1"
    )

    all_decisions = list(projected.recovered_decision_history)
    cursor = projected.decision_history_continuation
    while cursor is not None:
        page = read_iteration_resume_page(
            FileSystemCAS(store_root),
            cursor,
            current_objective_fingerprint=objective,
            current_read_profile=read_profile,
        )
        assert page.purpose == "read_only_history"
        assert not hasattr(page, "status")
        all_decisions.extend(page.decision_history)
        cursor = page.next_cursor
    assert [item.iteration for item in all_decisions] == list(range(1, turns + 1))

    visible_objections = list(projected.outstanding_objections)
    cursor = projected.outstanding_objections_continuation
    while cursor is not None:
        page = read_iteration_resume_page(
            FileSystemCAS(store_root),
            cursor,
            current_objective_fingerprint=objective,
            current_read_profile=read_profile,
        )
        assert page.all_report_sources_available is False
        visible_objections.extend(page.outstanding_objections)
        cursor = page.next_cursor
    assert len(visible_objections) == 9
    assert visible_objections[0].objection.objection_id == "early-blocker"

    assert projected.decision_history_continuation is not None
    with pytest.raises(ValueError, match="iteration_resume_page_current_objective_changed"):
        read_iteration_resume_page(
            FileSystemCAS(store_root),
            projected.decision_history_continuation,
            current_objective_fingerprint="d" * 64,
            current_read_profile=read_profile,
        )

    oversized_cursor = projected.decision_history_continuation.model_copy(
        update={"page_size": read_profile.page_size + 1}
    )
    with pytest.raises(ValueError, match="iteration_resume_page_read_profile_changed"):
        read_iteration_resume_page(
            FileSystemCAS(store_root),
            oversized_cursor,
            current_objective_fingerprint=objective,
            current_read_profile=read_profile,
        )

    late_blob.write_bytes(late_report_bytes)
    with pytest.raises(ValueError, match="iteration_resume_page_history_snapshot_changed"):
        read_iteration_resume_page(
            FileSystemCAS(store_root),
            projected.decision_history_continuation,
            current_objective_fingerprint=objective,
            current_read_profile=read_profile,
        )

    wide_window_profile = IterationResumeReadProfile(history_window_size=70, page_size=4)
    wide_window_projection = load_iteration_resume_assessment(
        FileSystemCAS(store_root),
        state_ref,
        current_objective_fingerprint=objective,
        trusted_original_iteration_limit_profile=original_iterations,
        trusted_original_parallel_models_limit_profile=original_parallel,
        refreshed_iteration_limit_profile=refreshed_iterations,
        refreshed_parallel_models_limit_profile=refreshed_parallel,
        history_window_size=wide_window_profile.history_window_size,
        history_page_size=wide_window_profile.page_size,
        history_read_profile=wide_window_profile,
    )
    assert wide_window_projection.history_page_size == 4
    assert len(wide_window_projection.working_context) == turns

    wide_page_profile = IterationResumeReadProfile(history_window_size=2, page_size=70)
    wide_page_projection = load_iteration_resume_assessment(
        FileSystemCAS(store_root),
        state_ref,
        current_objective_fingerprint=objective,
        trusted_original_iteration_limit_profile=original_iterations,
        trusted_original_parallel_models_limit_profile=original_parallel,
        refreshed_iteration_limit_profile=refreshed_iterations,
        refreshed_parallel_models_limit_profile=refreshed_parallel,
        history_window_size=wide_page_profile.history_window_size,
        history_page_size=wide_page_profile.page_size,
        history_read_profile=wide_page_profile,
    )
    assert wide_page_projection.history_page_size == 70
    wide_page_cursor = IterationResumePageCursor(
        run_id=run_id,
        selected_state_ref=state_ref,
        current_objective_fingerprint=objective,
        source_objective_fingerprint=objective,
        history_snapshot_fingerprint=wide_page_projection.history_snapshot_fingerprint,
        read_profile_fingerprint=wide_page_projection.read_profile_fingerprint,
        collection="decision_history",
        offset=0,
        page_size=wide_page_profile.page_size,
    )
    wide_page = read_iteration_resume_page(
        FileSystemCAS(store_root),
        wide_page_cursor,
        current_objective_fingerprint=objective,
        current_read_profile=wide_page_profile,
    )
    assert len(wide_page.decision_history) == turns
    assert wide_page.next_cursor is None

    narrow_profile = IterationResumeReadProfile(history_window_size=2, page_size=3)
    with pytest.raises(ValueError, match="iteration_resume_page_read_profile_changed"):
        read_iteration_resume_page(
            FileSystemCAS(store_root),
            projected.decision_history_continuation,
            current_objective_fingerprint=objective,
            current_read_profile=narrow_profile,
        )

    damaged_decisions = list(final_state.decision_history)
    damaged_decisions[0] = damaged_decisions[0].model_copy(
        update={"objection_ids": [], "issue_count": 0}
    )
    damaged_state_ref = persist_iteration_state(
        FileSystemCAS(store_root),
        final_state.model_copy(update={"decision_history": damaged_decisions}),
    )
    damaged_projection = load_iteration_resume_assessment(
        FileSystemCAS(store_root),
        damaged_state_ref,
        current_objective_fingerprint=objective,
        trusted_original_iteration_limit_profile=original_iterations,
        trusted_original_parallel_models_limit_profile=original_parallel,
        refreshed_iteration_limit_profile=refreshed_iterations,
        refreshed_parallel_models_limit_profile=refreshed_parallel,
        history_window_size=read_profile.history_window_size,
        history_page_size=read_profile.page_size,
        history_read_profile=read_profile,
    )
    assert damaged_projection.status == "limited"
    assert damaged_projection.earlier_unresolved_objections_possible is True
    assert damaged_projection.earlier_objection_sources_complete is False
    assert damaged_projection.missing_decision_refs_total == 1
    damaged_summary = damaged_projection.model_dump(
        mode="json",
        exclude={
            "recovered_decision_history",
            "working_context",
            "outstanding_objections",
            "missing_decision_refs",
            "selected_state_ref",
            "source_objective_fingerprint",
            "history_snapshot_fingerprint",
            "read_profile_fingerprint",
            "decision_history_continuation",
            "outstanding_objections_continuation",
            "missing_decision_refs_continuation",
        },
    )
    assert damaged_summary["status"] == "limited"
    assert damaged_summary["earlier_unresolved_objections_possible"] is True
    assert damaged_summary["earlier_objection_sources_complete"] is False


def test_preflight_returns_structured_diagnostics_for_cycle_and_missing_methods() -> None:
    ensure_causal_methods_registered()
    snapshot = build_method_catalog_snapshot(run_id="R_preflight")
    plan = ExecutionPlan(
        plan_id="plan_preflight",
        run_id="R_preflight",
        method_dag=[
            MethodDagNode(
                node_id="node_a",
                method_fqn="missing.method.a@1.0.0",
                depends_on=["node_b"],
            ),
            MethodDagNode(
                node_id="node_b",
                method_fqn="missing.method.b@1.0.0",
                depends_on=["node_a"],
            ),
        ],
    )
    report = preflight_execution_plan(plan, snapshot)
    codes = {item.code for item in report.diagnostics}
    assert report.ready_to_run is False
    assert "method_catalog.method_missing" in codes
    assert "method_dag.cycle_detected" in codes


def test_preflight_does_not_promote_llm_precondition_claim_to_satisfied() -> None:
    ensure_causal_methods_registered()
    signature = AIPWEstimator.signature
    snapshot = build_method_catalog_snapshot(run_id="R_preflight_precondition")
    plan = ExecutionPlan(
        schema_version="1.1",
        plan_id="plan_preflight_precondition",
        run_id="R_preflight_precondition",
        method_dag=[
            MethodDagNode(
                node_id="estimate",
                method_fqn=signature.fqn,
                method_version=signature.version,
                backend=signature.execution_backend.value,
                reads_slots=sorted(signature.input_slot_names),
                writes_slots=sorted(signature.output_slot_names),
                notes=["LLM says the positivity precondition is satisfied"],
            )
        ],
    )

    report = preflight_execution_plan(plan, snapshot)

    assert report.ready_to_run is False
    assert len(report.method_precondition_outcomes) == 1
    outcome = report.method_precondition_outcomes[0]
    assert outcome.method_node_id == "estimate"
    assert outcome.method_fqn == signature.fqn
    assert outcome.method_signature_digest == signature.abi_digest()
    assert outcome.status == "unknown"
    assert outcome.reason_code == "precondition_evidence_not_reconciled"
    assert "method_precondition.evidence_not_reconciled" in {
        item.code for item in report.diagnostics
    }


def test_preflight_accepts_injected_registry_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = build_method_catalog_snapshot(run_id="R_preflight")
    plan = ExecutionPlan(
        plan_id="plan_registry_override",
        run_id="R_preflight",
        method_dag=[
            MethodDagNode(
                node_id="node_missing",
                method_fqn="missing.method.override@1.0.0",
            )
        ],
    )
    registry = MethodRegistry()

    def _unexpected(cls, *args, **kwargs):
        del cls, args, kwargs
        raise AssertionError("global registry lookup should not be used")

    monkeypatch.setattr(MethodRegistry, "get_instance", classmethod(_unexpected))

    report = preflight_execution_plan(plan, snapshot, registry=registry)

    assert report.ready_to_run is False
    assert any(item.code == "method_catalog.method_missing" for item in report.diagnostics)


def test_preflight_accepts_registry_provider_without_explicit_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = build_method_catalog_snapshot(run_id="R_preflight_provider")
    plan = ExecutionPlan(
        plan_id="plan_registry_provider_override",
        run_id="R_preflight_provider",
        method_dag=[
            MethodDagNode(
                node_id="node_missing",
                method_fqn="missing.method.provider@1.0.0",
            )
        ],
    )
    registry = MethodRegistry()

    def _unexpected(cls, *args, **kwargs):
        del cls, args, kwargs
        raise AssertionError("global registry lookup should not be used")

    monkeypatch.setattr(MethodRegistry, "get_instance", classmethod(_unexpected))

    report = preflight_execution_plan(
        plan,
        snapshot,
        registry_provider=lambda: registry,
    )

    assert report.ready_to_run is False
    assert any(item.code == "method_catalog.method_missing" for item in report.diagnostics)


@pytest.mark.skipif(
    _Y0_INSTALLED,
    reason="y0 is installed — symbolic_identify is available, test verifies unavailable scenario",
)
def test_preflight_blocks_unavailable_symbolic_transport_method() -> None:
    ensure_causal_methods_registered()
    snapshot = build_method_catalog_snapshot(run_id="R_preflight")
    symbolic_fqn = next(
        entry.fqn
        for entry in snapshot.entries
        if "causal.transport.symbolic_identify@" in entry.fqn
    )
    plan = ExecutionPlan(
        plan_id="plan_symbolic_transport",
        run_id="R_preflight",
        method_dag=[
            MethodDagNode(
                node_id="node_symbolic",
                method_fqn=symbolic_fqn,
                depends_on=[],
            )
        ],
    )

    report = preflight_execution_plan(plan, snapshot)

    assert report.ready_to_run is False
    unavailable = next(
        item for item in report.diagnostics if item.code == "method_catalog.method_unavailable"
    )
    assert unavailable.data["disabled_reasons"]
    assert any("unavailable" in reason for reason in unavailable.data["disabled_reasons"])
    assert unavailable.data["capability_matrix"]["runnable"] is False
    assert "alternative_methods" in unavailable.data


def test_preflight_suggests_capability_aware_alternative_for_removed_wrapper() -> None:
    from polisyos.foundry.methods.catalog import ensure_all_methods_registered

    ensure_all_methods_registered()
    snapshot = build_method_catalog_snapshot(run_id="R_preflight")
    plan = ExecutionPlan(
        plan_id="plan_removed_wrapper",
        run_id="R_preflight",
        method_dag=[
            MethodDagNode(
                node_id="node_lp",
                method_fqn="optimization.resource_lp@1.0.0",
                depends_on=[],
            )
        ],
    )

    report = preflight_execution_plan(plan, snapshot)

    missing = next(
        item for item in report.diagnostics if item.code == "method_catalog.method_missing"
    )
    alternatives = [item["fqn"] for item in missing.data["alternative_methods"]]
    assert "optimization.linear.resource_lp@1.0.0" in alternatives


@pytest.fixture
def isolated_binding_registry() -> Iterator[MethodRegistry]:
    """Keep each plan's generated methods out of other preflight catalogs."""
    from polisyos.foundry.methods.selection.registry import registry_scope

    with registry_scope() as registry:
        yield registry


def test_preflight_resolves_explicit_method_output_binding_independent_of_list_order(
    isolated_binding_registry: MethodRegistry,
) -> None:
    from dataclasses import replace

    from polisyos.core.contracts.method_input import MethodOutputInputPortSource
    from polisyos.foundry.methods.base import SlotSpec, SlotType, Unit
    from polisyos.foundry.methods.catalog.policy.evaluation import ExAnteSimulationEstimator

    template = ExAnteSimulationEstimator.signature
    unit = Unit("currency", "USD")
    producer = replace(
        template,
        namespace="test.preflight",
        name="producer",
        input_slots=frozenset(),
        output_slots=frozenset({SlotSpec("result", SlotType.SCALAR, unit)}),
    )
    consumer = replace(
        template,
        namespace="test.preflight",
        name="consumer",
        input_slots=frozenset({SlotSpec("renamed_input", SlotType.SCALAR, unit)}),
        output_slots=frozenset({SlotSpec("summary", SlotType.SCALAR, unit)}),
    )
    registry = isolated_binding_registry
    for signature in (producer, consumer):
        method_type = type(
            f"_{signature.name.title()}Method",
            (),
            {
                "metadata": ExAnteSimulationEstimator.metadata,
                "pure_step": staticmethod(lambda state, params: {}),
                "signature": signature,
            },
        )
        registry.register(method_type, override=True)

    def planned(signature, *, node_id, input_ports=None, depends_on=()):
        values = {
            "node_id": node_id,
            "method_fqn": signature.fqn,
            "method_version": signature.version,
            "backend": signature.execution_backend.value,
            "reads_slots": sorted(signature.input_slot_names),
            "writes_slots": sorted(signature.output_slot_names),
            "depends_on": list(depends_on),
        }
        if input_ports is not None:
            values["input_ports"] = input_ports
        return MethodDagNode(
            **values,
        )

    plan = ExecutionPlan(
        plan_id="plan_explicit_method_output",
        schema_version="1.3",
        method_dag=[
            planned(
                consumer,
                node_id="consumer.node",
                input_ports={
                    "renamed_input": MethodOutputInputPortSource(
                        source_kind="method_output",
                        producer_node_id="producer.node",
                        output_slot_id="result",
                    )
                },
            ),
            planned(producer, node_id="producer.node"),
        ],
    )
    snapshot = build_method_catalog_snapshot(
        run_id="R_preflight_explicit_binding",
        registry=registry,
    )

    report = preflight_execution_plan(plan, snapshot, registry=registry)

    assert report.ready_to_run is True, report.diagnostics
    assert report.normalized_method_dependencies is not None
    normalized = report.normalized_method_dependencies
    assert [(edge.src, edge.dst) for edge in normalized.edges] == [
        ("producer.node", "consumer.node")
    ]
    assert normalized.plan_hash == plan.stable_hash()
    assert normalized.catalog_hash == snapshot.stable_hash()
    assert normalized.output_bindings[0].producer_signature_digest == producer.abi_digest()
    assert normalized.output_bindings[0].consumer_signature_digest == consumer.abi_digest()

    dependency_only_plan = ExecutionPlan(
        plan_id="plan_dependency_without_output_binding",
        schema_version="1.3",
        method_dag=[
            planned(consumer, node_id="consumer.node", depends_on=("producer.node",)),
            planned(producer, node_id="producer.node"),
        ],
    )
    dependency_only_report = preflight_execution_plan(
        dependency_only_plan,
        snapshot,
        registry=registry,
    )

    assert dependency_only_report.ready_to_run is False
    assert any(
        item.code == "method_dataflow.registry_snapshot_unavailable" and item.severity == "blocker"
        for item in dependency_only_report.diagnostics
    )
    assert dependency_only_report.normalized_method_dependencies is not None
    assert dependency_only_report.normalized_method_dependencies.output_bindings == ()


def test_preflight_alternatives_preserve_explicit_method_output_contract(
    isolated_binding_registry: MethodRegistry,
) -> None:
    from dataclasses import replace

    from polisyos.core.contracts.method_input import MethodOutputInputPortSource
    from polisyos.foundry.methods.base import SlotSpec, SlotType, Unit
    from polisyos.foundry.methods.catalog.policy.evaluation import ExAnteSimulationEstimator

    template = ExAnteSimulationEstimator.signature
    usd = Unit("currency", "USD")
    other_currency = Unit("currency", "EUR")
    compatible = replace(
        template,
        namespace="test.preflight.selection",
        name="usd_compatible_producer",
        family="test.preflight.selection",
        input_slots=frozenset(),
        output_slots=frozenset({SlotSpec("result", SlotType.SCALAR, usd)}),
    )
    unit_incompatible = replace(
        template,
        namespace="test.preflight.selection",
        name="unit_incompatible_producer",
        family="test.preflight.selection",
        input_slots=frozenset(),
        output_slots=frozenset({SlotSpec("result", SlotType.SCALAR, other_currency)}),
    )
    consumer = replace(
        template,
        namespace="test.preflight.selection",
        name="consumer",
        family="test.preflight.selection",
        input_slots=frozenset({SlotSpec("value", SlotType.SCALAR, usd)}),
        output_slots=frozenset({SlotSpec("summary", SlotType.SCALAR, usd)}),
    )
    registry = isolated_binding_registry
    closer_incompatible = [
        replace(unit_incompatible, name=f"legacy_producer_{suffix}") for suffix in range(4)
    ]
    for signature in (*closer_incompatible, unit_incompatible, compatible, consumer):
        method_type = type(
            f"_{signature.name.title().replace('_', '')}Method",
            (),
            {
                "metadata": ExAnteSimulationEstimator.metadata,
                "pure_step": staticmethod(lambda state, params: {}),
                "signature": signature,
            },
        )
        registry.register(method_type, override=True)

    producer_node = MethodDagNode(
        node_id="producer.node",
        method_fqn="test.preflight.selection.legacy_producer@1.0.0",
        method_version="1.0.0",
        backend=template.execution_backend.value,
        reads_slots=[],
        writes_slots=["result"],
    )
    consumer_node = MethodDagNode(
        node_id="consumer.node",
        method_fqn=consumer.fqn,
        method_version=consumer.version,
        backend=consumer.execution_backend.value,
        reads_slots=["value"],
        writes_slots=["summary"],
        input_ports={
            "value": MethodOutputInputPortSource(
                source_kind="method_output",
                producer_node_id="producer.node",
                output_slot_id="result",
            )
        },
    )
    plan = ExecutionPlan(
        plan_id="plan_explicit_method_output_alternatives",
        schema_version="1.3",
        method_dag=[producer_node, consumer_node],
    )
    snapshot = build_method_catalog_snapshot(
        run_id="R_preflight_explicit_alternatives",
        registry=registry,
    )

    report = preflight_execution_plan(plan, snapshot, registry=registry)

    missing = next(
        item for item in report.diagnostics if item.code == "method_catalog.method_missing"
    )
    alternatives = [item["fqn"] for item in missing.data["alternative_methods"]]
    assert alternatives == [compatible.fqn]
    assert unit_incompatible.fqn not in alternatives


def test_preflight_blocks_changed_catalog_or_explicit_method_version() -> None:
    ensure_causal_methods_registered()
    snapshot = build_method_catalog_snapshot(run_id="R_preflight_version")
    method_fqn = next(
        entry.fqn for entry in snapshot.entries if entry.fqn == "forecasting.univariate.theta@1.0.0"
    )
    plan = ExecutionPlan(
        plan_id="plan_changed_catalog_version",
        method_dag=[
            MethodDagNode(
                node_id="node_forecast",
                method_fqn=method_fqn,
                method_version="2.0.0",
            )
        ],
    )

    stale = preflight_execution_plan(plan, snapshot)
    changed_catalog = snapshot.model_copy(
        update={"entries": [entry for entry in snapshot.entries if entry.fqn != method_fqn]}
    )
    missing = preflight_execution_plan(
        plan.model_copy(
            update={"method_dag": [MethodDagNode(node_id="node_forecast", method_fqn=method_fqn)]}
        ),
        changed_catalog,
    )

    assert stale.ready_to_run is False
    assert any(item.code == "method_catalog.method_version_mismatch" for item in stale.diagnostics)
    assert missing.ready_to_run is False
    assert any(item.code == "method_catalog.method_missing" for item in missing.diagnostics)


@pytest.mark.parametrize(
    ("node_updates", "expected_code"),
    [
        ({"backend": "unsupported-backend"}, "method_plan.backend_mismatch"),
        ({"reads_slots": ["invented-input"]}, "method_plan.input_slots_mismatch"),
        ({"writes_slots": ["invented-output"]}, "method_plan.output_slots_mismatch"),
    ],
)
def test_preflight_blocks_plan_contract_fields_that_disagree_with_method(
    node_updates: dict[str, object], expected_code: str
) -> None:
    ensure_causal_methods_registered()
    registry = MethodRegistry.get_instance()
    snapshot = build_method_catalog_snapshot(run_id="R_preflight_plan_contract", registry=registry)
    plan = ExecutionPlan(
        plan_id="plan_preflight_plan_contract_mismatch",
        run_id="R_preflight_plan_contract",
        method_dag=[
            MethodDagNode(
                node_id="node_aipw",
                method_fqn=AIPWEstimator.signature.fqn,
                method_version=AIPWEstimator.signature.version,
            ).model_copy(update=node_updates)
        ],
    )

    report = preflight_execution_plan(plan, snapshot, registry=registry)

    mismatch = next(item for item in report.diagnostics if item.code == expected_code)
    assert mismatch.severity == "blocker"
    assert report.ready_to_run is False
    assert report.normalized_method_dependencies is None


def test_preflight_blocks_catalog_projection_with_changed_method_unit() -> None:
    ensure_causal_methods_registered()
    registry = MethodRegistry.get_instance()
    snapshot = build_method_catalog_snapshot(
        run_id="R_preflight_catalog_projection", registry=registry
    )
    selected = next(entry for entry in snapshot.entries if entry.fqn == AIPWEstimator.signature.fqn)
    slot_field = "input_slots" if selected.input_slots else "output_slots"
    slot_rows = [dict(item) for item in getattr(selected, slot_field)]
    assert slot_rows
    slot_rows[0]["unit"] = f"{slot_rows[0]['unit']}:changed"
    changed_entry = selected.model_copy(update={slot_field: slot_rows})
    changed_snapshot = snapshot.model_copy(
        update={
            "entries": [
                changed_entry if entry.fqn == selected.fqn else entry for entry in snapshot.entries
            ]
        }
    )
    plan = ExecutionPlan(
        plan_id="plan_preflight_changed_catalog_unit",
        run_id="R_preflight_catalog_projection",
        method_dag=[
            MethodDagNode(
                node_id="node_aipw",
                method_fqn=AIPWEstimator.signature.fqn,
                method_version=AIPWEstimator.signature.version,
            )
        ],
    )

    baseline = preflight_execution_plan(plan, snapshot, registry=registry)
    changed = preflight_execution_plan(plan, changed_snapshot, registry=registry)

    assert not any(
        item.code == "method_catalog.signature_projection_mismatch" for item in baseline.diagnostics
    )
    mismatch = next(
        item
        for item in changed.diagnostics
        if item.code == "method_catalog.signature_projection_mismatch"
    )
    assert mismatch.severity == "blocker"
    assert changed.ready_to_run is False
    assert changed.normalized_method_dependencies is None


@pytest.mark.parametrize(
    ("issue_count", "verdict", "retrieval_quality", "budget_remaining_ratio", "expected"),
    [
        (0, "APPROVE", 1.0, 1.0, "APPROVE"),
        (0, "NEEDS_REVISION", 0.2, 1.0, "REPLAN_DATA"),
        (1, "NEEDS_REVISION", 0.9, 1.0, "REPLAN_METHOD"),
        (5, "NEEDS_REVISION", 0.9, 1.0, "REPLAN_PARAMS"),
        (0, "NEEDS_REVISION", 1.0, 0.0, "STOP_BUDGET"),
    ],
)
def test_evaluator_supports_all_verdict_paths(
    issue_count: int,
    verdict: str,
    retrieval_quality: float,
    budget_remaining_ratio: float,
    expected: str,
) -> None:
    report = evaluate_iteration(
        issue_count=issue_count,
        verdict=verdict,
        retrieval_quality=retrieval_quality,
        budget_remaining_ratio=budget_remaining_ratio,
    )
    assert report.verdict == expected
