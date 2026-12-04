"""Admit an exact observed result for an isolated data-only publication test."""

from __future__ import annotations

from datetime import date
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    InputRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.scientist.policy_design.current_policy import read_current_policy_comparison
from polisyos.scientist.policy_design.current_policy_inputs import (
    CurrentPolicyTrust,
    PolicyDeliveryJournal,
    PolicyPopulation,
    PolicySlice,
    load_policy_input,
)
from polisyos.scientist.policy_design.output import (
    load_policy_artifact_bundle,
    load_replayable_audit_bundle,
)

_KIND = "runtime.quality.local_data_only_test_eligibility"
_SCHEMA = "polisyos.runtime.quality.LocalDataOnlyTestEligibility"
_VERSION = "1.0"
_PRODUCER = ProducerInfo(
    component="polisyos.runtime.quality.local_data_only_test", version=_VERSION
)
_COMPARISON_KIND = "scientist.current_policy_comparison"
_BUNDLE_KIND = "scientist.policy_artifact_bundle"
_Text = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]


class LocalDataOnlyTestObservation(BaseModel):
    """Report the observed count of cases in one complete, named test-source slice."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    case_id: _Text
    scope: PolicySlice
    population_ref: ArtifactRef
    journal_ref: ArtifactRef
    measurement_ref: ArtifactRef
    measurement_version: _Text
    observed_through: date
    known_on: date
    population_cases: int = Field(strict=True, ge=20)
    registered_cases: int = Field(strict=True, ge=0)
    completed_cases: int = Field(strict=True, ge=0)
    unit: Literal["case"] = "case"

    @property
    def data_claim(self) -> str:
        """Render the precise descriptive claim allowed on the test record."""
        return (
            f"Local test observation for {self.case_id} "
            f"({self.scope.district}/{self.scope.group}/{self.scope.channel}) "
            f"through {self.observed_through.isoformat()}. "
            f"{self.completed_cases} of {self.population_cases} cases completed. "
            f"{self.registered_cases} cases registered."
        )


class LocalDataOnlyTestEligibility(BaseModel):
    """Bind one exact local publication input, with explicit non-authority purposes."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    ARTIFACT_KIND: ClassVar[str] = _KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = _SCHEMA
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = _VERSION

    schema_version: Literal["1.0"] = "1.0"
    authority_purpose: Literal["local_test_publication_only"] = "local_test_publication_only"
    may_not_use_for: tuple[
        Literal["production_promotion"],
        Literal["real_public_release"],
        Literal["causal_effect"],
    ] = ("production_promotion", "real_public_release", "causal_effect")
    tenant_id: _Text
    cell_id: _Text
    run_id: _Text
    bundle_ref: ArtifactRef
    comparison_ref: ArtifactRef
    observation: LocalDataOnlyTestObservation

    @property
    def data_claim(self) -> str:
        """Expose only the rederived descriptive text for the test publication."""
        return self.observation.data_claim


def _require_selected(ref: ArtifactRef, kind: str) -> None:
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
    ):
        raise ValueError("local_data_only_test_exact_profile_required")


def _observation(
    store: FileSystemCAS,
    comparison_ref: ArtifactRef,
    *,
    scope: PolicySlice,
    trust: CurrentPolicyTrust,
) -> LocalDataOnlyTestObservation:
    resolved = read_current_policy_comparison(store, comparison_ref, trust=trust)
    comparison = resolved.comparison
    if resolved.status != "available" or comparison is None:
        raise ValueError("local_data_only_test_comparison_unverified")
    request = comparison.request
    population = load_policy_input(store, PolicyPopulation, request.population_ref)
    journal = load_policy_input(store, PolicyDeliveryJournal, request.journal_ref)
    cutoff = min(journal.observed_through, request.effective_on)
    if (
        journal.known_on > request.known_on
        or journal.measurement_version != comparison.measurement.version
    ):
        raise ValueError("local_data_only_test_source_cutoff_unverified")
    cohort = {
        case.case_id: case.arrived_on
        for case in population.cases
        if case.scope == scope and case.arrived_on <= request.effective_on
    }
    observations = {row.case_id: row for row in journal.records if row.case_id in cohort}
    if len(cohort) < 20 or cohort.keys() != observations.keys() or max(cohort.values()) > cutoff:
        raise ValueError("local_data_only_test_cohort_coverage_incomplete")
    completed = sum(
        row.completed_on is not None and row.completed_on <= cutoff for row in observations.values()
    )
    registered = sum(
        row.registered_on is not None and row.registered_on <= cutoff
        for row in observations.values()
    )
    native = [
        slice_result.outcome
        for scenario in comparison.scenarios
        if scenario.disposition == "observed_practice"
        for slice_result in scenario.scoped_outcomes
        if slice_result.scope == scope
    ]
    if len(native) != 1 or (
        native[0].completed,
        native[0].registered,
        native[0].population_cases,
        native[0].evidenced_cases,
    ) != (completed, registered, len(cohort), len(cohort)):
        raise ValueError("local_data_only_test_observation_recompute_mismatch")
    return LocalDataOnlyTestObservation(
        case_id=request.case_id,
        scope=scope,
        population_ref=request.population_ref,
        journal_ref=request.journal_ref,
        measurement_ref=request.measurement_ref,
        measurement_version=comparison.measurement.version,
        observed_through=cutoff,
        known_on=journal.known_on,
        population_cases=len(cohort),
        registered_cases=registered,
        completed_cases=completed,
    )


