"""Prepare an independent Search MethodJob repeat on one exact measurement basis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    CoreJSONArtifactStore,
    validate_core_model_json_artifact,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.canon import CanonSpec
from polisyos.scientist.compute.job_spec import JobSpec

from .models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    SearchMethodRunProfile,
    load_model_artifact,
)
from .source_profile_verification import (
    _method_request_matches_search_run_profile,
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
    if "search_replica_intent_ref" in prior.metadata or any(
        edge.role == "search_replica_intent" for edge in prior_manifest.inputs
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
