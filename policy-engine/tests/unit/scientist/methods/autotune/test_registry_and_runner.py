from __future__ import annotations

import json
import select
import subprocess
import sys
import textwrap
import threading

import pytest
from pydantic import ConfigDict, Field

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactManifest,
    ArtifactStore,
    ArtifactWriteOptions,
    PutOptions,
    RawManifestBytesReader,
    VerificationReport,
    WarningRecord,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec, CanonViolation
from polisyos.scientist.agent.failure_card import (
    FailureCard,
    FailureSeverity,
    FailureSource,
    RemediationTarget,
)
from polisyos.scientist.methods.autotune import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    ChampionRegistry,
    MetricDirection,
    MutationArtifact,
    PromotionPolicy,
    SearchLoopRunner,
    SearchLoopSpec,
    persist_benchmark_evaluation,
    persist_benchmark_suite,
    persist_mutation_artifact,
)
from polisyos.scientist.methods.autotune.models import (
    SearchSentinelRole,
    default_store,
    load_json_artifact,
    load_model_artifact,
)
from polisyos.scientist.methods.autotune.reflexion import (
    RecoverableRoutingDecision,
    ReflexionReplayRecorder,
    ReflexionRoutingConfig,
    ReflexionRoutingEvaluator,
    ReflexionRoutingRule,
    ReflexionRoutingRuntimeLoader,
    default_reflexion_policy,
)
from polisyos.scientist.methods.autotune.runtime import (
    ChampionBackedRuntimeLoader,
    PydanticMutationCodec,
    SequenceCandidateGenerator,
)


class DummyMutationConfig(MutationArtifact):
    model_config = ConfigDict(extra="forbid")

    loop_id: str = "dummy_loop"
    value: int = Field(default=0)


class PredictableDummyEvaluator:
    def __init__(
        self,
        *,
        suite_id: str = "dummy_suite",
        suite_version: str = "1.0",
        metric_unit: str | None = None,
    ) -> None:
        self._suite_id = suite_id
        self._suite_version = suite_version
        self._metric_unit = metric_unit

    def evaluate(self, candidate_ref, suite_ref, context):
        del suite_ref
        store = context["store"]
        candidate = load_model_artifact(store, candidate_ref, DummyMutationConfig)
        score = float(candidate.value)
        return BenchmarkEvaluation(
            loop_id="dummy_loop",
            suite_id=self._suite_id,
            suite_version=self._suite_version,
            candidate_ref=candidate_ref,
            selection_metrics={"score": score},
            holdout_metrics={"score": score},
            sample_counts={
                BenchmarkSplit.SELECTION.value: 3,
                BenchmarkSplit.HOLDOUT.value: 3,
            },
            guardrails={"score_present": True},
            promotable=True,
            runtime_split_type=BenchmarkSplit.HOLDOUT,
            metadata={"metric_unit": self._metric_unit} if self._metric_unit is not None else {},
        )


def test_noncalibration_registry_promotion_reaches_fresh_runtime_loader(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "other_loop_cas")
    registry_root = tmp_path / "other_loop_registry"
    registry = ChampionRegistry(root=registry_root, store=store)
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0")
    )
    candidate_ref = _persist_candidate(store, value=7, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store, candidate_ref=candidate_ref, suite_ref=suite_ref, score=7.0
    )
    decision = registry.consider_promotion(
        "dummy_loop", candidate_ref, evaluation_ref, _promotion_policy(), suite_ref=suite_ref
    )
    assert decision.promoted is True
    fresh_store = FileSystemCAS(tmp_path / "other_loop_cas")
    fresh_registry = ChampionRegistry(root=registry_root, store=fresh_store)
    loader = ChampionBackedRuntimeLoader(
        loop_id="dummy_loop",
        model_cls=DummyMutationConfig,
        baseline_factory=lambda _context: DummyMutationConfig(value=1),
        store=fresh_store,
        registry=fresh_registry,
    )
    assert loader.load().value == 7
    assert fresh_registry.get("dummy_loop").candidate_ref == candidate_ref


def _promotion_policy(
    *,
    loop_id: str = "dummy_loop",
    compare_split: BenchmarkSplit = BenchmarkSplit.HOLDOUT,
) -> PromotionPolicy:
    return PromotionPolicy(
        loop_id=loop_id,
        primary_metric="score",
        direction=MetricDirection.MAXIMIZE,
        compare_split=compare_split,
        min_sample_count=1,
        required_guardrails=["score_present"],
    )


