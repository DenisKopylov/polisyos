"""Bind deployment-selected descriptive evidence to an admitted candidate run."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactRef,
    ArtifactTenantContextInfo,
    ArtifactWriteOptions,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.contracts import DataSnapshot, DataSnapshotRef
from polisyos.fabric import SourceAccessRefusal
from polisyos.runtime.http.services.source_retirement import (
    REVIEWED_SOURCE_BINDING_COMPONENT,
    REVIEWED_SOURCE_BINDING_KIND,
)
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    ProblemFramingRepository,
    problem_framing_selection_ref,
)
from polisyos.scientist.evidence.claims import (
    hold_reviewed_factual_measure_projection,
    source_claim_use_request,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Protocol

    from polisyos.core import RunManifest
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.core.security import AccessScope
    from polisyos.fabric import SourceUseRequest
    from polisyos.runtime.http.routes.source_claims import (
        SourceClaimReadProfile,
        SourceClaimReadSelection,
    )
    from polisyos.runtime.http.services.source_retirement import SourceRetirementService
    from polisyos.runtime.quality import DesignProblem
    from polisyos.runtime.quality.problem_framing import ProblemFramingSelectionRequest
    from polisyos.scientist.evidence.claims import SourceClaimTarget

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


_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class _ReviewedFactualMeasureInput(BaseModel):
    """Owned receipt for verified descriptive evidence in the restricted library."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ARTIFACT_KIND: ClassVar[str] = REVIEWED_SOURCE_BINDING_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.reviewed_factual_measure_input"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1"

    schema_version: Literal["1"] = "1"
    authority_purpose: Literal["candidate_research_input"] = "candidate_research_input"
    tenant_id: str
    cell_id: str
    actor_subject: str
    actor_issuer_sha256: _Digest
    job_id: str
    run_id: str
    core_run_id: str
    claim_id: str
    ledger_ref: ArtifactRef
    review_ref: ArtifactRef
    data_snapshot_ref: DataSnapshotRef
    frame_selection_ref: ArtifactRef
    as_of: date
    purpose: str
    audience: str
    grant_event_sha256: _Digest
    raw_sha256: _Digest
    measure_sha256: _Digest


@dataclass(frozen=True, slots=True)
class _VerifiedProjection:
    """Bind the current reviewed result to its exact source and grant."""

    use: SourceUseRequest
    grant_event_sha256: str
    raw_sha256: str
    measure_sha256: str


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


def _reviewed_source_library(
    profile: SourceClaimReadProfile,
    selection: ReviewedFactualMeasureRunSelection,
    *,
    owner: SourceRetirementService,
    scope: AccessScope,
) -> tuple[FileSystemCAS, SourceUseRequest]:
    """Resolve a configured library input for the exact recipient and use."""
    claim = selection.claim
    if (
        scope.cell_id is None
        or scope.principal_type != "user"
        or (scope.tenant_id, scope.cell_id, scope.user_sub)
        != (claim.tenant_id, claim.cell_id, claim.subject)
        or owner.rights is not profile.rights
        or not owner.covers(scope)
    ):
        raise SourceAccessRefusal("reviewed_factual_measure_run_scope_changed")
    library = profile.store.for_tenant(scope.tenant_id, scope.cell_id)
    use = source_claim_use_request(library, claim.candidate_ref)
    if (use.purpose, use.audience) != (owner.use_purpose, owner.use_audience):
        raise SourceAccessRefusal("reviewed_factual_measure_source_use_changed")
    return library, use


def require_current_reviewed_source_rights(
    profile: SourceClaimReadProfile,
    selection: ReviewedFactualMeasureRunSelection,
    *,
    owner: SourceRetirementService,
    scope: AccessScope,
) -> None:
    """Reopen the admitted source grant at dispatch without rescanning the data."""
    _, use = _reviewed_source_library(profile, selection, owner=owner, scope=scope)
    ref = selection.claim.historical_ledger_ref
    if ref is None:
        raise SourceAccessRefusal("reviewed_factual_measure_selection_incomplete")
    with profile.rights.admit(scope, use, ("read", "derive", "release", "store")) as head:
        binding = profile.rights.source_binding_for_ref(ref)
        if binding is None or binding.grant_event_sha256 != head.grant_event_sha256:
            raise SourceAccessRefusal("reviewed_factual_measure_ledger_unbound")


@contextmanager
def _hold_verified_projection(
    profile: SourceClaimReadProfile,
    selection: ReviewedFactualMeasureRunSelection,
    *,
    owner: SourceRetirementService,
    scope: AccessScope,
) -> Iterator[_VerifiedProjection]:
    """Keep the reviewed ledger and the same Fabric source under current rights."""
    claim = selection.claim
    ref = claim.historical_ledger_ref
    target = claim.target
    if ref is None or target is None or claim.review_ref is None:
        raise SourceAccessRefusal("reviewed_factual_measure_selection_incomplete")
    library, use = _reviewed_source_library(profile, selection, owner=owner, scope=scope)
    raw_sha256 = _fabric_source_sha256(owner, scope, selection.data_snapshot_ref)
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
    ) as (record, measure):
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
        grant_event = record.metadata.get("source_rights_event_sha256")
        if not isinstance(grant_event, str):
            raise SourceAccessRefusal("reviewed_factual_measure_grant_unavailable")
        yield _VerifiedProjection(
            use=use,
            grant_event_sha256=grant_event,
            raw_sha256=raw_sha256,
            measure_sha256="sha256:"
            + sha256(to_canonical_bytes(measure.model_dump(mode="json"))).hexdigest(),
        )


