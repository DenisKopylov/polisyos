"""Bind deployment-selected descriptive evidence to an admitted candidate run."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from polisyos.core.artifacts import ArtifactRef, validate_core_model_json_artifact
from polisyos.core.contracts import DataSnapshot
from polisyos.fabric import SourceAccessRefusal
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingRepository,
    problem_framing_selection_ref,
)
from polisyos.scientist.evidence.claims import (
    hold_reviewed_factual_measure_projection,
    source_claim_use_request,
)

if TYPE_CHECKING:
    from typing import Protocol

    from polisyos.core import RunManifest
    from polisyos.core.contracts import DataSnapshotRef
    from polisyos.core.security import AccessScope
    from polisyos.runtime.http.routes.source_claims import (
        SourceClaimReadProfile,
        SourceClaimReadSelection,
    )
    from polisyos.runtime.http.services.source_retirement import SourceRetirementService
    from polisyos.runtime.quality import DesignProblem
    from polisyos.runtime.quality.problem_framing import ProblemFramingSelectionRequest

    class _ReviewedSourceRunOwner(Protocol):
        @property
        def run_manifest(self) -> RunManifest: ...

        @property
        def tenant_id(self) -> str | None: ...

        @property
        def cell_id(self) -> str | None: ...

        def add_input(self, ref: ArtifactRef) -> None: ...


@dataclass(frozen=True, slots=True)
class ReviewedFactualMeasureRunSelection:
    """Select an existing reviewed claim for an exact local frame and Fabric snapshot."""

    framing: ProblemFramingSelectionRequest
    data_snapshot_ref: DataSnapshotRef
    actor_issuer_sha256: str
    claim: SourceClaimReadSelection

    def __post_init__(self) -> None:
        """Require selected source profiles, a scoped review and a verified issuer identity."""
        if (
            self.framing.revision_ref.manifest_profile_sha256 is None
            or self.data_snapshot_ref.manifest_profile_sha256 is None
            or self.claim.review_ref is None
            or self.claim.target is None
            or self.claim.historical_ledger_ref is None
            or len(self.actor_issuer_sha256) != 71
            or not self.actor_issuer_sha256.startswith("sha256:")
            or any(char not in "0123456789abcdef" for char in self.actor_issuer_sha256[7:])
        ):
            raise ValueError("reviewed_factual_measure_selection_incomplete")

    @property
    def framing_slot(self) -> tuple[str, str]:
        """Identify a configured frame before validating the request's full selected profile."""
        return str(self.framing.revision_ref.artifact_id), self.framing.frame_id


def _fabric_source_sha256(
    owner: SourceRetirementService,
    scope: AccessScope,
    ref: DataSnapshotRef,
) -> str:
    from polisyos.fabric.data_plane import verify_live_ingestion_snapshot_profile
    from polisyos.fabric.ingestion import (
        load_source_evidence_bundle,
        verify_live_ingestion_evidence_profile,
    )
    from polisyos.runtime.quality.semantic_epoch import _connector_cache_payload_mapping

    store = owner.cas.for_tenant(scope.tenant_id, scope.cell_id)
    snapshot = validate_core_model_json_artifact(DataSnapshot, store, ref)
    verify_live_ingestion_snapshot_profile(store, ref, snapshot)
    if snapshot.evidence_ref is None or snapshot.data_ref.kind != "connector_cache.payload":
        raise SourceAccessRefusal("reviewed_factual_measure_fabric_source_unavailable")
    bundle, _ = load_source_evidence_bundle(
        store, snapshot.evidence_ref, require_selected_profile=True
    )
    verify_live_ingestion_evidence_profile(store, snapshot.evidence_ref, bundle)
    if bundle.sources != [snapshot.data_ref] or snapshot.data_ref.media_type not in {
        "application/vnd.polisyos.cached-result+application/parquet",
        "application/vnd.polisyos.cached-result+application/json",
    }:
        raise SourceAccessRefusal("reviewed_factual_measure_fabric_source_unavailable")
    envelope = _connector_cache_payload_mapping(
        store.get_bytes(snapshot.data_ref), media_type=snapshot.data_ref.media_type
    )
    version = envelope["version"]
    if not isinstance(version, dict) or not isinstance(version.get("content_hash"), str):
        raise SourceAccessRefusal("reviewed_factual_measure_fabric_source_unavailable")
    return version["content_hash"]


