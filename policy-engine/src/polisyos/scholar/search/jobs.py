"""Background/resumable deep-research jobs with CAS checkpoints and progress events."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import (
    artifact_ref_for_manifest,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.artifacts.async_store import (
    AsyncArtifactStoreAdapter,  # noqa: F401 - legacy monkeypatch surface
    ensure_async_artifact_store,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, ProducerInfo, SchemaInfo
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import (
    BoundedLivenessConfig,
    bounded_liveness_config_from_mapping,
)
from polisyos.scholar import (
    SCHOLAR_ACADEMIC_EVIDENCE_SCHEMA_VERSION,
    build_scholar_academic_evidence_report_from_web_bundle,
)
from polisyos.scholar.search._scoped_retrieval import (
    ScopedCorpusUnavailableError,
    verify_scoped_replay,
)
from polisyos.scholar.search.models import (
    QueryGraph,
    ResearchBrief,
    ResearchJobCheckpoint,
    ResearchJobStatus,
    ResearchProgressEvent,
    SearchBudgetControls,
    SearchConstraints,
    WebEvidenceBundle,
)
from polisyos.scholar.search.source_binding import validate_web_evidence_source_binding
from polisyos.scholar_requirement import (
    ScholarSupportRequirementSpec,
    normalize_scholar_support_requirement_specs,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.core.artifacts.protocol import ArtifactStore
    from polisyos.scholar.search.service import ScholarDeepSearchService


@dataclass
class _JobRecord:
    status: ResearchJobStatus
    task: asyncio.Task[WebEvidenceBundle] | None = None


def _resolve_status_index_path(store: ArtifactStore, status_root: Path | None) -> Path:
    if status_root is not None:
        base_root = status_root
    else:
        root_value = getattr(store, "root", None)
        if isinstance(root_value, Path):
            base_root = root_value
        elif isinstance(root_value, str):
            base_root = Path(root_value)
        else:
            base_root = Path.cwd() / ".polisyos" / "scholar_jobs"
    return base_root / "scholar_web_jobs" / "status_index.json"


def _bundle_runtime_ref(bundle: WebEvidenceBundle, *, suffix: str) -> str:
    payload = {
        "suffix": suffix,
        "bundle": bundle.model_dump(mode="json", exclude_none=True),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class DeepResearchJobManager:
    """Manage background deep-search jobs and checkpoint snapshots."""

    def __init__(
        self,
        *,
        service: ScholarDeepSearchService,
        cas: ArtifactStore,
        status_root: Path | None = None,
        liveness_config: BoundedLivenessConfig | Mapping[str, Any] | None = None,
    ) -> None:
        self._service = service
        self._cas = cas
        self._async_cas = ensure_async_artifact_store(cas)
        self._jobs: dict[str, _JobRecord] = {}
        self._status_index_path = _resolve_status_index_path(cas, status_root)
        self._liveness_config = bounded_liveness_config_from_mapping(liveness_config)
        self._load_status_index()

    def submit(
        self,
        *,
        question: str | None = None,
        brief: ResearchBrief | None = None,
        query_graph: QueryGraph | None = None,
        claim_texts: list[str] | None = None,
        requirement_specs: list[ScholarSupportRequirementSpec | Mapping[str, Any]] | None = None,
        constraints: SearchConstraints | None = None,
        budgets: SearchBudgetControls | None = None,
    ) -> str:
        """Start one background deep-search job and return its job ID."""
        job_id = f"research.{uuid.uuid4().hex[:24]}"
        status = ResearchJobStatus(job_id=job_id, status="pending")
        record = _JobRecord(status=status)
        self._jobs[job_id] = record
        self._persist_status_index()
        record.task = asyncio.create_task(
            self._run_job(
                job_id=job_id,
                question=question,
                brief=brief,
                query_graph=query_graph,
                claim_texts=claim_texts,
                requirement_specs=requirement_specs,
                constraints=constraints,
                budgets=budgets,
                resume_bundle=None,
            )
        )
        return str(job_id)

    async def resume(self, *, checkpoint_artifact_id: str) -> str:
        """Resume a failed/partial job from a CAS checkpoint artifact."""
        from polisyos.core.artifacts import aload_core_json_artifact

        payload = await aload_core_json_artifact(
            self._async_cas, ArtifactID.model_validate(checkpoint_artifact_id)
        )
        checkpoint = ResearchJobCheckpoint.model_validate(payload)
        resumed_bundle = checkpoint.bundle._validated_schema_1_1_candidate()
        job_id = str(checkpoint.job_id)
        # Only a failed, empty initial checkpoint can lack the scoped result.
        # Reopen the original request, never repurpose an unscoped search.
        retry_initial = (
            checkpoint.constraints is not None
            and checkpoint.constraints.scoped_query is not None
            and not resumed_bundle.is_scoped_discovery
        )
        if retry_initial and not (
            checkpoint.status == "failed"
            and checkpoint.retryable_read == "scoped_corpus"
            and not checkpoint.progress_events
            and resumed_bundle.partial
            and resumed_bundle.bundle_id == job_id
            and not (
                resumed_bundle.sources
                or resumed_bundle.snippets
                or resumed_bundle.claim_supports
                or resumed_bundle.query_graph.nodes
            )
            and checkpoint.brief == resumed_bundle.brief
            and checkpoint.query_graph == resumed_bundle.query_graph
        ):
            raise ValueError("scoped search checkpoint lacks the original discovery")
        self._jobs[job_id] = _JobRecord(
            status=ResearchJobStatus(
                job_id=job_id,
                status="pending",
                checkpoint_artifact_id=checkpoint_artifact_id,
                latest_event=checkpoint.progress_events[-1] if checkpoint.progress_events else None,
                result_bundle=resumed_bundle,
                error=checkpoint.error,
            )
        )
        self._persist_status_index()
        self._jobs[job_id].task = asyncio.create_task(
            self._run_job(
                job_id=job_id,
                question=checkpoint.brief.question,
                brief=None if retry_initial else checkpoint.brief,
                query_graph=None if retry_initial else checkpoint.query_graph,
                claim_texts=None
                if retry_initial
                else (
                    [item.claim_text for item in resumed_bundle.claim_supports]
                    or [checkpoint.brief.question]
                ),
                requirement_specs=checkpoint.requirement_specs,
                constraints=checkpoint.constraints,
                budgets=checkpoint.budgets,
                resume_bundle=None if retry_initial else resumed_bundle,
            )
        )
        return job_id

    def get_status(self, job_id: str) -> ResearchJobStatus:
        """Return current status and latest checkpoint metadata for one job."""
        if job_id not in self._jobs:
            raise KeyError(job_id)
        return self._jobs[job_id].status

    def get_snapshot(self, job_id: str) -> WebEvidenceBundle | None:
        """Return the latest partial/completed bundle for a job without awaiting a live task."""
        status = self.get_status(job_id)
        if status.result_bundle is not None:
            return status.result_bundle
        checkpoint_artifact_id = status.checkpoint_artifact_id
        if not checkpoint_artifact_id:
            return None
        payload = load_core_json_artifact(
            self._cas, ArtifactID.model_validate(checkpoint_artifact_id)
        )
        checkpoint = ResearchJobCheckpoint.model_validate(payload)
        return checkpoint.bundle

    def read_current_support(self, job_id: str) -> dict[str, Any]:
        """Reopen a completed job's exact source snapshots and replay its support."""
        status = self.get_status(job_id)
        if (
            status.status != "completed"
            or not status.checkpoint_artifact_id
            or not status.scholar_academic_evidence_artifact_id
        ):
            raise ValueError("scholar_support_job_incomplete")
        report_manifest = self._cas.get_manifest(status.scholar_academic_evidence_artifact_id)
        report_ref = artifact_ref_for_manifest(report_manifest)
        checkpoint_manifest = self._cas.get_manifest(status.checkpoint_artifact_id)
        checkpoint_ref = artifact_ref_for_manifest(checkpoint_manifest)
        if (
            report_manifest.kind != "scholar.academic_evidence"
            or checkpoint_manifest.kind != "scholar.web_research_checkpoint"
            or report_manifest.inputs
            != [input_ref_from_artifact_ref(checkpoint_ref, role="research_checkpoint")]
        ):
            raise ValueError("scholar_support_checkpoint_unbound")
        # The checkpoint selects the replay contract. An omitted report field
        # cannot turn a current run into a legacy one.
        checkpoint_owner = checkpoint_manifest.producer
        report_owner = report_manifest.producer
        if (
            checkpoint_owner is None
            or report_owner is None
            or checkpoint_owner.component != "polisyos.scholar.search.jobs"
            or checkpoint_owner.version not in {"1.0.0", "1.1.0"}
            or report_owner.component != checkpoint_owner.component
            or report_owner.version != checkpoint_owner.version
        ):
            raise ValueError("scholar_support_producer_mismatch")
        report = load_core_json_artifact(self._cas, report_ref)
        checkpoint = ResearchJobCheckpoint.model_validate(
            load_core_json_artifact(self._cas, checkpoint_ref)
        )
        if checkpoint.job_id != job_id or checkpoint.status != "completed":
            raise ValueError("scholar_support_checkpoint_mismatch")
        if checkpoint.bundle.brief.scoped_query is not None:
            if (
                checkpoint.constraints is None
                or checkpoint.constraints.scoped_query != checkpoint.bundle.brief.scoped_query
                or checkpoint.brief != checkpoint.bundle.brief
                or checkpoint.query_graph != checkpoint.bundle.query_graph
            ):
                raise ValueError("scoped search checkpoint mismatch")
            verify_scoped_replay(self._cas, checkpoint.bundle)
        binding = validate_web_evidence_source_binding(
            checkpoint.bundle, cas=self._cas, require_all_sources=True
        )
        if (
            not binding.passed
            or binding.warnings
            or not checkpoint.bundle.snippets
            or any(
                source.raw_artifact_ref is None
                or source.raw_artifact_ref.manifest_profile_sha256 is None
                for source in checkpoint.bundle.sources
                if source.fetch_status in {"ok", "cached"} and not source.paywalled
            )
        ):
            raise ValueError("scholar_support_source_binding_unverified")
        replay = build_scholar_academic_evidence_report_from_web_bundle(
            scholar_evidence_ref=_bundle_runtime_ref(checkpoint.bundle, suffix="academic-evidence"),
            bundle=checkpoint.bundle,
            corpus_snapshot_ref=_bundle_runtime_ref(checkpoint.bundle, suffix="corpus-snapshot"),
            lineage_ref=_bundle_runtime_ref(checkpoint.bundle, suffix="lineage"),
            runtime_event_ref=f"event://scholar/deep-research/{job_id}/academic-evidence",
            as_of=report["freshness"]["as_of"],
            source_binding_status="recomputed",
            requirement_specs=checkpoint.requirement_specs,
            source_bytes_store=self._cas,
            include_source_lineage=checkpoint_owner.version == "1.1.0",
        )
        spec = CanonSpec(forbid_floats=False)
        if to_canonical_bytes(report, spec) != to_canonical_bytes(replay, spec):
            raise ValueError("scholar_support_dependency_replay_mismatch")
        return replay

    async def wait(
        self,
        job_id: str,
        *,
        deadline_s: float | None = None,
    ) -> ResearchJobStatus:
        """Await job completion and return the latest status snapshot."""
        if job_id not in self._jobs:
            raise KeyError(job_id)
        record = self._jobs[job_id]
        if record.task is not None:
            liveness = self._liveness_config.resolve(
                "scholar.deep_research_job",
                requested_deadline_s=deadline_s,
            )
            done, _pending = await asyncio.wait({record.task}, timeout=liveness.deadline_s)
            if not done:
                record.task.cancel()
                record.status = record.status.model_copy(
                    update={
                        "status": "escalated",
                        "error": (f"bounded_liveness_deadline_exceeded:{liveness.producer_key}"),
                        "updated_at": datetime.now(UTC),
                    }
                )
                self._persist_status_index()
                return record.status
            await record.task
        return record.status

    async def _run_job(
        self,
        *,
        job_id: str,
        question: str | None,
        brief: ResearchBrief | None,
        query_graph: QueryGraph | None,
        claim_texts: list[str] | None,
        requirement_specs: list[ScholarSupportRequirementSpec | Mapping[str, Any]] | None,
        constraints: SearchConstraints | None,
        budgets: SearchBudgetControls | None,
        resume_bundle: WebEvidenceBundle | None,
    ) -> WebEvidenceBundle:
        record = self._jobs[job_id]
        record.status = record.status.model_copy(update={"status": "running"})
        self._persist_status_index()
        scholar_requirements = normalize_scholar_support_requirement_specs(requirement_specs)
        requirement_payloads = [
            requirement.model_dump(mode="json") for requirement in scholar_requirements
        ]

        # Until the fixed-corpus lookup has completed there is no discovery
        # result to attach. Keep the request in checkpoint.constraints.
        if resume_bundle is None and constraints and constraints.scoped_query is not None:
            brief_for_checkpoint = ResearchBrief(
                question=question or constraints.scoped_query.original_question,
                locale=constraints.locale,
            )
            graph_for_checkpoint = QueryGraph(brief=brief_for_checkpoint)
        else:
            brief_for_checkpoint = brief or ResearchBrief(question=question or "research")
            graph_for_checkpoint = query_graph or QueryGraph(brief=brief_for_checkpoint)
        bundle_for_checkpoint = resume_bundle or WebEvidenceBundle(
            bundle_id=job_id,
            brief=brief_for_checkpoint,
            query_graph=graph_for_checkpoint,
            partial=True,
        )
        progress_events: list[ResearchProgressEvent] = []

        async def _on_progress(
            event: ResearchProgressEvent,
            bundle: WebEvidenceBundle,
        ) -> None:
            nonlocal brief_for_checkpoint, graph_for_checkpoint, bundle_for_checkpoint
            patched_event = event.model_copy(update={"job_id": job_id})
            progress_events.append(patched_event)
            brief_for_checkpoint = bundle.brief
            graph_for_checkpoint = bundle.query_graph
            bundle_for_checkpoint = bundle
            checkpoint_ref = await self._persist_checkpoint_async(
                ResearchJobCheckpoint(
                    job_id=job_id,
                    status="running",
                    brief=brief_for_checkpoint,
                    query_graph=graph_for_checkpoint,
                    constraints=constraints,
                    budgets=budgets,
                    requirement_specs=requirement_payloads,
                    bundle=bundle_for_checkpoint,
                    progress_events=progress_events,
                )
            )
            record.status = ResearchJobStatus(
                job_id=job_id,
                status="running",
                checkpoint_artifact_id=str(checkpoint_ref.artifact_id),
                latest_event=patched_event.model_copy(
                    update={"checkpoint_artifact_id": str(checkpoint_ref.artifact_id)}
                ),
                result_bundle=bundle_for_checkpoint,
                updated_at=patched_event.created_at,
            )
            self._persist_status_index()

        try:
            bundle = await self._service.deep_search(
                question=question,
                brief=brief,
                query_graph=query_graph,
                claim_texts=claim_texts,
                requirement_specs=scholar_requirements,
                constraints=constraints,
                budgets=budgets,
                progress_callback=_on_progress,
                resume_bundle=resume_bundle,
            )
            checkpoint_ref = await self._persist_checkpoint_async(
                ResearchJobCheckpoint(
                    job_id=job_id,
                    status="completed",
                    brief=bundle.brief,
                    query_graph=bundle.query_graph,
                    constraints=constraints,
                    budgets=budgets,
                    requirement_specs=requirement_payloads,
                    bundle=bundle,
                    progress_events=progress_events,
                )
            )
            scholar_evidence_ref = await self._persist_scholar_academic_evidence_async(
                bundle,
                job_id=job_id,
                checkpoint_ref=checkpoint_ref,
                requirement_specs=scholar_requirements,
            )
            record.status = ResearchJobStatus(
                job_id=job_id,
                status="completed",
                checkpoint_artifact_id=str(checkpoint_ref.artifact_id),
                scholar_academic_evidence_artifact_id=str(scholar_evidence_ref.artifact_id),
                latest_event=progress_events[-1] if progress_events else None,
                result_bundle=bundle,
                updated_at=bundle.created_at,
            )
            self._persist_status_index()
            return bundle
        except Exception as exc:
            checkpoint_ref = await self._persist_checkpoint_async(
                ResearchJobCheckpoint(
                    job_id=job_id,
                    status="failed",
                    retryable_read="scoped_corpus"
                    if isinstance(exc, ScopedCorpusUnavailableError)
                    else None,
                    brief=brief_for_checkpoint,
                    query_graph=graph_for_checkpoint,
                    constraints=constraints,
                    budgets=budgets,
                    requirement_specs=requirement_payloads,
                    bundle=bundle_for_checkpoint,
                    progress_events=progress_events,
                    error=str(exc),
                )
            )
            scholar_evidence_ref = await self._persist_scholar_academic_evidence_async(
                bundle_for_checkpoint,
                job_id=job_id,
                checkpoint_ref=checkpoint_ref,
                requirement_specs=scholar_requirements,
            )
            record.status = ResearchJobStatus(
                job_id=job_id,
                status="failed",
                checkpoint_artifact_id=str(checkpoint_ref.artifact_id),
                scholar_academic_evidence_artifact_id=str(scholar_evidence_ref.artifact_id),
                latest_event=progress_events[-1] if progress_events else None,
                result_bundle=bundle_for_checkpoint,
                error=str(exc),
                updated_at=datetime.now(UTC),
            )
            self._persist_status_index()
            return bundle_for_checkpoint

    async def _persist_checkpoint_async(self, checkpoint: ResearchJobCheckpoint) -> ArtifactRef:
        checkpoint_payload = checkpoint.model_dump(mode="python")
        checkpoint_payload["bundle"] = (
            checkpoint.bundle._validated_schema_1_1_candidate().model_dump(mode="python")
        )
        persistable_checkpoint = ResearchJobCheckpoint.model_validate(checkpoint_payload)
        ref = await self._async_cas.put_json(
            persistable_checkpoint.model_dump(mode="json", exclude_none=True),
            ArtifactWriteOptions(
                kind="scholar.web_research_checkpoint",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.scholar.web_research_checkpoint", version="1.0"),
                producer=ProducerInfo(component="polisyos.scholar.search.jobs", version="1.1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )
        return artifact_ref_for_manifest(await self._async_cas.get_manifest(ref))

    async def _persist_scholar_academic_evidence_async(
        self,
        bundle: WebEvidenceBundle,
        *,
        job_id: str,
        checkpoint_ref: ArtifactRef,
        requirement_specs: list[ScholarSupportRequirementSpec] | None = None,
    ) -> ArtifactRef:
        persistable_bundle = bundle._validated_schema_1_1_candidate()
        binding = validate_web_evidence_source_binding(
            persistable_bundle, cas=self._cas, require_all_sources=True
        )
        binding_verified = (
            binding.passed and not binding.warnings and bool(persistable_bundle.snippets)
        )
        report = build_scholar_academic_evidence_report_from_web_bundle(
            scholar_evidence_ref=_bundle_runtime_ref(
                persistable_bundle, suffix="academic-evidence"
            ),
            bundle=persistable_bundle,
            corpus_snapshot_ref=_bundle_runtime_ref(persistable_bundle, suffix="corpus-snapshot"),
            lineage_ref=_bundle_runtime_ref(persistable_bundle, suffix="lineage"),
            runtime_event_ref=f"event://scholar/deep-research/{job_id}/academic-evidence",
            source_binding_status=("recomputed" if binding_verified else "not_established"),
            requirement_specs=requirement_specs,
            source_bytes_store=self._cas,
        )
        if not binding_verified:
            blockers = [
                dict(row)
                for row in report.get("literature_deficit_blockers", [])
                if isinstance(row, dict)
            ]
            if not any(
                row.get("code") == "policy_design_scholar_source_binding_unverified"
                for row in blockers
            ):
                blockers.append(
                    {
                        "blocker_id": "scholar-source-binding-unverified",
                        "code": "policy_design_scholar_source_binding_unverified",
                        "severity": "block",
                        "dimension": "exact_source_binding",
                        "observed": "not_established",
                        "required": "recomputed_source_binding",
                        "violation_codes": sorted(
                            {item.partition(":")[0] for item in binding.violations}
                        ),
                        "warning_codes": sorted(
                            {item.partition(":")[0] for item in binding.warnings}
                        ),
                        "next_action": (
                            "Reopen each cited source from its selected CAS snapshot and "
                            "verify citation spans before using this report as support."
                        ),
                    }
                )
            report["literature_deficit_blockers"] = blockers
            report["status"] = "fail" if report.get("issues") else "blocked"
        return await self._async_cas.put_json(
            report,
            ArtifactWriteOptions(
                kind="scholar.academic_evidence",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scholar.academic_evidence",
                    version=SCHOLAR_ACADEMIC_EVIDENCE_SCHEMA_VERSION,
                ),
                producer=ProducerInfo(component="polisyos.scholar.search.jobs", version="1.1.0"),
                inputs=[input_ref_from_artifact_ref(checkpoint_ref, role="research_checkpoint")],
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )

    def _load_status_index(self) -> None:
        if not self._status_index_path.exists():
            return
        try:
            payload = json.loads(self._status_index_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        for job_id, item in payload.items():
            if not isinstance(job_id, str) or not isinstance(item, dict):
                continue
            try:
                status = ResearchJobStatus.model_validate(item)
            except (TypeError, ValueError):
                continue
            self._jobs[job_id] = _JobRecord(status=status)

    def _persist_status_index(self) -> None:
        self._status_index_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            job_id: record.status.model_dump(mode="json", exclude_none=True)
            for job_id, record in sorted(self._jobs.items())
        }
        tmp = self._status_index_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self._status_index_path)


__all__ = ["DeepResearchJobManager"]
