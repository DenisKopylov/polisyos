"""Selected Search replica checks across actual MethodJob, CAS, and budget owners."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest

from polisyos.core.artifacts import ArtifactWriteOptions, SchemaInfo
from polisyos.core.artifacts.manifest import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import DataSnapshot
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.foundry.methods import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodRegistry,
    MethodSignature,
    ParameterSpec,
    SlotSpec,
    SlotType,
    Unit,
)
from polisyos.scientist.compute.job_spec import JobKey, JobSpec
from polisyos.scientist.methods.autotune.bayesian_generator import (
    BayesianCandidateGenerator,
    SearchSpace,
)
from polisyos.scientist.methods.autotune.execution_work import fingerprint_method_input_value
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    MetricDirection,
    MutationArtifact,
    PromotionPolicy,
    SearchLoopSpec,
    SearchMethodRunProfile,
    load_json_artifact,
    load_model_artifact,
    persist_benchmark_suite,
)
from polisyos.scientist.methods.autotune.paid_methodjob import PaidMethodJobExecutor
from polisyos.scientist.methods.autotune.registry import ChampionRegistry
from polisyos.scientist.methods.autotune.runtime import (
    MethodJobBenchmarkEvaluator,
    PydanticMutationCodec,
    SearchLoopRunner,
    _persist_search_benchmark_evaluation,
)
from polisyos.scientist.methods.autotune.search_replica import (
    ResolvedSearchReplica,
    SearchReplicaIntent,
    persist_search_replica_intent,
    resolve_search_replica_intent,
)
from polisyos.scientist.methods.autotune.source_profile_verification import (
    _search_source_fingerprint,
    _verify_search_source_profile_receipt,
)
from polisyos.scientist.methods.search.contracts import SearchIteration
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from polisyos.scientist.orchestration.engine.budget_ledger import (
    BudgetLedgerProducerRunBinding,
    FileBudgetLedger,
)
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

_BASE_SEED = 17
_EQUAL_DRAW_SEED = 18
_DISTINCT_DRAW_SEED = 21
_LOOP = "selected_search_replica"
_RUN = "local-selected-replica"
_FLOAT_CANON = CanonSpec(forbid_floats=False)


class _ReplicaMutation(MutationArtifact):
    loop_id: str = _LOOP
    value: float
    offset: float


class _SeededReplicaScore:
    """Controlled measurement using the actual NumPy backend's seeded draw."""

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="selected_search_replica_score",
        namespace="tests.scientist",
        version="1.0.0",
        input_slots=frozenset(
            {
                SlotSpec("value", SlotType.SCALAR, Unit("dimensionless", "1")),
                SlotSpec("observations", SlotType.VECTOR, Unit("dimensionless", "1")),
            }
        ),
        output_slots=frozenset({SlotSpec("score", SlotType.SCALAR, Unit("dimensionless", "1"))}),
        parameters=(ParameterSpec(name="offset", default=0.0),),
        fidelity=FidelityLevel.LOW,
        complexity=ComplexityClass.O_1,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )
    metadata: ClassVar[MethodMetadata] = MethodMetadata(description="Selected repeat score")
    observations: ClassVar[list[tuple[int, int, float]]] = []

    @staticmethod
    def pure_step(state: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        draw = int(params["__rng__"].integers(0, 2))
        _SeededReplicaScore.observations.append((params["__seed__"], draw, state["value"]))
        return {
            "score": state["value"] + params["offset"] + state["observations"][draw],
            "metric_units": {"score": "dimensionless"},
        }


@dataclass(frozen=True)
class _Observed:
    store: FileSystemCAS
    source_ref: ArtifactRef
    source: BenchmarkEvaluation
    profile: SearchMethodRunProfile
    history: tuple[SearchIteration, ...] = ()

    def intent(self, seed: int) -> SearchReplicaIntent:
        return SearchReplicaIntent(
            prior_evaluation_ref=self.source_ref,
            candidate_ref=self.source.candidate_ref,
            base_profile=self.profile,
            method_seed=seed,
        )


def _replica_generator() -> BayesianCandidateGenerator:
    return BayesianCandidateGenerator(
        SearchSpace(
            bounds=[
                {"name": "value", "lower": 0.0, "upper": 1.0},
                {"name": "offset", "lower": -0.5, "upper": 0.5},
            ]
        ),
        n_initial=4,
        seed=116,
        unit="dimensionless",
        compare_split=BenchmarkSplit.SELECTION,
    )


def _replica_spec(
    generator: BayesianCandidateGenerator,
    executor: PaidMethodJobExecutor | None = None,
) -> SearchLoopSpec:
    return SearchLoopSpec(
        loop_id=_LOOP,
        mutation_codec=PydanticMutationCodec(_ReplicaMutation),
        candidate_generator=generator,
        benchmark_evaluator=MethodJobBenchmarkEvaluator(
            method_fqn=_SeededReplicaScore.signature.fqn,
            candidate_input_bindings={"value": "value"},
            data_snapshot_bindings={"observations": "observations"},
            search_parameter_bindings={"offset": "offset"},
            split=BenchmarkSplit.SELECTION,
            seed=_BASE_SEED,
            paid_methodjob_executor=executor,
        ),
        promotion_policy=PromotionPolicy(
            loop_id=_LOOP,
            primary_metric="score",
            compare_split=BenchmarkSplit.SELECTION,
            direction=MetricDirection.MAXIMIZE,
            unit="dimensionless",
        ),
    )


@pytest.fixture
def observed(tmp_path: Path) -> _Observed:
    _SeededReplicaScore.observations.clear()
    MethodRegistry.get_instance().register(_SeededReplicaScore, override=True)
    store = FileSystemCAS(tmp_path / "cas")
    data_ref = store.put_json(
        {"observations": [0.125, 0.375]},
        ArtifactWriteOptions(
            kind="scientist.method_dataset",
            media_type="application/json",
            schema=SchemaInfo(name="tests.SearchReplicaData", version="1.0"),
        ),
        canon_spec=_FLOAT_CANON,
        return_selected_profile=True,
    )
    snapshot_ref = store.put_json(
        DataSnapshot(data_ref=data_ref),
        ArtifactWriteOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[input_ref_from_artifact_ref(data_ref, role="data_ref")],
        ),
        canon_spec=_FLOAT_CANON,
        return_selected_profile=True,
    )
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(
            suite_id="selected_replica_suite",
            suite_version="2.0",
            kind="method_job",
            data_snapshot_ref=snapshot_ref,
        ),
    )
    generator = _replica_generator()
    spec = _replica_spec(generator)
    run = SearchLoopRunner(
        store=store, registry=ChampionRegistry(root=tmp_path / "registry", store=store)
    ).run(
        spec,
        suite_ref=suite_ref,
        context={"run_id": _RUN, "policy_context": {"case": "same_basis_replica"}},
        max_iterations=2,
    )
    assert len(run.history) == 2
    assert len(_SeededReplicaScore.observations) == 2
    assert {seed for seed, _, _ in _SeededReplicaScore.observations} == {_BASE_SEED}
    assert run.history[0].candidate["value"] != run.history[1].candidate["value"]
    assert run.history[0].stage_b_result is not None
    source_ref = ArtifactRef.model_validate(
        run.history[0].stage_b_result["metadata"]["evaluation_artifact_ref"]
    )
    source = load_model_artifact(FileSystemCAS(store.root), source_ref, BenchmarkEvaluation)
    assert source.status == "measured_candidate", source.notes
    profile = generator._search_method_run_profile
    assert profile is not None and profile.schema_version == "2"
    assert profile.data_snapshot_ref == snapshot_ref and profile.data_ref == data_ref
    assert profile.data_sample_count == 2
    assert profile.suite_ref == suite_ref and profile.method_seed == _BASE_SEED

    [first, second] = generator._history_to_evaluations(run.history)
    assert first.score_status.value == second.score_status.value == "available"
    assert first.params["value"] != second.params["value"]
    return _Observed(
        store=store,
        source_ref=source_ref,
        source=source,
        profile=profile,
        history=tuple(run.history),
    )


