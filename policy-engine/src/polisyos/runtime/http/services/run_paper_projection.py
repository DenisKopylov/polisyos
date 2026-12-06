"""Resolve verified terminal run manifests into replayable paper packets."""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Any, cast

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core import artifacts
from polisyos.runtime.http.errors import RuntimeHTTPError
from polisyos.runtime.http.services.adapters.core_run import (
    BOUND_RUN_MANIFEST_SCHEMA_VERSION,
    load_terminal_core_run_source,
)
from polisyos.runtime.http.services.export_replay import (
    build_export_replay_address,
    hash_export_projection,
)
from polisyos.runtime.http.services.run_paper_case_record import (
    ResolvedRunBoundDesignRecord,
    RunBoundDesignRecordResolver,
)
from polisyos.runtime.http.services.run_paper_contracts import (
    RUN_PAPER_PROJECTION_RULE_VERSION,
    AuthorityAbstainingRunPaperCase,
    AvailableRunPaperStageTrace,
    CapacityCandidateRunPaperCase,
    RunPaperArtifactLink,
    RunPaperAuthorityNonReceipt,
    RunPaperPacket,
    RunPaperReplayConflictError,
    RunPaperReplayPins,
    RunPaperReplayQuery,
    RunPaperRun,
    RunPaperSourceBinding,
    RunPaperSourceError,
    RunPaperStageTraceResolution,
    UnavailableRunPaperStageTrace,
    build_run_paper_semantic_projection,
    run_paper_artifact_href,
)
from polisyos.runtime.quality.authority import authority_surface_decision
from polisyos.runtime.quality.capacity_candidate_handoff import (
    CAPACITY_CANDIDATE_HANDOFF_KIND,
    read_capacity_candidate_handoff,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from pathlib import Path

    from polisyos.runtime.http.services.adapters.core_run import TerminalCoreRunSource
    from polisyos.runtime.http.services.run_paper_contracts import RunPaperCaseRecord


class RunPaperProjectionService:
    """Build run paper only from a tenant-bound, verified terminal manifest."""

    def __init__(
        self,
        *,
        store: artifacts.ArtifactStore,
        core_runs_root: Path,
        tenant_id: str,
        admit_capacity_source: Callable[[artifacts.ArtifactRef, str | None], None] | None = None,
    ) -> None:
        self._store = store
        self._core_runs_root = core_runs_root
        self._resolver = RunBoundDesignRecordResolver(store, core_runs_root)
        self._tenant_id = tenant_id
        self._admit_capacity_source = admit_capacity_source

    def get(
        self,
        run_id: str,
        *,
        replay_query: RunPaperReplayQuery | None = None,
    ) -> RunPaperPacket:
        """Return the current packet or the exact packet named by complete pins."""

        try:
            terminal = load_terminal_core_run_source(
                store=self._store,
                core_runs_root=self._core_runs_root,
                run_id=run_id,
            )
            if terminal.tenant_id != self._tenant_id:
                raise RunPaperSourceError("run paper tenant binding mismatch")
            case_record = self._resolve_case_record(terminal)
        except (CanonicalProfileRefusalError, RunPaperSourceError, RuntimeHTTPError):
            raise
        except Exception as exc:
            raise RunPaperSourceError(str(exc)) from exc
        try:
            packet = self._project(terminal, case_record)
        except (TypeError, ValueError) as exc:
            if isinstance(exc, CanonicalProfileRefusalError | RunPaperSourceError):
                raise
            raise RunPaperSourceError(str(exc)) from exc
        self._check_replay_query(replay_query or RunPaperReplayQuery(), packet.replay_pins)
        return packet

    def resolve(self, run_id: str) -> RunPaperStageTraceResolution | None:
        """Resolve the narrow Cycle Board link, returning no value on any source gap."""

        try:
            packet = self.get(run_id)
        except (KeyError, RunPaperSourceError):
            return None
        if not isinstance(packet.stage_trace, AvailableRunPaperStageTrace):
            return None
        pins = packet.replay_pins
        return RunPaperStageTraceResolution(
            href=packet.report_href,
            manifest_artifact_id=pins.manifest_artifact_id,
            manifest_schema_version=pins.manifest_schema_version,
            paper_projection_rule_version=pins.paper_projection_rule_version,
            paper_projection_hash=pins.paper_projection_hash,
        )

    def _resolve_case_record(self, terminal: TerminalCoreRunSource) -> RunPaperCaseRecord:
        capacity_refs = [
            ref for ref in terminal.manifest.outputs if ref.kind == CAPACITY_CANDIDATE_HANDOFF_KIND
        ]
        if not capacity_refs:
            return self._project_s2_case(self._resolver.resolve_source(terminal))
        if len(capacity_refs) != 1:
            raise RunPaperSourceError("terminal run must name one candidate capacity handoff")
        if self._admit_capacity_source is None:
            raise RunPaperSourceError(
                "candidate capacity requires current source delivery admission"
            )
        (ref,) = capacity_refs
        self._admit_capacity_source(ref, terminal.cell_id)
        handoff = read_capacity_candidate_handoff(self._store, terminal, ref)
        return CapacityCandidateRunPaperCase(
            authority_purpose=handoff.authority_purpose,
            capacity_handoff_ref=ref,
            framing_revision_ref=handoff.framing_revision_ref,
            frame_scope_ref=handoff.frame_scope_ref,
            data_snapshot_ref=handoff.data_snapshot_ref,
            search_ref=handoff.search_ref,
            selected_program_id=handoff.selected_program_id,
            comparison=handoff.comparison,
        )

    def _project(
        self, terminal: TerminalCoreRunSource, case_record: RunPaperCaseRecord
    ) -> RunPaperPacket:
        manifest = terminal.manifest
        if manifest.tenant_id is None:
            raise RunPaperSourceError("verified run manifest is not tenant-bound")

        paper_run = RunPaperRun(
            run_id=manifest.run_id,
            status=manifest.status,
            run_terminality="terminal",
            started_at=manifest.started_at,
            finished_at=manifest.finished_at,
            duration_ms=self._duration_ms(manifest.started_at, manifest.finished_at),
            tenant_id=manifest.tenant_id,
            cell_id=manifest.cell_id,
        )
        if manifest.trace_ref is None:
            stage_trace = UnavailableRunPaperStageTrace()
        elif self._is_verified_ref(manifest.trace_ref):
            stage_trace = AvailableRunPaperStageTrace(trace_ref=manifest.trace_ref)
        else:
            stage_trace = UnavailableRunPaperStageTrace(
                availability="invalid_source",
                reason="run manifest trace reference failed content verification",
            )
        artifact_links = tuple(
            RunPaperArtifactLink(
                artifact_ref=artifact_ref,
                href=run_paper_artifact_href(artifact_ref),
            )
            for artifact_ref in manifest.outputs
            if self._is_verified_ref(artifact_ref)
        )
        source = RunPaperSourceBinding(
            manifest_ref=terminal.manifest_ref,
            producer=manifest.producer,
            environment=manifest.env,
            registry_bundle=manifest.registry_bundle,
        )
        semantic_projection = build_run_paper_semantic_projection(
            run=paper_run,
            case_record=case_record,
            stage_trace=stage_trace,
            artifact_links=artifact_links,
            source=source,
        )
        projection_hash = hash_export_projection(semantic_projection)
        pins = RunPaperReplayPins(
            manifest_artifact_id=str(terminal.manifest_ref.artifact_id),
            manifest_schema_version=BOUND_RUN_MANIFEST_SCHEMA_VERSION,
            paper_projection_rule_version=RUN_PAPER_PROJECTION_RULE_VERSION,
            paper_projection_hash=projection_hash,
        )
        stable_address = f"/api/v1/runs/{manifest.run_id}/paper"
        pin_values = pins.model_dump(mode="json")
        replay_address = build_export_replay_address(stable_address, pin_values)
        report_stable_address = f"/runs/{manifest.run_id}/report"
        report_href = (
            f"{build_export_replay_address(report_stable_address, pin_values)}#stage-trace"
        )
        return RunPaperPacket(
            run=paper_run,
            case_record=case_record,
            stage_trace=stage_trace,
            artifact_links=artifact_links,
            source=source,
            replay_pins=pins,
            projection_hash=projection_hash,
            stable_address=stable_address,
            replay_address=replay_address,
            report_href=report_href,
        )

    @staticmethod
    def _project_s2_case(resolved: ResolvedRunBoundDesignRecord) -> AuthorityAbstainingRunPaperCase:
        return AuthorityAbstainingRunPaperCase(
            case_id=resolved.binding.case_id,
            design_record_binding=resolved.binding,
            design_record=resolved.design_record,
            grounding_nonreceipt=RunPaperAuthorityNonReceipt(
                missing_authority="generation_cycle_grounding_authority",
                owner_route="polisyos.runtime.quality.generation_cycle.GroundingStatus",
                denied_uses=(
                    "grounding_state",
                    "grounded_case_projection",
                    "available_run_paper_case",
                ),
            ),
            admission_nonreceipt=RunPaperAuthorityNonReceipt(
                missing_authority="hypothesis_ledger_admission_authority",
                owner_route=("polisyos.runtime.quality.hypothesis_ledger.HypothesisAdmissionState"),
                denied_uses=(
                    "admission_state",
                    "admitted_case_projection",
                    "available_run_paper_case",
                ),
            ),
            promotion_nonreceipt=RunPaperAuthorityNonReceipt(
                missing_authority="layer3_g4_promotion_authority",
                owner_route=(
                    "polisyos.runtime.quality.proving_ground.governed_promotion_gate."
                    "Layer3G4PromotionRecord.promotion_state"
                ),
                denied_uses=(
                    "promotion_state",
                    "governed_case_projection",
                    "available_run_paper_case",
                ),
            ),
        )

    @staticmethod
    def _duration_ms(started_at: datetime | None, finished_at: datetime | None) -> int | None:
        if started_at is None or finished_at is None:
            return None
        delta = finished_at - started_at
        return max(int(delta.total_seconds() * 1000), 0)

    def _is_verified_ref(self, artifact_ref: object) -> bool:
        artifact_id = getattr(artifact_ref, "artifact_id", None)
        if artifact_id is None:
            return False
        try:
            selected_ref = artifact_ref if isinstance(artifact_ref, artifacts.ArtifactRef) else None
            target = selected_ref if selected_ref is not None else artifact_id
            verification = self._store.verify(target)
            if not verification.ok:
                return False
            sidecar = self._store.get_manifest(target)
        except (OSError, TypeError, ValueError):
            return False
        verified = sidecar.kind == getattr(
            artifact_ref, "kind", None
        ) and sidecar.media_type == getattr(artifact_ref, "media_type", None)
        if not verified or (
            selected_ref is not None
            and selected_ref.manifest_profile_sha256 is not None
            and artifacts.artifact_manifest_profile_sha256(sidecar)
            != selected_ref.manifest_profile_sha256
        ):
            return False
        decision = authority_surface_decision(
            {},
            surface="run",
            artifact_store=cast("Any", self._store),
            artifact_id=artifact_id,
            artifact_ref=selected_ref,
            require_cas_integrity=True,
        )
        if "eval_safety_projection" not in decision.composed_gate_inputs:
            return True
        return not (decision.blocking or decision.visible_downgrade)

    @staticmethod
    def _check_replay_query(
        query: RunPaperReplayQuery,
        actual: RunPaperReplayPins,
    ) -> None:
        requested = query.model_dump(mode="json")
        supplied = {key: value for key, value in requested.items() if value is not None}
        if not supplied:
            return
        if len(supplied) != len(RunPaperReplayQuery.model_fields):
            raise RunPaperReplayConflictError(
                "run paper replay requires exactly the complete four-pin tuple"
            )
        actual_values = actual.model_dump(mode="json")
        mismatched = [
            key
            for key, expected in supplied.items()
            if not hmac.compare_digest(str(expected), str(actual_values[key]))
        ]
        if mismatched:
            raise RunPaperReplayConflictError(
                "run paper replay pins do not match the resolved projection: "
                + ", ".join(sorted(mismatched))
            )


__all__ = ["RunPaperProjectionService", "build_run_paper_semantic_projection"]