def _require_target_scope(
    target: SourceClaimTarget | None,
    *,
    groups: set[str],
    data_time: str | None,
    jurisdiction: str | None,
) -> None:
    if (
        target is None
        or target.group not in groups
        or data_time != target.as_of.isoformat()
        or target.jurisdiction not in (None, jurisdiction)
    ):
        raise SourceAccessRefusal("reviewed_factual_measure_frame_scope_changed")


def require_reviewed_factual_measure(
    profile: SourceClaimReadProfile,
    selection: ReviewedFactualMeasureRunSelection,
    *,
    owner: SourceRetirementService,
    scope: AccessScope,
    question: str,
) -> None:
    """Verify the configured factual input before a candidate producer is allowed to run."""
    if scope.cell_id is None or scope.user_sub is None:
        raise SourceAccessRefusal("reviewed_factual_measure_run_scope_changed")
    with _hold_verified_projection(profile, selection, owner=owner, scope=scope):
        store = owner.cas.for_tenant(scope.tenant_id, scope.cell_id)
        revision = ProblemFramingRepository(store).validate_selection(
            selection.framing,
            question=question,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            actor_subject=scope.user_sub,
        )
        frame = next(
            item
            for item in revision.submission.frames
            if item.frame_id == selection.framing.frame_id
        )
        _require_target_scope(
            selection.claim.target,
            groups={item.name for item in frame.target_population},
            data_time=frame.jurisdiction_time.data_time,
            jurisdiction=frame.jurisdiction_time.region,
        )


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
) -> ArtifactRef:
    """Record the reviewed evidence through a run-owned, source-bound receipt.

    The private document, review and ledger stay in the restricted library.
    The receipt retains their exact selected identities and a digest of the
    recomputed measure for reconciliation with a scoped evidence read.
    """
    claim = selection.claim
    if (
        scope.cell_id is None
        or scope.user_sub is None
        or claim.review_ref is None
        or claim.historical_ledger_ref is None
        or claim.target is None
        or core.run_manifest.control_job_id != job_id
        or core.run_manifest.execution_profile != "dev"
        or (core.tenant_id, core.cell_id) != (scope.tenant_id, scope.cell_id)
    ):
        raise SourceAccessRefusal("reviewed_factual_measure_run_scope_changed")
    runtime_store = owner.cas.for_tenant(scope.tenant_id, scope.cell_id)
    frame_ref = problem_framing_selection_ref(problem)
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
    claimed_frame = problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    if (
        problem.design_problem_id != selection.framing.frame_id
        or claimed_frame["revision_ref"] != selection.framing.revision_ref.model_dump(mode="json")
        or claimed_frame["frame_scope_ref"] != selection.framing.frame_scope_ref
    ):
        raise SourceAccessRefusal("reviewed_factual_measure_frame_scope_changed")
    _require_target_scope(
        claim.target,
        groups={stakeholder.name for stakeholder in problem.stakeholders},
        data_time=problem.jurisdiction_time.data_time,
        jurisdiction=problem.jurisdiction_time.region,
    )

    with _hold_verified_projection(profile, selection, owner=owner, scope=scope) as proof:
        receipt = _ReviewedFactualMeasureInput(
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            actor_subject=scope.user_sub,
            actor_issuer_sha256=selection.actor_issuer_sha256,
            job_id=job_id,
            run_id=control_run_id,
            core_run_id=core.run_manifest.run_id,
            claim_id=claim.claim_id,
            ledger_ref=claim.historical_ledger_ref,
            review_ref=claim.review_ref,
            data_snapshot_ref=selection.data_snapshot_ref,
            frame_selection_ref=frame_ref,
            as_of=claim.target.as_of,
            purpose=proof.use.purpose,
            audience=proof.use.audience,
            grant_event_sha256=proof.grant_event_sha256,
            raw_sha256=proof.raw_sha256,
            measure_sha256=proof.measure_sha256,
        )
        ref = runtime_store.put_json(
            receipt.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind=receipt.ARTIFACT_KIND,
                media_type=receipt.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION
                ),
                producer=ProducerInfo(component=REVIEWED_SOURCE_BINDING_COMPONENT, version="1"),
                inputs=[
                    input_ref_from_artifact_ref(frame_ref, role="frame_selection"),
                    input_ref_from_artifact_ref(
                        selection.data_snapshot_ref, role="fabric_snapshot"
                    ),
                ],
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=scope.tenant_id, cell_id=scope.cell_id
                ),
                governance=ArtifactGovernanceInfo(classification="internal"),
            ),
            return_selected_profile=True,
        )

    # The journal rejects binding if the grant stopped being current after the
    # store write. Delivery also rejects an unbound receipt from this producer.
    profile.rights.bind_artifacts(scope, proof.use, (ref,))
    with profile.rights.admit(scope, proof.use, ("read", "derive", "release", "store")) as head:
        binding = profile.rights.source_binding_for_ref(ref)
        if (
            binding is None
            or binding.grant_event_sha256 != head.grant_event_sha256
            or head.grant_event_sha256 != receipt.grant_event_sha256
            or validate_core_model_json_artifact(_ReviewedFactualMeasureInput, runtime_store, ref)
            != receipt
        ):
            raise SourceAccessRefusal("reviewed_factual_measure_receipt_unverified")
        if ref not in core.run_manifest.inputs:
            core.add_input(ref)
    return ref
