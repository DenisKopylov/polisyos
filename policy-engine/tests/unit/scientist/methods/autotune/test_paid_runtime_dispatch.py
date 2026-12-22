"""Exercise the configured paid evaluator through the actual AutoTune runner."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactWriteOptions
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.llm.traced_client import TracedLLMClient
from polisyos.core.registry.builder import build_default_registry_bundle
from polisyos.core.run import RunContext
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.tenant_context import tenant_scope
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
from polisyos.scientist.methods.autotune.bayesian_generator import BayesianCandidateGenerator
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
    _RECEIPT_KIND,
    _RECEIPT_SCHEMA,
    _SAFE_CANON_SPEC,
    MethodJobComputeReceipt,
    MethodJobComputeReceiptV2,
    PaidMethodJobExecutor,
    PaidMethodJobUnresolvedError,
    persist_local_methodjob_tariff,
)
from polisyos.scientist.methods.autotune.registry import ChampionRegistry
from polisyos.scientist.methods.autotune.run_checkpoint import (
    _selected_compute_receipt_input,
    read_search_run_checkpoint,
    read_search_run_checkpoint_ref,
    retain_search_run_interruption,
)
from polisyos.scientist.methods.autotune.runtime import (
    MethodJobBenchmarkEvaluator,
    PydanticMutationCodec,
    SearchLoopRunner,
    SequenceCandidateGenerator,
)
from polisyos.scientist.methods.search.contracts import (
    _SEARCH_INTERRUPTION_ATTR,
    SearchInterruption,
    SearchResult,
    SearchStatus,
)
from polisyos.scientist.methods.search.controller import TracedLLMCandidateGenerator
from polisyos.scientist.methods.search.strategies.space import SearchSpace
from polisyos.scientist.methods.search.strategies.types import ParameterBounds
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerProducerRunBinding,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from polisyos.scientist.compute.job_spec import JobResult
    from polisyos.scientist.orchestration.engine.budget_ledger import BudgetLedgerComputeReservation


class _PaidMutation(MutationArtifact):
    value: float


class _ResumedPaidMutation(_PaidMutation):
    loop_id: str = "runtime-paid-resume"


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


def _persist_legacy_receipt(
    store: FileSystemCAS,
    receipt: MethodJobComputeReceiptV2,
    *,
    payload: Any | None = None,
) -> ArtifactRef:
    """Write an explicitly versioned historical v1 receipt for reader coverage."""
    legacy = MethodJobComputeReceipt.model_validate(
        receipt.model_dump(mode="python", exclude={"schema_version", "control_job_attempt"})
    )
    inputs = [input_ref_from_artifact_ref(legacy.tariff_ref, role="tariff")]
    inputs.extend(
        input_ref_from_artifact_ref(ref, role=f"subject_{name}")
        for name, ref in sorted(legacy.subject_refs.items())
    )
    inputs.extend(
        [
            input_ref_from_artifact_ref(legacy.method_result_ref, role="method_result"),
            input_ref_from_artifact_ref(legacy.method_evidence_ref, role="method_evidence"),
        ]
    )
    selected = store.put_json(
        legacy if payload is None else payload,
        ArtifactWriteOptions(
            kind=_RECEIPT_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_RECEIPT_SCHEMA, version="1.0"),
            producer=ProducerInfo(
                component="polisyos.scientist.methods.autotune.paid_methodjob", version="1.0"
            ),
            inputs=inputs,
        ),
        canon_spec=_SAFE_CANON_SPEC,
        return_selected_profile=True,
    )
    return selected


@pytest.fixture
def paid_resume_binding() -> Iterator[BudgetLedgerProducerRunBinding]:
    binding = BudgetLedgerProducerRunBinding(
        run_id="paid-runtime-resume",
        tenant_id="tenant-a",
        cell_id="cell-a",
        profile_id="profile-a",
        control_job_id="job-a",
    )
    with tenant_scope(None, tenant_id=binding.tenant_id, cell_id=binding.cell_id):
        yield binding


@pytest.mark.parametrize("unknown_after_checkpoint", [False, True], ids=["resume", "unknown"])
def test_paid_sobol_resume_preserves_the_selected_charge_without_old_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paid_resume_binding: BudgetLedgerProducerRunBinding,
    *,
    unknown_after_checkpoint: bool,
) -> None:
    MethodRegistry.get_instance().register(_PricedScore, override=True)
    cas_root = tmp_path / "cas"
    store = FileSystemCAS(cas_root).with_ambient_ownership_enforcement()
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="runtime-paid-resume-suite", kind="method_job"),
        return_selected_profile=True,
    )
    tariff_ref = persist_local_methodjob_tariff(
        store,
        tariff_id="runtime-paid-resume-v1",
        method_fqn=_PricedScore.signature.fqn,
        fixed_charge_usd=Decimal("0.125"),
    )
    binding = paid_resume_binding
    access_scope = AccessScope.for_service(
        tenant_id=binding.tenant_id, cell_id=binding.cell_id, spiffe_id="spiffe://tests/paid-resume"
    )
    key = f"nl-run:{binding.run_id}"
    budget = BudgetState(limits={key: BudgetLimit(key=key, max_usd=Decimal("0.5"))})
    ledger_path = tmp_path / "budget.json"
    run_dir = tmp_path / "runtime"
    registry_root = tmp_path / "registry"
    space = SearchSpace(bounds=[ParameterBounds(name="value", lower=0.0, upper=1.0)])
    seed = 17
    expected = [space.denormalize(vector)["value"] for vector in space.sample_sobol(2, seed=seed)]
    assert expected[0] != expected[1]

    def configured(
        cas: FileSystemCAS, ledger: FileBudgetLedger
    ) -> tuple[SearchLoopRunner, SearchLoopSpec, BudgetMiddleware, PaidMethodJobExecutor]:
        budget_owner = BudgetMiddleware(budget, ledger=ledger)
        executor = PaidMethodJobExecutor(
            store=cas,
            fresh_store_factory=lambda: FileSystemCAS(
                cas_root
            ).with_ambient_ownership_enforcement(),
            ledger=ledger,
            producer_settlement_store=budget_owner,
            run_binding=binding,
            tariff_ref=tariff_ref,
        )
        loop_id = "runtime-paid-resume"
        spec = SearchLoopSpec(
            loop_id=loop_id,
            mutation_codec=PydanticMutationCodec(_ResumedPaidMutation),
            candidate_generator=BayesianCandidateGenerator(
                space,
                unit="dimensionless",
                compare_split=BenchmarkSplit.SELECTION,
                n_initial=4,
                seed=seed,
            ),
            benchmark_evaluator=MethodJobBenchmarkEvaluator(
                method_fqn=_PricedScore.signature.fqn,
                method_version=_PricedScore.signature.version,
                candidate_input_bindings={"value": "value"},
                seed=seed,
                paid_methodjob_executor=executor,
            ),
            promotion_policy=PromotionPolicy(
                loop_id=loop_id,
                primary_metric="score",
                unit="dimensionless",
                compare_split=BenchmarkSplit.SELECTION,
            ),
        )
        runner = SearchLoopRunner(
            store=cas, registry=ChampionRegistry(root=registry_root, store=cas)
        )
        return runner, spec, budget_owner, executor

    physical_calls: list[str] = []
    run_job = compute_runner.run_job
    generate = BayesianCandidateGenerator.generate
    interruption = RuntimeError("interrupted after the selected paid MethodJob")

    def execute(*args: Any, **kwargs: Any) -> JobResult:
        measured = run_job(*args, **kwargs)
        physical_calls.append(measured.job_key.value)
        return measured

    def interrupt(self, history, current_best, runtime_context):
        if len(history) == 1:
            raise interruption
        return generate(self, history, current_best, runtime_context)

    monkeypatch.setattr(compute_runner, "run_job", execute)
    ledger = FileBudgetLedger(ledger_path)
    ledger.load_or_bootstrap(budget)
    runner, spec, owner, _ = configured(store, ledger)
    core = RunContext.start(
        store,
        registry_bundle,
        run_id=binding.run_id,
        run_dir=run_dir,
        tenant_id=binding.tenant_id,
        cell_id=binding.cell_id,
        access_scope=access_scope,
    )
    try:
        with (
            monkeypatch.context() as failure,
            owner.producer_run_binding_scope(binding),
        ):
            failure.setattr(BayesianCandidateGenerator, "generate", interrupt)
            with pytest.raises(
                RuntimeError, match="interrupted after the selected paid MethodJob"
            ) as caught:
                runner.run(spec, suite_ref=suite_ref, max_iterations=2, run_context=core)
        assert caught.value is interruption
        checkpoint_ref = read_search_run_checkpoint_ref(interruption)
        assert checkpoint_ref is not None, getattr(interruption, "__notes__", ())
        assert core.run_manifest.inputs == [suite_ref]
    finally:
        core.suspend_for_resume()

    fresh_store = FileSystemCAS(cas_root).with_ambient_ownership_enforcement()
    fresh_ledger = FileBudgetLedger(ledger_path)
    original_snapshot, original_bytes = fresh_ledger.snapshot_with_raw_bytes()
    [original_charge] = original_snapshot.compute_reservations.values()
    assert original_charge.selected_receipt_ref is not None
    assert original_snapshot.state.spent[key] == Decimal("0.125")
    assert len(physical_calls) == 1
    checkpoint = read_search_run_checkpoint(fresh_store, checkpoint_ref)
    assert checkpoint.restart_basis is not None, getattr(interruption, "__notes__", ())
    assert checkpoint.producer_budget_observation is not None
    assert checkpoint.completed[0].objective_value is not None
    assert checkpoint.producer_budget_observation["compute_receipt_refs"] == [
        original_charge.selected_receipt_ref.model_dump(mode="json")
    ]

    _, _, _, fresh_executor = configured(fresh_store, fresh_ledger)
    paid_receipt = fresh_executor.read_settled_receipt(original_charge)
    assert isinstance(paid_receipt, MethodJobComputeReceiptV2)
    checkpoint_evaluation = load_model_artifact(
        fresh_store, checkpoint.completed[0].evaluation_ref, BenchmarkEvaluation
    )
    legacy_ref = _persist_legacy_receipt(fresh_store, paid_receipt)
    legacy_evaluation = checkpoint_evaluation.model_copy(
        update={
            "metadata": {
                **checkpoint_evaluation.metadata,
                "method_job_compute_receipt_ref": legacy_ref.model_dump(mode="json"),
            }
        }
    )
    assert _selected_compute_receipt_input(
        fresh_store, legacy_evaluation, run_id=binding.run_id, suite_ref=suite_ref
    ) == input_ref_from_artifact_ref(legacy_ref, role="method_job_compute_receipt")

    mismatched_receipt = paid_receipt.model_copy(
        update={
            "run_binding": paid_receipt.run_binding.model_copy(
                update={"run_id": "different-run"}
            )
        }
    )
    mismatched_ref = _persist_legacy_receipt(fresh_store, mismatched_receipt)
    mismatched_evaluation = checkpoint_evaluation.model_copy(
        update={
            "metadata": {
                **checkpoint_evaluation.metadata,
                "method_job_compute_receipt_ref": mismatched_ref.model_dump(mode="json"),
            }
        }
    )
    with pytest.raises(ValueError, match="search_checkpoint_compute_receipt_source_mismatch"):
        _selected_compute_receipt_input(
            fresh_store, mismatched_evaluation, run_id=binding.run_id, suite_ref=suite_ref
        )

    corrupt_ref = _persist_legacy_receipt(
        fresh_store, paid_receipt, payload={"not_a_receipt": True}
    )
    corrupt_evaluation = checkpoint_evaluation.model_copy(
        update={
            "metadata": {
                **checkpoint_evaluation.metadata,
                "method_job_compute_receipt_ref": corrupt_ref.model_dump(mode="json"),
            }
        }
    )
    with pytest.raises(ValidationError):
        _selected_compute_receipt_input(
            fresh_store, corrupt_evaluation, run_id=binding.run_id, suite_ref=suite_ref
        )

    fresh_core = RunContext.resume(
        fresh_store,
        run_id=binding.run_id,
        run_dir=run_dir,
        registry_bundle=registry_bundle,
        producer=None,
        env=None,
        access_scope=access_scope,
    )
    try:
        if unknown_after_checkpoint:
            event_id = "intervening-unknown-reservation"
            digest = sha256(b"priced restart with a physically unknown operation").hexdigest()
            fresh_ledger.reserve_compute_once(event_id, digest, key, Decimal("0.125"))
            fresh_ledger.mark_compute_unknown(event_id, digest)
            unresolved = fresh_ledger.snapshot()
            assert unresolved.compute_reservations[event_id].status == "unknown"
            assert unresolved.state.reserved[key] == Decimal("0.125")
            assert unresolved.state.spent[key] == Decimal("0.125")
            fresh_runner, fresh_spec, fresh_owner, _ = configured(fresh_store, fresh_ledger)
            with (
                fresh_owner.producer_run_binding_scope(binding),
                pytest.raises(ValueError, match="search_restart_configuration_mismatch"),
            ):
                fresh_runner.resume(
                    fresh_spec,
                    suite_ref=suite_ref,
                    checkpoint_ref=checkpoint_ref,
                    run_context=fresh_core,
                    max_iterations=2,
                )
            assert fresh_core.run_manifest.inputs == [suite_ref]
            assert len(physical_calls) == 1
            assert fresh_ledger.snapshot() == unresolved
            return

        copied_ledger_path = tmp_path / "copied-budget.json"
        copied_ledger_path.write_bytes(original_bytes)
        copied_runner, copied_spec, copied_owner, _ = configured(
            fresh_store, FileBudgetLedger(copied_ledger_path)
        )
        with (
            copied_owner.producer_run_binding_scope(binding),
            pytest.raises(ValueError, match="search_restart_configuration_mismatch"),
        ):
            copied_runner.resume(
                copied_spec,
                suite_ref=suite_ref,
                checkpoint_ref=checkpoint_ref,
                run_context=fresh_core,
                max_iterations=2,
            )
        assert fresh_core.run_manifest.inputs == [suite_ref]
        assert fresh_ledger.snapshot() == original_snapshot and len(physical_calls) == 1

        fresh_runner, fresh_spec, fresh_owner, executor = configured(fresh_store, fresh_ledger)
        prior_receipt = executor.read_settled_receipt(original_charge)
        with pytest.raises(ValueError, match="search_restart_paid_live_scope_required"):
            fresh_runner.resume(
                fresh_spec,
                suite_ref=suite_ref,
                checkpoint_ref=checkpoint_ref,
                run_context=fresh_core,
                max_iterations=2,
            )
        assert fresh_core.run_manifest.inputs == [suite_ref]
        assert fresh_ledger.snapshot() == original_snapshot and len(physical_calls) == 1

        scope_closed_after_read = False
        read_receipt = PaidMethodJobExecutor.read_settled_receipt
        with monkeypatch.context() as race, ExitStack() as live_scope:
            live_scope.enter_context(fresh_owner.producer_run_binding_scope(binding))

            def close_after_read(
                current_executor: PaidMethodJobExecutor, record: BudgetLedgerComputeReservation
            ) -> MethodJobComputeReceipt:
                nonlocal scope_closed_after_read
                actual = read_receipt(current_executor, record)
                if current_executor is executor and not scope_closed_after_read:
                    fresh_owner.require_live_producer_run_binding(binding)
                    live_scope.close()
                    scope_closed_after_read = True
                return actual

            race.setattr(PaidMethodJobExecutor, "read_settled_receipt", close_after_read)
            with pytest.raises((ValueError, PaidMethodJobUnresolvedError)) as expired:
                fresh_runner.resume(
                    fresh_spec,
                    suite_ref=suite_ref,
                    checkpoint_ref=checkpoint_ref,
                    run_context=fresh_core,
                    max_iterations=2,
                )
        assert scope_closed_after_read
        assert fresh_core.run_manifest.inputs == [suite_ref]
        assert fresh_ledger.snapshot() == original_snapshot and len(physical_calls) == 1
        assert isinstance(expired.value, ValueError)
        assert str(expired.value) == "search_restart_paid_live_scope_required"

        add_input = RunContext.add_input

        def verify_claim_inside_scope(core: RunContext, claimed_ref: ArtifactRef) -> None:
            if core is fresh_core and claimed_ref == checkpoint_ref:
                acquired = fresh_owner._producer_binding_lock.acquire(blocking=False)
                if acquired:
                    fresh_owner._producer_binding_lock.release()
                assert not acquired, "the live scope must remain fenced through the Core append"
            add_input(core, claimed_ref)

        with monkeypatch.context() as observe, fresh_owner.producer_run_binding_scope(binding):
            observe.setattr(RunContext, "add_input", verify_claim_inside_scope)
            resumed = fresh_runner.resume(
                fresh_spec,
                suite_ref=suite_ref,
                checkpoint_ref=checkpoint_ref,
                run_context=fresh_core,
                max_iterations=2,
            )
        assert resumed.search_id == checkpoint.search_id
        assert fresh_core.run_manifest.inputs == [suite_ref, checkpoint_ref]
        assert [row.candidate["value"] for row in resumed.history] == expected
        assert resumed.stage_b_evaluations == resumed.iterations_completed == 2
        first, second = resumed.history
        assert first.stage_b_result["metadata"]["evaluation_artifact_ref"] == (
            checkpoint.completed[0].evaluation_ref.model_dump(mode="json")
        )
        assert (
            second.stage_b_result["metadata"]["evaluation_artifact_ref"]
            != (first.stage_b_result["metadata"]["evaluation_artifact_ref"])
        )
        assert len(physical_calls) == 2 and physical_calls[0] != physical_calls[1]
        assert executor.read_settled_receipt(original_charge) == prior_receipt
        new_snapshot = fresh_ledger.snapshot()
        assert new_snapshot.state.spent[key] == Decimal("0.250")
        assert new_snapshot.compute_reservations[original_charge.event_id] == original_charge
        assert new_snapshot.producer_settlements == {}
        assert len(new_snapshot.compute_reservations) == 2
        accounting = resumed.telemetry["producer_budget_owner"]
        assert accounting["status"] == "resolved"
        assert Decimal(accounting["compute_spent"]) == Decimal("0.250")
        assert Decimal(accounting["reserved"]) == 0
        assert accounting["compute_event_status_counts"] == {"settled": 2}
        assert resumed.telemetry["work_attempts"] == {
            "generation": {"started": 3, "completed": 2, "failed": 1, "cancelled": 0},
            "evaluation": {"started": 2, "completed": 2, "failed": 0, "cancelled": 0},
        }
        repeated_runner, repeated_spec, repeated_owner, _ = configured(fresh_store, fresh_ledger)
        with (
            repeated_owner.producer_run_binding_scope(binding),
            pytest.raises(ValueError, match="search_restart_checkpoint_already_consumed"),
        ):
            repeated_runner.resume(
                repeated_spec,
                suite_ref=suite_ref,
                checkpoint_ref=checkpoint_ref,
                run_context=fresh_core,
                max_iterations=2,
            )
        assert len(physical_calls) == 2 and fresh_ledger.snapshot() == new_snapshot
    finally:
        fresh_core.suspend_for_resume()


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
    assert _selected_compute_receipt_input(
        fresh_reader, evaluation, run_id=binding.run_id, suite_ref=suite_ref
    ) == input_ref_from_artifact_ref(
        record.selected_receipt_ref, role="method_job_compute_receipt"
    )
    checkpoint_error = RuntimeError("test checkpoint follows the genuine paid evaluation")
    vars(checkpoint_error)[_SEARCH_INTERRUPTION_ATTR] = SearchInterruption(
        phase="generation",
        result=replace(
            measured,
            status=SearchStatus.FAILED,
            stopping_reason="test checkpoint follows the genuine paid evaluation",
        ),
    )
    checkpoint_ref = retain_search_run_interruption(
        fresh_reader,
        checkpoint_error,
        run_id=binding.run_id,
        loop_id=loop_id,
        suite_ref=suite_ref,
    )
    assert checkpoint_ref is not None, getattr(checkpoint_error, "__notes__", ())
    checkpoint = read_search_run_checkpoint(fresh_reader, checkpoint_ref)
    assert checkpoint.completed[0].evaluation_ref == selected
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
