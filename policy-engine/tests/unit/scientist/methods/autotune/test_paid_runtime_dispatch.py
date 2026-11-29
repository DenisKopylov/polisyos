"""Exercise the configured paid evaluator through the actual AutoTune runner."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions
from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.llm.traced_client import TracedLLMClient
from polisyos.foundry.methods import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodRegistry,
    MethodSignature,
    SlotSpec,
    SlotType,
    Unit,
)
from polisyos.scientist.compute import runner as compute_runner
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    MutationArtifact,
    PromotionPolicy,
    SearchLoopSpec,
    load_model_artifact,
    persist_benchmark_suite,
)
from polisyos.scientist.methods.autotune.paid_methodjob import (
    PaidMethodJobExecutor,
    PaidMethodJobUnresolvedError,
    persist_local_methodjob_tariff,
)
from polisyos.scientist.methods.autotune.registry import ChampionRegistry
from polisyos.scientist.methods.autotune.runtime import (
    MethodJobBenchmarkEvaluator,
    PydanticMutationCodec,
    SearchLoopRunner,
    SequenceCandidateGenerator,
)
from polisyos.scientist.methods.search.controller import TracedLLMCandidateGenerator
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerProducerRunBinding,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.scientist.compute.job_spec import JobResult
    from polisyos.scientist.methods.search.contracts import SearchResult


class _PaidMutation(MutationArtifact):
    value: float


class _PricedScore:
    signature: ClassVar[MethodSignature] = MethodSignature(
        name="paid_runtime_score",
        namespace="tests.scientist",
        version="1.0.0",
        input_slots=frozenset({SlotSpec("value", SlotType.SCALAR, Unit("dimensionless", "1"))}),
        output_slots=frozenset({SlotSpec("score", SlotType.SCALAR, Unit("dimensionless", "1"))}),
        parameters=(),
        fidelity=FidelityLevel.LOW,
        complexity=ComplexityClass.O_1,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )
    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Measured dimensionless score for paid runtime dispatch."
    )

    @staticmethod
    def pure_step(state: Any, params: dict[str, Any]) -> dict[str, Any]:
        del params
        return {
            "score": float(state["value"]),
            "metric_units": {"score": "dimensionless"},
        }


def _selected_evaluation(result: SearchResult) -> ArtifactRef:
    [step] = result.history
    assert step.stage_b_result is not None
    return ArtifactRef.model_validate(step.stage_b_result["metadata"]["evaluation_artifact_ref"])


@pytest.mark.parametrize("use_provider", [False, True], ids=["paid-only", "provider-and-paid"])
def test_paid_runtime_requires_live_scope_and_reopens_one_settled_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, use_provider: bool
) -> None:
    MethodRegistry.get_instance().register(_PricedScore, override=True)
    store = FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="runtime-paid-suite", kind="method_job")
    )
    tariff_ref = persist_local_methodjob_tariff(
        store,
        tariff_id="runtime-paid-fixed-v1",
        method_fqn=_PricedScore.signature.fqn,
        fixed_charge_usd=Decimal("0.125"),
    )
    binding = BudgetLedgerProducerRunBinding(
        run_id="paid-runtime",
        tenant_id="tenant-a",
        cell_id="cell-a",
        profile_id="profile-a",
        control_job_id="job-a",
    )
    budget_key = f"nl-run:{binding.run_id}"
    budget = BudgetState(limits={budget_key: BudgetLimit(key=budget_key, max_usd=Decimal("1.00"))})
    ledger_path = tmp_path / "budget.json"
    ledger = FileBudgetLedger(ledger_path)
    ledger.load_or_bootstrap(budget)
    budget_owner = BudgetMiddleware(budget, ledger=ledger)
    executor = PaidMethodJobExecutor(
        store=store,
        fresh_store_factory=lambda: FileSystemCAS(tmp_path / "cas"),
        ledger=ledger,
        producer_settlement_store=budget_owner,
        run_binding=binding,
        tariff_ref=tariff_ref,
    )
    evaluation_calls: list[str] = []
    run_job = compute_runner.run_job

    def execute(*args: Any, **kwargs: Any) -> JobResult:
        actual = run_job(*args, **kwargs)
        evaluation_calls.append(actual.job_key.value)
        return actual

    monkeypatch.setattr(compute_runner, "run_job", execute)
    loop_id = "runtime-paid"
    subject = _PaidMutation(loop_id=loop_id, value=0.25)
    provider_calls: list[object] = []

    class Response:
        status = 200
        headers: ClassVar[dict[str, str]] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def text(self) -> str:
            return dumps(
                {
                    "model": "fixture-model",
                    "choices": [{"message": {"content": subject.model_dump_json()}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_cost_usd": 0.25},
                }
            )

    class Transport:
        closed = False

        def post(self, _url: str, **kwargs: Any) -> Response:
            provider_calls.append(kwargs["data"])
            return Response()

    def generator_for(owner: BudgetMiddleware):
        if not use_provider:
            return SequenceCandidateGenerator([subject])
        gateway = GatewayLLMClient(
            base_url="http://test.local", api_key="fixture", model="fixture-model", max_retries=0
        )
        gateway._session = Transport()
        return TracedLLMCandidateGenerator(
            TracedLLMClient(
                gateway,
                model_name="fixture-model",
                producer_settlement_store=owner,
                producer_budget_key=budget_key,
            ),
            "Return one typed mutation candidate.",
        )

    def producer_scope(owner: BudgetMiddleware) -> dict[str, Any]:
        if not use_provider:
            return {}
        return {"producer_settlement_store": owner, "producer_run_binding": binding}

    spec = SearchLoopSpec(
        loop_id=loop_id,
        mutation_codec=PydanticMutationCodec(_PaidMutation),
        candidate_generator=generator_for(budget_owner),
        benchmark_evaluator=MethodJobBenchmarkEvaluator(
            method_fqn=_PricedScore.signature.fqn,
            candidate_input_bindings={"value": "value"},
            seed=17,
            paid_methodjob_executor=executor,
        ),
        promotion_policy=PromotionPolicy(
            loop_id=loop_id,
            primary_metric="score",
            unit="dimensionless",
            compare_split=BenchmarkSplit.SELECTION,
        ),
    )
    runner = SearchLoopRunner(store=store, registry=registry)
    with pytest.raises(ValueError, match="methodjob_compute_run_binding_conflict"):
        runner.run(
            spec,
            suite_ref=suite_ref,
            initial_candidate=subject,
            max_iterations=1,
            context={"run_id": "other-run"},
            **producer_scope(budget_owner),
        )
    if not use_provider:
        with pytest.raises(PaidMethodJobUnresolvedError, match="live_run_capability_unavailable"):
            runner.run(spec, suite_ref=suite_ref, initial_candidate=subject, max_iterations=1)
    with (
        budget_owner.producer_run_binding_scope(binding),
        pytest.raises(ValueError, match="methodjob_compute_seed_override_requires_replica"),
    ):
        runner.run(
            spec,
            suite_ref=suite_ref,
            initial_candidate=None if use_provider else subject,
            max_iterations=1,
            context={"method_job_seed": 18},
            **producer_scope(budget_owner),
        )
    assert not evaluation_calls and not provider_calls
    assert ledger.snapshot().compute_reservations == {}

    with budget_owner.producer_run_binding_scope(binding):
        measured = runner.run(
            spec,
            suite_ref=suite_ref,
            initial_candidate=None if use_provider else subject,
            max_iterations=1,
            context={"method_job_seed": 17},
            **producer_scope(budget_owner),
        )
    fresh_reader = FileSystemCAS(tmp_path / "cas")
    fresh_ledger = FileBudgetLedger(ledger_path)
    fresh_owner = BudgetMiddleware(budget, ledger=fresh_ledger)
    fresh_executor = PaidMethodJobExecutor(
        store=fresh_reader,
        fresh_store_factory=lambda: FileSystemCAS(tmp_path / "cas"),
        ledger=fresh_ledger,
        producer_settlement_store=fresh_owner,
        run_binding=binding,
        tariff_ref=tariff_ref,
    )
    fresh_spec = replace(
        spec,
        candidate_generator=generator_for(fresh_owner),
        benchmark_evaluator=MethodJobBenchmarkEvaluator(
            method_fqn=_PricedScore.signature.fqn,
            candidate_input_bindings={"value": "value"},
            seed=17,
            paid_methodjob_executor=fresh_executor,
        ),
    )
    fresh_registry = ChampionRegistry(root=tmp_path / "registry", store=fresh_reader)
    fresh_runner = SearchLoopRunner(store=fresh_reader, registry=fresh_registry)
    with fresh_owner.producer_run_binding_scope(binding):
        replay = fresh_runner.run(
            fresh_spec,
            suite_ref=suite_ref,
            initial_candidate=subject,
            max_iterations=1,
            context={"method_job_seed": 17},
            **producer_scope(fresh_owner),
        )
    selected_source = fresh_ledger.snapshot()
    [record] = list(selected_source.compute_reservations.values())
    assert record.status == "settled"
    assert record.actual_amount == Decimal("0.125")
    assert record.selected_receipt_ref is not None
    assert len(evaluation_calls) == 1
    assert len(provider_calls) == int(use_provider)
    expected_provider = Decimal("0.25") if use_provider else Decimal(0)
    expected_cost = expected_provider + Decimal("0.125")
    assert selected_source.state.spent[budget_key] == expected_cost
    for observed in (measured, replay):
        accounting = observed.telemetry["producer_budget_owner"]
        assert accounting["status"] == "resolved"
        assert Decimal(accounting["producer_spent"]) == expected_provider
        assert Decimal(accounting["compute_spent"]) == Decimal("0.125")
        assert Decimal(accounting["spent"]) == expected_cost
        assert Decimal(accounting["reserved"]) == 0
        assert accounting["event_count"] == int(use_provider)
        assert accounting["compute_event_status_counts"] == {"settled": 1}
        assert accounting["compute_receipt_refs"] == [
            record.selected_receipt_ref.model_dump(mode="json")
        ]

    selected = _selected_evaluation(measured)
    assert _selected_evaluation(replay) == selected
    evaluation = load_model_artifact(fresh_reader, selected, BenchmarkEvaluation)
    assert evaluation.method_job_key == evaluation_calls[0]
    assert evaluation.selection_metrics == {"score": 0.25}
    assert evaluation.metadata["method_job_compute_receipt_ref"] == (
        record.selected_receipt_ref.model_dump(mode="json")
    )
    receipt = fresh_executor.read_settled_receipt(record)
    assert evaluation.method_result_ref is not None
    assert evaluation.method_evidence_ref is not None
    assert receipt.method_result_ref.model_dump(mode="json") == (
        evaluation.method_result_ref.model_dump(mode="json")
    )
    assert receipt.method_evidence_ref.model_dump(mode="json") == (
        evaluation.method_evidence_ref.model_dump(mode="json")
    )
    evaluation_manifest = fresh_reader.get_manifest(selected)
    assert (
        input_ref_from_artifact_ref(record.selected_receipt_ref, role="method_job_compute_receipt")
        in evaluation_manifest.inputs
    )
    refused = fresh_registry.consider_promotion(
        loop_id, evaluation.candidate_ref, selected, spec.promotion_policy, suite_ref=suite_ref
    )
    assert refused.reason == "methodjob_execution_provenance_not_established"
    no_receipt_edge = fresh_reader.put_bytes(
        fresh_reader.get_bytes(selected),
        ArtifactWriteOptions(
            kind=evaluation_manifest.kind,
            media_type=evaluation_manifest.media_type,
            schema=evaluation_manifest.artifact_schema,
            producer=evaluation_manifest.producer,
            env=evaluation_manifest.env,
            inputs=[
                source
                for source in evaluation_manifest.inputs
                if source.role != "method_job_compute_receipt"
            ],
            canon=evaluation_manifest.canon,
            governance=evaluation_manifest.governance,
            tenant_context=evaluation_manifest.tenant_context,
            same_input_closure=evaluation_manifest.same_input_closure,
            authority=evaluation_manifest.authority,
            warnings=evaluation_manifest.warnings,
        ),
        return_selected_profile=True,
    )
    assert no_receipt_edge.artifact_id == selected.artifact_id
    assert no_receipt_edge.manifest_profile_sha256 != selected.manifest_profile_sha256
    lineage_refusal = fresh_registry.consider_promotion(
        loop_id,
        evaluation.candidate_ref,
        no_receipt_edge,
        spec.promotion_policy,
        suite_ref=suite_ref,
    )
    assert lineage_refusal.reason == "methodjob_evaluation_source_lineage_mismatch"
    assert fresh_registry.get(loop_id) is None

    unresolved_digest = sha256(b"unresolved paid evaluation").hexdigest()
    unresolved, created = fresh_ledger.reserve_compute_once(
        "test-unresolved", unresolved_digest, budget_key, Decimal("0.125")
    )
    assert created and unresolved.status == "reserved"
    fresh_ledger.mark_compute_unknown("test-unresolved", unresolved_digest)
    with fresh_owner.producer_run_binding_scope(binding):
        denied = fresh_runner.run(
            fresh_spec,
            suite_ref=suite_ref,
            initial_candidate=subject,
            max_iterations=1,
            **producer_scope(fresh_owner),
        )
    assert not denied.history and len(evaluation_calls) == 1
    assert len(provider_calls) == int(use_provider)
    admission = denied.telemetry["producer_budget_owner"]
    assert admission["status"] == "unavailable"
    assert denied.telemetry["budget_spent"] is None
    assert admission["compute_spent"] is None
    assert admission["compute_event_status_counts"] == {"settled": 1, "unknown": 1}
    assert Decimal(admission["spent"]) == expected_cost
    assert Decimal(admission["reserved"]) == Decimal("0.125")
    assert "budget unavailable" in (denied.stopping_reason or "")
    assert len(evaluation_calls) == 1
