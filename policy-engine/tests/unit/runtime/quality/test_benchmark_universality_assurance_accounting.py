"""Candidate-only audit projection for persisted benchmark accounting."""

from decimal import Decimal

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