def _persist_candidate(
    store: FileSystemCAS,
    *,
    value: int,
    suite_ref,
) -> ArtifactRef:
    return persist_mutation_artifact(
        store,
        DummyMutationConfig(value=value),
        inputs=[input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")],
    )


def _persist_evaluation(
    store: FileSystemCAS,
    *,
    candidate_ref,
    suite_ref,
    score: float,
    loop_id: str = "dummy_loop",
    suite_id: str = "dummy_suite",
    suite_version: str = "1.0",
    selection_metrics: dict[str, float] | None = None,
    holdout_metrics: dict[str, float] | None = None,
    sample_counts: dict[str, int] | None = None,
    runtime_split_type: BenchmarkSplit | None = BenchmarkSplit.HOLDOUT,
    metric_unit: str | None = None,
):
    evaluation = BenchmarkEvaluation(
        loop_id=loop_id,
        suite_id=suite_id,
        suite_version=suite_version,
        candidate_ref=candidate_ref,
        selection_metrics=selection_metrics if selection_metrics is not None else {"score": score},
        holdout_metrics=holdout_metrics if holdout_metrics is not None else {"score": score},
        sample_counts=(
            sample_counts
            if sample_counts is not None
            else {
                BenchmarkSplit.SELECTION.value: 1,
                BenchmarkSplit.HOLDOUT.value: 1,
            }
        ),
        guardrails={"score_present": True},
        promotable=True,
        runtime_split_type=runtime_split_type,
        metadata={"metric_unit": metric_unit} if metric_unit is not None else {},
    )
    return persist_benchmark_evaluation(
        store,
        evaluation,
        inputs=[input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")],
    )


def _selected_manifest_view(
    store: FileSystemCAS, ref: ArtifactRef, *, warning_code: str
) -> ArtifactRef:
    manifest = store.get_manifest(ref)
    selected = store.put_bytes(
        store.get_bytes(ref),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            env=manifest.env,
            inputs=manifest.inputs,
            canon=manifest.canon,
            governance=manifest.governance,
            tenant_context=manifest.tenant_context,
            same_input_closure=manifest.same_input_closure,
            authority=manifest.authority,
            warnings=[
                *manifest.warnings,
                WarningRecord(code=warning_code, msg="test-only alternate profile view"),
            ],
        ),
        return_selected_profile=True,
    )
    assert selected.artifact_id == ref.artifact_id
    assert selected.manifest_profile_sha256 is not None
    assert selected.manifest_profile_sha256 != ref.manifest_profile_sha256
    assert store.get_bytes(selected) == store.get_bytes(ref)
    selected_manifest = store.get_manifest(selected)
    for field in (
        "kind",
        "media_type",
        "artifact_schema",
        "producer",
        "env",
        "inputs",
        "canon",
        "governance",
        "tenant_context",
        "same_input_closure",
        "authority",
    ):
        assert getattr(selected_manifest, field) == getattr(manifest, field)
    assert selected_manifest.warnings[:-1] == manifest.warnings
    return selected


def test_default_store_uses_storage_factory(tmp_path, monkeypatch) -> None:
    seen: dict[str, object] = {}
    expected_store = FileSystemCAS(tmp_path / ".polisyos")

    def _fake_build_artifact_store(config):
        seen["config"] = config
        return expected_store

    monkeypatch.setattr(
        "polisyos.scientist.methods.autotune.models.build_artifact_store",
        _fake_build_artifact_store,
    )

    store = default_store(tmp_path / ".polisyos")

    assert store is expected_store
    assert seen["config"].backend == "filesystem"
    assert seen["config"].root == str(tmp_path / ".polisyos")


class _ArtifactStoreProtocolFacade:
    """Test facade implementing the complete synchronous ArtifactStore contract."""

    def __init__(self, store: FileSystemCAS) -> None:
        self._store = store

    def has(self, artifact_id: ArtifactID | ArtifactRef) -> bool:
        return self._store.has(artifact_id)

    def get_bytes(self, artifact_id: ArtifactID | ArtifactRef) -> bytes:
        return self._store.get_bytes(artifact_id)

    def get_manifest(self, artifact_id: ArtifactID | ArtifactRef) -> ArtifactManifest:
        return self._store.get_manifest(artifact_id)

    def put_bytes(
        self,
        data: bytes,
        opts: ArtifactWriteOptions,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        return self._store.put_bytes(
            data,
            opts,
            return_selected_profile=return_selected_profile,
        )

    def put_json(
        self,
        obj: object,
        opts: ArtifactWriteOptions,
        canon_spec: CanonSpec | None = None,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        return self._store.put_json(
            obj,
            opts,
            canon_spec=canon_spec,
            return_selected_profile=return_selected_profile,
        )

    def verify(self, artifact_id: ArtifactID | ArtifactRef) -> VerificationReport:
        return self._store.verify(artifact_id)

    def iter_artifact_ids(self) -> list[ArtifactID]:
        return self._store.iter_artifact_ids()


class _RawManifestArtifactStoreProtocolFacade(_ArtifactStoreProtocolFacade):
    """ArtifactStore facade with the optional selected raw-manifest reader."""

    def get_raw_manifest_bytes(
        self,
        artifact_id: ArtifactID | ArtifactRef | str,
        *,
        manifest_profile_sha256: str | None = None,
    ) -> bytes:
        return self._store.get_raw_manifest_bytes(
            artifact_id,
            manifest_profile_sha256=manifest_profile_sha256,
        )


def test_autotune_persistence_helpers_accept_raw_manifest_protocol_store(tmp_path) -> None:
    backing_store = FileSystemCAS(tmp_path / ".polisyos")
    proxy = _RawManifestArtifactStoreProtocolFacade(backing_store)
    assert isinstance(proxy, ArtifactStore)
    assert isinstance(proxy, RawManifestBytesReader)

    ref = persist_mutation_artifact(
        proxy,
        DummyMutationConfig(value=5),
        return_selected_profile=True,
    )
    assert ref.manifest_profile_sha256 is not None
    loaded = load_model_artifact(proxy, ref, DummyMutationConfig)

    assert loaded.value == 5


def test_autotune_model_load_refuses_protocol_store_without_raw_manifest_reader(tmp_path) -> None:
    backing_store = FileSystemCAS(tmp_path / ".polisyos")
    proxy = _ArtifactStoreProtocolFacade(backing_store)
    assert isinstance(proxy, ArtifactStore)
    assert not isinstance(proxy, RawManifestBytesReader)

    ref = persist_mutation_artifact(
        proxy,
        DummyMutationConfig(value=5),
        return_selected_profile=True,
    )
    assert ref.manifest_profile_sha256 is not None
    assert proxy.has(ref)
    with pytest.raises(CanonicalProfileRefusalError) as exc_info:
        load_model_artifact(proxy, ref, DummyMutationConfig)

    assert exc_info.value.code == "canon_profile_raw_manifest_unavailable"


def test_search_loop_runner_promotes_and_runtime_loader_reads_champion(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    loader = ChampionBackedRuntimeLoader(
        loop_id="dummy_loop",
        model_cls=DummyMutationConfig,
        baseline_factory=lambda context: DummyMutationConfig(value=1),
        store=store,
        registry=registry,
    )
    spec = SearchLoopSpec(
        loop_id="dummy_loop",
        mutation_codec=PydanticMutationCodec(DummyMutationConfig),
        candidate_generator=SequenceCandidateGenerator(
            [
                DummyMutationConfig(value=2),
                DummyMutationConfig(value=7),
            ]
        ),
        benchmark_evaluator=PredictableDummyEvaluator(metric_unit="dimensionless"),
        promotion_policy=PromotionPolicy(
            loop_id="dummy_loop",
            primary_metric="score",
            unit="dimensionless",
            direction=MetricDirection.MAXIMIZE,
            compare_split=BenchmarkSplit.HOLDOUT,
            min_sample_count=1,
            required_guardrails=["score_present"],
        ),
        runtime_loader=loader,
    )

    result = SearchLoopRunner(store=store, registry=registry).run(
        spec,
        suite_ref=suite_ref,
        max_iterations=2,
    )

    assert result.best_candidate is not None
    assert result.best_candidate["value"] == 7
    champion = registry.get("dummy_loop")
    assert champion is not None
    loaded = loader.load()
    assert loaded.value == 7


def test_champion_registry_is_idempotent_for_same_candidate_and_evaluation(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    candidate_ref = _persist_candidate(store, value=3, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_ref,
        suite_ref=suite_ref,
        score=3.0,
    )
    policy = _promotion_policy()

    first = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        policy,
        suite_ref=suite_ref,
    )
    second = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        policy,
        suite_ref=suite_ref,
    )

    assert first.promoted is True
    assert second.promoted is False
    assert second.reason == "already_champion"


def test_champion_registry_rejects_omitted_suite_binding(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="foreign_suite", suite_version="1.0"),
    )
    candidate_ref = _persist_candidate(store, value=7, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_ref,
        suite_ref=suite_ref,
        score=7.0,
        suite_id="foreign_suite",
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        _promotion_policy(),
    )

    assert decision.promoted is False
    assert decision.reason == "suite_ref_required"
    assert registry.get("dummy_loop") is None


def test_champion_registry_rejects_evaluation_for_different_candidate(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    candidate_a = _persist_candidate(store, value=3, suite_ref=suite_ref)
    candidate_b = _persist_candidate(store, value=7, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_a,
        suite_ref=suite_ref,
        score=7.0,
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        candidate_b,
        evaluation_ref,
        _promotion_policy(),
        suite_ref=suite_ref,
    )

    assert decision.promoted is False
    assert decision.reason == "evaluation_candidate_mismatch"
    assert registry.get("dummy_loop") is None


def test_champion_registry_rejects_evaluation_for_different_loop(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    candidate_ref = _persist_candidate(store, value=7, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_ref,
        suite_ref=suite_ref,
        score=7.0,
        loop_id="foreign_loop",
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        _promotion_policy(),
        suite_ref=suite_ref,
    )

    assert decision.promoted is False
    assert decision.reason == "evaluation_loop_mismatch"
    assert registry.get("dummy_loop") is None


def test_champion_registry_rejects_policy_for_different_loop(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    candidate_ref = _persist_candidate(store, value=7, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_ref,
        suite_ref=suite_ref,
        score=7.0,
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        _promotion_policy(loop_id="foreign_loop"),
        suite_ref=suite_ref,
    )

    assert decision.promoted is False
    assert decision.reason == "policy_loop_mismatch"
    assert registry.get("dummy_loop") is None


@pytest.mark.parametrize(
    ("suite_id", "suite_version", "expected_reason"),
    [
        ("foreign_suite", "1.0", "suite_mismatch"),
        ("dummy_suite", "2.0", "suite_version_mismatch"),
    ],
)
def test_champion_registry_rejects_incompatible_suite(
    tmp_path,
    suite_id: str,
    suite_version: str,
    expected_reason: str,
) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id=suite_id, suite_version=suite_version),
    )
    candidate_ref = _persist_candidate(store, value=7, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_ref,
        suite_ref=suite_ref,
        score=7.0,
        suite_id="dummy_suite",
        suite_version="1.0",
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        _promotion_policy(),
        suite_ref=suite_ref,
    )

    assert decision.promoted is False
    assert decision.reason == expected_reason
    assert registry.get("dummy_loop") is None


def test_champion_registry_rejects_evaluation_from_different_suite_basis(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    evaluation_suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0", metadata={"basis": "a"}),
    )
    requested_suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0", metadata={"basis": "b"}),
    )
    candidate_ref = _persist_candidate(store, value=7, suite_ref=evaluation_suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_ref,
        suite_ref=evaluation_suite_ref,
        score=7.0,
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        _promotion_policy(),
        suite_ref=requested_suite_ref,
    )

    assert decision.promoted is False
    assert decision.reason == "suite_basis_mismatch"
    assert registry.get("dummy_loop") is None


def test_champion_registry_rejects_bound_promotion_over_unknown_seed_basis(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    baseline_candidate = _persist_candidate(store, value=1, suite_ref=suite_ref)
    baseline_evaluation = _persist_evaluation(
        store,
        candidate_ref=baseline_candidate,
        suite_ref=suite_ref,
        score=1.0,
    )
    registry.seed_baseline(
        "dummy_loop",
        candidate_ref=baseline_candidate,
        evaluation_ref=baseline_evaluation,
    )
    challenger = _persist_candidate(store, value=7, suite_ref=suite_ref)
    challenger_evaluation = _persist_evaluation(
        store,
        candidate_ref=challenger,
        suite_ref=suite_ref,
        score=7.0,
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        challenger,
        challenger_evaluation,
        _promotion_policy(),
        suite_ref=suite_ref,
    )

    assert decision.promoted is False
    assert decision.reason == "champion_suite_basis_unknown"
    champion = registry.get("dummy_loop")
    assert champion is not None
    assert champion.candidate_ref.artifact_id == baseline_candidate.artifact_id


def test_champion_registry_binds_selected_candidate_and_suite_views(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_default = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0")
    )
    suite_selected = _selected_manifest_view(
        store, suite_default, warning_code="tests.autotune.selected-suite-view"
    )
    candidate = _persist_candidate(store, value=7, suite_ref=suite_selected)
    evaluation = _persist_evaluation(
        store, candidate_ref=candidate, suite_ref=suite_selected, score=7.0
    )
    matched = registry.consider_promotion(
        "dummy_loop", candidate, evaluation, _promotion_policy(), suite_ref=suite_selected
    )
    assert matched.promoted
    champion = registry.get("dummy_loop")
    assert champion is not None
    assert champion.metadata["suite_ref"] == suite_selected.model_dump(mode="json")

    other_candidate = _persist_candidate(store, value=8, suite_ref=suite_default)
    other_evaluation = _persist_evaluation(
        store, candidate_ref=other_candidate, suite_ref=suite_default, score=8.0
    )
    refused = registry.consider_promotion(
        "dummy_loop",
        other_candidate,
        other_evaluation,
        _promotion_policy(),
        suite_ref=suite_default,
    )
    assert not refused.promoted
    assert refused.reason == "champion_suite_basis_mismatch"
    assert registry.get("dummy_loop") == champion


def test_champion_registry_rejects_same_candidate_bytes_with_other_selected_profile(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0")
    )
    candidate = _persist_candidate(store, value=7, suite_ref=suite_ref)
    selected_candidate = _selected_manifest_view(
        store, candidate, warning_code="tests.autotune.selected-candidate-view"
    )
    evaluation = _persist_evaluation(store, candidate_ref=candidate, suite_ref=suite_ref, score=7.0)
    decision = registry.consider_promotion(
        "dummy_loop", selected_candidate, evaluation, _promotion_policy(), suite_ref=suite_ref
    )
    assert not decision.promoted
    assert decision.reason == "evaluation_candidate_mismatch"
    assert registry.get("dummy_loop") is None


@pytest.mark.parametrize(
    "role",
    [
        "candidate",
        "method_result",
        "method_evidence",
        "execution_work_packet",
        "search_gp_fit_basis",
    ],
)
def test_persist_evaluation_preserves_selected_profiles_and_rejects_conflicting_view(
    tmp_path, role
) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    suite = persist_benchmark_suite(
        store, BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0")
    )
    candidate = _persist_candidate(store, value=7, suite_ref=suite)
    selected_candidate = _selected_manifest_view(
        store, candidate, warning_code="tests.autotune.selected-candidate-view"
    )
    if role == "candidate":
        selected_role = selected_candidate
        conflicting_role = _selected_manifest_view(
            store, candidate, warning_code="tests.autotune.other-candidate-view"
        )
    else:
        role_source = store.put_json(
            {"role": role},
            PutOptions(kind=f"tests.autotune.{role}", media_type="application/json"),
        )
        selected_role = _selected_manifest_view(
            store, role_source, warning_code=f"tests.autotune.{role}.selected-view"
        )
        conflicting_role = _selected_manifest_view(
            store, role_source, warning_code=f"tests.autotune.{role}.other-view"
        )
    role_fields = {
        "candidate": {},
        "method_result": {"method_result_ref": selected_role},
        "method_evidence": {"method_evidence_ref": selected_role},
        "execution_work_packet": {
            "execution_work_packet_ref": selected_role,
            "execution_work_packet_status": "rejected",
        },
        "search_gp_fit_basis": {
            "metadata": {"search_gp_fit_basis_ref": selected_role.model_dump(mode="json")}
        },
    }[role]
    evaluation = BenchmarkEvaluation(
        loop_id="dummy_loop",
        suite_id="dummy_suite",
        suite_version="1.0",
        candidate_ref=selected_candidate,
        selection_metrics={"score": 7.0},
        holdout_metrics={"score": 7.0},
        sample_counts={"selection": 1, "holdout": 1},
        guardrails={"score_present": True},
        promotable=True,
        runtime_split_type=BenchmarkSplit.HOLDOUT,
        **role_fields,
    )
    conflicting_inputs = []
    if role != "candidate":
        conflicting_inputs.append(input_ref_from_artifact_ref(selected_candidate, role="candidate"))
    conflicting_inputs.append(input_ref_from_artifact_ref(conflicting_role, role=role))
    with pytest.raises(ValueError, match=f"benchmark_evaluation_input_profile_mismatch:{role}"):
        persist_benchmark_evaluation(store, evaluation, inputs=conflicting_inputs)

    profileless_edge = input_ref_from_artifact_ref(selected_role, role=role).model_copy(
        update={"manifest_profile_sha256": None}
    )
    compatible_inputs = []
    if role != "candidate":
        compatible_inputs.append(input_ref_from_artifact_ref(selected_candidate, role="candidate"))
    compatible_inputs.append(profileless_edge)
    evaluation_ref = persist_benchmark_evaluation(store, evaluation, inputs=compatible_inputs)
    manifest = store.get_manifest(evaluation_ref)
    assert [item for item in manifest.inputs if item.role == role] == [
        input_ref_from_artifact_ref(selected_role, role=role)
    ]
    assert [item for item in manifest.inputs if item.role == "candidate"] == [
        input_ref_from_artifact_ref(selected_candidate, role="candidate")
    ]


def test_champion_registry_rejects_wrong_comparison_split(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    candidate_ref = _persist_candidate(store, value=7, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_ref,
        suite_ref=suite_ref,
        score=7.0,
        runtime_split_type=BenchmarkSplit.SELECTION,
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        _promotion_policy(compare_split=BenchmarkSplit.HOLDOUT),
        suite_ref=suite_ref,
    )

    assert decision.promoted is False
    assert decision.reason == "runtime_split_mismatch"
    assert registry.get("dummy_loop") is None


def test_champion_registry_rejects_missing_runtime_split_when_resolution_disagrees(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    candidate_ref = _persist_candidate(store, value=7, suite_ref=suite_ref)
    evaluation_ref = _persist_evaluation(
        store,
        candidate_ref=candidate_ref,
        suite_ref=suite_ref,
        score=7.0,
        runtime_split_type=None,
    )

    decision = registry.consider_promotion(
        "dummy_loop",
        candidate_ref,
        evaluation_ref,
        _promotion_policy(compare_split=BenchmarkSplit.HOLDOUT),
        suite_ref=suite_ref,
    )

    assert decision.promoted is False
    assert decision.reason == "runtime_split_mismatch"
    assert registry.get("dummy_loop") is None


def test_champion_registry_keeps_newer_champion_when_stale_score_arrives(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    current_candidate = _persist_candidate(store, value=3, suite_ref=suite_ref)
    current_evaluation = _persist_evaluation(
        store,
        candidate_ref=current_candidate,
        suite_ref=suite_ref,
        score=3.0,
    )
    first = registry.consider_promotion(
        "dummy_loop",
        current_candidate,
        current_evaluation,
        _promotion_policy(),
        suite_ref=suite_ref,
    )
    assert first.promoted is True

    stale_candidate = _persist_candidate(store, value=2, suite_ref=suite_ref)
    stale_evaluation = _persist_evaluation(
        store,
        candidate_ref=stale_candidate,
        suite_ref=suite_ref,
        score=2.0,
    )
    second = registry.consider_promotion(
        "dummy_loop",
        stale_candidate,
        stale_evaluation,
        _promotion_policy(),
        suite_ref=suite_ref,
    )

    assert second.promoted is False
    assert second.reason == "not_better_than_champion"
    champion = registry.get("dummy_loop")
    assert champion is not None
    assert champion.candidate_ref.artifact_id == current_candidate.artifact_id
    assert champion.metrics["score"] == 3.0


@pytest.mark.parametrize(
    ("policy_update", "runtime_split", "metrics"),
    [
        ({"compare_split": BenchmarkSplit.SELECTION}, BenchmarkSplit.SELECTION, {"score": 20.0}),
        ({"primary_metric": "other"}, BenchmarkSplit.HOLDOUT, {"other": -999.0}),
        ({"direction": MetricDirection.MINIMIZE}, BenchmarkSplit.HOLDOUT, {"score": 1.0}),
        ({"unit": "EUR"}, BenchmarkSplit.HOLDOUT, {"score": 20.0}),
    ],
    ids=["split", "metric", "direction", "unit"],
)
def test_champion_registry_requires_an_explicit_comparison_basis_transition(
    tmp_path, policy_update, runtime_split, metrics
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry_root = tmp_path / "registry"
    registry = ChampionRegistry(root=registry_root, store=store)
    suite = persist_benchmark_suite(store, BenchmarkSuite(suite_id="dummy_suite"))
    incumbent = _persist_candidate(store, value=10, suite_ref=suite)
    first = _persist_evaluation(
        store, candidate_ref=incumbent, suite_ref=suite, score=10.0, metric_unit="USD"
    )
    old_policy = _promotion_policy().model_copy(update={"unit": "USD"})
    assert registry.consider_promotion(
        "dummy_loop", incumbent, first, old_policy, suite_ref=suite
    ).promoted
    pointer_path = registry_root / "dummy_loop" / "champion.json"
    before = pointer_path.read_bytes()

    challenger = _persist_candidate(store, value=20, suite_ref=suite)
    evaluation = _persist_evaluation(
        store,
        candidate_ref=challenger,
        suite_ref=suite,
        score=20.0,
        selection_metrics=metrics,
        holdout_metrics=metrics,
        runtime_split_type=runtime_split,
        metric_unit=policy_update.get("unit", "USD"),
    )
    prospective_policy = old_policy.model_copy(update=policy_update)
    refused = registry.consider_promotion(
        "dummy_loop",
        challenger,
        evaluation,
        prospective_policy,
        suite_ref=suite,
    )

    assert not refused.promoted
    assert refused.reason == "champion_comparison_transition_required"
    assert pointer_path.read_bytes() == before
    fresh = ChampionRegistry(root=registry_root, store=FileSystemCAS(tmp_path / "cas"))
    assert fresh.get("dummy_loop") == refused.previous_champion
    assert refused.previous_champion.candidate_ref == incumbent


def test_champion_never_compares_declared_source_units_under_an_absent_policy_unit(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    suite = persist_benchmark_suite(store, BenchmarkSuite(suite_id="dummy_suite"))
    policy = _promotion_policy()
    legacy = _persist_candidate(store, value=1, suite_ref=suite)
    legacy_evaluation = _persist_evaluation(store, candidate_ref=legacy, suite_ref=suite, score=1.0)
    measured = registry.consider_promotion(
        policy.loop_id, legacy, legacy_evaluation, policy, suite_ref=suite
    )
    assert measured.promoted

    for value, unit in ((2, "USD"), (3, "EUR")):
        candidate = _persist_candidate(store, value=value, suite_ref=suite)
        evaluation = _persist_evaluation(
            store, candidate_ref=candidate, suite_ref=suite, score=float(value), metric_unit=unit
        )
        refused = registry.consider_promotion(
            policy.loop_id, candidate, evaluation, policy, suite_ref=suite
        )
        assert refused.reason == "metric_unit_mismatch"
        assert not refused.promoted
        assert registry.get(policy.loop_id) == measured.champion


@pytest.mark.parametrize(
    ("suite_id", "runtime_split"),
    [("dummy_suite", BenchmarkSplit.SENTINEL), ("legacy_sentinel_samples", None)],
    ids=["explicit-physical-split", "legacy-suite-split"],
)
def test_champion_rejects_a_persisted_control_split_without_a_role(
    tmp_path, suite_id, runtime_split
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    registry = ChampionRegistry(root=tmp_path / "registry", store=store)
    suite = persist_benchmark_suite(store, BenchmarkSuite(suite_id=suite_id))
    candidate = _persist_candidate(store, value=3, suite_ref=suite)
    evaluation = _persist_evaluation(
        store,
        candidate_ref=candidate,
        suite_ref=suite,
        score=3.0,
        suite_id=suite_id,
        runtime_split_type=runtime_split,
        sample_counts={"sentinel": 1},
    )
    persisted = load_model_artifact(store, evaluation, BenchmarkEvaluation)
    assert persisted.sentinel_role is None
    assert persisted.promotable
    assert persisted.resolved_runtime_split_type() is BenchmarkSplit.SENTINEL

    policy = _promotion_policy(compare_split=BenchmarkSplit.SENTINEL)
    decision = registry.consider_promotion(
        policy.loop_id, candidate, evaluation, policy, suite_ref=suite
    )
    assert decision.reason == "sentinel_evaluation_ineligible"
    assert not decision.promoted
    assert registry.get(policy.loop_id) is None


def _record_reflexion_suite(store, output_dir, *, drafter_succeeds, error_codes=("schema_error",)):
    recorder = ReflexionReplayRecorder()
    for error_code in error_codes:
        recorder.record_case(
            case_id=error_code,
            card=FailureCard(
                source_step=FailureSource.VALIDATOR_SCHEMA,
                run_id="routing-run",
                error_code=error_code,
                severity=FailureSeverity.RECOVERABLE,
                violation_summary="schema mismatch",
                remediation_advice="retry after correction",
                remediation_target=RemediationTarget.FORMALIZER,
                attempt_number=1,
                max_iterations=3,
            ),
            decision_outcomes={
                RecoverableRoutingDecision.RETURN_TO_FORMALIZER.value: not drafter_succeeds,
                RecoverableRoutingDecision.RETURN_TO_DRAFTER.value: drafter_succeeds,
            },
        )
    return persist_benchmark_suite(
        store,
        recorder.write_dataset(output_dir=output_dir, holdout_fraction=1.0),
        return_selected_profile=True,
    )


def _measure_reflexion_candidate(store, registry, config, suite_ref):
    candidate_ref = persist_mutation_artifact(
        store,
        config,
        inputs=[input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")],
        return_selected_profile=True,
    )
    evaluator = ReflexionRoutingEvaluator(store=store, registry=registry)
    evaluation = evaluator.evaluate(candidate_ref, suite_ref, {})
    evaluation_ref = persist_benchmark_evaluation(
        store,
        evaluation,
        inputs=[input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")],
        return_selected_profile=True,
    )
    return candidate_ref, evaluation_ref


def test_champion_loader_rebases_only_a_measured_current_incumbent(tmp_path) -> None:
    cas_root = tmp_path / "cas"
    registry_root = tmp_path / "registry"
    store = FileSystemCAS(cas_root)
    registry = ChampionRegistry(root=registry_root, store=store)
    loader = ReflexionRoutingRuntimeLoader(store=store, registry=registry)
    baseline = loader.load()
    policy = default_reflexion_policy()
    loop_id = policy.loop_id
    seeded = registry.get(loop_id)
    assert seeded is not None
    assert seeded.metrics == {}
    original_evaluation = store.get_bytes(seeded.evaluation_ref)
    suite = _record_reflexion_suite(store, tmp_path / "first", drafter_succeeds=True)
    changed_suite = _record_reflexion_suite(store, tmp_path / "second", drafter_succeeds=False)
    challenger = ReflexionRoutingConfig(
        rules=[
            ReflexionRoutingRule(
                error_codes=["schema_error"],
                decision=RecoverableRoutingDecision.RETURN_TO_DRAFTER,
            )
        ],
    )
    better_candidate_ref, better_evaluation_ref = _measure_reflexion_candidate(
        store, registry, challenger, suite
    )
    first_candidate_ref, first_evaluation_ref = _measure_reflexion_candidate(
        store, registry, baseline, suite
    )

    refused = registry.consider_promotion(
        loop_id, better_candidate_ref, better_evaluation_ref, policy, suite_ref=suite
    )
    assert refused.reason == "champion_suite_basis_unknown"
    assert (
        registry.comparison_basis_failure(seeded, policy=policy, suite_ref=suite) == refused.reason
    )
    wrong_incumbent = registry.rebase_comparison(
        loop_id,
        better_candidate_ref,
        better_evaluation_ref,
        policy,
        suite_ref=suite,
        expected_predecessor=seeded,
    )
    assert wrong_incumbent.reason == "champion_comparison_incumbent_mismatch"
    wrong_suite = registry.rebase_comparison(
        loop_id,
        first_candidate_ref,
        first_evaluation_ref,
        policy,
        suite_ref=changed_suite,
        expected_predecessor=seeded,
    )
    assert wrong_suite.reason == "suite_basis_mismatch"
    missing_profile = registry.rebase_comparison(
        loop_id,
        first_candidate_ref,
        first_evaluation_ref.model_copy(update={"manifest_profile_sha256": None}),
        policy,
        suite_ref=suite,
        expected_predecessor=seeded,
    )
    assert missing_profile.reason == "champion_comparison_selected_profile_required"
    assert registry.get(loop_id) == seeded

    rebase = registry.rebase_comparison(
        loop_id,
        first_candidate_ref,
        first_evaluation_ref,
        policy,
        suite_ref=suite,
        expected_predecessor=seeded,
    )
    assert rebase.promoted and rebase.reason == "comparison_rebased"
    assert rebase.champion is not None
    assert rebase.champion.metrics["retry_success_rate"] == 0.0
    assert rebase.previous_champion == seeded
    transition_ref = ArtifactRef.model_validate(
        rebase.champion.metadata["comparison_transition_ref"]
    )
    assert transition_ref.manifest_profile_sha256 is not None
    assert first_candidate_ref.artifact_id == seeded.candidate_ref.artifact_id
    assert first_candidate_ref.manifest_profile_sha256 is not None

    fresh_store = FileSystemCAS(cas_root)
    fresh_registry = ChampionRegistry(root=registry_root, store=fresh_store)
    fresh_loader = ReflexionRoutingRuntimeLoader(store=fresh_store, registry=fresh_registry)
    assert fresh_loader.load() == baseline
    assert fresh_registry.get(loop_id) == rebase.champion
    assert fresh_store.get_bytes(seeded.evaluation_ref) == original_evaluation
    transition = load_json_artifact(fresh_store, transition_ref)
    assert transition["authority_purpose"] == "technical_champion_comparison"
    assert transition["predecessor"]["evaluation_ref"]["artifact_id"] == str(
        seeded.evaluation_ref.artifact_id
    )
    assert transition["measured_candidate_ref"]["manifest_profile_sha256"] == (
        first_candidate_ref.manifest_profile_sha256
    )
    assert transition["measured_evaluation_ref"]["manifest_profile_sha256"] == (
        first_evaluation_ref.manifest_profile_sha256
    )

    incumbent_blob, _ = fresh_store._paths(first_evaluation_ref.artifact_id)
    retained_blob = incumbent_blob.read_bytes()
    incumbent_blob.unlink()
    try:
        refused = fresh_registry.consider_promotion(
            loop_id, better_candidate_ref, better_evaluation_ref, policy, suite_ref=suite
        )
        assert refused.reason == "champion_comparison_source_unavailable"
        assert fresh_registry.get(loop_id) == rebase.champion
    finally:
        incumbent_blob.write_bytes(retained_blob)

    promoted = fresh_registry.consider_promotion(
        loop_id, better_candidate_ref, better_evaluation_ref, policy, suite_ref=suite
    )
    assert promoted.promoted
    assert promoted.champion is not None
    assert promoted.champion.metrics["retry_success_rate"] == 1.0
    assert (
        promoted.champion.metadata["comparison_transition_ref"]
        == (rebase.champion.metadata["comparison_transition_ref"])
    )
    assert fresh_loader.load() == challenger
    assert (
        fresh_registry.consider_promotion(
            loop_id, first_candidate_ref, first_evaluation_ref, policy, suite_ref=suite
        ).reason
        == "not_better_than_champion"
    )

    new_candidate_ref, new_evaluation_ref = _measure_reflexion_candidate(
        fresh_store, fresh_registry, challenger, changed_suite
    )
    assert (
        fresh_registry.consider_promotion(
            loop_id, new_candidate_ref, new_evaluation_ref, policy, suite_ref=changed_suite
        ).reason
        == "champion_suite_basis_mismatch"
    )
    stale = fresh_registry.rebase_comparison(
        loop_id,
        new_candidate_ref,
        new_evaluation_ref,
        policy,
        suite_ref=changed_suite,
        expected_predecessor=rebase.champion,
    )
    assert stale.reason == "champion_comparison_predecessor_changed"
    assert fresh_registry.get(loop_id) == promoted.champion
    changed = fresh_registry.rebase_comparison(
        loop_id,
        new_candidate_ref,
        new_evaluation_ref,
        policy,
        suite_ref=changed_suite,
        expected_predecessor=promoted.champion,
    )
    assert changed.promoted
    assert changed.champion is not None
    assert changed.champion.metrics["retry_success_rate"] == 0.0
    assert fresh_loader.load() == challenger
    assert load_json_artifact(fresh_store, transition_ref) == transition


def test_real_benchmark_finite_zero_reopens_and_canonical_source_refuses_nonfinite(
    tmp_path,
) -> None:
    cas_root = tmp_path / "cas"
    registry_root = tmp_path / "registry"
    store = FileSystemCAS(cas_root)
    registry = ChampionRegistry(root=registry_root, store=store)
    policy = default_reflexion_policy()
    suite = _record_reflexion_suite(store, tmp_path / "active", drafter_succeeds=True)
    candidate_ref, evaluation_ref = _measure_reflexion_candidate(
        store,
        registry,
        ReflexionRoutingConfig(),
        suite,
    )
    measurement = load_model_artifact(store, evaluation_ref, BenchmarkEvaluation)
    assert measurement.holdout_metrics["retry_success_rate"] == 0.0
    assert measurement.sample_count(split=BenchmarkSplit.HOLDOUT) == 1
    for scalar in (float("nan"), float("inf"), -float("inf")):
        defective = measurement.model_copy(
            update={"holdout_metrics": {"retry_success_rate": scalar}},
        )
        with pytest.raises(CanonViolation, match=r"[Nn]a[Nn]|[Ii]nf"):
            persist_benchmark_evaluation(
                store,
                defective,
                inputs=[input_ref_from_artifact_ref(suite, role="benchmark_suite")],
                return_selected_profile=True,
            )
        assert registry.get(policy.loop_id) is None

    assert measurement.metadata["metric_unit"] == policy.unit == "dimensionless"
    unmeasured_unit_ref = persist_benchmark_evaluation(
        store,
        measurement.model_copy(update={"metadata": {}}),
        inputs=[input_ref_from_artifact_ref(suite, role="benchmark_suite")],
        return_selected_profile=True,
    )
    assert (
        registry.consider_promotion(
            policy.loop_id, candidate_ref, unmeasured_unit_ref, policy, suite_ref=suite
        ).reason
        == "metric_unit_mismatch"
    )
    assert registry.get(policy.loop_id) is None

    sentinel_evaluation = measurement.model_copy(
        update={
            "sentinel_role": SearchSentinelRole(
                sentinel_id="control-1",
                sentinel_kind="regression",
                candidate_hash=str(candidate_ref.artifact_id),
                expected_stage_a_pass=True,
                expected_stage_b_approve=True,
                expected_min_level=1,
            ),
            "promotable": True,
        },
    )
    sentinel_ref = persist_benchmark_evaluation(
        store,
        sentinel_evaluation,
        inputs=[input_ref_from_artifact_ref(suite, role="benchmark_suite")],
        return_selected_profile=True,
    )
    refused = registry.consider_promotion(
        policy.loop_id,
        candidate_ref,
        sentinel_ref,
        policy,
        suite_ref=suite,
    )
    assert refused.reason == "sentinel_evaluation_ineligible"
    assert registry.get(policy.loop_id) is None

    outcome = registry.consider_promotion(
        policy.loop_id,
        candidate_ref,
        evaluation_ref,
        policy,
        suite_ref=suite,
    )
    assert outcome.promoted
    assert outcome.champion is not None
    fresh_store = FileSystemCAS(cas_root)
    fresh_registry = ChampionRegistry(root=registry_root, store=fresh_store)
    fresh_loader = ReflexionRoutingRuntimeLoader(store=fresh_store, registry=fresh_registry)
    assert fresh_loader.load() == ReflexionRoutingConfig()
    assert fresh_registry.get(policy.loop_id) == outcome.champion
    corrupt = outcome.champion.model_copy(update={"metrics": {"retry_success_rate": float("inf")}})
    with pytest.raises(ValueError, match="champion_pointer_nonfinite_metric"):
        registry.write_pointer(policy.loop_id, corrupt)
    assert fresh_registry.get(policy.loop_id) == outcome.champion


def test_champion_registry_serializes_compare_and_publish_against_new_predecessor(
    tmp_path,
    monkeypatch,
) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    root = tmp_path / ".polisyos" / "search_registry"
    seed_registry = ChampionRegistry(root=root, store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    seed_candidate = _persist_candidate(store, value=1, suite_ref=suite_ref)
    seed_evaluation = _persist_evaluation(
        store,
        candidate_ref=seed_candidate,
        suite_ref=suite_ref,
        score=1.0,
    )
    seed_registry.consider_promotion(
        "dummy_loop",
        seed_candidate,
        seed_evaluation,
        _promotion_policy(),
        suite_ref=suite_ref,
    )

    slow_registry = ChampionRegistry(root=root, store=store)
    fast_registry = ChampionRegistry(root=root, store=store)
    slow_candidate = _persist_candidate(store, value=2, suite_ref=suite_ref)
    slow_evaluation = _persist_evaluation(
        store,
        candidate_ref=slow_candidate,
        suite_ref=suite_ref,
        score=2.0,
    )
    fast_candidate = _persist_candidate(store, value=3, suite_ref=suite_ref)
    fast_evaluation = _persist_evaluation(
        store,
        candidate_ref=fast_candidate,
        suite_ref=suite_ref,
        score=3.0,
    )

    slow_read = threading.Event()
    release_slow = threading.Event()
    fast_read = threading.Event()
    release_fast = threading.Event()
    slow_done = threading.Event()
    fast_done = threading.Event()
    decisions: dict[str, object] = {}
    errors: list[BaseException] = []
    pause_slow_once = True

    original_slow_get = slow_registry.get
    original_fast_get = fast_registry.get

    def paused_slow_get(loop_id: str):
        nonlocal pause_slow_once
        current = original_slow_get(loop_id)
        if pause_slow_once:
            pause_slow_once = False
            slow_read.set()
            if not release_slow.wait(timeout=5):
                raise AssertionError("slow writer was not released")
        return current

    def paused_fast_get(loop_id: str):
        current = original_fast_get(loop_id)
        fast_read.set()
        if not release_fast.wait(timeout=5):
            raise AssertionError("fast writer was not released")
        return current

    monkeypatch.setattr(slow_registry, "get", paused_slow_get)
    monkeypatch.setattr(fast_registry, "get", paused_fast_get)

    def run_slow() -> None:
        try:
            decisions["slow"] = slow_registry.consider_promotion(
                "dummy_loop",
                slow_candidate,
                slow_evaluation,
                _promotion_policy(),
                suite_ref=suite_ref,
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            slow_done.set()

    def run_fast() -> None:
        try:
            decisions["fast"] = fast_registry.consider_promotion(
                "dummy_loop",
                fast_candidate,
                fast_evaluation,
                _promotion_policy(),
                suite_ref=suite_ref,
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            fast_done.set()

    slow_thread = threading.Thread(target=run_slow, name="opt04-slow-writer")
    fast_thread = threading.Thread(target=run_fast, name="opt04-fast-writer")
    slow_thread.start()
    assert slow_read.wait(timeout=5)
    fast_thread.start()

    try:
        fast_seen_before_release = fast_read.wait(timeout=0.5)
        if fast_seen_before_release:
            # Unlocked read/compare/publish: force the stronger writer to publish
            # before the stale writer is released, reproducing B117 deterministically.
            release_fast.set()
            assert fast_done.wait(timeout=5)
            release_slow.set()
        else:
            # A correct transaction holds the predecessor read while the slow
            # writer is paused. Once it commits, the strong writer may re-read.
            release_slow.set()
            assert fast_read.wait(timeout=5)
            release_fast.set()
        assert slow_done.wait(timeout=5)
        assert fast_done.wait(timeout=5)
    finally:
        release_slow.set()
        release_fast.set()
        slow_thread.join(timeout=5)
        fast_thread.join(timeout=5)

    assert not slow_thread.is_alive()
    assert not fast_thread.is_alive()
    assert not errors, errors
    assert set(decisions) == {"slow", "fast"}
    champion = ChampionRegistry(root=root, store=store).get("dummy_loop")
    assert champion is not None
    assert champion.metrics["score"] == 3.0


_PROCESS_PROMOTION = textwrap.dedent(
    """
    import fcntl
    import json
    import sys
    from contextlib import nullcontext
    from pathlib import Path
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.scientist.methods.autotune import ChampionRegistry
    from polisyos.scientist.methods.autotune.reflexion import default_reflexion_policy

    case = json.loads(sys.argv[1])
    store = FileSystemCAS(Path(case["cas"]))
    registry = ChampionRegistry(root=Path(case["registry"]), store=store)
    policy = default_reflexion_policy()
    original_get = registry.get

    def observe_read(loop_id):
        current = original_get(loop_id)
        if case["writer"] == "slow":
            print("read", flush=True)
            assert sys.stdin.readline().strip() == "release"
        return current

    registry.get = observe_read
    if case["remove_lock"]:
        registry._promotion_lock = lambda _: nullcontext()
    if case["writer"] == "fast":
        lock_path = Path(case["registry"]) / policy.loop_id / "champion.lock"
        with lock_path.open("rb") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("locked", flush=True)
            else:
                fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
                print("unlocked", flush=True)
        assert sys.stdin.readline().strip() == "start"
    result = registry.consider_promotion(
        policy.loop_id,
        ArtifactRef.model_validate(case["candidate"]),
        ArtifactRef.model_validate(case["evaluation"]),
        policy,
        suite_ref=ArtifactRef.model_validate(case["suite"]),
    )
    print(json.dumps(result.model_dump(mode="json")), flush=True)
    """
)


def _read_writer_signal(process, expected) -> None:
    readable, _, _ = select.select([process.stdout], [], [], 30)
    assert readable, f"writer did not reach {expected}"
    assert process.stdout.readline().strip() == expected


@pytest.mark.parametrize(("remove_lock", "winner_score"), [(False, 1.0), (True, 0.5)])
def test_champion_processes_compare_fresh_predecessor_with_native_cas(
    tmp_path, remove_lock, winner_score
) -> None:
    cas_root = tmp_path / "cas"
    registry_root = tmp_path / "registry"
    store = FileSystemCAS(cas_root)
    registry = ChampionRegistry(root=registry_root, store=store)
    policy = default_reflexion_policy()
    errors = ["schema_error", "unit_error"]
    suite = _record_reflexion_suite(
        store, tmp_path / "active", drafter_succeeds=True, error_codes=errors
    )

    def measure(codes: list[str]) -> tuple[ArtifactRef, ArtifactRef]:
        config = ReflexionRoutingConfig(
            rules=[
                ReflexionRoutingRule(
                    error_codes=codes,
                    decision=RecoverableRoutingDecision.RETURN_TO_DRAFTER,
                )
            ]
            if codes
            else [],
        )
        return _measure_reflexion_candidate(store, registry, config, suite)

    seed, seed_evaluation = measure([])
    assert registry.consider_promotion(
        policy.loop_id,
        seed,
        seed_evaluation,
        policy,
        suite_ref=suite,
    ).promoted
    slow_refs = measure(errors[:1])
    fast_refs = measure(errors)

    def writer(name, refs):
        candidate, evaluation = refs
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                _PROCESS_PROMOTION,
                json.dumps(
                    {
                        "cas": str(cas_root),
                        "registry": str(registry_root),
                        "writer": name,
                        "remove_lock": remove_lock,
                        "candidate": candidate.model_dump(mode="json"),
                        "evaluation": evaluation.model_dump(mode="json"),
                        "suite": suite.model_dump(mode="json"),
                    }
                ),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    with writer("slow", slow_refs) as slow:
        try:
            _read_writer_signal(slow, "read")
            with writer("fast", fast_refs) as fast:
                try:
                    _read_writer_signal(fast, "unlocked" if remove_lock else "locked")
                    fast.stdin.write("start\n")
                    fast.stdin.flush()
                    if remove_lock:
                        fast_output, fast_error = fast.communicate(timeout=30)
                        assert fast.returncode == 0, fast_error
                    slow_output, slow_error = slow.communicate(input="release\n", timeout=30)
                    assert slow.returncode == 0, slow_error
                    if not remove_lock:
                        fast_output, fast_error = fast.communicate(timeout=30)
                        assert fast.returncode == 0, fast_error
                finally:
                    if fast.poll() is None:
                        fast.kill()
        finally:
            if slow.poll() is None:
                slow.kill()
    fast_result = json.loads(fast_output.splitlines()[-1])
    slow_result = json.loads(slow_output.splitlines()[-1])
    metric = "retry_success_rate"
    assert slow_result["previous_champion"]["metrics"][metric] == 0.0
    assert fast_result["previous_champion"]["metrics"][metric] == (0.0 if remove_lock else 0.5)

    fresh_store = FileSystemCAS(cas_root)
    fresh_registry = ChampionRegistry(root=registry_root, store=fresh_store)
    champion = fresh_registry.get(policy.loop_id)
    assert champion is not None
    assert champion.metrics[metric] == winner_score
    assert champion.candidate_ref == (slow_refs[0] if remove_lock else fast_refs[0])
    fresh_config = ReflexionRoutingRuntimeLoader(store=fresh_store, registry=fresh_registry).load()
    assert fresh_config.rules[0].error_codes == (errors[:1] if remove_lock else errors)


def test_search_loop_runner_rejects_evaluator_from_foreign_suite(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = ChampionRegistry(root=tmp_path / ".polisyos" / "search_registry", store=store)
    suite_ref = persist_benchmark_suite(
        store,
        BenchmarkSuite(suite_id="dummy_suite", suite_version="1.0"),
    )
    spec = SearchLoopSpec(
        loop_id="dummy_loop",
        mutation_codec=PydanticMutationCodec(DummyMutationConfig),
        candidate_generator=SequenceCandidateGenerator([DummyMutationConfig(value=7)]),
        benchmark_evaluator=PredictableDummyEvaluator(suite_id="foreign_suite"),
        promotion_policy=_promotion_policy(),
    )

    result = SearchLoopRunner(store=store, registry=registry).run(
        spec,
        suite_ref=suite_ref,
        max_iterations=1,
    )

    assert result.history
    stage_b_result = result.history[-1].stage_b_result
    assert stage_b_result is not None
    assert stage_b_result["feedback"]["promotion_decision"]["reason"] == "suite_mismatch"
    assert registry.get("dummy_loop") is None


def test_pydantic_mutation_codec_keeps_runtime_identity_after_modeling() -> None:
    from polisyos.scientist.methods.autotune.models import (
        PydanticMutationCodec as ModelCodec,
    )
    from polisyos.scientist.methods.autotune.runtime import (
        PydanticMutationCodec as RuntimeCodec,
    )

    assert RuntimeCodec is ModelCodec
    assert RuntimeCodec.__module__ == "polisyos.scientist.methods.autotune.runtime"