def _derive(
    store: FileSystemCAS,
    *,
    bundle_ref: ArtifactRef,
    comparison_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
    run_id: str,
    scope: PolicySlice,
    trust: CurrentPolicyTrust,
) -> LocalDataOnlyTestEligibility:
    _require_selected(bundle_ref, _BUNDLE_KIND)
    _require_selected(comparison_ref, _COMPARISON_KIND)
    bundle = load_policy_artifact_bundle(store, bundle_ref)
    replay_ref = bundle.replayable_audit_bundle_ref
    _require_selected(replay_ref, "scientist.replayable_audit_bundle")
    if load_replayable_audit_bundle(store, replay_ref).run_id != run_id:
        raise ValueError("local_data_only_test_bundle_run_mismatch")
    audit_matches = [
        index
        for index, ref in enumerate(bundle.audit_refs)
        if artifact_ref_identity_key(ref) == artifact_ref_identity_key(comparison_ref)
    ]
    if len(audit_matches) != 1:
        raise ValueError("local_data_only_test_bundle_observation_mismatch")
    expected_input = input_ref_from_artifact_ref(
        comparison_ref, role=f"upstream_audit_ref:{audit_matches[0]}"
    )
    if tuple(store.get_manifest(bundle_ref).inputs or ()).count(expected_input) != 1:
        raise ValueError("local_data_only_test_bundle_lineage_mismatch")
    return LocalDataOnlyTestEligibility(
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id=run_id,
        bundle_ref=bundle_ref,
        comparison_ref=comparison_ref,
        observation=_observation(store, comparison_ref, scope=scope, trust=trust),
    )


def _inputs(receipt: LocalDataOnlyTestEligibility) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(receipt.bundle_ref, role="selected_policy_bundle"),
        input_ref_from_artifact_ref(receipt.comparison_ref, role="observed_comparison"),
    ]


def produce_local_data_only_test_eligibility(
    store: FileSystemCAS,
    *,
    bundle_ref: ArtifactRef,
    comparison_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
    run_id: str,
    scope: PolicySlice,
    trust: CurrentPolicyTrust,
) -> ArtifactRef:
    """Persist the observed test input after recomputing its exact bundle and source.

    The deployment admits this artifact only against an independently configured
    local scope and a native run. No caller-supplied result or promotion flag
    participates in the comparison.
    """
    selected_store = store.for_tenant(tenant_id, cell_id)
    receipt = _derive(
        selected_store,
        bundle_ref=bundle_ref,
        comparison_ref=comparison_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id=run_id,
        scope=scope,
        trust=trust,
    )
    return selected_store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=_KIND,
            media_type=receipt.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=_SCHEMA, version=_VERSION),
            producer=_PRODUCER,
            inputs=_inputs(receipt),
        ),
        return_selected_profile=True,
    )


def resolve_local_data_only_test_eligibility(
    store: FileSystemCAS,
    receipt_ref: ArtifactRef,
    *,
    bundle_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
    run_id: str,
    trust: CurrentPolicyTrust,
) -> LocalDataOnlyTestEligibility:
    """Replay the selected receipt through its tenant-scoped view."""
    return replay_local_data_only_test_eligibility(
        store.for_tenant(tenant_id, cell_id),
        receipt_ref,
        bundle_ref=bundle_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id=run_id,
        trust=trust,
    )


def replay_local_data_only_test_eligibility(
    store: FileSystemCAS,
    receipt_ref: ArtifactRef,
    *,
    bundle_ref: ArtifactRef,
    tenant_id: str,
    cell_id: str,
    run_id: str,
    trust: CurrentPolicyTrust,
) -> LocalDataOnlyTestEligibility:
    """Recompute the receipt on the caller's already authorized store instance.

    The publication owner records and replays an exact read closure. Creating a
    second store here would discard that instance's capability and read capture.
    """
    _require_selected(receipt_ref, _KIND)
    receipt = validate_core_model_json_artifact(LocalDataOnlyTestEligibility, store, receipt_ref)
    if (receipt.tenant_id, receipt.cell_id, receipt.run_id) != (
        tenant_id,
        cell_id,
        run_id,
    ) or artifact_ref_identity_key(receipt.bundle_ref) != artifact_ref_identity_key(bundle_ref):
        raise ValueError("local_data_only_test_scope_mismatch")
    manifest = store.get_manifest(receipt_ref)
    if manifest.producer != _PRODUCER or list(manifest.inputs or ()) != _inputs(receipt):
        raise ValueError("local_data_only_test_receipt_lineage_mismatch")
    expected = _derive(
        store,
        bundle_ref=bundle_ref,
        comparison_ref=receipt.comparison_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id=run_id,
        scope=receipt.observation.scope,
        trust=trust,
    )
    if expected.model_dump(mode="json") != receipt.model_dump(mode="json"):
        raise ValueError("local_data_only_test_receipt_recompute_mismatch")
    return receipt
