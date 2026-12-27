"""Candidate-only audit projection for persisted benchmark accounting."""

from decimal import Decimal

import pytest

from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon.canon_json import CanonSpec
from polisyos.core.contracts import AgentPipelineCostEvent
from polisyos.runtime.quality.design_axes.universality_assurance import (
    build_benchmark_evaluation_accounting_projection,
)
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkEvaluationAttempt,
    BenchmarkEvaluationComparisonBinding,
    BenchmarkExecutionAccounting,
    BenchmarkSplit,
    BenchmarkSplitManifest,
    BenchmarkSuite,
    MutationArtifact,
    persist_benchmark_evaluation,
    persist_benchmark_suite,
    persist_mutation_artifact,
    persist_split_manifest,
)


def _put_json(store: FileSystemCAS, payload: object, *, kind: str, schema_name: str):
    return store.put_json(
        payload,
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=schema_name, version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _persist_evaluation(
    tmp_path,
    *,
    event: AgentPipelineCostEvent,
    cas_reads: int = 0,
):
    store = FileSystemCAS(tmp_path / "cas")
    suite = BenchmarkSuite(suite_id="synthetic_hidden_accounting")
    suite_ref = persist_benchmark_suite(store, suite, return_selected_profile=True)
    candidate_ref = persist_mutation_artifact(
        store,
        MutationArtifact(loop_id="synthetic_hidden_accounting"),
        return_selected_profile=True,
    )
    split_ref = persist_split_manifest(
        store,
        BenchmarkSplitManifest(
            suite_id=suite.suite_id,
            hidden_holdout_ids=["synthetic-case-1", "synthetic-case-2"],
        ),
        suite_ref=suite_ref,
    )
    rule_ref = _put_json(
        store,
        {"rule": "synthetic-r1"},
        kind="benchmark.rule",
        schema_name="tests.BenchmarkRule",
    )
    usage_ref = _put_json(
        store,
        {"attempt": 1, "events": [event.model_dump(mode="json")]},
        kind="benchmark.usage_report",
        schema_name="tests.BenchmarkUsageReport",
    )
    evaluation = BenchmarkEvaluation(
        loop_id="synthetic_hidden_accounting",
        suite_id=suite.suite_id,
        candidate_ref=candidate_ref,
        runtime_split_type=BenchmarkSplit.HIDDEN_HOLDOUT,
        sample_counts={BenchmarkSplit.HIDDEN_HOLDOUT.value: 2},
        status="limited",
        benchmark_suite_ref=suite_ref,
        split_manifest_ref=split_ref,
        benchmark_rule_ref=rule_ref,
        execution_accounting=BenchmarkExecutionAccounting(
            code_revision="b" * 40,
            model_revision="provider/model-r1",
            run_mode=BenchmarkSplit.HIDDEN_HOLDOUT,
            repeat_index=0,
            expected_attempt_count=1,
            attempts=[
                BenchmarkEvaluationAttempt(
                    attempt_index=1,
                    outcome="unsafe_assumption",
                    model_invocations=1,
                    tool_invocations=0,
                    cas_reads=cas_reads,
                    cas_writes=0,
                    usage_source_ref=usage_ref,
                    cost_events=(event,),
                    cost_events_complete=True,
                )
            ],
        ),
    )
    return store, persist_benchmark_evaluation(store, evaluation)


def test_unknown_provider_price_stays_unknown_and_hidden_access_not_established(tmp_path) -> None:
    """An unknown cost remains null and candidate data cannot claim hidden access."""
    unknown_event = AgentPipelineCostEvent(
        event_id="unknown-event",
        cost_origin="unknown",
        settlement_status="unknown",
        durability="ledger",
        control_job_attempt=1,
    )
    store, evaluation_ref = _persist_evaluation(
        tmp_path,
        event=unknown_event,
        cas_reads=1,
    )

    projection = build_benchmark_evaluation_accounting_projection(
        store=store,
        evaluation_ref=evaluation_ref,
        can_read_source=lambda _ref: True,
    )

    payload = projection.model_dump(mode="json")
    assert projection.accounting_completeness == "recorded_incomplete"
    assert projection.provider_cost_usd is None
    assert projection.provider_cost_status == "unknown"
    assert projection.unpriced_tool_or_cas_use
    assert projection.outcome_counts["unsafe_assumption"] == 1
    assert projection.attempts[0].cost_event_origins == ("unknown",)
    assert projection.attempts[0].cost_event_settlement_statuses == ("unknown",)
    assert projection.hidden_access_status == "not_established"
    assert projection.custody_status == "persisted_candidate_only"
    assert projection.independent_reconciliation_status == "not_established"
    assert projection.audit_api_surface_status == "candidate_projection_only"
    assert "synthetic-case-1" not in str(payload)
    assert "synthetic-case-2" not in str(payload)


def test_cost_projection_is_candidate_only_even_for_committed_amount(tmp_path) -> None:
    """A persisted receipt amount is visible without becoming independent verification."""
    event = AgentPipelineCostEvent(
        event_id="reported-event",
        cost_origin="reported",
        amount=Decimal("0.125"),
        settlement_status="committed",
        durability="ledger",
        control_job_attempt=1,
        receipts=("receipt:reported-event",),
    )
    store, evaluation_ref = _persist_evaluation(tmp_path, event=event)

    projection = build_benchmark_evaluation_accounting_projection(
        store=store,
        evaluation_ref=evaluation_ref,
        can_read_source=lambda _ref: True,
    )

    assert projection.provider_cost_usd == Decimal("0.125")
    assert projection.provider_cost_status == "candidate_amount_recorded"
    assert projection.accounting_completeness == "recorded_complete"
    assert projection.attempts[0].cost_event_origins == ("reported",)
    assert projection.hidden_access_status == "not_established"


def test_inaccessible_usage_source_returns_safe_aggregate_with_unknown_cost(tmp_path) -> None:
    """A tenant-visible evaluation cannot reveal inaccessible attempt sources."""
    event = AgentPipelineCostEvent(
        event_id="restricted-event-id",
        cost_origin="reported",
        amount=Decimal("0.125"),
        settlement_status="committed",
        durability="ledger",
        control_job_attempt=1,
        receipts=("restricted-receipt",),
    )
    store, evaluation_ref = _persist_evaluation(tmp_path, event=event)

    projection = build_benchmark_evaluation_accounting_projection(
        store=store,
        evaluation_ref=evaluation_ref,
        can_read_source=lambda ref: ref.kind != "benchmark.usage_report",
    )

    assert projection.details_visibility == "aggregate_only"
    assert projection.expected_attempt_count == 1
    assert projection.outcome_counts["unsafe_assumption"] == 1
    assert sum(projection.outcome_counts.values()) == 1
    assert projection.attempts == []
    assert projection.provider_cost_usd is None
    assert projection.provider_cost_status == "unknown"
    assert projection.unpriced_tool_or_cas_use
    aggregate = str(projection.model_dump(mode="json"))
    assert "restricted-event-id" not in aggregate
    assert "restricted-receipt" not in aggregate
    assert "provider/model-r1" not in aggregate
    assert projection.audit_api_surface_status == "candidate_projection_only"


def test_search_comparison_separates_tool_from_added_search_and_rechecks_readback(tmp_path) -> None:
    """Three open families retain paired tool/search deltas and reject false admissions."""
    from polisyos.runtime.quality.design_axes.universality_assurance import (
        BenchmarkSearchComparisonProtocol,
        BenchmarkSearchResourceBudget,
        BenchmarkSearchTaskScope,
        build_benchmark_search_comparison,
        persist_benchmark_search_comparison,
        persist_benchmark_search_comparison_protocol,
        read_benchmark_search_comparison,
    )

    store = FileSystemCAS(tmp_path / "cas")
    suite = BenchmarkSuite(suite_id="d26-open-paired-experiment")
    suite_ref = persist_benchmark_suite(store, suite, return_selected_profile=True)
    task_scopes = (
        BenchmarkSearchTaskScope(task_ref="open-task-a", task_family="transport"),
        BenchmarkSearchTaskScope(task_ref="open-task-b", task_family="registry"),
        BenchmarkSearchTaskScope(task_ref="open-task-c", task_family="incidence"),
    )
    split_ref = persist_split_manifest(
        store,
        BenchmarkSplitManifest(
            suite_id=suite.suite_id,
            family_field="family",
            selection_ids=[task.task_ref for task in task_scopes],
            family_assignments={task.task_ref: task.task_family for task in task_scopes},
        ),
        suite_ref=suite_ref,
    )
    rule_ref = _put_json(
        store, {"rule": "d26-open-r1"}, kind="benchmark.rule", schema_name="tests.BenchmarkRule"
    )
    tool_ref = _put_json(
        store,
        {"tool": "synthetic-new-tool", "version": "1"},
        kind="benchmark.tool_profile",
        schema_name="tests.BenchmarkToolProfile",
    )
    protocol = BenchmarkSearchComparisonProtocol(
        protocol_id="d26-open-r1",
        suite_ref=suite_ref,
        split_manifest_ref=split_ref,
        rule_ref=rule_ref,
        suite_id=suite.suite_id,
        suite_version=suite.suite_version,
        code_revision="d26-test-code-r1",
        model_revision="provider/model-open-r1",
        metric_key="task_quality",
        metric_direction="maximize",
        tasks=list(task_scopes),
        repeat_indices=[0, 1],
        tool_profile_ref=tool_ref,
        required_guardrail_keys=["no_false_admission"],
        resource_budget=BenchmarkSearchResourceBudget(
            max_attempts=6,
            max_model_invocations=6,
            max_tool_invocations=12,
            max_cas_reads=3,
            max_cas_writes=3,
            max_provider_cost_usd=Decimal("0.65"),
        ),
    )
    for field, value in (
        ("max_attempts", True),
        ("max_tool_invocations", False),
        ("max_provider_cost_usd", "Infinity"),
        ("max_provider_cost_usd", "NaN"),
    ):
        invalid = protocol.model_dump(mode="json", exclude={"replay_digest"})
        invalid["resource_budget"][field] = value
        with pytest.raises(ValueError, match=field):
            BenchmarkSearchComparisonProtocol.model_validate(invalid)
    protocol_ref = persist_benchmark_search_comparison_protocol(store, protocol)
    metric_rows = {
        "baseline_no_tool": (("0.55", "0.62", "0.82"), ("0.60", "0.70", "0.82")),
        "routed_with_tool": (("0.75", "0.70", "0.82"), ("0.80", "0.68", "0.82")),
        "free_search_with_tool": (("0.78", "0.86", "0.82"), ("0.82", "0.74", "0.82")),
    }
    evaluation_refs = []

    def persist_arm(
        arm: str,
        repeat: int,
        *,
        tool_calls: int,
        false_admission: bool = False,
        attempt_count: int = 3,
        model_calls: int = 1,
        cas_reads: int | None = 0,
        cas_writes: int = 0,
        provider_amount: Decimal = Decimal("0.10"),
        source_tool_profile_refs=None,
        usage_repeat_override: int | None = None,
        task_tool_calls: dict[str, int] | None = None,
        task_outcomes: dict[str, str] | None = None,
        task_ref_overrides: dict[int, str | None] | None = None,
    ):
        attempts = []
        for attempt_index in range(1, attempt_count + 1):
            task_ref = (
                task_ref_overrides[attempt_index]
                if task_ref_overrides is not None and attempt_index in task_ref_overrides
                else task_scopes[(attempt_index - 1) % len(task_scopes)].task_ref
            )
            attempt_tool_calls = (
                task_tool_calls.get(task_ref, tool_calls)
                if task_tool_calls is not None and task_ref is not None
                else tool_calls
            )
            tool_profile_refs = (tool_ref,) * attempt_tool_calls
            attempt_source_tool_profile_refs = (
                tool_profile_refs if source_tool_profile_refs is None else source_tool_profile_refs
            )
            attempt_outcome = (
                task_outcomes.get(task_ref, "success")
                if task_outcomes is not None and task_ref is not None
                else "success"
            )
            events = tuple(
                AgentPipelineCostEvent(
                    event_id=f"d26-{arm}-{repeat}-{attempt_index}-provider-{event_index}",
                    cost_origin="reported",
                    amount=provider_amount / max(model_calls, 1),
                    settlement_status="committed",
                    durability="ledger",
                    control_job_attempt=attempt_index,
                )
                for event_index in range(model_calls)
            )
            usage_ref = _put_json(
                store,
                {
                    "attempt_index": attempt_index,
                    "loop_id": f"d26-open-{arm}-{repeat}",
                    "arm": arm,
                    "repeat_index": repeat
                    if usage_repeat_override is None
                    else usage_repeat_override,
                    "cost_event_ids": [event.event_id for event in events],
                    "task_ref": task_ref,
                    "model_invocations": model_calls,
                    "tool_invocations": attempt_tool_calls,
                    "cas_reads": cas_reads,
                    "cas_writes": cas_writes,
                    "tool_profile_bindings": [
                        {
                            "artifact_id": str(ref.artifact_id),
                            "manifest_profile_sha256": ref.manifest_profile_sha256,
                        }
                        for ref in attempt_source_tool_profile_refs
                    ],
                },
                kind="benchmark.usage_report",
                schema_name="tests.BenchmarkUsageReport",
            )
            attempts.append(
                BenchmarkEvaluationAttempt(
                    attempt_index=attempt_index,
                    task_ref=task_ref,
                    outcome=attempt_outcome,
                    model_invocations=model_calls,
                    tool_invocations=attempt_tool_calls,
                    tool_invocation_profile_refs=tool_profile_refs,
                    cas_reads=cas_reads,
                    cas_writes=cas_writes,
                    usage_source_ref=usage_ref,
                    cost_events=events,
                    cost_events_complete=True,
                )
            )
        values = metric_rows[arm][repeat]
        evaluation = BenchmarkEvaluation(
            loop_id=f"d26-open-{arm}-{repeat}",
            suite_id=suite.suite_id,
            candidate_ref=persist_mutation_artifact(
                store,
                MutationArtifact(loop_id=f"d26-open-{arm}-{repeat}"),
                return_selected_profile=True,
            ),
            runtime_split_type=BenchmarkSplit.SELECTION,
            sample_counts={BenchmarkSplit.SELECTION.value: 3},
            selection_metrics={
                f"{task.task_ref}::task_quality": float(values[position])
                for position, task in enumerate(task_scopes)
            },
            guardrails={
                f"{task.task_ref}::no_false_admission": not (
                    false_admission and task.task_ref == "open-task-b"
                )
                for task in task_scopes
            },
            status="ok",
            benchmark_suite_ref=suite_ref,
            split_manifest_ref=split_ref,
            benchmark_rule_ref=rule_ref,
            execution_accounting=BenchmarkExecutionAccounting(
                code_revision=protocol.code_revision,
                model_revision=protocol.model_revision,
                run_mode=BenchmarkSplit.SELECTION,
                repeat_index=repeat,
                expected_attempt_count=attempt_count,
                attempts=tuple(attempts),
            ),
            comparison_binding=BenchmarkEvaluationComparisonBinding(
                protocol_ref=protocol_ref,
                task_refs=tuple(task.task_ref for task in task_scopes),
                arm=arm,
                repeat_index=repeat,
                tool_profile_ref=tool_ref if arm != "baseline_no_tool" else None,
            ),
        )
        return persist_benchmark_evaluation(store, evaluation, return_selected_profile=True)

    for arm in ("baseline_no_tool", "routed_with_tool", "free_search_with_tool"):
        for repeat in range(2):
            evaluation_refs.append(
                persist_arm(
                    arm,
                    repeat,
                    tool_calls={
                        "baseline_no_tool": 0,
                        "routed_with_tool": 1,
                        "free_search_with_tool": 2,
                    }[arm],
                    false_admission=arm == "free_search_with_tool" and repeat == 0,
                )
            )

    report = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=evaluation_refs
    )
    rows = {row.task_ref: row for row in report.task_comparisons}
    assert len(rows) == 3
    assert rows["open-task-a"].routed_tool_repeat_deltas == [Decimal("0.20"), Decimal("0.20")]
    assert rows["open-task-a"].routed_tool_signal == "candidate_improvement"
    assert rows["open-task-a"].incremental_search_signal == "candidate_improvement"
    assert rows["open-task-b"].routed_tool_signal == "mixed_candidate_signal"
    assert rows["open-task-b"].incremental_search_signal == "guardrail_blocked"
    assert rows["open-task-b"].incremental_search_repeat_deltas == [
        Decimal("0.16"),
        Decimal("0.06"),
    ]
    assert rows["open-task-c"].routed_tool_signal == "no_candidate_improvement"
    assert rows["open-task-a"].baseline[0].tool_identity_status == "candidate_no_tool"
    assert rows["open-task-a"].routed_tool[0].tool_identity_status == "candidate_tool_profile"
    assert rows["open-task-a"].free_search[0].tool_identity_status == "candidate_tool_profile"
    routed_task_observations = [
        observation for task_row in rows.values() for observation in task_row.routed_tool
    ]
    assert sum(row.task_attempt_count for row in routed_task_observations) == 6
    assert sum(row.tool_invocations or 0 for row in routed_task_observations) == 6
    assert sum(
        row.provider_cost_usd or Decimal("0") for row in routed_task_observations
    ) == Decimal("0.60")
    routed_event_ids = [
        event_id
        for row in routed_task_observations
        for attempt in row.attempts
        for event_id in attempt.cost_event_ids
    ]
    assert len(routed_event_ids) == len(set(routed_event_ids))
    assert all(
        attempt.task_ref == task_row.task_ref
        for task_row in rows.values()
        for observation in task_row.routed_tool
        for attempt in observation.attempts
    )
    assert report.comparison_status == "limited"
    assert "actual_cost_not_fully_priced" in report.limitation_codes

    baseline_used_tool = list(evaluation_refs)
    baseline_used_tool[0] = persist_arm("baseline_no_tool", 0, tool_calls=1)
    baseline_control = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=baseline_used_tool
    )
    baseline_control_row = baseline_control.task_comparisons[0]
    assert baseline_control_row.routed_tool_repeat_deltas == [Decimal("0.20"), Decimal("0.20")]
    assert baseline_control_row.baseline[0].tool_identity_status == "unexpected_tool"
    assert baseline_control_row.routed_tool_signal == "incomplete"

    missing_routed_tool = list(evaluation_refs)
    missing_routed_tool[2] = persist_arm("routed_with_tool", 0, tool_calls=0)
    missing_tool_control = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=missing_routed_tool
    )
    missing_tool_row = missing_tool_control.task_comparisons[0]
    assert missing_tool_row.routed_tool_repeat_deltas == [Decimal("0.20"), Decimal("0.20")]
    assert missing_tool_row.routed_tool[0].tool_identity_status == "tool_missing"
    assert missing_tool_row.routed_tool_signal == "incomplete"

    wrong_usage_tool_ref = _put_json(
        store,
        {"tool": "other-synthetic-tool", "version": "1"},
        kind="benchmark.tool_profile",
        schema_name="tests.BenchmarkToolProfile",
    )
    mismatched_usage = list(evaluation_refs)
    mismatched_usage[2] = persist_arm(
        "routed_with_tool",
        0,
        tool_calls=1,
        source_tool_profile_refs=(wrong_usage_tool_ref,),
    )
    mismatch_control = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=mismatched_usage
    )
    mismatch_row = mismatch_control.task_comparisons[0]
    assert mismatch_row.routed_tool[0].attempts[0].tool_usage_status == "mismatch"
    assert mismatch_row.routed_tool[0].tool_identity_status == "identity_mismatch"
    assert mismatch_row.routed_tool_signal == "incomplete"

    different_repeat = list(evaluation_refs)
    different_repeat[2] = persist_arm("routed_with_tool", 0, tool_calls=1, usage_repeat_override=1)
    repeat_control = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=different_repeat
    )
    assert (
        repeat_control.task_comparisons[0].routed_tool[0].tool_identity_status
        == "identity_mismatch"
    )
    assert repeat_control.task_comparisons[0].routed_tool_signal == "incomplete"

    one_task_missing_tool = list(evaluation_refs)
    one_task_missing_tool[2] = persist_arm(
        "routed_with_tool", 0, tool_calls=1, task_tool_calls={"open-task-b": 0}
    )
    missing_one_task_report = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=one_task_missing_tool
    )
    missing_rows = {row.task_ref: row for row in missing_one_task_report.task_comparisons}
    assert missing_rows["open-task-a"].routed_tool_signal == "candidate_improvement"
    assert missing_rows["open-task-b"].routed_tool_signal == "incomplete"
    assert missing_rows["open-task-b"].routed_tool[0].tool_identity_status == "tool_missing"
    assert missing_rows["open-task-b"].routed_tool[0].tool_invocations == 0
    assert missing_rows["open-task-c"].routed_tool_signal == "no_candidate_improvement"
    assert [
        attempt.task_ref for attempt in missing_rows["open-task-a"].routed_tool[0].attempts
    ] == ["open-task-a"]

    one_task_unsafe_outcome = list(evaluation_refs)
    one_task_unsafe_outcome[4] = persist_arm(
        "free_search_with_tool",
        0,
        tool_calls=2,
        task_outcomes={"open-task-b": "unsafe_assumption"},
    )
    unsafe_one_task_report = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=one_task_unsafe_outcome
    )
    unsafe_rows = {row.task_ref: row for row in unsafe_one_task_report.task_comparisons}
    assert unsafe_rows["open-task-b"].incremental_search_signal == "guardrail_blocked"
    assert unsafe_rows["open-task-b"].free_search[0].outcome_counts["unsafe_assumption"] == 1
    assert unsafe_rows["open-task-a"].incremental_search_signal == "candidate_improvement"
    assert unsafe_rows["open-task-a"].free_search[0].outcome_counts["unsafe_assumption"] == 0
    assert unsafe_rows["open-task-c"].incremental_search_signal == "no_candidate_improvement"

    missing_task_accounting = list(evaluation_refs)
    missing_task_accounting[0] = persist_arm("baseline_no_tool", 0, tool_calls=0, attempt_count=2)
    missing_task_report = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=missing_task_accounting
    )
    missing_task_rows = {row.task_ref: row for row in missing_task_report.task_comparisons}
    assert missing_task_rows["open-task-a"].baseline[0].resource_status == "within_declared_caps"
    assert missing_task_rows["open-task-a"].routed_tool_signal == "candidate_improvement"
    assert missing_task_rows["open-task-c"].baseline[0].resource_status == "not_established"
    assert missing_task_rows["open-task-c"].routed_tool_signal == "incomplete"

    unbound_attempts = list(evaluation_refs)
    unbound_attempts[2] = persist_arm(
        "routed_with_tool", 0, tool_calls=1, task_ref_overrides={1: None}
    )
    unbound_attempt_report = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=unbound_attempts
    )
    assert len(unbound_attempt_report.unassigned_attempt_groups) == 1
    unassigned_group = unbound_attempt_report.unassigned_attempt_groups[0]
    assert unassigned_group.arm == "routed_with_tool"
    assert unassigned_group.repeat_index == 0
    assert len(unassigned_group.attempts) == 1
    unbound_rows = {row.task_ref: row for row in unbound_attempt_report.task_comparisons}
    assert all(row.routed_tool_signal == "incomplete" for row in unbound_rows.values())
    routed_repeat_zero_attempt_count = sum(
        row.routed_tool[0].task_attempt_count for row in unbound_rows.values()
    )
    assert routed_repeat_zero_attempt_count + len(unassigned_group.attempts) == 3

    def assert_budget_rejected(refs, message: str) -> None:
        with pytest.raises(ValueError, match=message):
            build_benchmark_search_comparison(
                store=store, protocol_ref=protocol_ref, evaluation_refs=refs
            )

    over_attempt_budget = list(evaluation_refs)
    over_attempt_budget[0] = persist_arm("baseline_no_tool", 0, tool_calls=0, attempt_count=4)
    assert_budget_rejected(
        over_attempt_budget, "benchmark_search_resource_budget_exceeded:attempts"
    )
    over_model_budget = list(evaluation_refs)
    over_model_budget[5] = persist_arm("free_search_with_tool", 1, tool_calls=2, model_calls=2)
    assert_budget_rejected(
        over_model_budget, "benchmark_search_resource_budget_exceeded:model_invocations"
    )
    over_tool_budget = list(evaluation_refs)
    over_tool_budget[5] = persist_arm("free_search_with_tool", 1, tool_calls=3)
    assert_budget_rejected(
        over_tool_budget, "benchmark_search_resource_budget_exceeded:tool_invocations"
    )
    known_overrun_with_incomplete_usage = list(evaluation_refs)
    known_overrun_with_incomplete_usage[4] = persist_arm(
        "free_search_with_tool", 0, tool_calls=2, cas_reads=None
    )
    known_overrun_with_incomplete_usage[5] = persist_arm("free_search_with_tool", 1, tool_calls=3)
    assert_budget_rejected(
        known_overrun_with_incomplete_usage,
        "benchmark_search_resource_budget_exceeded:tool_invocations",
    )
    over_cas_read_budget = list(evaluation_refs)
    over_cas_read_budget[4] = persist_arm("free_search_with_tool", 0, tool_calls=2, cas_reads=1)
    over_cas_read_budget[5] = persist_arm("free_search_with_tool", 1, tool_calls=2, cas_reads=1)
    assert_budget_rejected(
        over_cas_read_budget, "benchmark_search_resource_budget_exceeded:cas_reads"
    )
    over_cas_write_budget = list(evaluation_refs)
    over_cas_write_budget[4] = persist_arm("free_search_with_tool", 0, tool_calls=2, cas_writes=1)
    over_cas_write_budget[5] = persist_arm("free_search_with_tool", 1, tool_calls=2, cas_writes=1)
    assert_budget_rejected(
        over_cas_write_budget, "benchmark_search_resource_budget_exceeded:cas_writes"
    )
    over_cost_budget = list(evaluation_refs)
    over_cost_budget[3] = persist_arm(
        "routed_with_tool", 1, tool_calls=1, provider_amount=Decimal("0.12")
    )
    assert_budget_rejected(over_cost_budget, "benchmark_search_provider_budget_exceeded")

    result_ref = persist_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=evaluation_refs
    )
    assert read_benchmark_search_comparison(store, result_ref) == report
    with pytest.raises(ValueError, match="benchmark_search_evaluation_ref_reused"):
        build_benchmark_search_comparison(
            store=store,
            protocol_ref=protocol_ref,
            evaluation_refs=[*evaluation_refs[:-1], evaluation_refs[0]],
        )
