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
from polisyos.scientist.methods.autotune import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSplitManifest,
    BenchmarkSuite,
    MutationArtifact,
    persist_benchmark_evaluation,
    persist_benchmark_suite,
    persist_mutation_artifact,
    persist_split_manifest,
)
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluationAttempt,
    BenchmarkEvaluationComparisonBinding,
    BenchmarkExecutionAccounting,
)


def test_runtime_accounting_types_share_the_canonical_models() -> None:
    """Keep integration bindings on the scientist facade without creating new public exports."""
    from polisyos import scientist

    for model in (BenchmarkEvaluation, BenchmarkEvaluationAttempt, BenchmarkExecutionAccounting):
        assert getattr(scientist, model.__name__) is model
        assert model.__name__ not in scientist.__all__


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


@pytest.mark.asyncio
async def test_projection_reopens_local_bound_dispatch_event_and_receipt(tmp_path) -> None:
    """A local provider event is tied to one saved attempt without promoting caller mode."""
    import copy
    import hashlib
    from contextlib import contextmanager
    from dataclasses import replace

    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import LLMProducerOperationBinding, TracedLLMClient
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
    from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
    from polisyos.scientist.orchestration.llm.gateway_client import (
        GatewayLLMResponse,
        GatewayUsage,
    )

    class _Span:
        def set_attribute(self, _name: str, _value: object) -> None:
            pass

        def set_status(self, _status: object) -> None:
            pass

        def record_exception(self, _error: BaseException) -> None:
            pass

    class _Tracer:
        @contextmanager
        def start_as_current_span(self, *_args: object, **_kwargs: object):
            yield _Span()

    class _LocalPhysicalProvider:
        provider = "local-controlled-adapter"
        model = "local-controlled-model"

        def __init__(self, payload_sha256: str, physical_attempt_id: str) -> None:
            self.payload_sha256 = payload_sha256
            self.physical_attempt_id = physical_attempt_id
            self.calls = 0

        async def generate(self, *_args: object, **_kwargs: object) -> GatewayLLMResponse:
            self.calls += 1
            response = GatewayLLMResponse(
                content="candidate response",
                usage=GatewayUsage(prompt_tokens=2, completion_tokens=1, cost_usd=0.125),
                model=self.model,
                provider=self.provider,
                request_id="local-physical-request-1",
            )
            response.physical_attempt_id = self.physical_attempt_id
            response.physical_payload_sha256 = self.payload_sha256
            return response

    store = FileSystemCAS(tmp_path / "cas")
    prompt_bytes = b"controlled local dispatch input"
    physical_payload_sha256 = hashlib.sha256(prompt_bytes).hexdigest()
    physical_attempt_id = hashlib.sha256(b"local physical attempt 1").hexdigest()[:32]

    def selected_ref(label: str) -> SelectedArtifactRef:
        artifact_ref = _put_json(
            store,
            {"label": label},
            kind="tests.d48.selected_input",
            schema_name="tests.D48SelectedInput",
        )
        return SelectedArtifactRef.model_validate(artifact_ref.model_dump(mode="python"))

    binding = LLMProducerOperationBinding(
        operation_ref=selected_ref("operation"),
        input_refs=(selected_ref("input"),),
        input_sha256=f"sha256:{physical_payload_sha256}",
        result_schema_ref=selected_ref("result-schema"),
        consumer_ref=selected_ref("consumer"),
        permission_ref=selected_ref("permission"),
        profile_id="local-profile",
        profile_fingerprint=f"sha256:{'b' * 64}",
        endpoint_fingerprint=f"sha256:{'c' * 64}",
        operation_id="d48-local-selection-attempt-1",
        spend_identity="d48-local-run",
    )

    ledger_path = tmp_path / "provider-ledger.json"
    middleware = BudgetMiddleware(
        BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("1"))}),
        ledger=FileBudgetLedger(ledger_path),
    )
    provider = _LocalPhysicalProvider(physical_payload_sha256, physical_attempt_id)
    client = TracedLLMClient(
        provider,
        model_name=provider.model,
        tracer=_Tracer(),
        producer_settlement_store=middleware,
        producer_operation_binding=binding,
    )
    response = await client.generate(user=prompt_bytes.decode())
    event = response.settlement.event
    receipt = response.settlement.ack
    ledger_snapshot = FileBudgetLedger(ledger_path).snapshot()
    ledger_record = ledger_snapshot.producer_settlements[event.event_id]

    assert provider.calls == 1
    assert event.physical_attempt_id == physical_attempt_id
    assert event.physical_payload_sha256 == physical_payload_sha256
    assert event.operation_binding == binding
    assert ledger_record.payload_digest == event.payload_digest
    assert ledger_record.binding_digest == event.binding_digest
    assert ledger_record.status == receipt.status == "committed"
    assert receipt.durability == "ledger"
    assert receipt.receipts

    event_payload = {
        "event_id": event.event_id,
        "request_digest": event.request_digest,
        "response_digest": event.response_digest,
        "model": event.model,
        "provider": event.provider,
        "amount": str(event.amount),
        "cost_origin": event.cost_origin,
        "kind": event.kind,
        "origin_event_id": event.origin_event_id,
        "operation_binding": event.operation_binding.model_dump(mode="json"),
        "physical_attempt_id": event.physical_attempt_id,
        "physical_payload_sha256": event.physical_payload_sha256,
        "structured_response_digest": event.structured_response_digest,
    }
    receipt_payload = {
        "event_id": receipt.event_id,
        "payload_digest": receipt.payload_digest,
        "status": receipt.status,
        "receipts": list(receipt.receipts),
        "durability": receipt.durability,
    }
    loop_id = "d48-local-selection"
    task_ref = "local-task"

    def usage_payload(
        *,
        physical_id: str = physical_attempt_id,
        receipt_values: list[str] | None = None,
        claimed_mode: str = BenchmarkSplit.SELECTION.value,
        include_dispatch: bool = True,
    ) -> dict[str, object]:
        dispatch_event = {**event_payload, "physical_attempt_id": physical_id}
        dispatch_receipt = {
            **receipt_payload,
            "receipts": list(receipt.receipts if receipt_values is None else receipt_values),
        }
        result: dict[str, object] = {
            "attempt_index": 1,
            "task_ref": task_ref,
            "model_invocations": 1,
            "tool_invocations": 0,
            "cas_reads": 0,
            "cas_writes": 0,
            "tool_profile_bindings": [],
        }
        if include_dispatch:
            result["physical_dispatch_evidence"] = {
                "schema_version": "policyos.benchmark_attempt_dispatch_evidence.v1",
                "claimed_loop_id": loop_id,
                "claimed_run_mode": claimed_mode,
                "claimed_task_ref": task_ref,
                "claimed_attempt_index": 1,
                "claimed_repeat_index": 0,
                "claimed_arm": None,
                "settled_dispatches": [
                    {"producer_event": dispatch_event, "receipt": dispatch_receipt}
                ],
            }
        return result

    suite = BenchmarkSuite(suite_id="d48-local-suite")
    suite_ref = persist_benchmark_suite(store, suite, return_selected_profile=True)
    candidate_ref = persist_mutation_artifact(
        store, MutationArtifact(loop_id=loop_id), return_selected_profile=True
    )
    split_ref = persist_split_manifest(
        store,
        BenchmarkSplitManifest(suite_id=suite.suite_id, selection_ids=[task_ref]),
        suite_ref=suite_ref,
    )
    rule_ref = _put_json(
        store, {"rule": "d48-local-r1"}, kind="benchmark.rule", schema_name="tests.BenchmarkRule"
    )
    attempt_cost = AgentPipelineCostEvent(
        event_id=event.event_id,
        cost_origin=event.cost_origin,
        amount=event.amount,
        settlement_status=receipt.status,
        durability=receipt.durability,
        receipts=receipt.receipts,
        payload_digest=event.payload_digest,
        model=event.model,
        provider=event.provider,
        control_job_attempt=1,
    )

    def persist_and_read(raw_usage: dict[str, object]):
        usage_ref = _put_json(
            store,
            raw_usage,
            kind="benchmark.usage_report",
            schema_name="tests.BenchmarkUsageReport",
        )
        evaluation = BenchmarkEvaluation(
            loop_id=loop_id,
            suite_id=suite.suite_id,
            candidate_ref=candidate_ref,
            runtime_split_type=BenchmarkSplit.SELECTION,
            sample_counts={BenchmarkSplit.SELECTION.value: 1},
            selection_metrics={f"{task_ref}::task_quality": 0.75},
            guardrails={f"{task_ref}::no_false_admission": True},
            status="ok",
            benchmark_suite_ref=suite_ref,
            split_manifest_ref=split_ref,
            benchmark_rule_ref=rule_ref,
            execution_accounting=BenchmarkExecutionAccounting(
                code_revision="d48-local-code-r1",
                model_revision=provider.model,
                run_mode=BenchmarkSplit.SELECTION,
                repeat_index=0,
                expected_attempt_count=1,
                attempts=(
                    BenchmarkEvaluationAttempt(
                        attempt_index=1,
                        task_ref=task_ref,
                        outcome="success",
                        model_invocations=1,
                        tool_invocations=0,
                        cas_reads=0,
                        cas_writes=0,
                        usage_source_ref=usage_ref,
                        cost_events=(attempt_cost,),
                        cost_events_complete=True,
                    ),
                ),
            ),
        )
        evaluation_ref = persist_benchmark_evaluation(
            store, evaluation, return_selected_profile=True
        )
        return build_benchmark_evaluation_accounting_projection(
            store=store,
            evaluation_ref=evaluation_ref,
            can_read_source=lambda _ref: True,
        )

    projection = persist_and_read(usage_payload())
    attempt = projection.attempts[0]
    assert attempt.physical_dispatch_status == "candidate_consistent"
    assert attempt.physical_attempt_ids == (physical_attempt_id,)
    assert attempt.dispatch_context_status == "candidate_consistent"
    assert attempt.benchmark_mode_binding_status == "not_established"
    assert projection.independent_reconciliation_status == "not_established"
    assert projection.provider_cost_usd == Decimal("0.125")

    # Core rejects a stale input even before checking the settlement receipt.
    wrong_payload = hashlib.sha256(b"another operation").hexdigest()
    with pytest.raises(ValueError, match="physical producer payload differs from the bound input"):
        replace(event, physical_payload_sha256=wrong_payload)
    changed_input = copy.deepcopy(usage_payload())
    changed_input["physical_dispatch_evidence"]["settled_dispatches"][0]["producer_event"][
        "physical_payload_sha256"
    ] = wrong_payload
    wrong_input_report = persist_and_read(changed_input)
    assert wrong_input_report.attempts[0].physical_dispatch_status == "mismatch"
    assert wrong_input_report.provider_cost_status == "unknown"
    assert wrong_input_report.provider_cost_usd is None

    changed_attempt = copy.deepcopy(usage_payload())
    changed_attempt["physical_dispatch_evidence"]["settled_dispatches"][0]["producer_event"][
        "physical_attempt_id"
    ] = "f" * 32
    changed_attempt_projection = persist_and_read(changed_attempt)
    assert changed_attempt_projection.attempts[0].physical_dispatch_status == "mismatch"
    assert changed_attempt_projection.provider_cost_usd is None
    assert changed_attempt_projection.provider_cost_status == "unknown"

    changed_receipt = persist_and_read(usage_payload(receipt_values=["receipt:substituted"]))
    assert changed_receipt.attempts[0].physical_dispatch_status == "mismatch"
    assert changed_receipt.provider_cost_status == "unknown"

    changed_mode = persist_and_read(usage_payload(claimed_mode="hidden_holdout"))
    assert changed_mode.attempts[0].physical_dispatch_status == "candidate_consistent"
    assert changed_mode.attempts[0].dispatch_context_status == "mismatch"
    assert changed_mode.attempts[0].benchmark_mode_binding_status == "not_established"
    assert changed_mode.provider_cost_status == "unknown"

    legacy_usage = persist_and_read(usage_payload(include_dispatch=False))
    assert legacy_usage.attempts[0].physical_dispatch_status == "not_established"
    assert legacy_usage.attempts[0].dispatch_context_status == "not_established"
    assert legacy_usage.attempts[0].benchmark_mode_binding_status == "not_established"
    assert legacy_usage.provider_cost_usd == Decimal("0.125")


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
    import hashlib

    from polisyos.core.contracts import SelectedArtifactRef
    from polisyos.core.llm import LLMProducerEvent, LLMProducerOperationBinding, LLMSettlementAck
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
        physical_attempt_ids: dict[int, str] | None = None,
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
            usage_payload = {
                "attempt_index": attempt_index,
                "loop_id": f"d26-open-{arm}-{repeat}",
                "arm": arm,
                "repeat_index": repeat if usage_repeat_override is None else usage_repeat_override,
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
            }
            physical_attempt_id = (
                physical_attempt_ids.get(attempt_index)
                if physical_attempt_ids is not None
                else None
            )
            if physical_attempt_id is not None:
                assert model_calls == 1
                physical_payload_sha256 = hashlib.sha256(
                    f"d26-unit-input:{arm}:{repeat}:{attempt_index}".encode()
                ).hexdigest()

                def selected(ref):
                    return SelectedArtifactRef.model_validate(ref.model_dump(mode="python"))

                operation_binding = LLMProducerOperationBinding(
                    operation_ref=selected(suite_ref),
                    input_refs=(selected(split_ref),),
                    input_sha256=f"sha256:{physical_payload_sha256}",
                    result_schema_ref=selected(rule_ref),
                    consumer_ref=selected(suite_ref),
                    permission_ref=selected(split_ref),
                    profile_id="d26-controlled-unit-profile",
                    profile_fingerprint=f"sha256:{'a' * 64}",
                    endpoint_fingerprint=f"sha256:{'b' * 64}",
                    operation_id=f"d26:{arm}:{repeat}:{attempt_index}",
                    spend_identity=f"d26:{arm}:{repeat}:{attempt_index}",
                )
                provider_event = LLMProducerEvent(
                    event_id=events[0].event_id,
                    request_digest=hashlib.sha256(
                        f"d26-unit-request:{arm}:{repeat}:{attempt_index}".encode()
                    ).hexdigest(),
                    response_digest=hashlib.sha256(
                        f"d26-unit-response:{arm}:{repeat}:{attempt_index}".encode()
                    ).hexdigest(),
                    model=protocol.model_revision,
                    provider="d26-controlled-unit-provider",
                    amount=events[0].amount,
                    cost_origin="reported",
                    operation_binding=operation_binding,
                    physical_attempt_id=physical_attempt_id,
                    physical_payload_sha256=physical_payload_sha256,
                )
                receipt = LLMSettlementAck(
                    event_id=provider_event.event_id,
                    payload_digest=provider_event.payload_digest,
                    status="committed",
                    receipts=(f"d26-unit-receipt:{arm}:{repeat}:{attempt_index}",),
                    durability="ledger",
                )
                events = (
                    AgentPipelineCostEvent(
                        event_id=provider_event.event_id,
                        cost_origin=provider_event.cost_origin,
                        amount=provider_event.amount,
                        settlement_status=receipt.status,
                        durability=receipt.durability,
                        receipts=receipt.receipts,
                        payload_digest=provider_event.payload_digest,
                        model=provider_event.model,
                        provider=provider_event.provider,
                        control_job_attempt=attempt_index,
                    ),
                )
                usage_payload["cost_event_ids"] = [provider_event.event_id]
                usage_payload["physical_dispatch_evidence"] = {
                    "schema_version": "policyos.benchmark_attempt_dispatch_evidence.v1",
                    "claimed_loop_id": f"d26-open-{arm}-{repeat}",
                    "claimed_run_mode": BenchmarkSplit.SELECTION.value,
                    "claimed_task_ref": task_ref,
                    "claimed_attempt_index": attempt_index,
                    "claimed_repeat_index": repeat,
                    "claimed_arm": arm,
                    "settled_dispatches": [
                        {
                            "producer_event": {
                                "event_id": provider_event.event_id,
                                "request_digest": provider_event.request_digest,
                                "response_digest": provider_event.response_digest,
                                "model": provider_event.model,
                                "provider": provider_event.provider,
                                "amount": str(provider_event.amount),
                                "cost_origin": provider_event.cost_origin,
                                "kind": provider_event.kind,
                                "origin_event_id": provider_event.origin_event_id,
                                "operation_binding": operation_binding.model_dump(mode="json"),
                                "physical_attempt_id": provider_event.physical_attempt_id,
                                "physical_payload_sha256": provider_event.physical_payload_sha256,
                                "structured_response_digest": provider_event.structured_response_digest,
                            },
                            "receipt": {
                                "event_id": receipt.event_id,
                                "payload_digest": receipt.payload_digest,
                                "status": receipt.status,
                                "receipts": list(receipt.receipts),
                                "durability": receipt.durability,
                            },
                        }
                    ],
                }
            usage_ref = _put_json(
                store,
                usage_payload,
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
    assert "physical_dispatch_identity_not_established" in report.limitation_codes
    assert "benchmark_mode_binding_not_established" in report.limitation_codes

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

    # Synthetic receipts here exercise product identity enforcement only. They are
    # independent of the factual Gonka attempt inventory checked by the local audit.
    repeated_physical_attempt = list(evaluation_refs)
    repeated_physical_id = "d" * 32
    repeated_physical_attempt[0] = persist_arm(
        "baseline_no_tool",
        0,
        tool_calls=0,
        physical_attempt_ids={1: repeated_physical_id},
    )
    repeated_physical_attempt[2] = persist_arm(
        "routed_with_tool",
        0,
        tool_calls=1,
        physical_attempt_ids={1: repeated_physical_id},
    )
    with pytest.raises(ValueError, match="benchmark_search_physical_attempt_reused"):
        build_benchmark_search_comparison(
            store=store,
            protocol_ref=protocol_ref,
            evaluation_refs=repeated_physical_attempt,
        )