def _write_with_inputs(
    store: FileSystemCAS, source: ArtifactRef, inputs: list[Any], value: Any
) -> ArtifactRef:
    manifest = store.get_manifest(source)
    return store.put_json(
        value,
        ArtifactWriteOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=inputs,
        ),
        canon_spec=_FLOAT_CANON,
        return_selected_profile=True,
    )


def test_replica_intent_preserves_exact_profile_and_refuses_unbound_sources(
    observed: _Observed,
) -> None:
    source = observed.source
    store = observed.store
    original_basis = observed.profile.model_dump_json()
    intent = observed.intent(_EQUAL_DRAW_SEED)
    intent_ref = persist_search_replica_intent(store, intent)
    resolved = resolve_search_replica_intent(
        FileSystemCAS(store.root), intent_ref, base_profile=observed.profile
    )

    original_job = JobSpec.model_validate(source.metadata["method_request_basis"]["job_spec"])
    assert resolved.job_spec.seed == _EQUAL_DRAW_SEED
    assert resolved.job_spec.model_copy(update={"seed": _BASE_SEED}) == original_job
    assert JobKey.from_spec(original_job).value == source.method_job_key
    assert JobKey.from_spec(resolved.job_spec).value != source.method_job_key
    assert resolved.method_run_profile.model_copy(update={"method_seed": _BASE_SEED}) == (
        observed.profile
    )
    assert observed.profile.model_dump_json() == original_basis
    assert persist_search_replica_intent(store, intent) == intent_ref

    with pytest.raises(ValueError, match="search_replica_seed_must_differ"):
        observed.intent(_BASE_SEED)
    with pytest.raises(ValueError, match="search_replica_unit_not_established"):
        SearchReplicaIntent(
            prior_evaluation_ref=observed.source_ref,
            candidate_ref=source.candidate_ref,
            base_profile=observed.profile.model_copy(update={"unit": None}),
            method_seed=_EQUAL_DRAW_SEED,
        )
    with pytest.raises(ValueError, match="search_replica_base_profile_mismatch"):
        resolve_search_replica_intent(store, intent_ref, base_profile=resolved.method_run_profile)

    altered_intent = _write_with_inputs(
        store,
        intent_ref,
        [edge for edge in store.get_manifest(intent_ref).inputs if edge.role != "data"],
        intent,
    )
    assert altered_intent.artifact_id == intent_ref.artifact_id
    assert altered_intent.manifest_profile_sha256 != intent_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="search_replica_intent_lineage_mismatch"):
        resolve_search_replica_intent(store, altered_intent, base_profile=observed.profile)

    for unsupported_split in (None, BenchmarkSplit.HIDDEN_HOLDOUT):
        unsupported_source = _persist_search_benchmark_evaluation(
            store,
            source.model_copy(update={"runtime_split_type": unsupported_split}),
            suite_ref=observed.profile.suite_ref,
        )
        with pytest.raises(ValueError, match="search_replica_prior_split_mismatch"):
            persist_search_replica_intent(
                store, intent.model_copy(update={"prior_evaluation_ref": unsupported_source})
            )
    assert len(_SeededReplicaScore.observations) == 2


