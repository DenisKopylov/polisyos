"""Public autotune runtime module API."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, Literal, Protocol, TypeGuard, TypeVar
from uuid import uuid4

from pydantic import AliasChoices, AliasPath, BaseModel, ValidationError

from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    CoreJSONArtifactStore,
    artifact_ref_identity_key,
    matches_runtime_protocol_definition,
    resolve_manifest_by_profile,
    validate_core_model_json_artifact,
    with_ambient_ownership_enforcement_if_supported,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import DataSnapshot
from polisyos.scientist.compute.job_spec import JobKey, JobSpec
from polisyos.scientist.methods.search.contracts import SearchResult
from polisyos.scientist.methods.search.controller import (
    SearchConfig,
    TracedLLMCandidateGenerator,
    _OwnerBudgetStopping,
)
from polisyos.scientist.methods.search.objective import (
    CompositeObjective,
    _configured_search_metric_profile_fingerprint,
    _ConfiguredSearchMetricObjective,
)
from polisyos.scientist.methods.search.sentinels import (
    SENTINEL_METADATA_KEY,
    _capture_sentinel_dispatch,
    _sentinel_wrapped_source,
    extract_sentinel_metadata,
)
from polisyos.scientist.methods.search.stopping import MaxIterations

from .models import (
    _BENCHMARK_EVALUATION_SCHEMA_NAME,
    BayesianSourceProfile,
    BenchmarkedEvaluator,
    BenchmarkEvaluation,
    BenchmarkSplit,
    BenchmarkSuite,
    ChampionPointer,
    MetricDirection,
    MutationArtifact,
    MutationCodec,
    PromotionDecision,
    PromotionPolicy,
    PydanticMutationCodec,
    SearchGPFitBasis,
    SearchGPFitBound,
    SearchGPProposalUncertainty,
    SearchLoopSpec,
    SearchMethodRunProfile,
    SearchSentinelRole,
    _benchmark_evaluation_artifact_kind,
    _benchmark_evaluation_input_refs,
    _search_method_parameters_match_run_profile,
    default_store,
    load_json_artifact,
    load_model_artifact,
    persist_benchmark_evaluation,
    persist_mutation_artifact,
)
from .registry import (
    ChampionRegistry,
    _calibration_champion_admission_failure,
    _CalibrationChampionUnavailableError,
    _methodjob_execution_provenance_failure,
    _methodjob_method_inputs_only_basis,
    _methodjob_source_admission_failure,
    _methodjob_suite_source_data_ref,
)
from .source_profile_verification import (
    _SEARCH_SOURCE_CANON_SPEC as _SEARCH_SOURCE_CANON_SPEC,
)
from .source_profile_verification import (
    _SEARCH_SOURCE_RECEIPT_KEY as _SEARCH_SOURCE_RECEIPT_KEY,
)
from .source_profile_verification import (
    _method_request_matches_search_run_profile as _method_request_matches_search_run_profile,
)
from .source_profile_verification import (
    _recompute_search_gp_fit_basis as _recompute_search_gp_fit_basis,
)
from .source_profile_verification import (
    _search_source_fingerprint as _search_source_fingerprint,
)
from .source_profile_verification import (
    _search_source_manifest_input_matches as _search_source_manifest_input_matches,
)
from .source_profile_verification import (
    _search_source_manifest_schema_matches as _search_source_manifest_schema_matches,
)
from .source_profile_verification import (
    _source_sample_count as _source_sample_count,
)
from .source_profile_verification import (
    _verify_search_source_profile_receipt as _verify_search_source_profile_receipt,
)

if TYPE_CHECKING:
    from typing import TypeGuard

    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.run.custody import RunCustodyOwner
    from polisyos.scientist.methods.search.strategies.transfer import RunFingerprint
    from polisyos.scientist.orchestration.engine.budget_ledger import (
        BudgetLedgerProducerRunBinding,
    )
    from polisyos.scientist.orchestration.engine.budget_middleware import (
        BudgetMiddleware,
    )

    from .execution_work import MethodJobExecutionWorkPacket
    from .paid_methodjob import PaidMethodJobExecutor
    from .warm_start import WarmStartBridge


_METHOD_JOB_COMPUTE_RECEIPT_KEY = "method_job_compute_receipt_ref"


def _is_core_json_artifact_store(value: object) -> TypeGuard[CoreJSONArtifactStore]:
    """Narrow a handle after deriving its full Core JSON Protocol shape."""
    return matches_runtime_protocol_definition(value, CoreJSONArtifactStore)


def _default_core_json_store() -> CoreJSONArtifactStore:
    """Require the configured default backend to support semantic Core JSON reads."""
    store = default_store()
    if not _is_core_json_artifact_store(store):
        raise TypeError("core_json_artifact_store_unavailable")
    return store


class _RootedCoreJSONArtifactStore(CoreJSONArtifactStore, Protocol):
    """Core JSON store that exposes the explicit local execution root."""

    @property
    def root(self) -> Path:
        """Return the filesystem root used by the MethodJob runner."""
        ...


def _is_rooted_core_json_artifact_store(
    value: object,
) -> TypeGuard[_RootedCoreJSONArtifactStore]:
    """Narrow only a selected-profile Core JSON store with a root boundary."""
    return matches_runtime_protocol_definition(value, _RootedCoreJSONArtifactStore)


ModelT = TypeVar("ModelT", bound=MutationArtifact)


def _build_baseline_evaluation(
    *,
    loop_id: str,
    candidate_ref: ArtifactRef,
    suite_version: str,
    metadata: dict[str, Any] | None = None,
) -> BenchmarkEvaluation:
    """Construct the baseline's non-benchmark record for seeding and readback."""
    return BenchmarkEvaluation(
        loop_id=loop_id,
        suite_id=f"{loop_id}.baseline",
        suite_version=suite_version,
        candidate_ref=candidate_ref,
        promotable=True,
        status="seeded_baseline",
        notes=["seeded production baseline"],
        metadata={"seeded_baseline": True, **(metadata or {})},
    )


def seed_loop_baseline(
    *,
    loop_id: str,
    baseline: MutationArtifact,
    store: CoreJSONArtifactStore | None = None,
    registry: ChampionRegistry | None = None,
    suite_version: str = "1.0",
    metadata: dict[str, Any] | None = None,
) -> ChampionPointer:
    """Seed loop baseline helper."""
    active_store = store if store is not None else _default_core_json_store()
    active_registry = registry or ChampionRegistry(store=active_store)
    candidate_ref = persist_mutation_artifact(
        active_store, baseline, return_selected_profile=loop_id == "calibration_meta"
    )
    evaluation = _build_baseline_evaluation(
        loop_id=loop_id,
        suite_version=suite_version,
        candidate_ref=candidate_ref,
        metadata=metadata,
    )
    evaluation_ref = persist_benchmark_evaluation(
        active_store,
        evaluation,
        inputs=[InputRef(artifact_id=candidate_ref.artifact_id, role="candidate")],
        return_selected_profile=loop_id == "calibration_meta",
    )
    return active_registry.seed_baseline(
        loop_id,
        candidate_ref=candidate_ref,
        evaluation_ref=evaluation_ref,
        suite_version=suite_version,
        metadata=metadata,
    )


class ChampionBackedRuntimeLoader(Generic[ModelT]):
    """Champion backed runtime loader implementation."""

    def __init__(
        self,
        *,
        loop_id: str,
        model_cls: type[ModelT],
        baseline_factory: Any,
        store: CoreJSONArtifactStore | None = None,
        registry: ChampionRegistry | None = None,
        suite_version: str = "1.0",
    ) -> None:
        self._loop_id = loop_id
        self._model_cls = model_cls
        self._baseline_factory = baseline_factory
        self._store = store if store is not None else _default_core_json_store()
        self._registry = registry or ChampionRegistry(store=self._store)
        self._suite_version = suite_version

    def ensure_baseline(self, context: dict[str, Any] | None = None) -> ChampionPointer:
        baseline = self._baseline_factory(context or {})
        return seed_loop_baseline(
            loop_id=self._loop_id,
            baseline=baseline,
            store=self._store,
            registry=self._registry,
            suite_version=self._suite_version,
        )

    def load(self, context: dict[str, Any] | None = None) -> ModelT:
        try:
            champion = self._registry.get(self._loop_id)
            if champion is None:
                champion = self.ensure_baseline(context)
            refusal = _calibration_champion_admission_failure(
                self._store,
                loop_id=self._loop_id,
                candidate_ref=champion.candidate_ref,
                evaluation_ref=champion.evaluation_ref,
                pointer=champion,
            )
            if refusal is not None:
                raise _CalibrationChampionUnavailableError(refusal)
        except _CalibrationChampionUnavailableError:
            if self._loop_id != "calibration_meta":
                raise
            # Keep an old unverified pointer intact for inspection. The fallback is the
            # fixed product baseline, never a caller-provided factory or baseline label.
            from .calibration import build_baseline_calibration_meta_config

            return self._model_cls.model_validate(
                build_baseline_calibration_meta_config().model_dump(mode="python")
            )
        payload = load_model_artifact(self._store, champion.candidate_ref, self._model_cls)
        return payload


@dataclass
class SearchRunArtifacts:
    """Search run artifacts public type."""

    candidate_ref: ArtifactRef
    evaluation_ref: ArtifactRef
    evaluation: BenchmarkEvaluation


