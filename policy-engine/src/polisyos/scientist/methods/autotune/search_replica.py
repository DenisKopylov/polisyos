"""Prepare and publish independent Search MethodJob observations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    CoreJSONArtifactStore,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.manifest import (
    ArtifactManifest,
    ArtifactRef,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
from polisyos.scientist.compute.job_spec import JobSpec

from .models import (
    BayesianSourceProfile,
    BenchmarkEvaluation,
    BenchmarkSplit,
    SearchMethodRunProfile,
    _benchmark_evaluation_input_refs,
    load_json_artifact,
    load_model_artifact,
    persist_benchmark_evaluation,
)
from .paid_methodjob import PaidMethodJobExecutor, PaidMethodJobOutcome
from .source_profile_verification import (
    _SEARCH_REPLICA_INTENT_KEY,
    _SEARCH_REPLICA_INTENT_ROLE,
    _SEARCH_REPLICA_PROPOSAL_SOURCE,
    _method_request_matches_search_run_profile,
    _search_source_fingerprint,
    _verify_search_source_profile_receipt,
)

_PRODUCER = ProducerInfo(
    component="polisyos.scientist.methods.autotune.search_replica",
    version="1.0",
)


class SearchReplicaIntent(BaseModel):
    """Select a distinct measurement seed against a previously observed action."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    ARTIFACT_KIND: ClassVar[str] = "scientist.autotune.search_replica_intent"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.autotune.SearchReplicaIntent"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    schema_version: Literal["1.0"] = "1.0"
    prior_evaluation_ref: ArtifactRef
    candidate_ref: ArtifactRef
    base_profile: SearchMethodRunProfile
    method_seed: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_intent(self) -> Self:
        if self.method_seed == self.base_profile.method_seed:
            raise ValueError("search_replica_seed_must_differ")
        unit = self.base_profile.unit
        if unit is None or not unit or unit != unit.strip():
            raise ValueError("search_replica_unit_not_established")
        if any(edge.manifest_profile_sha256 is None for edge in self._inputs()):
            raise ValueError("search_replica_selected_input_profile_required")
        return self

    def _inputs(self) -> list[InputRef]:
        """Bind the prior occurrence and selected source profiles to this intent."""
        refs = {
            "prior_evaluation": self.prior_evaluation_ref,
            "candidate": self.candidate_ref,
            "benchmark_suite": self.base_profile.suite_ref,
            "data_snapshot": self.base_profile.data_snapshot_ref,
            "data": self.base_profile.data_ref,
        }
        return [
            input_ref_from_artifact_ref(ref, role=role)
            for role, ref in refs.items()
            if ref is not None
        ]


@dataclass(frozen=True)
class ResolvedSearchReplica:
    """Freshly reconciled measurement request for the existing paid owner."""

    intent: SearchReplicaIntent
    job_spec: JobSpec

    @property
    def method_run_profile(self) -> SearchMethodRunProfile:
        """Return the per-measurement profile and leave the run basis intact."""
        return self.intent.base_profile.model_copy(
            update={"method_seed": self.intent.method_seed}, deep=True
        )