@pytest.mark.parametrize("changed_dispatch_field", ["seed", "slot_value", "input_schema"])
def test_replica_intent_refuses_contradictory_selected_dispatch_evidence(
    observed: _Observed, changed_dispatch_field: str
) -> None:
    store = observed.store
    source = observed.source
    evidence_ref = source.method_evidence_ref
    assert evidence_ref is not None
    evidence = load_json_artifact(store, evidence_ref)
    dispatch = evidence["method_dispatch_binding"]
    if changed_dispatch_field == "seed":
        dispatch["method_seed"] = _EQUAL_DRAW_SEED
    elif changed_dispatch_field == "slot_value":
        wrong = fingerprint_method_input_value([0.125, 0.625]).model_dump(mode="json")
        assert wrong != dispatch["input_state_fingerprints"]["observations"]
        dispatch["input_state_fingerprints"]["observations"] = wrong
    else:
        dispatch["input_schemas"]["data"]["version"] = "9.0"
    contradictory_evidence = _write_with_inputs(
        store, evidence_ref, store.get_manifest(evidence_ref).inputs, evidence
    )
    receipt = dict(source.metadata["search_source_profile_receipt"])
    receipt.pop("receipt_sha256")
    receipt["method_evidence_ref"] = contradictory_evidence.model_dump(mode="json")
    receipt["receipt_sha256"] = _search_source_fingerprint(receipt)
    contradictory_source = _persist_search_benchmark_evaluation(
        store,
        source.model_copy(
            update={
                "method_evidence_ref": contradictory_evidence,
                "metadata": {**source.metadata, "search_source_profile_receipt": receipt},
            }
        ),
        suite_ref=observed.profile.suite_ref,
    )
    intent = observed.intent(_EQUAL_DRAW_SEED).model_copy(
        update={"prior_evaluation_ref": contradictory_source}
    )

    with pytest.raises(ValueError, match="search_replica_prior_source_not_established"):
        persist_search_replica_intent(store, intent)
    assert len(_SeededReplicaScore.observations) == 2