def attach_reviewed_factual_measure(
    profile: SourceClaimReadProfile,
    selection: ReviewedFactualMeasureRunSelection,
    *,
    owner: SourceRetirementService,
    scope: AccessScope,
    problem: DesignProblem,
    control_run_id: str,
    job_id: str,
    core: _ReviewedSourceRunOwner,
) -> None:
    """Reopen the owned frame and record its exact reviewed ledger as a Core input.

    The input locator identifies a verified descriptive research artifact in the
    restricted library. The Core outputs and model request remain independent
    of that library and its contents.
    """
    claim = selection.claim
    ref = claim.historical_ledger_ref
    target = claim.target
    if (
        ref is None
        or target is None
        or claim.review_ref is None
        or scope.cell_id is None
        or scope.principal_type != "user"
        or (scope.tenant_id, scope.cell_id, scope.user_sub)
        != (claim.tenant_id, claim.cell_id, claim.subject)
        or core.run_manifest.control_job_id != job_id
        or core.run_manifest.execution_profile != "dev"
        or (core.tenant_id, core.cell_id) != (scope.tenant_id, scope.cell_id)
        or owner.rights is not profile.rights
        or not owner.covers(scope)
    ):
        raise SourceAccessRefusal("reviewed_factual_measure_run_scope_changed")
    frame_ref = problem_framing_selection_ref(problem)
    runtime_store = owner.cas.for_tenant(scope.tenant_id, scope.cell_id)
    if (
        frame_ref is None
        or ProblemFramingRepository(runtime_store).read_selected_problem(
            frame_ref,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            job_id=job_id,
            run_id=control_run_id,
        )
        != problem
    ):
        raise SourceAccessRefusal("reviewed_factual_measure_frame_unverified")
    claimed_frame = problem.nl_provenance.source_context["policy_problem_framing"]
    if (
        problem.design_problem_id != selection.framing.frame_id
        or claimed_frame["revision_ref"] != selection.framing.revision_ref.model_dump(mode="json")
        or claimed_frame["frame_scope_ref"] != selection.framing.frame_scope_ref
        or target.group not in {stakeholder.name for stakeholder in problem.stakeholders}
        or problem.jurisdiction_time.data_time != target.as_of.isoformat()
        or target.jurisdiction not in (None, problem.jurisdiction_time.region)
    ):
        raise SourceAccessRefusal("reviewed_factual_measure_frame_scope_changed")
    raw_sha256 = _fabric_source_sha256(owner, scope, selection.data_snapshot_ref)
    library = profile.store.for_tenant(scope.tenant_id, scope.cell_id)
    use = source_claim_use_request(library, claim.candidate_ref)
    if (use.purpose, use.audience) != (owner.use_purpose, owner.use_audience):
        raise SourceAccessRefusal("reviewed_factual_measure_source_use_changed")
    with hold_reviewed_factual_measure_projection(
        library,
        claim.candidate_ref,
        review_ref=claim.review_ref,
        ledger_ref=ref,
        rights=profile.rights,
        scope=scope,
        verifier=profile.verifier,
        appointments=profile.appointments,
        target=target,
    ) as (record, _measure):
        raw_inputs = [
            raw
            for raw in library.get_manifest(record.evidence_refs[0]).inputs or ()
            if raw.role == "raw"
        ]
        if (
            record.claim_id != claim.claim_id
            or len(raw_inputs) != 1
            or raw_inputs[0].manifest_profile_sha256 is None
            or str(raw_inputs[0].artifact_id) != raw_sha256
        ):
            raise SourceAccessRefusal("reviewed_factual_measure_source_identity_changed")
        if ref not in core.run_manifest.inputs:
            core.add_input(ArtifactRef.model_validate(ref.model_dump(mode="python")))