def persist_search_replica_intent(
    store: CoreJSONArtifactStore, intent: SearchReplicaIntent
) -> ArtifactRef:
    """Record verified candidate-grade intent before paid measurement admission."""
    # The strict record owns mutable nested inputs at this boundary.
    intent = SearchReplicaIntent.model_validate_json(intent.model_dump_json())
    _resolve_replica_job(store, intent)
    return store.put_json(
        intent,
        ArtifactWriteOptions(
            kind=SearchReplicaIntent.ARTIFACT_KIND,
            media_type=SearchReplicaIntent.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=SearchReplicaIntent.ARTIFACT_SCHEMA_NAME,
                version=SearchReplicaIntent.ARTIFACT_SCHEMA_VERSION,
            ),
            producer=_PRODUCER,
            inputs=intent._inputs(),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def resolve_search_replica_intent(
    store: CoreJSONArtifactStore,
    intent_ref: ArtifactRef,
    *,
    base_profile: SearchMethodRunProfile,
) -> ResolvedSearchReplica:
    """Reopen a selected request and verify its exact basis and selected lineage."""
    if intent_ref.manifest_profile_sha256 is None:
        raise ValueError("search_replica_intent_profile_required")
    intent = validate_core_model_json_artifact(SearchReplicaIntent, store, intent_ref)
    if intent.base_profile != base_profile:
        raise ValueError("search_replica_base_profile_mismatch")
    manifest = store.get_manifest(intent_ref)
    expected_inputs = intent._inputs()
    if (
        manifest.producer != _PRODUCER
        or len(manifest.inputs) != len(expected_inputs)
        or any(edge not in manifest.inputs for edge in expected_inputs)
    ):
        raise ValueError("search_replica_intent_lineage_mismatch")
    return ResolvedSearchReplica(intent=intent, job_spec=_resolve_replica_job(store, intent))


def _resolve_replica_job(store: CoreJSONArtifactStore, intent: SearchReplicaIntent) -> JobSpec:
    """Derive the only altered field after reconciling the actual prior MethodJob."""
    prior_ref = intent.prior_evaluation_ref
    prior = load_model_artifact(store, prior_ref, BenchmarkEvaluation)
    if (
        prior.runtime_split_type is not BenchmarkSplit(intent.base_profile.split)
        or prior.sentinel_role is not None
    ):
        raise ValueError("search_replica_prior_split_mismatch")
    prior_manifest = store.get_manifest(prior_ref)
    if _SEARCH_REPLICA_INTENT_KEY in prior.metadata or any(
        edge.role == _SEARCH_REPLICA_INTENT_ROLE for edge in prior_manifest.inputs
    ):
        raise ValueError("search_replica_requires_original_observation")
    verified = _verify_search_source_profile_receipt(
        store=store,
        evaluation_ref=prior_ref,
        _skip_fit_recomputation=True,
        _require_exact_dispatch=True,
    )
    if verified is None:
        raise ValueError("search_replica_prior_source_not_established")
    source_profile, receipt, candidate_ref = verified
    base = intent.base_profile
    if (
        candidate_ref != intent.candidate_ref
        or source_profile.search_space_fingerprint != base.search_space_fingerprint
        or source_profile.context_fingerprint != base.context_fingerprint
        or source_profile.objective_fingerprint != base.objective_fingerprint
        or not _method_request_matches_search_run_profile(
            reader=store, evaluation=prior, receipt=receipt, run_profile=base
        )
    ):
        raise ValueError("search_replica_prior_basis_mismatch")
    original = JobSpec.model_validate(receipt["method_request_basis"]["job_spec"])
    return original.model_copy(update={"seed": intent.method_seed}, deep=True)


def _resolve_paid_search_replica(
    store: CoreJSONArtifactStore,
    *,
    intent_ref: ArtifactRef,
    base_profile: SearchMethodRunProfile,
    paid_executor: PaidMethodJobExecutor,
    dispatch: bool = False,
) -> tuple[ResolvedSearchReplica, BenchmarkEvaluation, dict[str, object], PaidMethodJobOutcome]:
    """Reconcile and complete one exact repeat through the configured paid owner."""
    if type(paid_executor) is not PaidMethodJobExecutor:
        raise TypeError("search_replica_paid_owner_required")
    cas_root = getattr(store, "root", None)
    if not isinstance(cas_root, Path):
        raise TypeError("search_replica_requires_rooted_store")
    resolved = resolve_search_replica_intent(store, intent_ref, base_profile=base_profile)
    prior = load_model_artifact(store, resolved.intent.prior_evaluation_ref, BenchmarkEvaluation)

    candidate = load_json_artifact(store, resolved.intent.candidate_ref)
    if not isinstance(candidate, Mapping):
        raise ValueError("search_replica_candidate_unavailable")
    method_state = {
        slot: candidate[field] for slot, field in base_profile.candidate_input_bindings.items()
    }
    if base_profile.data_ref is not None:
        data = load_json_artifact(store, base_profile.data_ref)
        if not isinstance(data, Mapping):
            raise ValueError("search_replica_data_unavailable")
        method_state.update(
            (slot, data[field]) for slot, field in base_profile.data_snapshot_bindings.items()
        )
    request_basis = {
        name: value
        for name, value in prior.metadata["method_request_basis"].items()
        if name != "method_inputs_only_basis"
    }
    request_basis["job_spec"] = resolved.job_spec.model_dump(mode="json", exclude_none=True)
    if base_profile.search_parameter_bindings:
        request_basis["search_method_run_profile"] = resolved.method_run_profile.model_dump(
            mode="json", exclude_none=True
        )
    request_basis[_SEARCH_REPLICA_INTENT_KEY] = intent_ref.model_dump(mode="json")
    subject_refs = {
        role: SelectedArtifactRef.model_validate(ref.model_dump(mode="python"))
        for role, ref in resolved.job_spec.input_refs.items()
    }
    cas_root = cas_root.resolve()
    if dispatch:
        if (
            prior.search_source_profile is None
            or prior.search_source_profile.profile_kind != "configured_native_gp"
        ):
            raise ValueError("search_replica_native_profile_required")

        def same_store(requested_root: Path) -> CoreJSONArtifactStore:
            if requested_root.resolve() != cas_root:
                raise ValueError("search_replica_store_root_mismatch")
            return store

        outcome = paid_executor.run_once(
            spec=resolved.job_spec,
            method_state=method_state,
            request_basis=request_basis,
            subject_refs=subject_refs,
            cas_root=cas_root,
            store_factory=same_store,
        )
    else:
        outcome = paid_executor.read_settled(
            spec=resolved.job_spec,
            method_state=method_state,
            request_basis=request_basis,
            subject_refs=subject_refs,
            cas_root=cas_root,
        )
    return resolved, prior, request_basis, outcome


def _publish_selected_search_replica(
    store: CoreJSONArtifactStore,
    *,
    intent_ref: ArtifactRef,
    base_profile: SearchMethodRunProfile,
    paid_executor: PaidMethodJobExecutor,
    dispatch: bool = False,
) -> ArtifactRef:
    """Complete the requested selected observation and persist its exact lineage."""
    resolved, prior, request_basis, outcome = _resolve_paid_search_replica(
        store,
        intent_ref=intent_ref,
        base_profile=base_profile,
        paid_executor=paid_executor,
        dispatch=dispatch,
    )
    evaluation = _build_replica_evaluation(
        store, resolved, prior, intent_ref, request_basis, outcome
    )
    return persist_benchmark_evaluation(
        store,
        evaluation,
        inputs=_replica_publication_inputs(evaluation, base_profile, intent_ref, outcome),
        return_selected_profile=True,
    )


def _replica_publication_inputs(
    evaluation: BenchmarkEvaluation,
    base_profile: SearchMethodRunProfile,
    intent_ref: ArtifactRef,
    outcome: PaidMethodJobOutcome,
) -> list[InputRef]:
    """Use the benchmark writer's complete selected lineage, with two owner edges."""
    return _benchmark_evaluation_input_refs(
        evaluation,
        suite_ref=base_profile.suite_ref,
        inputs=[
            input_ref_from_artifact_ref(base_profile.suite_ref, role="benchmark_suite"),
            input_ref_from_artifact_ref(intent_ref, role=_SEARCH_REPLICA_INTENT_ROLE),
            input_ref_from_artifact_ref(outcome.receipt_ref, role="method_job_compute_receipt"),
        ],
    )


def _require_published_search_replica(
    store: CoreJSONArtifactStore,
    *,
    manifest: ArtifactManifest,
    evaluation: BenchmarkEvaluation,
    base_profile: SearchMethodRunProfile,
    paid_executor: PaidMethodJobExecutor,
) -> None:
    """Independently reopen the paid owner and reproduce the selected evaluation."""
    basis = evaluation.metadata.get("method_request_basis")
    if not isinstance(basis, Mapping):
        raise ValueError("search_replica_request_unavailable")
    intent_ref = ArtifactRef.model_validate(basis.get(_SEARCH_REPLICA_INTENT_KEY))
    resolved, prior, request_basis, outcome = _resolve_paid_search_replica(
        store, intent_ref=intent_ref, base_profile=base_profile, paid_executor=paid_executor
    )
    selected = _build_replica_evaluation(store, resolved, prior, intent_ref, request_basis, outcome)
    expected_edges = {
        edge.role: edge
        for edge in _replica_publication_inputs(selected, base_profile, intent_ref, outcome)
    }
    if (
        evaluation != selected
        or len(manifest.inputs) != len(expected_edges)
        or {edge.role: edge for edge in manifest.inputs} != expected_edges
    ):
        raise ValueError("search_replica_published_source_mismatch")


def _build_replica_evaluation(
    store: CoreJSONArtifactStore,
    resolved: ResolvedSearchReplica,
    prior: BenchmarkEvaluation,
    intent_ref: ArtifactRef,
    request_basis: dict[str, object],
    outcome: PaidMethodJobOutcome,
) -> BenchmarkEvaluation:
    """Read the selected numerical result and issue a current-only candidate record."""
    base_profile = resolved.intent.base_profile
    prior_profile = prior.search_source_profile
    if prior_profile is None or prior_profile.profile_kind != "configured_native_gp":
        raise ValueError("search_replica_native_profile_required")
    result_ref = outcome.job_result.method_result_ref
    evidence_ref = outcome.job_result.method_evidence_ref
    if result_ref is None or evidence_ref is None:
        raise ValueError("search_replica_selected_outputs_required")
    result_ref = ArtifactRef.model_validate(result_ref.model_dump(mode="json"))
    evidence_ref = ArtifactRef.model_validate(evidence_ref.model_dump(mode="json"))

    output = load_json_artifact(store, result_ref)
    if not isinstance(output, Mapping):
        raise ValueError("search_replica_result_unavailable")
    metric_output = output.get("result")
    metrics = metric_output if isinstance(metric_output, Mapping) else output
    unit_map = metrics.get("metric_units")
    raw_value = metrics.get(base_profile.primary_metric)
    if (
        not isinstance(unit_map, Mapping)
        or unit_map.get(base_profile.primary_metric) != base_profile.unit
        or raw_value is None
        or isinstance(raw_value, bool)
    ):
        raise ValueError("search_replica_measured_metric_unavailable")
    try:
        value = float(raw_value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError("search_replica_measured_metric_unavailable") from exc
    if not isfinite(value):
        raise ValueError("search_replica_measured_metric_unavailable")

    from .runtime import MethodJobBenchmarkEvaluator

    source_profile = BayesianSourceProfile(
        profile_kind=prior_profile.profile_kind,
        optimizer_fqn=prior_profile.optimizer_fqn,
        proposal_source=_SEARCH_REPLICA_PROPOSAL_SOURCE,
        search_space_fingerprint=base_profile.search_space_fingerprint,
        context_fingerprint=base_profile.context_fingerprint,
        objective_fingerprint=base_profile.objective_fingerprint,
    )
    profile_payload = source_profile.model_dump(mode="json", exclude_none=True)
    job_key = outcome.job_result.job_key.value
    receipt = {
        "schema_version": "1",
        "authority_purpose": "candidate_search_history_profile",
        "grade": "candidate_only",
        "profile": profile_payload,
        "profile_sha256": _search_source_fingerprint(profile_payload),
        "proposal": {
            "proposal_id": f"search-replica:{intent_ref.artifact_id}",
            "params": prior.metadata["search_source_profile_receipt"]["proposal"]["params"],
        },
        "candidate_ref": prior.candidate_ref.model_dump(mode="json"),
        "suite_ref": base_profile.suite_ref.model_dump(mode="json"),
        "method_request_basis": request_basis,
        "method_result_ref": result_ref.model_dump(mode="json"),
        "method_evidence_ref": evidence_ref.model_dump(mode="json"),
        "method_job_key": job_key,
        "metric": base_profile.primary_metric,
        "direction": base_profile.direction,
        "split": base_profile.split,
        "unit": base_profile.unit,
        "scalar_score": -value if base_profile.direction == "maximize" else value,
    }
    receipt["receipt_sha256"] = _search_source_fingerprint(receipt)
    selected_metric = {base_profile.primary_metric: value}
    split = BenchmarkSplit(base_profile.split)
    return BenchmarkEvaluation(
        loop_id=prior.loop_id,
        suite_id=prior.suite_id,
        suite_version=prior.suite_version,
        candidate_ref=prior.candidate_ref,
        method_result_ref=result_ref,
        method_evidence_ref=evidence_ref,
        method_job_key=job_key,
        search_source_profile=source_profile,
        selection_metrics=selected_metric if split is BenchmarkSplit.SELECTION else {},
        holdout_metrics=selected_metric if split is BenchmarkSplit.HOLDOUT else {},
        sample_counts=MethodJobBenchmarkEvaluator._sample_counts(metrics.get("sample_counts")),
        guardrails=MethodJobBenchmarkEvaluator._guardrails(metrics.get("guardrails")),
        status="measured_candidate",
        runtime_split_type=split,
        metadata={
            "metric_unit": base_profile.unit,
            "method_fqn": resolved.job_spec.method_fqn,
            "method_version": resolved.job_spec.method_version,
            "method_seed": resolved.job_spec.seed,
            "method_job_key": job_key,
            "method_input_bindings": base_profile.candidate_input_bindings,
            "method_request_basis": request_basis,
            "method_job_compute_receipt_ref": outcome.receipt_ref.model_dump(mode="json"),
            "search_source_profile_receipt": receipt,
        },
    )