def _paid_inputs(
    observed: _Observed,
    resolved: ResolvedSearchReplica,
    intent_ref: ArtifactRef,
) -> dict[str, Any]:
    assert resolved.intent.base_profile.data_ref is not None
    candidate = load_json_artifact(observed.store, resolved.intent.candidate_ref)
    data = load_json_artifact(observed.store, resolved.intent.base_profile.data_ref)
    method_state = {"value": candidate["value"], "observations": data["observations"]}
    return {
        "spec": resolved.job_spec,
        "method_state": method_state,
        "request_basis": {
            **observed.source.metadata["method_request_basis"],
            "job_spec": resolved.job_spec.model_dump(mode="json", exclude_none=True),
            "search_method_run_profile": resolved.method_run_profile.model_dump(
                mode="json", exclude_none=True
            ),
            "search_replica_intent_ref": intent_ref.model_dump(mode="json"),
        },
        "subject_refs": {
            role: SelectedArtifactRef.model_validate(ref.model_dump(mode="python"))
            for role, ref in resolved.job_spec.input_refs.items()
        },
        "cas_root": observed.store.root,
    }


def test_selected_replicas_use_real_rng_and_paid_replays_do_not_redispatch(
    observed: _Observed, tmp_path: Path
) -> None:
    from polisyos.scientist.methods.autotune.paid_methodjob import (
        PaidMethodJobUnresolvedError,
        persist_local_methodjob_tariff,
    )

    store = observed.store
    binding = BudgetLedgerProducerRunBinding(
        run_id=_RUN,
        tenant_id="replica-tenant",
        cell_id="replica-cell",
        profile_id="replica-profile",
        control_job_id="replica-job",
    )
    budget_key = f"nl-run:{binding.run_id}"
    budget_state = BudgetState(
        limits={budget_key: BudgetLimit(key=budget_key, max_usd=Decimal("0.25"))}
    )
    ledger_path = tmp_path / "replica-budget.json"
    ledger = FileBudgetLedger(ledger_path)
    ledger.load_or_bootstrap(budget_state)
    owner = BudgetMiddleware(budget_state, ledger=ledger)
    tariff_ref = persist_local_methodjob_tariff(
        store,
        tariff_id="tests-replica-local-attempt-v1",
        method_fqn=_SeededReplicaScore.signature.fqn,
        fixed_charge_usd=Decimal("0.125"),
    )
    executor = PaidMethodJobExecutor(
        store=store,
        fresh_store_factory=lambda: FileSystemCAS(store.root),
        ledger=ledger,
        producer_settlement_store=owner,
        run_binding=binding,
        tariff_ref=tariff_ref,
    )

    intents = []
    intent_refs = []
    for seed in (_EQUAL_DRAW_SEED, _DISTINCT_DRAW_SEED):
        intent_ref = persist_search_replica_intent(store, observed.intent(seed))
        resolved = resolve_search_replica_intent(
            FileSystemCAS(store.root), intent_ref, base_profile=observed.profile
        )
        intents.append(_paid_inputs(observed, resolved, intent_ref))
        intent_refs.append(intent_ref)

    def same_store(requested_root: Path) -> FileSystemCAS:
        assert requested_root == store.root
        return store

    context = {"run_id": _RUN, "policy_context": {"case": "same_basis_replica"}}
    suite_ref = observed.profile.suite_ref
    runner = SearchLoopRunner(
        store=store, registry=ChampionRegistry(root=tmp_path / "registry", store=store)
    )
    spec = _replica_spec(_replica_generator(), executor)
    # The ordinary paid evaluator cannot spend on a raw alternate seed.
    with pytest.raises(ValueError, match="methodjob_compute_seed_override_requires_replica"):
        runner.run(spec, suite_ref=suite_ref, context={**context, "method_job_seed": 18})
    with pytest.raises(PaidMethodJobUnresolvedError, match="live_run_capability_unavailable"):
        runner.evaluate_replica(
            spec, suite_ref=suite_ref, intent_ref=intent_refs[0], context=context, mode="measure"
        )
    with pytest.raises(PaidMethodJobUnresolvedError, match="compute_settlement_missing"):
        runner.evaluate_replica(
            spec, suite_ref=suite_ref, intent_ref=intent_refs[0], context=context
        )
    with pytest.raises(ValueError, match="search_replica_base_profile_mismatch"):
        runner.evaluate_replica(
            spec,
            suite_ref=suite_ref,
            intent_ref=intent_refs[0],
            context={**context, "policy_context": {"case": "foreign"}},
            mode="measure",
        )
    assert ledger.snapshot().compute_reservations == {}
    assert len(_SeededReplicaScore.observations) == 2

    with owner.producer_run_binding_scope(binding):
        measured = [
            runner.evaluate_replica(
                spec, suite_ref=suite_ref, intent_ref=ref, context=context, mode="measure"
            )
            for ref in intent_refs
        ]
    first, second = [executor.read_settled(**request) for request in intents]
    reservations = list(ledger.snapshot().compute_reservations.values())
    assert len(reservations) == 2
    assert all(
        row.status == "settled" and row.actual_amount == Decimal("0.125") for row in reservations
    )
    assert first.receipt_ref != second.receipt_ref
    assert first.job_result.job_key != second.job_result.job_key
    first_result_ref = first.job_result.method_result_ref
    second_result_ref = second.job_result.method_result_ref
    original_result_ref = observed.source.method_result_ref
    assert (
        first_result_ref is not None
        and second_result_ref is not None
        and original_result_ref is not None
    )
    assert first_result_ref.model_dump(mode="json") == original_result_ref.model_dump(mode="json")
    assert second_result_ref.artifact_id != original_result_ref.artifact_id
    first_evidence_ref = first.job_result.method_evidence_ref
    original_evidence_ref = observed.source.method_evidence_ref
    assert first_evidence_ref is not None and original_evidence_ref is not None
    assert first_evidence_ref.artifact_id != original_evidence_ref.artifact_id

    reopened_store = FileSystemCAS(store.root)
    assert load_json_artifact(reopened_store, first.job_result.method_result_ref)[
        "score"
    ] - load_json_artifact(reopened_store, second.job_result.method_result_ref)[
        "score"
    ] == pytest.approx(0.25)
    chosen_value = _SeededReplicaScore.observations[0][2]
    assert _SeededReplicaScore.observations[-2:] == [
        (_EQUAL_DRAW_SEED, 1, chosen_value),
        (_DISTINCT_DRAW_SEED, 0, chosen_value),
    ]

    reopened_ledger = FileBudgetLedger(ledger_path)
    reopened_owner = BudgetMiddleware(budget_state, ledger=reopened_ledger)
    fresh = PaidMethodJobExecutor(
        store=reopened_store,
        fresh_store_factory=lambda: FileSystemCAS(store.root),
        ledger=reopened_ledger,
        producer_settlement_store=reopened_owner,
        run_binding=binding,
        tariff_ref=tariff_ref,
    )
    before = reopened_ledger.snapshot()
    for request, original in zip(intents, (first, second), strict=True):
        reopened = fresh.read_settled(**request)
        assert reopened.receipt_ref == original.receipt_ref
        assert reopened.job_result.method_result_ref == original.job_result.method_result_ref
        assert reopened.job_result.method_evidence_ref == original.job_result.method_evidence_ref
        assert reopened.replayed and reopened.newly_charged_usd == Decimal("0")

    replica_refs = []
    fresh_runner = SearchLoopRunner(
        store=reopened_store,
        registry=ChampionRegistry(root=tmp_path / "registry", store=reopened_store),
    )
    fresh_generator = _replica_generator()
    fresh_spec = _replica_spec(fresh_generator, fresh)
    for intent_ref, original, produced in zip(intent_refs, (first, second), measured, strict=True):
        selected = fresh_runner.evaluate_replica(
            fresh_spec, suite_ref=suite_ref, intent_ref=intent_ref, context=context
        )
        replica_refs.append(selected)
        reader = FileSystemCAS(store.root)
        assert selected == produced
        assert (
            fresh_runner.evaluate_replica(
                fresh_spec,
                suite_ref=suite_ref,
                intent_ref=intent_ref,
                context=context,
                mode="measure",
            )
            == selected
        )
        evaluation = load_model_artifact(reader, selected, BenchmarkEvaluation)
        assert evaluation.status == "measured_candidate" and not evaluation.promotable
        assert evaluation.candidate_ref == observed.source.candidate_ref
        assert evaluation.method_job_key == original.job_result.job_key.value
        assert evaluation.method_result_ref.model_dump(mode="json") == (
            original.job_result.method_result_ref.model_dump(mode="json")
        )
        assert evaluation.method_evidence_ref.model_dump(mode="json") == (
            original.job_result.method_evidence_ref.model_dump(mode="json")
        )
        assert evaluation.selection_metrics == {
            "score": load_json_artifact(reader, original.job_result.method_result_ref)["score"]
        }
        assert not evaluation.holdout_metrics
        assert evaluation.search_source_profile is not None
        assert not evaluation.search_source_profile.warm_start_eligible
        assert "search_gp_fit_basis_ref" not in evaluation.metadata
        selected_edges = reader.get_manifest(selected).inputs
        assert (
            input_ref_from_artifact_ref(intent_ref, role="search_replica_intent") in selected_edges
        )
        assert (
            input_ref_from_artifact_ref(original.receipt_ref, role="method_job_compute_receipt")
            in selected_edges
        )
        assert _verify_search_source_profile_receipt(store=reader, evaluation_ref=selected) is None
        verified = _verify_search_source_profile_receipt(
            store=reader,
            evaluation_ref=selected,
            expected_method_run_profile=observed.profile,
            paid_replica_executor=fresh,
        )
        assert verified is not None and verified[2] == observed.source.candidate_ref
    assert replica_refs[0] != replica_refs[1]

    # A repeat record cannot become a historical warm source or enter current
    # training under a metadata-only claim, a different owner, or changed lineage.
    reader = FileSystemCAS(store.root)
    first_replica = load_model_artifact(reader, replica_refs[0], BenchmarkEvaluation)
    stripped = _write_with_inputs(
        reader,
        replica_refs[0],
        [
            edge
            for edge in reader.get_manifest(replica_refs[0]).inputs
            if edge.role != "search_replica_intent"
        ],
        first_replica,
    )
    assert (
        _verify_search_source_profile_receipt(
            store=reader,
            evaluation_ref=stripped,
            expected_method_run_profile=observed.profile,
            paid_replica_executor=fresh,
        )
        is None
    )
    assert (
        _verify_search_source_profile_receipt(
            store=reader,
            evaluation_ref=replica_refs[0],
            expected_method_run_profile=observed.profile,
            paid_replica_executor=fresh,
            require_warm_start_eligible=True,
        )
        is None
    )

    generator = fresh_generator
    fresh_runner.run(
        fresh_spec,
        suite_ref=suite_ref,
        context=context,
        max_iterations=1,
        replica_evaluation_refs=(*replica_refs, replica_refs[0], stripped),
    )
    evaluations = generator._history_to_evaluations(list(observed.history))
    assert len(evaluations) == 6
    assert evaluations[-1].scalar_score is None
    assert not evaluations[-1].metadata.get("search_source_profile_receipt")
    corpus = generator._optimizer._effective_training_corpus(evaluations)
    assert len(corpus) == 4
    assert corpus[0].scalar_score == corpus[2].scalar_score
    assert corpus[0].params_normalized == corpus[2].params_normalized == corpus[3].params_normalized
    assert corpus[2].provenance_ref == str(first_evidence_ref.artifact_id)
    assert corpus[2].timestamp == reader.get_manifest(first_evidence_ref).created_at
    assert corpus[0].provenance_ref != corpus[2].provenance_ref
    assert {item.metadata["search_source_evaluation_ref"]["artifact_id"] for item in corpus} >= {
        str(ref.artifact_id) for ref in replica_refs
    }
    x, y = generator._optimizer._prepare_training_data(corpus)
    assert tuple(x.shape) == (4, 2) and tuple(y.shape) == (4, 1)

    generator._configure_source_store(reader, replica_evaluation_refs=replica_refs)
    without_owner = generator._history_to_evaluations(list(observed.history))
    assert all(item.scalar_score is None for item in without_owner[2:])
    assert len(generator._optimizer._effective_training_corpus(without_owner)) == 2

    changed_metadata = {
        **intents[0],
        "request_basis": {**intents[0]["request_basis"], "evaluation_id": "another-label"},
    }
    with pytest.raises(PaidMethodJobUnresolvedError, match="event_identity_conflict"):
        fresh.run_once(**changed_metadata, store_factory=same_store)
    assert len(_SeededReplicaScore.observations) == 4
    after = reopened_ledger.snapshot()
    assert after.compute_reservations == before.compute_reservations
    assert after.state.spent[budget_key] == Decimal("0.25")
    assert after.state.reserved.get(budget_key, Decimal("0")) == Decimal("0")