class SequenceCandidateGenerator:
    """Sequence candidate generator implementation."""

    def __init__(self, candidates: list[dict[str, Any] | MutationArtifact]) -> None:
        self._candidates = list(candidates)
        self._index = 0

    def generate(
        self,
        history: list[Any],
        current_best: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        del history, current_best, context
        if self._index >= len(self._candidates):
            return (
                self._candidates[-1].model_dump(mode="json")
                if isinstance(self._candidates[-1], BaseModel)
                else dict(self._candidates[-1])
            )
        candidate = self._candidates[self._index]
        self._index += 1
        if isinstance(candidate, BaseModel):
            return candidate.model_dump(mode="json")
        return dict(candidate)


class MethodJobBenchmarkEvaluator:
    """Evaluate a candidate by executing a Foundry MethodJob and retaining its CAS evidence.

    The evaluator consumes a candidate artifact as the typed state for one method job.
    Candidate input bindings map method slot names to fields in that artifact. A metric
    is admitted only when the method returns the policy's exact metric name and, when
    the policy declares a unit, the method also returns that exact unit.
    """

    def __init__(
        self,
        *,
        method_fqn: str,
        candidate_input_bindings: Mapping[str, str],
        data_snapshot_bindings: Mapping[str, str] | None = None,
        method_version: str | None = None,
        method_params: Mapping[str, Any] | None = None,
        search_parameter_bindings: Mapping[str, str] | None = None,
        split: BenchmarkSplit = BenchmarkSplit.SELECTION,
        seed: int = 0,
        paid_methodjob_executor: PaidMethodJobExecutor | None = None,
    ) -> None:
        if not method_fqn.strip():
            raise ValueError("method_fqn must be non-empty")
        resolved_data_bindings = dict(data_snapshot_bindings or {})
        if set(candidate_input_bindings) & set(resolved_data_bindings):
            raise ValueError("candidate and DataSnapshot input bindings must not overlap")
        if split not in {BenchmarkSplit.SELECTION, BenchmarkSplit.HOLDOUT}:
            raise ValueError("MethodJob evaluation supports selection or holdout splits")
        if isinstance(seed, bool):
            raise TypeError("seed must be an integer")
        if paid_methodjob_executor is not None:
            from .paid_methodjob import PaidMethodJobExecutor

            if type(paid_methodjob_executor) is not PaidMethodJobExecutor:
                raise TypeError("methodjob_compute_requires_exact_executor")
        resolved_method_params = dict(method_params or {})
        resolved_search_bindings = dict(search_parameter_bindings or {})
        if any(
            not isinstance(search_name, str)
            or not search_name.strip()
            or not isinstance(method_name, str)
            or not method_name.strip()
            for search_name, method_name in resolved_search_bindings.items()
        ):
            raise TypeError("search_parameter_bindings must map non-empty names to non-empty names")
        method_parameter_names = list(resolved_search_bindings.values())
        if len(set(method_parameter_names)) != len(method_parameter_names):
            raise ValueError("each dynamic MethodJob parameter can have one SearchSpace binding")
        if set(method_parameter_names) & set(resolved_method_params):
            raise ValueError("bound MethodJob parameters must not also appear in method_params")
        self._method_fqn = method_fqn
        self._method_version = method_version
        self._candidate_input_bindings = dict(candidate_input_bindings)
        self._data_snapshot_bindings = resolved_data_bindings
        self._method_params = resolved_method_params
        self._search_parameter_bindings = resolved_search_bindings
        self._split = split
        self._seed = int(seed)
        self._paid_methodjob_executor = paid_methodjob_executor

    @property
    def requires_source_bound_execution_work_packet(self) -> bool:
        """Require admission whenever the MethodJob consumes DataSnapshot slots."""
        return bool(self._data_snapshot_bindings)

    def _resolve_method_signature(self) -> Any | None:
        """Freeze the exact registered method version before building a request."""
        from polisyos.foundry.methods import MethodNotFoundError, MethodRegistry

        try:
            method_class = MethodRegistry.get_instance().get(
                self._method_fqn,
                version=self._method_version,
            )
        except MethodNotFoundError:
            return None
        signature = method_class.signature
        if self._method_fqn.rsplit("@", 1)[0] != signature.fqn.rsplit("@", 1)[0]:
            return None
        if "@" in self._method_fqn and signature.fqn != self._method_fqn:
            return None
        if self._method_version is not None and signature.version != self._method_version:
            return None
        self._method_fqn = signature.fqn
        self._method_version = signature.version
        return signature

    def evaluate(
        self,
        candidate_ref: ArtifactRef,
        suite_ref: ArtifactRef,
        context: dict[str, Any],
    ) -> BenchmarkEvaluation:
        """Execute one MethodJob and return the exact measured output with its refs."""
        from polisyos.scientist.compute.job_spec import JobResult, JobSpec
        from polisyos.scientist.compute.runner import run_job

        paid_executor = self._paid_methodjob_executor
        if paid_executor is not None:
            context = dict(context)
            _bind_paid_methodjob_run_context(paid_executor, context, configured_seed=self._seed)
        store = context.get("store")
        policy = context.get("policy")
        loop_id = context.get("loop_id")
        if not _is_rooted_core_json_artifact_store(store):
            raise TypeError(
                "MethodJobBenchmarkEvaluator requires a root-backed Core JSON artifact store"
            )
        store = with_ambient_ownership_enforcement_if_supported(store)
        if not _is_rooted_core_json_artifact_store(store):
            raise TypeError(
                "MethodJobBenchmarkEvaluator requires a tenant-safe root-backed Core JSON store"
            )
        if not isinstance(policy, PromotionPolicy):
            raise TypeError("MethodJobBenchmarkEvaluator requires the active PromotionPolicy")
        if not isinstance(loop_id, str) or not loop_id:
            raise TypeError("MethodJobBenchmarkEvaluator requires the active loop_id")
        cas_root = store.root
        if not isinstance(cas_root, Path):
            raise TypeError("MethodJobBenchmarkEvaluator requires a filesystem CAS root")
        cas_root = cas_root.resolve()

        candidate = load_json_artifact(store, candidate_ref)
        suite = load_model_artifact(store, suite_ref, BenchmarkSuite)
        if not isinstance(suite, BenchmarkSuite):
            raise TypeError("MethodJob suite payload has an unexpected type")
        if not isinstance(candidate, Mapping):
            raise TypeError("candidate artifact must contain an object")
        if candidate.get("loop_id") != loop_id:
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="candidate_loop_mismatch",
            )

        signature = self._resolve_method_signature()
        if signature is None:
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_signature_unavailable",
            )

        try:
            data_ref = _methodjob_suite_source_data_ref(store, suite_ref, suite)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, ValidationError) as exc:
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="benchmark_suite_source_unavailable",
                notes=[str(exc)],
            )
        data_snapshot_ref = suite.data_snapshot_ref
        raw_snapshot_ref = context.get("data_snapshot_ref")
        if raw_snapshot_ref is not None:
            try:
                context_snapshot_ref = (
                    raw_snapshot_ref
                    if isinstance(raw_snapshot_ref, ArtifactRef)
                    else ArtifactRef.model_validate(raw_snapshot_ref)
                )
            except (TypeError, ValueError, ValidationError) as exc:
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="data_snapshot_unavailable",
                    notes=[str(exc)],
                )
            if context_snapshot_ref != data_snapshot_ref:
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="data_snapshot_unavailable",
                    notes=["methodjob_context_snapshot_does_not_match_suite"],
                )

        input_slots = {slot.name for slot in signature.input_slots}
        if set(self._candidate_input_bindings) | set(
            self._data_snapshot_bindings
        ) != input_slots or set(self._candidate_input_bindings) & set(self._data_snapshot_bindings):
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_input_binding_mismatch",
            )

        method_state: dict[str, Any] = {}
        for slot_name, candidate_field in self._candidate_input_bindings.items():
            if candidate_field not in candidate:
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="method_input_unavailable",
                    notes=[f"Candidate does not contain input field '{candidate_field}'."],
                )
            method_state[slot_name] = candidate[candidate_field]

        data_payload: Mapping[str, Any] | None = None
        if self._data_snapshot_bindings:
            try:
                if data_snapshot_ref is None or data_ref is None:
                    raise ValueError("methodjob_suite_source_snapshot_unavailable")
                snapshot_manifest = store.get_manifest(data_snapshot_ref)
                if snapshot_manifest.kind != "fabric.data_snapshot":
                    raise ValueError("data_snapshot_manifest_kind_mismatch")
                snapshot = validate_core_model_json_artifact(DataSnapshot, store, data_snapshot_ref)
                if not isinstance(snapshot, DataSnapshot):
                    raise TypeError("data_snapshot_payload_unavailable")
                if snapshot.data_ref != data_ref:
                    raise ValueError("methodjob_suite_snapshot_data_reference_mismatch")
                snapshot_input_ids = {
                    (item.role, str(item.artifact_id)) for item in snapshot_manifest.inputs
                }
                if ("data_ref", str(data_ref.artifact_id)) not in snapshot_input_ids:
                    raise ValueError("data_snapshot_data_ref_not_in_manifest")
                raw_data = load_json_artifact(store, data_ref)
                if not isinstance(raw_data, Mapping):
                    raise TypeError("data_ref_payload_must_be_object")
                data_payload = raw_data
                for slot_name, data_field in self._data_snapshot_bindings.items():
                    if data_field not in data_payload:
                        raise KeyError(f"DataSnapshot data is missing '{data_field}'")
                    method_state[slot_name] = data_payload[data_field]
            except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="data_snapshot_unavailable",
                    notes=[str(exc)],
                )
        elif data_snapshot_ref is not None or data_ref is not None:
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="data_snapshot_unavailable",
                notes=["methodjob_suite_data_source_binding_mismatch"],
            )

        configured_seed = context.get("method_job_seed", self._seed)
        if isinstance(configured_seed, bool) or not isinstance(configured_seed, int):
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_seed_unavailable",
            )
        search_method_run_profile = _search_method_run_profile_from_context(context)
        configured_method_params = dict(self._method_params)
        search_parameter_values: dict[str, Any] = {}
        if self._search_parameter_bindings:
            data_sample_count = _source_sample_count(data_payload, self._data_snapshot_bindings)
            if not _search_method_run_profile_matches_evaluator(
                profile=search_method_run_profile,
                evaluator=self,
                suite_ref=suite_ref,
                policy=policy,
                loop_id=loop_id,
                method_seed=configured_seed,
                data_snapshot_ref=data_snapshot_ref,
                data_ref=data_ref,
                data_sample_count=data_sample_count,
            ):
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="search_parameter_basis_unavailable",
                )
            if search_method_run_profile is None:
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="search_parameter_basis_unavailable",
                )
            if any(name not in candidate for name in self._search_parameter_bindings):
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="search_parameter_binding_rejected",
                )
            search_parameter_values = {
                name: candidate[name] for name in self._search_parameter_bindings
            }
            for search_name, method_name in self._search_parameter_bindings.items():
                configured_method_params[method_name] = candidate[search_name]
            if not _search_method_parameters_match_run_profile(
                profile=search_method_run_profile,
                candidate=candidate,
                method_params=configured_method_params,
            ):
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="search_parameter_binding_rejected",
                )
        input_refs = {"candidate": candidate_ref, "benchmark_suite": suite_ref}
        if data_snapshot_ref is not None and data_ref is not None:
            input_refs.update({"data_snapshot": data_snapshot_ref, "data": data_ref})
        method_state_fingerprint = _search_source_fingerprint(method_state)
        target_basis = {
            "schema_version": "1",
            "method_fqn": signature.fqn,
            "method_version": signature.version,
            "method_signature_digest": signature.abi_digest(),
            "target_parameters": signature.target_parameter_values(configured_method_params),
            "candidate_input_bindings": dict(sorted(self._candidate_input_bindings.items())),
            "data_snapshot_bindings": dict(sorted(self._data_snapshot_bindings.items())),
            "source_state_fingerprint": method_state_fingerprint,
            "data_snapshot_ref": (
                data_snapshot_ref.model_dump(mode="json") if data_snapshot_ref is not None else None
            ),
            "data_ref": data_ref.model_dump(mode="json") if data_ref is not None else None,
        }
        target_fingerprint = _search_source_fingerprint(target_basis)
        if method_state_fingerprint is None or target_fingerprint is None:
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_target_fingerprint_unavailable",
            )
        spec = JobSpec(
            job_kind="method",
            method_fqn=self._method_fqn,
            method_version=self._method_version,
            method_params=configured_method_params,
            input_refs=input_refs,
            seed=configured_seed,
        )
        method_request_basis = {
            "schema_version": "2" if search_method_run_profile is not None else "1",
            "job_spec": spec.model_dump(mode="json", exclude_none=True),
            "candidate_ref": candidate_ref.model_dump(mode="json"),
            "suite_ref": suite_ref.model_dump(mode="json"),
            "method_state_fingerprint": method_state_fingerprint,
            "candidate_input_bindings": dict(self._candidate_input_bindings),
            "data_snapshot_bindings": dict(self._data_snapshot_bindings),
            "target_basis": target_basis,
            "target_fingerprint": target_fingerprint,
            "primary_metric": policy.primary_metric,
            "direction": policy.direction.value,
            "split": self._split.value,
            "unit": policy.unit,
        }
        if search_method_run_profile is not None:
            method_request_basis.update(
                {
                    "search_method_run_profile": search_method_run_profile.model_dump(
                        mode="json", exclude_none=True
                    ),
                    "search_parameter_values": search_parameter_values,
                }
            )

        def same_root_store_factory(requested_root: Path) -> ArtifactStore:
            """Keep MethodJob reads and writes on the exact admitted store handle."""
            if requested_root.resolve() != cas_root:
                raise ValueError("methodjob_store_root_mismatch")
            return store

        compute_receipt_ref = None
        if paid_executor is None:
            job_result = run_job(
                spec,
                cas_root=cas_root,
                method_state=method_state,
                store_factory=same_root_store_factory,
                capture_dispatch_binding=True,
            )
        else:
            from polisyos.core.contracts import SelectedArtifactRef

            outcome = paid_executor.run_once(
                spec=spec,
                method_state=method_state,
                request_basis=method_request_basis,
                subject_refs={
                    role: SelectedArtifactRef.model_validate(ref.model_dump(mode="python"))
                    for role, ref in spec.input_refs.items()
                },
                cas_root=cas_root,
                store_factory=same_root_store_factory,
                run_job=run_job,
            )
            # The paid receipt requires selected ref subclasses. The ordinary
            # benchmark contract compares its canonical base refs with evidence.
            job_result = JobResult.model_validate(outcome.job_result.model_dump(mode="python"))
            compute_receipt_ref = outcome.receipt_ref

        refs = {
            "method_result_ref": job_result.method_result_ref,
            "method_evidence_ref": job_result.method_evidence_ref,
            "method_job_key": job_result.job_key.value,
        }
        base_metadata: dict[str, Any] = {
            "method_fqn": self._method_fqn,
            "method_version": self._method_version,
            "method_seed": configured_seed,
            "method_job_key": job_result.job_key.value,
            "method_input_bindings": dict(self._candidate_input_bindings),
            "method_request_basis": method_request_basis,
        }
        if compute_receipt_ref is not None:
            base_metadata[_METHOD_JOB_COMPUTE_RECEIPT_KEY] = compute_receipt_ref.model_dump(
                mode="json"
            )
        if job_result.issues or job_result.method_result_ref is None:
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_job_failed",
                notes=[f"MethodJob returned {len(job_result.issues)} issue(s)."],
                metadata=base_metadata,
                refs=refs,
            )

        fresh_reader = store
        output = load_json_artifact(fresh_reader, job_result.method_result_ref)
        if not isinstance(output, Mapping):
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_output_unavailable",
                metadata=base_metadata,
                refs=refs,
            )

        if job_result.method_evidence_ref is None:
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_dispatch_binding_unavailable",
                metadata=base_metadata,
                refs=refs,
            )
        dispatch_evidence = load_json_artifact(fresh_reader, job_result.method_evidence_ref)
        if not isinstance(dispatch_evidence, Mapping):
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_dispatch_binding_unavailable",
                metadata=base_metadata,
                refs=refs,
            )
        try:
            from .execution_work import MethodDispatchBinding

            dispatch_binding = MethodDispatchBinding.model_validate(
                dispatch_evidence.get("method_dispatch_binding")
            )
        except (TypeError, ValueError, ValidationError) as exc:
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_dispatch_binding_unavailable",
                notes=[str(exc)],
                metadata=base_metadata,
                refs=refs,
            )
        if dispatch_evidence.get("method_dispatch_binding_status") != "recomputed":
            return self._empty_evaluation(
                loop_id=loop_id,
                suite=suite,
                candidate_ref=candidate_ref,
                split=self._split,
                status="method_dispatch_binding_unavailable",
                metadata=base_metadata,
                refs=refs,
            )
        if not self._data_snapshot_bindings:
            try:
                method_request_basis["method_inputs_only_basis"] = (
                    _methodjob_method_inputs_only_basis(
                        signature=signature,
                        job_spec=spec,
                        candidate_bindings=self._candidate_input_bindings,
                        source_state=method_state,
                        dispatch_binding=dispatch_binding,
                    )
                )
            except (OverflowError, TypeError, ValueError) as exc:
                return self._empty_evaluation(
                    loop_id=loop_id,
                    suite=suite,
                    candidate_ref=candidate_ref,
                    split=self._split,
                    status="method_dispatch_binding_unavailable",
                    notes=[str(exc)],
                    metadata=base_metadata,
                    refs=refs,
                )

        execution_work_ref, execution_work_status, execution_work_note = (
            self._persist_execution_work_packet(
                store=fresh_reader,
                candidate=candidate,
                candidate_ref=candidate_ref,
                suite_ref=suite_ref,
                data_snapshot_ref=data_snapshot_ref,
                data_ref=data_ref,
                data_payload=data_payload,
                job_spec=spec,
                method_result_ref=job_result.method_result_ref,
                method_evidence_ref=job_result.method_evidence_ref,
                method_job_key=job_result.job_key.value,
                method_output=output,
                context=context,
                search_method_run_profile=search_method_run_profile,
                search_parameter_values=search_parameter_values,
            )
        )

        metric_output = output.get("result")
        metric_source = metric_output if isinstance(metric_output, Mapping) else output
        raw_metric = metric_source.get(policy.primary_metric)
        source_units = metric_source.get("metric_units")
        source_unit = (
            source_units.get(policy.primary_metric) if isinstance(source_units, Mapping) else None
        )
        metric_unit_matches = source_unit == policy.unit
        metric_value: float | None = None
        if not isinstance(raw_metric, bool) and raw_metric is not None:
            try:
                parsed = float(raw_metric)
            except (TypeError, ValueError, OverflowError):
                parsed = float("nan")
            if isfinite(parsed) and metric_unit_matches:
                metric_value = parsed

        sample_counts = self._sample_counts(metric_source.get("sample_counts"))
        guardrails = self._guardrails(metric_source.get("guardrails"))
        metadata = {
            **base_metadata,
            "metric_unit": source_unit,
            "method_warnings": list(job_result.warnings),
            "data_snapshot_ref": (
                str(data_snapshot_ref.artifact_id) if data_snapshot_ref is not None else None
            ),
            "data_ref": str(data_ref.artifact_id) if data_ref is not None else None,
        }
        if metric_value is None:
            return BenchmarkEvaluation(
                loop_id=loop_id,
                suite_id=suite.suite_id,
                suite_version=suite.suite_version,
                candidate_ref=candidate_ref,
                method_result_ref=job_result.method_result_ref,
                method_evidence_ref=job_result.method_evidence_ref,
                method_job_key=job_result.job_key.value,
                execution_work_packet_ref=execution_work_ref,
                execution_work_packet_status=execution_work_status,
                execution_work_packet_note=execution_work_note,
                sample_counts=sample_counts,
                guardrails=guardrails,
                promotable=False,
                status="metric_unavailable",
                notes=[
                    f"MethodJob did not return finite '{policy.primary_metric}'"
                    " with the policy's declared unit."
                ],
                runtime_split_type=self._split,
                metadata=metadata,
            )

        metric_mapping = {policy.primary_metric: metric_value}
        metric_counts = sample_counts.get(self._split.value, 0)
        metric_promotable = (
            metric_counts > 0
            and metric_counts >= policy.min_sample_count
            and self._split == policy.compare_split
            and all(guardrails.get(name) is True for name in policy.required_guardrails)
        )
        evaluation = BenchmarkEvaluation(
            loop_id=loop_id,
            suite_id=suite.suite_id,
            suite_version=suite.suite_version,
            candidate_ref=candidate_ref,
            method_result_ref=job_result.method_result_ref,
            method_evidence_ref=job_result.method_evidence_ref,
            method_job_key=job_result.job_key.value,
            execution_work_packet_ref=execution_work_ref,
            execution_work_packet_status=execution_work_status,
            execution_work_packet_note=execution_work_note,
            selection_metrics=(metric_mapping if self._split == BenchmarkSplit.SELECTION else {}),
            holdout_metrics=(metric_mapping if self._split == BenchmarkSplit.HOLDOUT else {}),
            sample_counts=sample_counts,
            guardrails=guardrails,
            promotable=metric_promotable,
            status="measured_candidate",
            notes=["MethodJob output is candidate-grade measurement."],
            runtime_split_type=self._split,
            metadata=metadata,
        )
        provenance_failure = _methodjob_execution_provenance_failure(
            evaluation=evaluation,
            suite_ref=suite_ref,
        )
        if provenance_failure is not None:
            return evaluation.model_copy(
                update={
                    "promotable": False,
                    "notes": [*evaluation.notes, provenance_failure],
                }
            )
        return evaluation

    @staticmethod
    def _sample_counts(value: Any) -> dict[str, int]:
        if not isinstance(value, Mapping):
            return {}
        counts: dict[str, int] = {}
        for split in BenchmarkSplit:
            count = value.get(split.value)
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                counts[split.value] = count
        return counts

    @staticmethod
    def _guardrails(value: Any) -> dict[str, bool]:
        if not isinstance(value, Mapping):
            return {}
        return {
            str(name): status
            for name, status in value.items()
            if isinstance(name, str) and isinstance(status, bool)
        }

    @staticmethod
    def _empty_evaluation(
        *,
        loop_id: str,
        suite: BenchmarkSuite,
        candidate_ref: ArtifactRef,
        status: str,
        split: BenchmarkSplit,
        notes: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        refs: dict[str, Any] | None = None,
    ) -> BenchmarkEvaluation:
        return BenchmarkEvaluation(
            loop_id=loop_id,
            suite_id=suite.suite_id,
            suite_version=suite.suite_version,
            candidate_ref=candidate_ref,
            method_result_ref=(refs or {}).get("method_result_ref"),
            method_evidence_ref=(refs or {}).get("method_evidence_ref"),
            method_job_key=(refs or {}).get("method_job_key"),
            promotable=False,
            status=status,
            notes=list(notes or []),
            runtime_split_type=split,
            metadata=dict(metadata or {}),
        )

    def _persist_execution_work_packet(
        self,
        *,
        store: CoreJSONArtifactStore,
        candidate: Mapping[str, Any],
        candidate_ref: ArtifactRef,
        suite_ref: ArtifactRef,
        data_snapshot_ref: ArtifactRef | None,
        data_ref: ArtifactRef | None,
        data_payload: Mapping[str, Any] | None,
        job_spec: JobSpec,
        method_result_ref: ArtifactRef,
        method_evidence_ref: ArtifactRef,
        method_job_key: str,
        method_output: Mapping[str, Any],
        context: Mapping[str, Any],
        search_method_run_profile: SearchMethodRunProfile | None,
        search_parameter_values: Mapping[str, Any],
    ) -> tuple[ArtifactRef | None, str, str | None]:
        """Persist and fresh-read an explicitly diagnostic source-bound work packet."""
        from .execution_work import (
            MethodJobExecutionWorkPacket,
            _fingerprint_method_request_material,
            method_execution_measurement_from_evidence,
            persist_method_job_execution_work_packet,
        )

        if self._method_params.get("capture_execution_work") is not True:
            return None, "unavailable", "method_work_capture_not_enabled"
        if not self._data_snapshot_bindings or data_snapshot_ref is None or data_ref is None:
            return None, "unavailable", "source_data_snapshot_not_bound"
        if candidate.get("candidate_status") != "diagnostic_only":
            return None, "rejected", "candidate_is_not_marked_diagnostic_only"

        run_id = context.get("run_id")
        evaluation_id = context.get("evaluation_id")
        attempt_id = context.get("evaluation_attempt_id")
        if not isinstance(run_id, str) or not run_id.strip():
            return None, "unavailable", "run_evaluation_attempt_identity_unavailable"
        if not isinstance(evaluation_id, str) or not evaluation_id.strip():
            return None, "unavailable", "run_evaluation_attempt_identity_unavailable"
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            return None, "unavailable", "run_evaluation_attempt_identity_unavailable"

        raw_result = method_output.get("result")
        if not isinstance(raw_result, Mapping):
            return None, "unavailable", "method_result_payload_unavailable"
        raw_work = raw_result.get("bootstrap_execution")
        if raw_work is None:
            return None, "unavailable", "method_result_has_no_measured_bootstrap_work"
        from polisyos.foundry.methods import (
            BootstrapExecutionWork,
        )

        try:
            work = BootstrapExecutionWork.model_validate(raw_work)
        except (TypeError, ValueError, ValidationError):
            return None, "rejected", "method_result_bootstrap_counts_invalid"

        sample_count = _source_sample_count(data_payload, self._data_snapshot_bindings)
        raw_n_obs = raw_result.get("n_obs")
        effective_config = raw_result.get("nuisance_config")
        if (
            sample_count is None
            or isinstance(raw_n_obs, bool)
            or not isinstance(raw_n_obs, int)
            or raw_n_obs != sample_count
            or not isinstance(effective_config, Mapping)
        ):
            return None, "rejected", "method_result_sample_binding_invalid"

        try:
            method_profile_fingerprint = _fingerprint_method_request_material(
                job_spec.model_dump(mode="json", exclude_none=True)
            )
        except (OverflowError, TypeError, ValueError):
            return (
                None,
                "rejected",
                "method_work_packet_request_profile_unfingerprintable",
            )

        try:
            evidence_payload = load_json_artifact(store, method_evidence_ref)
            execution_measurement = method_execution_measurement_from_evidence(
                evidence_payload,
                method_fqn=self._method_fqn,
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return None, "unavailable", "method_execution_measurement_unavailable"

        try:
            packet = MethodJobExecutionWorkPacket(
                run_id=run_id,
                evaluation_id=evaluation_id,
                evaluation_attempt_id=attempt_id,
                candidate_ref=candidate_ref,
                benchmark_suite_ref=suite_ref,
                data_snapshot_ref=data_snapshot_ref,
                data_ref=data_ref,
                method_result_ref=method_result_ref,
                method_evidence_ref=method_evidence_ref,
                method_job_key=method_job_key,
                method_fqn=self._method_fqn,
                method_version=self._method_version,
                method_seed=job_spec.seed,
                schema_version="1.4",
                configured_method_params=dict(job_spec.method_params),
                effective_method_config=dict(effective_config),
                candidate_slot_bindings=dict(self._candidate_input_bindings),
                data_slot_bindings=dict(self._data_snapshot_bindings),
                search_method_run_profile=search_method_run_profile,
                search_parameter_values=dict(search_parameter_values),
                method_profile_fingerprint=method_profile_fingerprint,
                actual_sample_count=sample_count,
                bootstrap_execution=work,
                execution_measurement=execution_measurement,
            )
        except (TypeError, ValueError, ValidationError):
            return None, "rejected", "method_work_packet_contract_mismatch"
        try:
            packet_ref = persist_method_job_execution_work_packet(store, packet)
        except (OSError, RuntimeError, TypeError, ValueError):
            return None, "unavailable", "method_work_packet_persistence_failed"
        try:
            read_method_job_execution_work_packet(store, packet_ref)
        except (
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            ValidationError,
        ):
            return (
                packet_ref,
                "rejected",
                "persisted_method_work_packet_failed_fresh_admission",
            )
        return packet_ref, "available", None


def read_method_job_execution_work_packet(
    store: CoreJSONArtifactStore,
    ref: ArtifactRef,
) -> MethodJobExecutionWorkPacket:
    """Fresh-read and reconcile a diagnostic work packet against source CAS artifacts."""
    from .execution_work import (
        MethodDispatchBinding,
        MethodJobExecutionWorkPacket,
        _fingerprint_method_request_material,
        fingerprint_method_input_value,
        method_execution_measurement_from_evidence,
    )

    if ref.kind != "scientist.autotune.method_execution_work_packet":
        raise ValueError("method_work_packet_kind_mismatch")
    packet_manifest = store.get_manifest(ref)
    if (
        packet_manifest.kind != "scientist.autotune.method_execution_work_packet"
        or packet_manifest.artifact_schema is None
        or packet_manifest.artifact_schema.name
        != "polisyos.scientist.methods.autotune.MethodJobExecutionWorkPacket"
        or packet_manifest.artifact_schema.version not in {"1.2", "1.3", "1.4"}
    ):
        raise ValueError("method_work_packet_manifest_mismatch")
    packet = load_model_artifact(store, ref, MethodJobExecutionWorkPacket)
    if not isinstance(packet, MethodJobExecutionWorkPacket):
        raise TypeError("method_work_packet_payload_unavailable")
    if packet_manifest.artifact_schema.version != packet.schema_version:
        raise ValueError("method_work_packet_manifest_mismatch")

    expected_packet_inputs = {
        role: input_ref_from_artifact_ref(source_ref, role=role)
        for role, source_ref in (
            ("candidate", packet.candidate_ref),
            ("benchmark_suite", packet.benchmark_suite_ref),
            ("data_snapshot", packet.data_snapshot_ref),
            ("data", packet.data_ref),
            ("method_result", packet.method_result_ref),
            ("method_evidence", packet.method_evidence_ref),
        )
    }
    packet_inputs = {item.role: item for item in packet_manifest.inputs}
    if (
        len(packet_manifest.inputs) != len(expected_packet_inputs)
        or packet_inputs != expected_packet_inputs
    ):
        raise ValueError("method_work_packet_lineage_mismatch")

    candidate = load_json_artifact(store, packet.candidate_ref)
    if not isinstance(candidate, Mapping) or candidate.get("candidate_status") != "diagnostic_only":
        raise ValueError("method_work_packet_candidate_status_mismatch")
    if packet.schema_version in {"1.3", "1.4"} and packet.search_method_run_profile is not None:
        profile = packet.search_method_run_profile
        if (
            profile is None
            or profile.loop_id != candidate.get("loop_id")
            or profile.suite_ref != packet.benchmark_suite_ref
            or profile.method_fqn != packet.method_fqn
            or profile.method_version != packet.method_version
            or profile.method_seed != packet.method_seed
            or profile.data_snapshot_ref != packet.data_snapshot_ref
            or profile.data_ref != packet.data_ref
            or profile.data_sample_count != packet.actual_sample_count
            or profile.candidate_input_bindings != packet.candidate_slot_bindings
            or profile.data_snapshot_bindings != packet.data_slot_bindings
        ):
            raise ValueError("method_work_packet_search_profile_mismatch")
        actual_search_values = {
            name: candidate[name] for name in profile.search_parameter_bindings if name in candidate
        }
        if (
            set(actual_search_values) != set(profile.search_parameter_bindings)
            or actual_search_values != packet.search_parameter_values
        ):
            raise ValueError("method_work_packet_search_parameter_source_mismatch")
        if not _search_method_parameters_match_run_profile(
            profile=profile,
            candidate=candidate,
            method_params=packet.configured_method_params,
        ):
            raise ValueError("method_work_packet_search_parameter_binding_mismatch")
    snapshot_manifest = store.get_manifest(packet.data_snapshot_ref)
    snapshot = validate_core_model_json_artifact(DataSnapshot, store, packet.data_snapshot_ref)
    if (
        snapshot_manifest.kind != "fabric.data_snapshot"
        or not isinstance(snapshot, DataSnapshot)
        or snapshot.data_ref != packet.data_ref
        or not any(
            item == input_ref_from_artifact_ref(packet.data_ref, role="data_ref")
            for item in snapshot_manifest.inputs
        )
    ):
        raise ValueError("method_work_packet_snapshot_binding_mismatch")
    data_payload = load_json_artifact(store, packet.data_ref)
    if not isinstance(data_payload, Mapping):
        raise ValueError("method_work_packet_data_payload_unavailable")
    source_slot_values: dict[str, Any] = {}
    for slot_name, field_name in packet.candidate_slot_bindings.items():
        if field_name not in candidate:
            raise ValueError("method_work_packet_candidate_slot_source_mismatch")
        source_slot_values[slot_name] = candidate[field_name]
    for slot_name, field_name in packet.data_slot_bindings.items():
        if field_name not in data_payload:
            raise ValueError("method_work_packet_data_slot_source_mismatch")
        source_slot_values[slot_name] = data_payload[field_name]
    if not source_slot_values:
        raise ValueError("method_work_packet_source_slot_bindings_unavailable")
    try:
        expected_input_state_fingerprints = {
            slot_name: fingerprint_method_input_value(value).model_dump(mode="json")
            for slot_name, value in sorted(source_slot_values.items())
        }
    except (TypeError, ValueError) as exc:
        raise ValueError("method_work_packet_source_slot_not_fingerprintable") from exc
    sample_count = _source_sample_count(data_payload, packet.data_slot_bindings)
    if sample_count is None or sample_count != packet.actual_sample_count:
        raise ValueError("method_work_packet_source_sample_mismatch")

    job_spec = JobSpec(
        job_kind="method",
        method_fqn=packet.method_fqn,
        method_version=packet.method_version,
        method_params=packet.configured_method_params,
        input_refs={
            "candidate": packet.candidate_ref,
            "benchmark_suite": packet.benchmark_suite_ref,
            "data_snapshot": packet.data_snapshot_ref,
            "data": packet.data_ref,
        },
        seed=packet.method_seed,
    )
    try:
        observed_method_profile_fingerprint = _fingerprint_method_request_material(
            job_spec.model_dump(mode="json", exclude_none=True)
        )
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError("method_work_packet_request_profile_unfingerprintable") from exc
    if (
        JobKey.from_spec(job_spec).value != packet.method_job_key
        or observed_method_profile_fingerprint != packet.method_profile_fingerprint
    ):
        raise ValueError("method_work_packet_job_profile_mismatch")

    expected_result_inputs = {
        f"input:{name}": input_ref_from_artifact_ref(
            input_ref,
            role=f"input:{name}",
        )
        for name, input_ref in job_spec.input_refs.items()
    }
    result_manifest = store.get_manifest(packet.method_result_ref)
    result_inputs = {item.role: item for item in result_manifest.inputs}
    if (
        not result_manifest.kind.startswith("scientist.method_result.")
        or len(result_manifest.inputs) != len(expected_result_inputs)
        or result_inputs != expected_result_inputs
    ):
        raise ValueError("method_work_packet_result_lineage_mismatch")

    evidence_manifest = store.get_manifest(packet.method_evidence_ref)
    evidence_payload = load_json_artifact(store, packet.method_evidence_ref)
    if not isinstance(evidence_payload, Mapping):
        raise ValueError("method_work_packet_evidence_binding_mismatch")
    try:
        evidence_result_ref = ArtifactRef.model_validate(evidence_payload.get("method_result_ref"))
    except (TypeError, ValueError, ValidationError) as exc:
        raise ValueError("method_work_packet_evidence_binding_mismatch") from exc
    if (
        evidence_manifest.kind != "scientist.method_evidence"
        or len(evidence_manifest.inputs) != 1
        or evidence_manifest.inputs[0]
        != input_ref_from_artifact_ref(packet.method_result_ref, role="method_result")
        or evidence_result_ref != packet.method_result_ref
        or evidence_payload.get("authority_purpose") != "method_execution"
        or evidence_payload.get("result_ref") != str(packet.method_result_ref.artifact_id)
        or evidence_payload.get("method_fqn") != packet.method_fqn
    ):
        raise ValueError("method_work_packet_evidence_binding_mismatch")
    raw_dispatch_binding = evidence_payload.get("method_dispatch_binding")
    if evidence_payload.get("method_dispatch_binding_status") != "recomputed" or not isinstance(
        raw_dispatch_binding, Mapping
    ):
        raise ValueError("method_work_packet_dispatch_binding_unavailable")
    try:
        dispatch_binding = MethodDispatchBinding.model_validate(raw_dispatch_binding)
    except (TypeError, ValueError, ValidationError) as exc:
        raise ValueError("method_work_packet_dispatch_binding_invalid") from exc
    expected_dispatch_input_refs = job_spec.input_refs
    selected_input_manifests = {
        name: store.get_manifest(input_ref) for name, input_ref in job_spec.input_refs.items()
    }
    expected_dispatch_input_schemas = {
        name: manifest.artifact_schema for name, manifest in selected_input_manifests.items()
    }
    try:
        expected_method_params_fingerprint = _fingerprint_method_request_material(
            packet.configured_method_params
        )
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError("method_work_packet_dispatch_params_unfingerprintable") from exc
    if (
        dispatch_binding.method_fqn != packet.method_fqn
        or dispatch_binding.method_version != packet.method_version
        or dispatch_binding.method_seed != packet.method_seed
        or dispatch_binding.method_params_fingerprint != expected_method_params_fingerprint
        or dispatch_binding.input_refs != expected_dispatch_input_refs
        or dispatch_binding.input_schemas != expected_dispatch_input_schemas
        or {
            slot_name: value.model_dump(mode="json")
            for slot_name, value in dispatch_binding.input_state_fingerprints.items()
        }
        != expected_input_state_fingerprints
    ):
        raise ValueError("method_work_packet_dispatch_binding_mismatch")

    if packet.schema_version == "1.4":
        try:
            observed_measurement = method_execution_measurement_from_evidence(
                evidence_payload,
                method_fqn=packet.method_fqn,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("method_work_packet_execution_measurement_unavailable") from exc
        if observed_measurement != packet.execution_measurement:
            raise ValueError("method_work_packet_execution_measurement_mismatch")

    method_result = load_json_artifact(store, packet.method_result_ref)
    if not isinstance(method_result, Mapping) or not isinstance(
        method_result.get("result"), Mapping
    ):
        raise ValueError("method_work_packet_result_payload_unavailable")
    result_body = method_result["result"]
    from polisyos.foundry.methods import (
        BootstrapExecutionWork,
    )

    observed_work = BootstrapExecutionWork.model_validate(result_body.get("bootstrap_execution"))
    packet_work = BootstrapExecutionWork.model_validate(packet.bootstrap_execution)
    raw_n_obs = result_body.get("n_obs")
    effective_config = result_body.get("nuisance_config")
    if (
        observed_work != packet_work
        or isinstance(raw_n_obs, bool)
        or raw_n_obs != packet.actual_sample_count
        or not isinstance(effective_config, Mapping)
        or dict(effective_config) != packet.effective_method_config
    ):
        raise ValueError("method_work_packet_result_measurement_mismatch")
    return packet


def _search_work_packet_admission_failure(
    *,
    store: CoreJSONArtifactStore,
    evaluation: BenchmarkEvaluation,
    evaluator: MethodJobBenchmarkEvaluator | None,
    candidate_ref: ArtifactRef,
    suite_ref: ArtifactRef,
    policy: PromotionPolicy,
    context: Mapping[str, Any],
    run_id: str,
    evaluation_id: str,
    evaluation_attempt_id: str,
) -> str | None:
    """Reconcile a claimed Search score with its current source-bound MethodJob."""
    if (
        evaluation.execution_work_packet_status != "available"
        or evaluation.execution_work_packet_ref is None
    ):
        return evaluation.execution_work_packet_note or "search_work_packet_not_available"
    if (
        evaluation.candidate_ref != candidate_ref
        or evaluation.loop_id != policy.loop_id
        or evaluation.method_result_ref is None
        or evaluation.method_evidence_ref is None
        or evaluation.method_job_key is None
    ):
        return "search_work_packet_evaluation_binding_mismatch"

    try:
        work_packet = read_method_job_execution_work_packet(
            store, evaluation.execution_work_packet_ref
        )
        raw_snapshot_ref = context.get("data_snapshot_ref")
        if raw_snapshot_ref is None:
            return "search_work_packet_context_snapshot_unavailable"
        expected_snapshot_ref = (
            raw_snapshot_ref
            if isinstance(raw_snapshot_ref, ArtifactRef)
            else ArtifactRef.model_validate(raw_snapshot_ref)
        )
        suite = load_model_artifact(store, suite_ref, BenchmarkSuite)
        if not isinstance(suite, BenchmarkSuite):
            return "search_work_packet_suite_unavailable"
        if (
            work_packet.candidate_ref != candidate_ref
            or work_packet.benchmark_suite_ref != suite_ref
            or work_packet.method_result_ref != evaluation.method_result_ref
            or work_packet.method_evidence_ref != evaluation.method_evidence_ref
            or work_packet.method_job_key != evaluation.method_job_key
            or work_packet.run_id != run_id
            or work_packet.evaluation_id != evaluation_id
            or work_packet.evaluation_attempt_id != evaluation_attempt_id
            or work_packet.data_snapshot_ref != expected_snapshot_ref
            or evaluation.suite_id != suite.suite_id
            or evaluation.suite_version != suite.suite_version
        ):
            return "search_work_packet_evaluation_binding_mismatch"

        if evaluator is not None:
            expected_seed = context.get("method_job_seed", evaluator._seed)
            if isinstance(expected_seed, bool) or not isinstance(expected_seed, int):
                return "search_work_packet_request_seed_unavailable"
            if (
                work_packet.method_fqn != evaluator._method_fqn
                or work_packet.method_version != evaluator._method_version
                or work_packet.method_seed != expected_seed
                or work_packet.candidate_slot_bindings != evaluator._candidate_input_bindings
                or work_packet.data_slot_bindings != evaluator._data_snapshot_bindings
            ):
                return "search_work_packet_method_request_mismatch"
            if evaluator._search_parameter_bindings:
                candidate_payload = load_json_artifact(store, candidate_ref)
                run_profile = _search_method_run_profile_from_context(context)
                if (
                    not isinstance(candidate_payload, Mapping)
                    or run_profile is None
                    or work_packet.search_method_run_profile != run_profile
                    or not _search_method_run_profile_matches_evaluator(
                        profile=run_profile,
                        evaluator=evaluator,
                        suite_ref=suite_ref,
                        policy=policy,
                        loop_id=policy.loop_id,
                        method_seed=expected_seed,
                        data_snapshot_ref=expected_snapshot_ref,
                        data_ref=work_packet.data_ref,
                        data_sample_count=work_packet.actual_sample_count,
                    )
                    or not _search_method_parameters_match_run_profile(
                        profile=run_profile,
                        candidate=candidate_payload,
                        method_params=work_packet.configured_method_params,
                    )
                ):
                    return "search_work_packet_method_request_mismatch"
            elif (
                work_packet.configured_method_params != evaluator._method_params
                or work_packet.search_method_run_profile is not None
                or work_packet.search_parameter_values
            ):
                return "search_work_packet_method_request_mismatch"

        method_output = load_json_artifact(store, work_packet.method_result_ref)
        if not isinstance(method_output, Mapping):
            return "search_work_packet_method_result_unavailable"
        metric_output = method_output.get("result")
        metric_source = metric_output if isinstance(metric_output, Mapping) else method_output
        reported_value = evaluation.primary_value(
            split=policy.compare_split,
            metric=policy.primary_metric,
        )
        if reported_value is not None and isfinite(reported_value):
            raw_metric = metric_source.get(policy.primary_metric)
            source_units = metric_source.get("metric_units")
            source_unit = (
                source_units.get(policy.primary_metric)
                if isinstance(source_units, Mapping)
                else None
            )
            if isinstance(raw_metric, bool) or raw_metric is None:
                return "search_work_packet_metric_binding_mismatch"
            actual_value = float(raw_metric)
            if (
                not isfinite(actual_value)
                or actual_value != reported_value
                or source_unit != policy.unit
                or evaluation.metadata.get("metric_unit") != source_unit
            ):
                return "search_work_packet_metric_binding_mismatch"
    except (
        KeyError,
        OSError,
        OverflowError,
        RuntimeError,
        TypeError,
        ValueError,
        ValidationError,
    ):
        return "search_work_packet_cas_admission_failed"
    return None


def _search_method_run_profile_from_context(
    context: Mapping[str, Any],
) -> SearchMethodRunProfile | None:
    """Parse the runner-owned Search → MethodJob basis without trusting caller shape."""
    raw_profile = context.get("_search_method_run_profile")
    if isinstance(raw_profile, SearchMethodRunProfile):
        return raw_profile
    if not isinstance(raw_profile, Mapping):
        return None
    try:
        return SearchMethodRunProfile.model_validate(raw_profile)
    except (TypeError, ValueError, ValidationError):
        return None


def _search_method_run_profile_matches_evaluator(
    *,
    profile: SearchMethodRunProfile | None,
    evaluator: MethodJobBenchmarkEvaluator,
    suite_ref: ArtifactRef,
    policy: PromotionPolicy,
    loop_id: str,
    method_seed: int,
    data_snapshot_ref: ArtifactRef | None,
    data_ref: ArtifactRef | None,
    data_sample_count: int | None,
) -> bool:
    """Reconcile a run profile with the evaluator's fixed request and exact data basis."""
    return (
        profile is not None
        and profile.schema_version == "2"
        and profile.loop_id == loop_id
        and profile.suite_ref == suite_ref
        and profile.method_fqn == evaluator._method_fqn
        and profile.method_version == evaluator._method_version
        and profile.method_params_fingerprint
        == _search_source_fingerprint(evaluator._method_params)
        and profile.candidate_input_bindings == evaluator._candidate_input_bindings
        and profile.data_snapshot_bindings == evaluator._data_snapshot_bindings
        and profile.search_parameter_bindings == evaluator._search_parameter_bindings
        and profile.data_snapshot_ref == data_snapshot_ref
        and profile.data_ref == data_ref
        and profile.data_sample_count == data_sample_count
        and profile.method_seed == method_seed
        and profile.primary_metric == policy.primary_metric
        and profile.direction == policy.direction.value
        and profile.split == evaluator._split.value
        and profile.unit == policy.unit
    )


def _build_search_parameter_profile(
    *,
    evaluator: MethodJobBenchmarkEvaluator,
    generator: Any,
) -> tuple[list[SearchGPFitBound], str] | None:
    """Resolve declared SearchSpace dimensions to dynamic parameters of the current ABI."""
    bindings = evaluator._search_parameter_bindings
    if not bindings:
        return [], ""
    search_space = getattr(generator, "_search_space", None)
    raw_bounds = getattr(search_space, "bounds", None)
    if not isinstance(raw_bounds, list) or not raw_bounds:
        return None
    bounds_by_name = {getattr(bound, "name", None): bound for bound in raw_bounds}
    if len(bounds_by_name) != len(raw_bounds) or not set(bindings).issubset(bounds_by_name):
        return None
    if set(bindings.values()) & set(evaluator._method_params):
        return None
    try:
        from polisyos.foundry.methods import MethodRegistry

        signature = MethodRegistry.get_instance().get_signature(evaluator._method_fqn)
        if (
            signature is None
            or signature.fqn != evaluator._method_fqn
            or signature.version != evaluator._method_version
        ):
            return None
        parameters = {parameter.name: parameter for parameter in signature.parameters}
        profile_bounds: list[SearchGPFitBound] = []
        for search_name, method_name in sorted(bindings.items()):
            bound = bounds_by_name[search_name]
            parameter = parameters.get(method_name)
            raw_dtype = getattr(getattr(bound, "dtype", None), "value", None)
            lower = getattr(bound, "lower", None)
            upper = getattr(bound, "upper", None)
            if parameter is None or parameter.is_static:
                return None
            if type(parameter.default) is int:
                integer_parameter = True
            elif type(parameter.default) is float:
                integer_parameter = False
            else:
                return None
            if type(lower) is int:
                lower_value: int | float = lower
            elif type(lower) is float:
                lower_value = lower
            else:
                return None
            if type(upper) is int:
                upper_value: int | float = upper
            elif type(upper) is float:
                upper_value = upper
            else:
                return None
            if not isfinite(float(lower_value)) or not isfinite(float(upper_value)):
                return None
            if lower_value >= upper_value or getattr(bound, "categories", None) is not None:
                return None
            if raw_dtype == "integer":
                dtype: Literal["integer", "continuous", "log_continuous"] = "integer"
            elif raw_dtype == "continuous":
                dtype = "continuous"
            elif raw_dtype == "log_continuous":
                dtype = "log_continuous"
            else:
                return None
            if integer_parameter:
                if (
                    dtype != "integer"
                    or not float(lower_value).is_integer()
                    or not float(upper_value).is_integer()
                ):
                    return None
            elif dtype not in {"continuous", "log_continuous"}:
                return None
            declared_lower, declared_upper = parameter.bounds
            if (declared_lower is not None and lower_value < declared_lower) or (
                declared_upper is not None and upper_value > declared_upper
            ):
                return None
            profile_bounds.append(
                SearchGPFitBound(
                    name=search_name,
                    lower=lower_value,
                    upper=upper_value,
                    dtype=dtype,
                    log_scale=bool(getattr(bound, "log_scale", False)),
                    categories=None,
                )
            )
        return profile_bounds, signature.abi_digest()
    except (AttributeError, TypeError, ValueError, OverflowError, ValidationError):
        return None


def _build_search_method_run_profile(
    *,
    store: CoreJSONArtifactStore,
    generator: Any,
    spec: SearchLoopSpec,
    suite_ref: ArtifactRef,
    context: Mapping[str, Any],
    context_fingerprint: str | None = None,
) -> SearchMethodRunProfile | None:
    """Resolve the exact method, data, objective, and search basis for one run."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.scientist.methods.search.strategies.space import SearchSpace as NativeSearchSpace

    from .bayesian_generator import SearchSpace

    evaluator = spec.benchmark_evaluator
    search_space = getattr(generator, "_search_space", None)
    native_space = search_space._native if isinstance(search_space, SearchSpace) else search_space
    if context_fingerprint is None:
        context_fingerprint = getattr(generator, "_search_run_context_fingerprint", None)
    objective_fn = getattr(generator, "_objective_profile_fingerprint", None)
    if (
        type(evaluator) is not MethodJobBenchmarkEvaluator
        or not isinstance(native_space, NativeSearchSpace)
        or not callable(objective_fn)
        or not isinstance(context_fingerprint, str)
        or not context_fingerprint
    ):
        return None
    split = _search_method_split_label(evaluator._split)
    if split is None:
        return None
    search_space_fingerprint = native_space.sobol_space_fingerprint()
    objective_fingerprint = objective_fn(unit=spec.promotion_policy.unit)
    method_seed = context.get("method_job_seed", evaluator._seed)
    if (
        isinstance(method_seed, bool)
        or not isinstance(method_seed, int)
        or objective_fingerprint is None
    ):
        return None
    data_snapshot_ref: ArtifactRef | None = None
    data_ref: ArtifactRef | None = None
    data_sample_count: int | None = None
    if evaluator._data_snapshot_bindings:
        try:
            suite = load_model_artifact(store, suite_ref, BenchmarkSuite)
            if not isinstance(suite, BenchmarkSuite):
                return None
            data_snapshot_ref = suite.data_snapshot_ref
            data_ref = _methodjob_suite_source_data_ref(store, suite_ref, suite)
            if data_snapshot_ref is None or data_ref is None:
                return None
            raw_context_snapshot_ref = context.get("data_snapshot_ref")
            if raw_context_snapshot_ref is not None:
                context_snapshot_ref = (
                    raw_context_snapshot_ref
                    if isinstance(raw_context_snapshot_ref, ArtifactRef)
                    else ArtifactRef.model_validate(raw_context_snapshot_ref)
                )
                if context_snapshot_ref != data_snapshot_ref:
                    return None
            if data_snapshot_ref.manifest_profile_sha256 is None:
                return None
            snapshot_manifest = store.get_manifest(data_snapshot_ref)
            snapshot = validate_core_model_json_artifact(DataSnapshot, store, data_snapshot_ref)
            if snapshot.data_ref != data_ref:
                return None
            if data_ref.manifest_profile_sha256 is None:
                return None
            if (
                snapshot_manifest.kind != "fabric.data_snapshot"
                or not _search_source_manifest_input_matches(
                    snapshot_manifest, "data_ref", data_ref
                )
            ):
                return None
            data_payload = load_core_json_artifact(store, data_ref)
            if not isinstance(data_payload, Mapping):
                return None
            data_sample_count = _source_sample_count(
                data_payload, evaluator._data_snapshot_bindings
            )
            if data_sample_count is None:
                return None
        except (
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            ValidationError,
        ):
            return None
    method_params_fingerprint = _search_source_fingerprint(dict(evaluator._method_params))
    if method_params_fingerprint is None:
        return None
    parameter_profile = _build_search_parameter_profile(evaluator=evaluator, generator=generator)
    if parameter_profile is None:
        return None
    parameter_bounds, method_signature_abi_digest = parameter_profile
    has_parameter_bindings = bool(evaluator._search_parameter_bindings)
    try:
        return SearchMethodRunProfile(
            schema_version="2" if has_parameter_bindings else "1",
            loop_id=spec.loop_id,
            suite_ref=suite_ref,
            method_fqn=evaluator._method_fqn,
            method_version=evaluator._method_version,
            method_params_fingerprint=method_params_fingerprint,
            candidate_input_bindings=dict(evaluator._candidate_input_bindings),
            data_snapshot_bindings=dict(evaluator._data_snapshot_bindings),
            search_parameter_bindings=dict(evaluator._search_parameter_bindings),
            search_parameter_bounds=parameter_bounds,
            method_signature_abi_digest=(
                method_signature_abi_digest if has_parameter_bindings else None
            ),
            data_snapshot_ref=data_snapshot_ref,
            data_ref=data_ref,
            data_sample_count=data_sample_count,
            method_seed=method_seed,
            primary_metric=spec.promotion_policy.primary_metric,
            direction=spec.promotion_policy.direction.value,
            split=split,
            unit=spec.promotion_policy.unit,
            search_space_fingerprint=search_space_fingerprint,
            context_fingerprint=context_fingerprint,
            objective_fingerprint=objective_fingerprint,
        )
    except (TypeError, ValueError, ValidationError):
        return None


def _persist_search_benchmark_evaluation(
    store: ArtifactStore,
    evaluation: BenchmarkEvaluation,
    *,
    suite_ref: ArtifactRef,
    compute_receipt_ref: ArtifactRef | None = None,
) -> ArtifactRef:
    """Persist an evaluation with its exact selected producer source edges."""
    inputs = _benchmark_evaluation_input_refs(evaluation, suite_ref=suite_ref)
    if compute_receipt_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(compute_receipt_ref, role="method_job_compute_receipt")
        )
    return store.put_json(
        evaluation,
        ArtifactWriteOptions(
            kind=_benchmark_evaluation_artifact_kind(evaluation.loop_id),
            media_type="application/json",
            schema=SchemaInfo(
                name=_BENCHMARK_EVALUATION_SCHEMA_NAME,
                version=evaluation.suite_version,
            ),
            producer=ProducerInfo(
                component="polisyos.scientist.methods.autotune.benchmark_evaluator",
                version="2.0",
            ),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _persist_execution_plan_search_ledger(
    store: CoreJSONArtifactStore,
    result: SearchResult,
    *,
    context: Mapping[str, Any],
    evaluation_budget: int,
) -> tuple[ArtifactRef, Any]:
    """Persist and cold-read the observed execution-plan search trace.

    The runtime history supplies only candidates actually proposed in this run.
    They are recorded as an observed set, never as the complete generator space.
    """
    from polisyos.core.contracts import (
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
    from polisyos.scientist.methods.research_dag import (
        load_execution_plan_search_ledger,
        persist_execution_plan_search_ledger,
    )

    def selected_source(
        *,
        model_cls: type[Any],
        ref_cls: type[Any],
        value_keys: tuple[str, ...],
        ref_keys: tuple[str, ...],
    ) -> tuple[Any | None, Any | None]:
        supplied_value = next((context[key] for key in value_keys if key in context), None)
        raw_ref = next((context[key] for key in ref_keys if key in context), None)
        try:
            ref = raw_ref if isinstance(raw_ref, ref_cls) else ref_cls.model_validate(raw_ref)
        except (TypeError, ValueError):
            return None, None
        if ref.manifest_profile_sha256 is None:
            return None, None
        selected_value = load_model_artifact(store, ref, model_cls)
        if supplied_value is not None and supplied_value != selected_value:
            raise ValueError("execution_plan_search_context_source_differs_from_selected_ref")
        return selected_value, ref

    base_plan, base_plan_ref = selected_source(
        model_cls=ExecutionPlan,
        ref_cls=ExecutionPlanRef,
        value_keys=("baseline_execution_plan", "execution_plan"),
        ref_keys=("baseline_execution_plan_ref", "execution_plan_ref"),
    )
    catalog, catalog_ref = selected_source(
        model_cls=MethodCatalogSnapshot,
        ref_cls=MethodCatalogSnapshotRef,
        value_keys=("catalog_snapshot", "method_catalog_snapshot"),
        ref_keys=("catalog_snapshot_ref", "method_catalog_snapshot_ref"),
    )
    preflight, preflight_ref = selected_source(
        model_cls=PreflightReport,
        ref_cls=PreflightReportRef,
        value_keys=("preflight_report",),
        ref_keys=("preflight_report_ref",),
    )

    configs_by_id: dict[str, ExecutionPlanSearchConfig] = {}
    outcomes_by_id: dict[str, ExecutionPlanSearchCandidateOutcome] = {}
    occurrence_counts: dict[str, int] = {}
    unresolved_occurrences: dict[str, int] = {}
    evaluation_counts_by_id: dict[str, int] = {}
    evidence_pairs_by_id: dict[str, list[tuple[ArtifactRef, ArtifactRef]]] = {}
    evidence_pair_keys_by_id: dict[str, set[tuple[Any, Any]]] = {}
    for iteration in result.history:
        try:
            config = ExecutionPlanSearchConfig.model_validate(iteration.candidate)
        except (TypeError, ValueError) as exc:
            raise ValueError("execution_plan_search_history_candidate_invalid") from exc
        candidate_id = execution_plan_search_candidate_id(config)
        configs_by_id.setdefault(candidate_id, config)
        occurrence_counts[candidate_id] = occurrence_counts.get(candidate_id, 0) + 1

        stage_b = iteration.stage_b_result
        metadata = stage_b.get("metadata") if isinstance(stage_b, Mapping) else None
        raw_evaluation_ref = (
            metadata.get("evaluation_artifact_ref") if isinstance(metadata, Mapping) else None
        )
        if raw_evaluation_ref is None and iteration.evaluation_ref is not None:
            raw_evaluation_ref = iteration.evaluation_ref
        try:
            evaluation_ref = (
                raw_evaluation_ref
                if isinstance(raw_evaluation_ref, ArtifactRef)
                else ArtifactRef.model_validate(raw_evaluation_ref)
            )
        except (TypeError, ValueError):
            evaluation_ref = None

        if evaluation_ref is None or evaluation_ref.manifest_profile_sha256 is None:
            unresolved_occurrences[candidate_id] = unresolved_occurrences.get(candidate_id, 0) + 1
            continue

        evaluation = load_model_artifact(store, evaluation_ref, BenchmarkEvaluation)
        if evaluation.loop_id != "execution_plan":
            raise ValueError("execution_plan_search_evaluation_loop_mismatch")
        candidate_ref = evaluation.candidate_ref
        if candidate_ref.manifest_profile_sha256 is None:
            unresolved_occurrences[candidate_id] = unresolved_occurrences.get(candidate_id, 0) + 1
            continue
        stored_config = load_model_artifact(store, candidate_ref, ExecutionPlanSearchConfig)
        if stored_config != config:
            raise ValueError("execution_plan_search_evaluation_candidate_mismatch")
        evaluation_counts_by_id[candidate_id] = evaluation_counts_by_id.get(candidate_id, 0) + 1
        pair_key = (
            artifact_ref_identity_key(candidate_ref),
            artifact_ref_identity_key(evaluation_ref),
        )
        seen_pairs = evidence_pair_keys_by_id.setdefault(candidate_id, set())
        if pair_key not in seen_pairs:
            seen_pairs.add(pair_key)
            evidence_pairs_by_id.setdefault(candidate_id, []).append(
                (candidate_ref, evaluation_ref)
            )

    if not configs_by_id:
        raise ValueError("execution_plan_search_history_empty")
    for candidate_id in configs_by_id:
        evidence_pairs = evidence_pairs_by_id.get(candidate_id, [])
        if evidence_pairs:
            count = occurrence_counts[candidate_id]
            unresolved_count = unresolved_occurrences.get(candidate_id, 0)
            reason = None
            if count > 1 or unresolved_count:
                reason = (
                    f"observed_occurrences={count}; unresolved_occurrences={unresolved_count}; "
                    f"unique_selected_evaluation_pairs={len(evidence_pairs)}"
                )
            outcomes_by_id[candidate_id] = ExecutionPlanSearchCandidateOutcome(
                status="evaluated",
                reason=reason,
                evaluation_count=evaluation_counts_by_id[candidate_id],
                candidate_ref=evidence_pairs[-1][0],
                additional_candidate_refs=tuple(pair[0] for pair in evidence_pairs[:-1]),
                evaluation_ref=evidence_pairs[-1][1],
                additional_evaluation_refs=tuple(pair[1] for pair in evidence_pairs[:-1]),
            )
        else:
            outcomes_by_id[candidate_id] = ExecutionPlanSearchCandidateOutcome(
                status="frontier",
                reason="selected_evaluation_reference_unavailable",
            )

    selected_candidate_id = None
    if result.best_candidate is not None:
        try:
            selected_config = ExecutionPlanSearchConfig.model_validate(result.best_candidate)
        except (TypeError, ValueError):
            selected_config = None
        if selected_config is not None:
            candidate_id = execution_plan_search_candidate_id(selected_config)
            if (
                candidate_id in outcomes_by_id
                and outcomes_by_id[candidate_id].status == "evaluated"
            ):
                selected_candidate_id = candidate_id

    stop_detail = result.stopping_reason
    normalized_stop_detail = stop_detail.casefold() if isinstance(stop_detail, str) else ""
    observed_budget_stop = any(
        marker in normalized_stop_detail
        for marker in (
            "maximum iterations (",
            "hard iteration limit (",
            "search_evaluation_attempt_limit_reached",
        )
    )
    stop_reason = (
        "evaluation_budget_reached"
        if evaluation_budget >= 0
        and result.iterations_completed >= evaluation_budget
        and observed_budget_stop
        else "open_generation"
    )
    ledger = build_execution_plan_search_ledger(
        ledger_id=f"execution-plan-search:{result.search_id}",
        run_id=result.search_id,
        candidate_configs=tuple(configs_by_id.values()),
        candidate_outcomes=outcomes_by_id,
        base_execution_plan=base_plan,
        base_execution_plan_ref=base_plan_ref,
        catalog_snapshot=catalog,
        catalog_snapshot_ref=catalog_ref,
        preflight_report=preflight,
        preflight_report_ref=preflight_ref,
        evaluation_budget=evaluation_budget,
        selected_candidate_id=selected_candidate_id,
        candidate_denominator_scope="observed_only",
        stop_reason=stop_reason,
        stop_detail=stop_detail,
    )
    ledger_ref = persist_execution_plan_search_ledger(store, ledger)
    readback = load_execution_plan_search_ledger(store, ledger_ref)
    if readback != ledger:
        raise ValueError("execution_plan_search_ledger_cold_readback_mismatch")
    return ledger_ref, ledger


def _persist_execution_plan_search_audit(
    store: CoreJSONArtifactStore,
    search_ledger_ref: ArtifactRef,
    expected_ledger: Any,
) -> tuple[ArtifactRef, Any]:
    """Project the persisted search ledger into a ResearchDAG sidecar and cold-read it."""
    from polisyos.scientist.methods.research_dag import (
        ResearchDAGArtifact,
        ResearchDAGBuilder,
        ResearchNodeType,
        load_execution_plan_search_ledger,
        load_research_dag,
        persist_research_dag,
        project_execution_plan_search_ledger_to_research_audit,
    )

    ledger = load_execution_plan_search_ledger(store, search_ledger_ref)
    if ledger != expected_ledger:
        raise ValueError("execution_plan_search_audit_source_changed_after_ledger_readback")

    workflow_id = "autotune.execution_plan_search"
    audit = project_execution_plan_search_ledger_to_research_audit(
        ledger,
        search_ledger_ref=search_ledger_ref,
        workflow_id=workflow_id,
    )
    builder = ResearchDAGBuilder(run_id=ledger.run_id, workflow_id=workflow_id)
    builder.add_node(
        node_type=ResearchNodeType.PLAN,
        node_id=f"search-ledger:{ledger.ledger_id}",
        producer="polisyos.scientist.methods.autotune.runtime",
        summary="Record the bounded execution-plan search and its observed frontier.",
        artifact_refs=[search_ledger_ref],
        safety_labels=["candidate_only"],
        metadata={
            "authority_purpose": ledger.authority_purpose,
            "completion_status": ledger.completion_status,
            "selection_status": ledger.selection_status,
        },
    )
    base_dag = builder.artifact()
    dag_payload = base_dag.model_dump(mode="json")
    dag_payload["search_ledger_audits"] = [audit.model_dump(mode="json")]
    research_dag = ResearchDAGArtifact.model_validate(dag_payload)

    research_dag_ref = persist_research_dag(store, research_dag)
    if research_dag_ref.manifest_profile_sha256 is None:
        raise ValueError("execution_plan_search_audit_profile_not_established")
    readback = load_research_dag(store, research_dag_ref)
    if readback != research_dag or readback.search_ledger_audits != [audit]:
        raise ValueError("execution_plan_search_audit_cold_readback_mismatch")
    return research_dag_ref, audit


def _is_method_job_benchmark_evaluator(
    evaluator: BenchmarkedEvaluator,
) -> TypeGuard[MethodJobBenchmarkEvaluator]:
    """Narrow an evaluator without admitting subclasses to protected provenance paths."""
    return type(evaluator) is MethodJobBenchmarkEvaluator


def _bind_paid_methodjob_run_context(
    executor: PaidMethodJobExecutor,
    context: dict[str, Any],
    *,
    configured_seed: int,
) -> None:
    """Bind the ordinary MethodJob run and seed before paid dispatch."""
    run_id = executor.run_binding.run_id
    requested_run_id = context.get("run_id")
    if requested_run_id is not None and requested_run_id != run_id:
        raise ValueError("methodjob_compute_run_binding_conflict")
    requested_seed = context.get("method_job_seed", configured_seed)
    if type(requested_seed) is not int or requested_seed != configured_seed:
        raise ValueError("methodjob_compute_seed_override_requires_replica")
    context["run_id"] = run_id


def _search_method_split_label(
    split: BenchmarkSplit,
) -> Literal["selection", "holdout"] | None:
    """Return the profile schema's supported split label, preserving unsupported state."""
    if split is BenchmarkSplit.SELECTION:
        return "selection"
    if split is BenchmarkSplit.HOLDOUT:
        return "holdout"
    return None


def _declares_mutation_field(codec: MutationCodec, name: str) -> bool:
    if not isinstance(codec, PydanticMutationCodec):
        return False
    for field_name, field in codec._model_cls.model_fields.items():
        alias = field.validation_alias
        if field_name == name or alias == name:
            return True
        if isinstance(alias, AliasPath) and alias.path[0] == name:
            return True
        if isinstance(alias, AliasChoices) and any(
            path[0] == name for path in alias.convert_to_aliases()
        ):
            return True
    return False


def _candidate_sentinel_role(
    candidate: dict[str, Any], *, issued: bool
) -> SearchSentinelRole | None:
    if SENTINEL_METADATA_KEY not in candidate:
        if issued:
            raise ValueError("search_sentinel_role_invalid")
        return None
    marker = extract_sentinel_metadata(candidate)
    if marker is None:
        raise ValueError("search_sentinel_role_invalid")
    if not issued:
        raise ValueError("search_sentinel_role_unissued")
    return SearchSentinelRole.model_validate(
        {key: marker[key] for key in SearchSentinelRole.model_fields if key in marker}
    )


def _is_legacy_bayesian_profile_marker(metadata: Any) -> bool:
    """Recognize the historical compatibility hint without admitting a source receipt."""
    return (
        isinstance(metadata, dict)
        and set(metadata) == {"candidate_id", "warm_start_compatibility"}
        and isinstance(metadata["candidate_id"], str)
        and bool(metadata["candidate_id"].strip())
        and isinstance(metadata["warm_start_compatibility"], dict)
    )


def _complete_search_gp_uncertainty_profile_fields(
    profile: BayesianSourceProfile,
) -> tuple[str, str, str, str, int, str, str]:
    """Require every source fact used by a persisted native-GP uncertainty receipt."""
    optimizer_fqn = profile.optimizer_fqn
    if not isinstance(optimizer_fqn, str) or not optimizer_fqn.strip():
        raise ValueError("native GP optimizer identity is incomplete")
    optimizer_config_fingerprint = profile.optimizer_config_fingerprint
    if (
        not isinstance(optimizer_config_fingerprint, str)
        or not optimizer_config_fingerprint.strip()
    ):
        raise ValueError("native GP optimizer configuration is incomplete")
    search_space_fingerprint = profile.search_space_fingerprint
    if not isinstance(search_space_fingerprint, str) or not search_space_fingerprint.strip():
        raise ValueError("native GP search space is incomplete")
    training_corpus_fingerprint = profile.training_corpus_fingerprint
    if not isinstance(training_corpus_fingerprint, str) or not training_corpus_fingerprint.strip():
        raise ValueError("native GP training corpus is incomplete")
    training_observation_count = profile.training_observation_count
    if (
        isinstance(training_observation_count, bool)
        or not isinstance(training_observation_count, int)
        or training_observation_count < 1
    ):
        raise ValueError("native GP training observation count is incomplete")
    context_fingerprint = profile.context_fingerprint
    if not isinstance(context_fingerprint, str) or not context_fingerprint.strip():
        raise ValueError("native GP context fingerprint is incomplete")
    objective_fingerprint = profile.objective_fingerprint
    if not isinstance(objective_fingerprint, str) or not objective_fingerprint.strip():
        raise ValueError("native GP objective fingerprint is incomplete")
    return (
        optimizer_fqn,
        optimizer_config_fingerprint,
        search_space_fingerprint,
        training_corpus_fingerprint,
        training_observation_count,
        context_fingerprint,
        objective_fingerprint,
    )


class SearchLoopRunner:
    """Search loop runner public type."""

    def __init__(
        self,
        *,
        store: CoreJSONArtifactStore | None = None,
        registry: ChampionRegistry | None = None,
    ) -> None:
        selected_store = store if store is not None else _default_core_json_store()
        normalized_store = with_ambient_ownership_enforcement_if_supported(selected_store)
        if not _is_core_json_artifact_store(normalized_store):
            raise TypeError("SearchLoopRunner requires a tenant-safe Core JSON artifact store")
        self._store = normalized_store
        self._registry = registry or ChampionRegistry(store=self._store)

    def evaluate_replica(
        self,
        spec: SearchLoopSpec,
        *,
        suite_ref: ArtifactRef,
        intent_ref: ArtifactRef,
        context: dict[str, Any] | None = None,
        mode: Literal["replay", "measure"] = "replay",
    ) -> ArtifactRef:
        """Publish one explicitly selected repeat on the configured paid MethodJob owner.

        Args:
            spec: The original configured native Search measurement basis.
            suite_ref: The exact selected benchmark suite.
            intent_ref: The selected repeat of an existing observation.
            context: The unchanged Search context of the original observation.
            mode: Replay a settled observation or request one authorized dispatch.

        Returns:
            The exact selected candidate-grade BenchmarkEvaluation reference.
        """
        from .bayesian_generator import BayesianCandidateGenerator
        from .search_replica import _publish_selected_search_replica

        if mode not in ("replay", "measure"):
            raise ValueError("search_replica_mode_invalid")
        evaluator = spec.benchmark_evaluator
        if not _is_method_job_benchmark_evaluator(evaluator):
            raise ValueError("search_replica_methodjob_evaluator_required")
        executor = evaluator._paid_methodjob_executor
        if executor is None:
            raise ValueError("search_replica_paid_owner_required")
        generator = spec.candidate_generator
        wrapped = _sentinel_wrapped_source(generator)
        if type(wrapped) is BayesianCandidateGenerator:
            generator = wrapped
        if type(generator) is not BayesianCandidateGenerator:
            raise ValueError("search_replica_native_profile_required")
        search_context = dict(context or {})
        _bind_paid_methodjob_run_context(
            executor, dict(search_context), configured_seed=evaluator._seed
        )
        evaluator._resolve_method_signature()
        context_fingerprint = generator._profile_fingerprint(search_context)
        if context_fingerprint is None:
            raise ValueError("search_replica_base_profile_unavailable")
        base_profile = _build_search_method_run_profile(
            store=self._store,
            generator=generator,
            spec=spec,
            suite_ref=suite_ref,
            context=search_context,
            context_fingerprint=context_fingerprint,
        )
        if base_profile is None:
            raise ValueError("search_replica_base_profile_unavailable")
        return _publish_selected_search_replica(
            self._store,
            intent_ref=intent_ref,
            base_profile=base_profile,
            paid_executor=executor,
            dispatch=(mode == "measure"),
        )

    def remeasure_champion(
        self,
        spec: SearchLoopSpec,
        *,
        suite_ref: ArtifactRef,
        expected_predecessor: ChampionPointer,
        context: dict[str, Any] | None = None,
    ) -> PromotionDecision:
        """Measure the current incumbent through the selected benchmark once.

        Supplying the exact current pointer requests the comparison transition
        explicitly. The registry rechecks it and the measurement when publishing.
        This operation uses the benchmark's normal admission without starting a
        candidate search.
        """
        loop_id = spec.loop_id
        policy = spec.promotion_policy
        failure = self._registry.comparison_rebase_scope_failure(loop_id)
        if failure is None:
            if policy.loop_id != loop_id:
                failure = "policy_loop_mismatch"
            elif not isfinite(policy.min_improvement):
                failure = "invalid_min_improvement"
            elif policy.compare_split is BenchmarkSplit.SENTINEL:
                failure = "sentinel_evaluation_ineligible"
            elif suite_ref.manifest_profile_sha256 is None:
                failure = "champion_comparison_selected_suite_required"
        current = self._registry.get(loop_id) if failure is None else None
        if failure is None:
            if current is None or current != expected_predecessor:
                failure = "champion_comparison_predecessor_changed"
            elif (
                self._registry.comparison_basis_failure(current, policy=policy, suite_ref=suite_ref)
                is None
            ):
                failure = "champion_comparison_basis_current"
        if failure is not None:
            return PromotionDecision(
                loop_id=loop_id,
                promoted=False,
                reason=failure,
                champion=current,
                previous_champion=current,
            )
        assert current is not None
        subject = load_json_artifact(self._store, current.candidate_ref)
        if not isinstance(subject, dict):
            raise TypeError("champion_comparison_incumbent_payload_invalid")

        runtime_context = dict(context or {})
        runtime_context.pop("_search_method_run_profile", None)
        evaluator = spec.benchmark_evaluator
        if _is_method_job_benchmark_evaluator(evaluator) and evaluator._search_parameter_bindings:
            from .bayesian_generator import BayesianCandidateGenerator

            generator = spec.candidate_generator
            if type(generator) is BayesianCandidateGenerator:
                evaluator._resolve_method_signature()
                context_fingerprint = generator._profile_fingerprint(runtime_context)
                profile = (
                    _build_search_method_run_profile(
                        store=self._store,
                        generator=generator,
                        spec=spec,
                        suite_ref=suite_ref,
                        context=runtime_context,
                        context_fingerprint=context_fingerprint,
                    )
                    if context_fingerprint is not None
                    else None
                )
                if profile is not None:
                    runtime_context["_search_method_run_profile"] = profile.model_dump(
                        mode="json", exclude_none=True
                    )
        if _is_method_job_benchmark_evaluator(evaluator):
            paid_executor = evaluator._paid_methodjob_executor
            if paid_executor is not None:
                _bind_paid_methodjob_run_context(
                    paid_executor, runtime_context, configured_seed=evaluator._seed
                )
        runtime_context.setdefault("run_id", f"search-comparison:{uuid4().hex}")
        result = self._evaluate_candidate(
            spec,
            suite_ref=suite_ref,
            candidate_payload=subject,
            context=runtime_context,
            generator=None,
            comparison_predecessor=current,
        )
        return PromotionDecision.model_validate(result["feedback"]["promotion_decision"])

    def run(
        self,
        spec: SearchLoopSpec,
        *,
        suite_ref: ArtifactRef,
        initial_candidate: MutationArtifact | dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        max_iterations: int = 10,
        scheduler: Any | None = None,
        dedup: Any | None = None,
        warm_start_bridge: Any | None = None,
        warm_start_fingerprint: Any | None = None,
        producer_settlement_store: BudgetMiddleware | None = None,
        producer_run_binding: BudgetLedgerProducerRunBinding | None = None,
        run_context: RunCustodyOwner | None = None,
        replica_evaluation_refs: tuple[ArtifactRef, ...] = (),
    ) -> SearchResult:
        """Run search and retain interruptions when given an active Core owner.

        The Core owner uses the same scoped artifact store as this runner. Its
        selected benchmark suite is recorded before entering work, and any
        subsequent continuation goes through :meth:`resume`. Selected replica refs use
        the configured paid owner for local current history.
        """
        from .run_checkpoint import _search_session_scope

        del scheduler  # reserved for future Hyperband integration
        with _search_session_scope(run_context, self._store):
            return self._run_search(
                spec,
                suite_ref=suite_ref,
                initial_candidate=initial_candidate,
                context=context,
                max_iterations=max_iterations,
                dedup=dedup,
                warm_start_bridge=warm_start_bridge,
                warm_start_fingerprint=warm_start_fingerprint,
                producer_settlement_store=producer_settlement_store,
                producer_run_binding=producer_run_binding,
                run_context=run_context,
                replica_evaluation_refs=replica_evaluation_refs,
            )

    def resume(
        self,
        spec: SearchLoopSpec,
        *,
        suite_ref: ArtifactRef,
        checkpoint_ref: ArtifactRef,
        run_context: RunCustodyOwner,
        context: dict[str, Any] | None = None,
        max_iterations: int = 10,
        warm_start_bridge: WarmStartBridge | None = None,
        warm_start_fingerprint: RunFingerprint | None = None,
    ) -> SearchResult:
        """Continue the selected, compatible checkpoint on its active Core owner.

        Args:
            spec: Fresh instance of the original native search configuration.
            suite_ref: Exact benchmark suite profile from the original session.
            checkpoint_ref: Selected interruption ref returned by the original run.
            run_context: Active Core context for the same durable run and store.
            context: Original search inputs.
            max_iterations: Original ordinary-evaluation cap, including retained work.
            warm_start_bridge: Current reader of the original diagnostic warm history.
            warm_start_fingerprint: Original warm history target, when one was used.

        Returns:
            The continued result, including its previously completed history.
        """
        from .run_checkpoint import _search_session_scope

        if type(checkpoint_ref) is not ArtifactRef or run_context is None:
            raise ValueError("search_restart_exact_checkpoint_and_owner_required")
        with _search_session_scope(run_context, self._store):
            return self._run_search(
                spec,
                suite_ref=suite_ref,
                context=context,
                max_iterations=max_iterations,
                run_context=run_context,
                checkpoint_ref=checkpoint_ref,
                warm_start_bridge=warm_start_bridge,
                warm_start_fingerprint=warm_start_fingerprint,
            )

    def _run_search(
        self,
        spec: SearchLoopSpec,
        *,
        suite_ref: ArtifactRef,
        context: dict[str, Any] | None,
        max_iterations: int,
        initial_candidate: MutationArtifact | dict[str, Any] | None = None,
        dedup: Any | None = None,
        warm_start_bridge: Any | None = None,
        warm_start_fingerprint: Any | None = None,
        producer_settlement_store: BudgetMiddleware | None = None,
        producer_run_binding: BudgetLedgerProducerRunBinding | None = None,
        run_context: RunCustodyOwner | None = None,
        checkpoint_ref: ArtifactRef | None = None,
        replica_evaluation_refs: tuple[ArtifactRef, ...] = (),
    ) -> SearchResult:
        generator = spec.candidate_generator
        if generator is None:
            raise ValueError(f"Search loop '{spec.loop_id}' is missing a candidate generator")
        if spec.loop_id == "claim_adjudication":
            suite_profile = suite_ref.manifest_profile_sha256
            if suite_profile is None:
                raise ValueError("claim_adjudication_selected_profile_required:benchmark_suite")
            resolve_manifest_by_profile(self._store, suite_ref.artifact_id, suite_profile)
        if (producer_settlement_store is None) != (producer_run_binding is None):
            raise ValueError("durable producer budget requires both owner and run binding")
        if producer_settlement_store is not None:
            assert producer_run_binding is not None
            TracedLLMCandidateGenerator.require_bound_owner(
                generator,
                producer_settlement_store,
                producer_run_binding,
            )
        search_context = dict(context or {})
        if run_context is not None:
            run_id = run_context.run_manifest.run_id
            if search_context.get("run_id", run_id) != run_id:
                raise ValueError("search_checkpoint_core_run_id_conflict")
            search_context["run_id"] = run_id
        runtime_context = dict(search_context)
        evaluator = spec.benchmark_evaluator
        method_evaluator = evaluator if _is_method_job_benchmark_evaluator(evaluator) else None
        paid_executor = (
            method_evaluator._paid_methodjob_executor if method_evaluator is not None else None
        )
        if paid_executor is not None and method_evaluator is not None:
            if producer_settlement_store is not None and (
                not paid_executor.uses_budget_owner(producer_settlement_store)
                or paid_executor.run_binding != producer_run_binding
            ):
                raise ValueError("methodjob_compute_run_binding_conflict")
            _bind_paid_methodjob_run_context(
                paid_executor, runtime_context, configured_seed=method_evaluator._seed
            )
        if producer_run_binding is not None:
            supplied_run_id = runtime_context.get("run_id")
            if supplied_run_id is not None and supplied_run_id != producer_run_binding.run_id:
                raise ValueError("search run_id conflicts with producer run binding")
            runtime_context["run_id"] = producer_run_binding.run_id
        else:
            runtime_context.setdefault("run_id", f"search-run:{uuid4().hex}")
        if isinstance(spec.benchmark_evaluator, MethodJobBenchmarkEvaluator):
            spec.benchmark_evaluator._resolve_method_signature()
        set_search_run_context = getattr(generator, "set_search_run_context", None)
        if callable(set_search_run_context):
            set_search_run_context(search_context)
        from .bayesian_generator import BayesianCandidateGenerator

        source = _sentinel_wrapped_source(generator)
        wrapped_bayesian = type(source) is BayesianCandidateGenerator
        proposal_generator = source if wrapped_bayesian else generator
        method_run_profile: SearchMethodRunProfile | None = None
        if replica_evaluation_refs:
            if run_context is not None:
                raise ValueError("search_restart_replica_basis_not_supported")
            if type(proposal_generator) is not BayesianCandidateGenerator or paid_executor is None:
                raise ValueError("search_replica_configured_owner_required")
            if any(
                type(ref) is not ArtifactRef or ref.manifest_profile_sha256 is None
                for ref in replica_evaluation_refs
            ):
                raise ValueError("search_replica_exact_evaluation_refs_required")
        if type(proposal_generator) is BayesianCandidateGenerator:
            BayesianCandidateGenerator._configure_source_store(
                proposal_generator,
                self._store,
                paid_replica_executor=paid_executor,
                replica_evaluation_refs=replica_evaluation_refs,
            )
            method_run_profile = _build_search_method_run_profile(
                store=self._store,
                generator=proposal_generator,
                spec=spec,
                suite_ref=suite_ref,
                context=search_context,
            )
            BayesianCandidateGenerator.set_search_method_run_profile(
                proposal_generator, method_run_profile
            )
        if (
            isinstance(spec.benchmark_evaluator, MethodJobBenchmarkEvaluator)
            and spec.benchmark_evaluator._search_parameter_bindings
        ):
            runtime_context["_search_method_run_profile"] = (
                method_run_profile.model_dump(mode="json", exclude_none=True)
                if method_run_profile is not None
                else None
            )
        from .run_checkpoint import (
            SearchRestartInputs,
            _admit_search_run_continuation,
            _prepare_restart_warm_source,
            _record_new_search_session,
            read_search_run_checkpoint,
            retain_search_run_interruption,
        )

        warm_source = None
        if warm_start_bridge is not None:
            if warm_start_fingerprint is None:
                raise ValueError("warm_start_fingerprint is required with a warm-start bridge")
            if wrapped_bayesian and run_context is not None:
                expected_warm = None
                if checkpoint_ref is not None:
                    checkpoint = read_search_run_checkpoint(self._store, checkpoint_ref)
                    if (
                        checkpoint.restart_basis is None
                        or checkpoint.restart_basis.configuration.warm_source is None
                    ):
                        raise ValueError("search_restart_warm_profile_unavailable")
                    expected_warm = checkpoint.restart_basis.configuration.warm_source
                warm_start_evaluations, warm_source = _prepare_restart_warm_source(
                    warm_start_bridge, warm_start_fingerprint, self._store, expected=expected_warm
                )
            else:
                if checkpoint_ref is not None:
                    raise ValueError("search_restart_warm_profile_unavailable")
                warm_start_evaluations = warm_start_bridge.load_warm_start(warm_start_fingerprint)
            contextual_warm_start = getattr(generator, "warm_start_for_context", None)
            if callable(contextual_warm_start):
                contextual_warm_start(
                    warm_start_evaluations,
                    context=search_context,
                )
            else:
                warm_start = getattr(generator, "warm_start", None)
                if not callable(warm_start):
                    raise TypeError("candidate generator does not accept warm-start evaluations")
                warm_start(warm_start_evaluations)
        policy = spec.promotion_policy
        objective = CompositeObjective(
            [
                _ConfiguredSearchMetricObjective(
                    metric_name=policy.primary_metric,
                    source_direction=policy.direction.value,
                    expected_unit=policy.unit,
                )
            ]
        )
        from polisyos.scientist.methods.search.lifecycle import _SearchLifecycleOwner
        from polisyos.scientist.methods.search.service import _NativeSearchServiceDriver

        sentinel_evaluation_refs: list[ArtifactRef] = []
        sentinel_role: SearchSentinelRole | None = None

        def admit_sentinel(candidate: dict[str, Any]) -> bool:
            nonlocal sentinel_role
            issued = sentinel_dispatch is not None and sentinel_dispatch.consume(candidate)
            sentinel_role = _candidate_sentinel_role(candidate, issued=issued)
            return sentinel_role is not None

        def evaluate_candidate(candidate: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
            result = self._evaluate_candidate(
                spec,
                suite_ref=suite_ref,
                candidate_payload=candidate,
                context=ctx,
                generator=proposal_generator,
                sentinel_role=sentinel_role,
            )
            if "sentinel_role" in result["metadata"]:
                sentinel_evaluation_refs.append(
                    ArtifactRef.model_validate(result["metadata"]["evaluation_artifact_ref"])
                )
            return result

        stopping = MaxIterations(max_iterations)
        lifecycle_owner = _SearchLifecycleOwner(
            config=SearchConfig(
                stopping=(
                    _OwnerBudgetStopping(stopping)
                    if paid_executor is not None and producer_settlement_store is None
                    else stopping
                ),
                objective=objective,
                enable_stage_a=False,
                producer_settlement_store=producer_settlement_store,
                producer_run_binding=producer_run_binding,
            ),
            candidate_generator=generator,
            stage_a_evaluator=lambda candidate, ctx: (0.0, True),
            stage_b_evaluator=evaluate_candidate,
            sentinel_admission=admit_sentinel,
            bound_owner_validator=TracedLLMCandidateGenerator.require_bound_owner,
            paid_methodjob_executor=paid_executor,
        )
        initial_payload = (
            initial_candidate.model_dump(mode="json")
            if isinstance(initial_candidate, BaseModel)
            else initial_candidate
        )
        driver = _NativeSearchServiceDriver(lifecycle_owner)
        producer_scope = (
            producer_settlement_store.producer_run_binding_scope(producer_run_binding)
            if producer_settlement_store is not None and producer_run_binding is not None
            else nullcontext()
        )
        with (
            _capture_sentinel_dispatch(
                generator, single_source_call=wrapped_bayesian
            ) as sentinel_dispatch,
            producer_scope,
        ):
            retained = None
            restart_inputs = None
            if run_context is not None:
                restart_inputs = SearchRestartInputs(
                    spec=spec,
                    max_iterations=max_iterations,
                    context=search_context,
                    warm_source=warm_source,
                )
                if checkpoint_ref is None:
                    _record_new_search_session(run_context, suite_ref)
                else:
                    retained = _admit_search_run_continuation(
                        run_context, checkpoint_ref, inputs=restart_inputs
                    )
            try:
                if retained is None:
                    result = driver.run_search(
                        initial_context=runtime_context,
                        initial_candidate=initial_payload,
                    )
                else:
                    sentinel_evaluation_refs.extend(retained.retained_control_refs)
                    result = driver._resume_search(
                        retained=retained.result,
                        initial_context=runtime_context,
                        retained_control_refs=retained.retained_control_refs,
                    )
            except BaseException as error:
                if run_context is not None:
                    retain_search_run_interruption(
                        self._store,
                        error,
                        run_id=runtime_context["run_id"],
                        loop_id=spec.loop_id,
                        suite_ref=suite_ref,
                        sentinel_evaluation_refs=sentinel_evaluation_refs,
                        run_context=run_context,
                        restart_inputs=restart_inputs,
                    )
                raise
        if sentinel_evaluation_refs:
            result.telemetry["sentinel_benchmark_evaluation_refs"] = [
                ref.model_dump(mode="json") for ref in sentinel_evaluation_refs
            ]
        if spec.loop_id == "execution_plan":
            try:
                search_ledger_ref, search_ledger = _persist_execution_plan_search_ledger(
                    self._store,
                    result,
                    context=runtime_context,
                    evaluation_budget=max_iterations,
                )
            except (OSError, RuntimeError, TypeError, ValueError, ValidationError) as exc:
                result.telemetry["execution_plan_search_ledger"] = {
                    "status": "not_confirmed",
                    "reason": type(exc).__name__,
                }
            else:
                result.telemetry["execution_plan_search_ledger"] = {
                    "status": "cold_read_verified",
                    "ref": search_ledger_ref.model_dump(mode="json"),
                    "completion_status": search_ledger.completion_status,
                    "candidate_denominator_scope": search_ledger.candidate_denominator_scope,
                    "stop_reason": search_ledger.stop_reason,
                    "stop_detail": search_ledger.stop_detail,
                    "authority_purpose": search_ledger.authority_purpose,
                    "may_not_use_for": list(search_ledger.may_not_use_for),
                }
                try:
                    audit_ref, audit = _persist_execution_plan_search_audit(
                        self._store,
                        search_ledger_ref,
                        search_ledger,
                    )
                except (OSError, RuntimeError, TypeError, ValueError, ValidationError) as exc:
                    result.telemetry["execution_plan_search_audit"] = {
                        "status": "not_confirmed",
                        "reason": type(exc).__name__,
                    }
                else:
                    result.telemetry["execution_plan_search_audit"] = {
                        "status": "cold_read_verified",
                        "ref": audit_ref.model_dump(mode="json"),
                        "ledger_ref": search_ledger_ref.model_dump(mode="json"),
                        "ledger_id": audit.ledger_id,
                        "completion_status": audit.completion_status,
                        "selection_status": audit.selection_status,
                        "frontier_candidate_ids": list(audit.frontier_candidate_ids),
                        "authority_purpose": audit.authority_purpose,
                        "may_not_use_for": list(audit.may_not_use_for),
                    }
        return result

    def _evaluate_candidate(
        self,
        spec: SearchLoopSpec,
        *,
        suite_ref: ArtifactRef,
        candidate_payload: dict[str, Any],
        context: dict[str, Any],
        generator: Any,
        sentinel_role: SearchSentinelRole | None = None,
        comparison_predecessor: ChampionPointer | None = None,
    ) -> dict[str, Any]:
        codec = spec.mutation_codec
        if codec is None:
            raise ValueError(f"Search loop '{spec.loop_id}' is missing a mutation codec")
        from .bayesian_generator import BayesianCandidateGenerator

        projected_payload = dict(candidate_payload)
        if sentinel_role is not None:
            projected_payload.pop(SENTINEL_METADATA_KEY)
        elif SENTINEL_METADATA_KEY in candidate_payload:
            raise ValueError("search_sentinel_role_unissued")
        bayesian_selected_profile = type(generator) is BayesianCandidateGenerator
        proposal_receipt = (
            BayesianCandidateGenerator._consume_issued_source_profile(generator, candidate_payload)
            if bayesian_selected_profile and sentinel_role is None
            else None
        )
        generation_metadata = None
        if proposal_receipt is not None:
            if _declares_mutation_field(codec, "_strategy_metadata"):
                raise ValueError("candidate_strategy_metadata_subject_conflict")
            generation_metadata = projected_payload.pop("_strategy_metadata")
        elif (
            bayesian_selected_profile
            and sentinel_role is None
            and not _declares_mutation_field(codec, "_strategy_metadata")
            and _is_legacy_bayesian_profile_marker(projected_payload.get("_strategy_metadata"))
        ):
            # Preserve ordinary evaluation behind the old hint. Only the
            # generator-issued receipt may place strategy data in the benchmark.
            projected_payload.pop("_strategy_metadata")
        if (
            proposal_receipt is not None
            and not _declares_mutation_field(codec, "semantic")
            and projected_payload.get("semantic") == {"interventions": []}
        ):
            projected_payload.pop("semantic")
        candidate = codec.decode(projected_payload)

        claim_selected_profile = spec.loop_id == "claim_adjudication"
        execution_plan_selected_profile = spec.loop_id == "execution_plan"
        method_job_selected_profile = isinstance(
            spec.benchmark_evaluator,
            MethodJobBenchmarkEvaluator,
        )
        method_job_evaluator: MethodJobBenchmarkEvaluator | None = None
        method_split: Literal["selection", "holdout"] | None = None
        if _is_method_job_benchmark_evaluator(spec.benchmark_evaluator):
            method_job_evaluator = spec.benchmark_evaluator
            method_split = _search_method_split_label(method_job_evaluator._split)
        if claim_selected_profile and suite_ref.manifest_profile_sha256 is None:
            raise ValueError("claim_adjudication_selected_profile_required:benchmark_suite")
        candidate_ref = persist_mutation_artifact(
            self._store,
            candidate,
            inputs=[input_ref_from_artifact_ref(suite_ref, role="benchmark_suite")],
            return_selected_profile=(
                claim_selected_profile
                or execution_plan_selected_profile
                or method_job_selected_profile
                or bayesian_selected_profile
                or comparison_predecessor is not None
            ),
        )
        if (
            comparison_predecessor is not None
            and candidate_ref.artifact_id != comparison_predecessor.candidate_ref.artifact_id
        ):
            raise ValueError("champion_comparison_incumbent_mismatch")
        if claim_selected_profile and candidate_ref.manifest_profile_sha256 is None:
            raise ValueError("claim_adjudication_selected_profile_required:candidate")
        if method_job_selected_profile and candidate_ref.manifest_profile_sha256 is None:
            raise ValueError("methodjob_selected_profile_required:candidate")
        if bayesian_selected_profile and candidate_ref.manifest_profile_sha256 is None:
            raise ValueError("bayesian_selected_profile_required:candidate")
        evaluation_id = f"search-evaluation:{uuid4().hex}"
        evaluation_attempt_id = f"search-attempt:{uuid4().hex}"
        evaluation = spec.benchmark_evaluator.evaluate(
            candidate_ref,
            suite_ref,
            {
                **dict(context),
                "store": self._store,
                "registry": self._registry,
                "policy": spec.promotion_policy,
                "loop_id": spec.loop_id,
                "candidate_generation_metadata": generation_metadata,
                "sentinel_role": sentinel_role,
                "evaluation_id": evaluation_id,
                "evaluation_attempt_id": evaluation_attempt_id,
            },
        )
        if evaluation.candidate_ref.model_dump(mode="json") != candidate_ref.model_dump(
            mode="json"
        ):
            raise ValueError("benchmark_evaluation_candidate_identity_mismatch")
        control_split = evaluation.resolved_runtime_split_type() is BenchmarkSplit.SENTINEL
        evaluation_metadata = dict(evaluation.metadata)
        evaluation_metadata.pop(_SEARCH_SOURCE_RECEIPT_KEY, None)
        evaluation_metadata.pop("comparison_measurement", None)
        raw_compute_receipt = evaluation_metadata.pop(_METHOD_JOB_COMPUTE_RECEIPT_KEY, None)
        compute_receipt_ref = None
        if (
            raw_compute_receipt is not None
            and method_job_evaluator is not None
            and method_job_evaluator._paid_methodjob_executor is not None
        ):
            compute_receipt_ref = ArtifactRef.model_validate(raw_compute_receipt)
            if compute_receipt_ref.manifest_profile_sha256 is None:
                raise ValueError("methodjob_compute_selected_receipt_required")
            evaluation_metadata[_METHOD_JOB_COMPUTE_RECEIPT_KEY] = compute_receipt_ref.model_dump(
                mode="json"
            )
        if comparison_predecessor is not None:
            evaluation_metadata["comparison_measurement"] = {
                "evaluation_id": evaluation_id,
                "evaluation_attempt_id": evaluation_attempt_id,
            }
        evaluation = evaluation.model_copy(
            update={
                "search_source_profile": None,
                "metadata": evaluation_metadata,
                "sentinel_role": sentinel_role,
                "promotable": evaluation.promotable and sentinel_role is None and not control_split,
            }
        )
        source_profile = (
            proposal_receipt["profile"]
            if proposal_receipt is not None and method_job_evaluator is not None
            else None
        )
        if (
            source_profile is not None
            and proposal_receipt is not None
            and evaluation.status == "measured_candidate"
            and evaluation.method_result_ref is not None
            and evaluation.method_evidence_ref is not None
            and evaluation.method_job_key is not None
            and method_job_evaluator is not None
            and method_split is not None
        ):
            request_basis = evaluation.metadata.get("method_request_basis")
            objective_fingerprint = _configured_search_metric_profile_fingerprint(
                spec.promotion_policy.primary_metric,
                spec.promotion_policy.direction.value,
                spec.promotion_policy.unit,
            )
            method_evaluator = method_job_evaluator
            metric_value = evaluation.primary_value(
                split=method_evaluator._split,
                metric=spec.promotion_policy.primary_metric,
            )
            if (
                isinstance(request_basis, Mapping)
                and request_basis.get("candidate_ref") == candidate_ref.model_dump(mode="json")
                and request_basis.get("suite_ref") == suite_ref.model_dump(mode="json")
                and source_profile.objective_fingerprint == objective_fingerprint
                and metric_value is not None
                and isfinite(metric_value)
            ):
                scalar_score = (
                    -float(metric_value)
                    if spec.promotion_policy.direction is MetricDirection.MAXIMIZE
                    else float(metric_value)
                )
                receipt: dict[str, Any] = {
                    "schema_version": "1",
                    "authority_purpose": "candidate_search_history_profile",
                    "grade": "candidate_only",
                    "profile": source_profile.model_dump(mode="json", exclude_none=True),
                    "profile_sha256": _search_source_fingerprint(
                        source_profile.model_dump(mode="json", exclude_none=True)
                    ),
                    "proposal": {
                        "proposal_id": proposal_receipt["proposal_id"],
                        "params": proposal_receipt["params"],
                    },
                    "candidate_ref": candidate_ref.model_dump(mode="json"),
                    "suite_ref": suite_ref.model_dump(mode="json"),
                    "method_request_basis": dict(request_basis),
                    "method_result_ref": evaluation.method_result_ref.model_dump(mode="json"),
                    "method_evidence_ref": evaluation.method_evidence_ref.model_dump(mode="json"),
                    "method_job_key": evaluation.method_job_key,
                    "metric": spec.promotion_policy.primary_metric,
                    "direction": spec.promotion_policy.direction.value,
                    "split": method_split,
                    "unit": spec.promotion_policy.unit,
                    "scalar_score": scalar_score,
                }
                fit_basis_ref = proposal_receipt.get("fit_basis_ref")
                if source_profile.warm_start_eligible and isinstance(fit_basis_ref, ArtifactRef):
                    receipt["fit_basis_ref"] = fit_basis_ref.model_dump(mode="json")
                    raw_prediction = proposal_receipt.get("proposal_prediction")
                    fit_basis = load_model_artifact(
                        self._store,
                        fit_basis_ref,
                        SearchGPFitBasis,
                    )
                    if not isinstance(raw_prediction, Mapping) or not isinstance(
                        fit_basis, SearchGPFitBasis
                    ):
                        raise ValueError("native GP proposal lacks its typed uncertainty basis")
                    (
                        optimizer_fqn,
                        optimizer_config_fingerprint,
                        search_space_fingerprint,
                        training_corpus_fingerprint,
                        training_observation_count,
                        context_fingerprint,
                        objective_fingerprint,
                    ) = _complete_search_gp_uncertainty_profile_fields(source_profile)
                    method_request_basis_sha256 = _search_source_fingerprint(dict(request_basis))
                    if method_request_basis_sha256 is None:
                        raise ValueError("method request basis is not fingerprintable")
                    proposal_params_sha256 = _search_source_fingerprint(
                        dict(proposal_receipt["params"])
                    )
                    if proposal_params_sha256 is None:
                        raise ValueError("proposal parameters are not fingerprintable")
                    proposal_uncertainty = SearchGPProposalUncertainty(
                        producer_optimizer_fqn=optimizer_fqn,
                        proposal_id=proposal_receipt["proposal_id"],
                        candidate_ref=candidate_ref,
                        suite_ref=suite_ref,
                        method_result_ref=evaluation.method_result_ref,
                        method_evidence_ref=evaluation.method_evidence_ref,
                        method_job_key=evaluation.method_job_key,
                        metric=spec.promotion_policy.primary_metric,
                        direction=spec.promotion_policy.direction.value,
                        split=method_split,
                        unit=spec.promotion_policy.unit,
                        method_request_basis_sha256=method_request_basis_sha256,
                        proposal_params_sha256=proposal_params_sha256,
                        source_profile_sha256=receipt["profile_sha256"],
                        fit_basis_ref=fit_basis_ref,
                        fit_backend=fit_basis.fit_backend,
                        fitted_model_state_fingerprint=(fit_basis.fitted_model_state_fingerprint),
                        optimizer_config_fingerprint=optimizer_config_fingerprint,
                        search_space_fingerprint=search_space_fingerprint,
                        training_corpus_fingerprint=training_corpus_fingerprint,
                        training_observation_count=training_observation_count,
                        acquisition_evaluation_count=(fit_basis.acquisition_observation_count),
                        context_fingerprint=context_fingerprint,
                        objective_fingerprint=objective_fingerprint,
                        acquisition_type=raw_prediction["acquisition_type"],
                        predicted_mean=raw_prediction["predicted_mean"],
                        predicted_std=raw_prediction["predicted_std"],
                        acquisition_value=raw_prediction["acquisition_value"],
                    )
                    receipt["proposal_uncertainty"] = proposal_uncertainty.model_dump(
                        mode="json",
                        exclude_none=True,
                    )
                    evaluation_metadata = {
                        **evaluation.metadata,
                        _SEARCH_SOURCE_RECEIPT_KEY: receipt,
                        "search_gp_fit_basis_ref": fit_basis_ref.model_dump(mode="json"),
                    }
                else:
                    source_profile = source_profile.model_copy(
                        update={"warm_start_eligible": False}
                    )
                    receipt["profile"] = source_profile.model_dump(mode="json", exclude_none=True)
                    receipt["profile_sha256"] = _search_source_fingerprint(receipt["profile"])
                    receipt.pop("fit_basis_ref", None)
                    receipt["receipt_sha256"] = _search_source_fingerprint(
                        {key: value for key, value in receipt.items() if key != "receipt_sha256"}
                    )
                    evaluation_metadata = {
                        **evaluation.metadata,
                        _SEARCH_SOURCE_RECEIPT_KEY: receipt,
                    }
                if "receipt_sha256" not in receipt:
                    receipt["receipt_sha256"] = _search_source_fingerprint(receipt)
                    evaluation_metadata[_SEARCH_SOURCE_RECEIPT_KEY] = receipt
                evaluation = evaluation.model_copy(
                    update={
                        "search_source_profile": source_profile,
                        "metadata": evaluation_metadata,
                    }
                )
        benchmark_evaluator = spec.benchmark_evaluator
        methodjob_admission_failure: str | None = None
        methodjob_execution_provenance_failure: str | None = None
        if (
            isinstance(benchmark_evaluator, MethodJobBenchmarkEvaluator)
            and evaluation.status == "measured_candidate"
        ):
            try:
                methodjob_admission_failure = _methodjob_source_admission_failure(
                    store=self._store,
                    candidate_ref=candidate_ref,
                    evaluation_ref=None,
                    evaluation=evaluation,
                    suite_ref=suite_ref,
                    policy=spec.promotion_policy,
                )
            except (
                KeyError,
                OSError,
                OverflowError,
                RuntimeError,
                TypeError,
                ValueError,
            ):
                methodjob_admission_failure = "methodjob_source_admission_check_failed"
            if methodjob_admission_failure is None:
                methodjob_execution_provenance_failure = _methodjob_execution_provenance_failure(
                    evaluation=evaluation,
                    suite_ref=suite_ref,
                )
        packet_admission_failure: str | None = None
        if (
            not isinstance(benchmark_evaluator, MethodJobBenchmarkEvaluator)
            and evaluation.execution_work_packet_status == "available"
        ):
            packet_admission_failure = _search_work_packet_admission_failure(
                store=self._store,
                evaluation=evaluation,
                evaluator=None,
                candidate_ref=candidate_ref,
                suite_ref=suite_ref,
                policy=spec.promotion_policy,
                context=context,
                run_id=str(context.get("run_id") or ""),
                evaluation_id=evaluation_id,
                evaluation_attempt_id=evaluation_attempt_id,
            )
        source_profile_conflict = evaluation.status == "source_profile_conflict"
        search_source_rejected = (
            methodjob_admission_failure is not None
            or packet_admission_failure is not None
            or source_profile_conflict
        )
        if search_source_rejected:
            rejected_note = (
                methodjob_admission_failure
                or packet_admission_failure
                or "search_source_profile_conflict"
            )
            rejected_update: dict[str, Any] = {
                "selection_metrics": {
                    name: value
                    for name, value in evaluation.selection_metrics.items()
                    if name != spec.promotion_policy.primary_metric
                },
                "holdout_metrics": {
                    name: value
                    for name, value in evaluation.holdout_metrics.items()
                    if name != spec.promotion_policy.primary_metric
                },
                "promotable": False,
                "status": (
                    "methodjob_source_rejected"
                    if methodjob_admission_failure is not None
                    else (
                        "source_work_packet_rejected"
                        if packet_admission_failure is not None
                        else evaluation.status
                    )
                ),
                "guardrails": {
                    **evaluation.guardrails,
                    "primary_metric_available": False,
                },
                "notes": [*evaluation.notes, rejected_note],
            }
            if packet_admission_failure is not None:
                rejected_update.update(
                    {
                        "execution_work_packet_status": "rejected",
                        "execution_work_packet_note": packet_admission_failure,
                    }
                )
            evaluation = evaluation.model_copy(update=rejected_update)
        elif methodjob_execution_provenance_failure is not None:
            methodjob_notes = list(evaluation.notes)
            if methodjob_execution_provenance_failure not in methodjob_notes:
                methodjob_notes.append(methodjob_execution_provenance_failure)
            evaluation = evaluation.model_copy(
                update={
                    "promotable": False,
                    "notes": methodjob_notes,
                }
            )
        primary_value = evaluation.primary_value(
            split=spec.promotion_policy.compare_split,
            metric=spec.promotion_policy.primary_metric,
        )
        if primary_value is None or not isfinite(primary_value):
            selection_metrics = {
                name: value
                for name, value in evaluation.selection_metrics.items()
                if isfinite(value)
            }
            holdout_metrics = {
                name: value for name, value in evaluation.holdout_metrics.items() if isfinite(value)
            }
            evaluation = evaluation.model_copy(
                update={
                    "selection_metrics": selection_metrics,
                    "holdout_metrics": holdout_metrics,
                    "promotable": False,
                    "status": (
                        evaluation.status if search_source_rejected else "metric_unavailable"
                    ),
                    "guardrails": {
                        **evaluation.guardrails,
                        "primary_metric_available": False,
                    },
                }
            )
        if evaluation.status != "measured_candidate":
            retained_metadata = dict(evaluation.metadata)
            retained_metadata.pop(_SEARCH_SOURCE_RECEIPT_KEY, None)
            retained_metadata.pop("search_gp_fit_basis_ref", None)
            evaluation = evaluation.model_copy(
                update={"search_source_profile": None, "metadata": retained_metadata}
            )
        evaluation_ref = _persist_search_benchmark_evaluation(
            self._store,
            evaluation,
            suite_ref=suite_ref,
            compute_receipt_ref=compute_receipt_ref,
        )
        if comparison_predecessor is None:
            decision = self._registry.consider_promotion(
                spec.loop_id,
                candidate_ref,
                evaluation_ref,
                spec.promotion_policy,
                suite_ref=suite_ref,
            )
        else:
            decision = self._registry.rebase_comparison(
                spec.loop_id,
                candidate_ref,
                evaluation_ref,
                spec.promotion_policy,
                suite_ref=suite_ref,
                expected_predecessor=comparison_predecessor,
            )
        metrics = evaluation.metrics_for_split(spec.promotion_policy.compare_split)
        primary_value = metrics.get(spec.promotion_policy.primary_metric)
        provenance_ref = evaluation.method_result_ref or evaluation_ref
        simulation_results: dict[str, Any] = {
            "evaluation_ref": str(evaluation_ref.artifact_id),
            "candidate_ref": str(candidate_ref.artifact_id),
        }
        if evaluation.execution_work_packet_ref is not None:
            simulation_results["execution_work_packet_ref"] = str(
                evaluation.execution_work_packet_ref.artifact_id
            )
        if (
            primary_value is not None
            and isfinite(primary_value)
            and not control_split
            and evaluation.resolved_runtime_split_type() == spec.promotion_policy.compare_split
        ):
            primary_metric = spec.promotion_policy.primary_metric
            simulation_results[primary_metric] = primary_value
            # This is the evaluator's existing candidate-grade projection.
            # MethodJob source admission above independently reopens the result;
            # history must reverify it before treating it as MethodJob evidence.
            source_unit = evaluation.metadata.get("metric_unit")
            if (
                isinstance(source_unit, str)
                and source_unit.strip()
                and source_unit == source_unit.strip()
            ):
                simulation_results["metric_units"] = {primary_metric: source_unit}
        result_metadata = {
            "evaluation_id": str(evaluation_ref.artifact_id),
            "evaluation_artifact_ref": evaluation_ref.model_dump(mode="json"),
            "provenance_ref": str(provenance_ref.artifact_id),
            "split": evaluation.resolved_runtime_split_type().value,
        }
        if sentinel_role is not None:
            result_metadata["sentinel_role"] = sentinel_role.model_dump(mode="json")
        return {
            "simulation_results": simulation_results,
            "feedback": {
                "verdict": "APPROVE" if decision.promoted else "REJECT",
                "promotion_decision": decision.model_dump(mode="json"),
                "guardrails": dict(evaluation.guardrails),
                "status": evaluation.status,
                "execution_work_packet_status": evaluation.execution_work_packet_status,
            },
            "metadata": result_metadata,
        }


__all__ = [
    "ChampionBackedRuntimeLoader",
    "MethodJobBenchmarkEvaluator",
    "PydanticMutationCodec",
    "SearchLoopRunner",
    "SearchRunArtifacts",
    "SequenceCandidateGenerator",
    "read_method_job_execution_work_packet",
    "seed_loop_baseline",
]
