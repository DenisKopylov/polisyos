"""Resolve verified terminal run manifests into replayable paper packets."""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Any, Protocol, cast

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core import artifacts
from polisyos.core.contracts import DecisionValidityEvaluation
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
    RunPaperBasisBinding,
    RunPaperBasisIssue,
    RunPaperPacket,
    RunPaperReplayConflictError,
    RunPaperReplayPins,
    RunPaperReplayQuery,
    RunPaperRun,
    RunPaperSourceBinding,
    RunPaperSourceError,
    RunPaperStageTraceResolution,
    UnavailableRunPaperCase,
    UnavailableRunPaperStageTrace,
    build_run_paper_semantic_projection,
    run_paper_artifact_href,
)
from polisyos.runtime.quality.authority import authority_surface_decision
from polisyos.runtime.quality.capacity_candidate_handoff import (
    CAPACITY_CANDIDATE_HANDOFF_KIND,
    read_capacity_candidate_projection,
)
from polisyos.scientist import (
    ClaimLedgerOwnerPort,
    PacketBoundClaimLedgerSnapshot,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from pathlib import Path

    from polisyos.runtime.http.services.adapters.core_run import TerminalCoreRunSource
    from polisyos.runtime.http.services.run_paper_contracts import RunPaperCaseRecord


class _DecisionValidityReader(Protocol):
    """Narrow read-only view of the registered Decision Validity owner."""

    def read_registered_packet_ref(self, packet_ref: str) -> artifacts.ArtifactRef | None: ...

    def read_run_index_projection(
        self, selected_ref: artifacts.ArtifactRef
    ) -> DecisionValidityEvaluation | None: ...


class RunPaperProjectionService:
    """Build run paper only from a tenant-bound, verified terminal manifest."""

    def __init__(
        self,
        *,
        store: artifacts.ArtifactStore,
        core_runs_root: Path,
        tenant_id: str,
        admit_proposal_only: Callable[[artifacts.ArtifactRef, str, artifacts.ArtifactRef], None]
        | None = None,
        admit_capacity_source: Callable[[artifacts.ArtifactRef, str | None], None] | None = None,
        decision_validity_reader: _DecisionValidityReader | None = None,
        claim_ledger_owner: ClaimLedgerOwnerPort | None = None,
    ) -> None:
        self._store = store
        self._core_runs_root = core_runs_root
        self._resolver = RunBoundDesignRecordResolver(store, core_runs_root)
        self._tenant_id = tenant_id
        self._admit_proposal_only = admit_proposal_only
        self._admit_capacity_source = admit_capacity_source
        self._decision_validity_reader = decision_validity_reader
        self._claim_ledger_owner = claim_ledger_owner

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

    def read_current_basis_binding(self, run_id: str) -> RunPaperBasisBinding:
        """Re-read current Decision Packet validity and Claim Ledger head for one run."""
        try:
            terminal = load_terminal_core_run_source(
                store=self._store,
                core_runs_root=self._core_runs_root,
                run_id=run_id,
            )
            if terminal.tenant_id != self._tenant_id:
                raise RunPaperSourceError("run paper tenant binding mismatch")
            return self._resolve_basis_binding(terminal)
        except (CanonicalProfileRefusalError, RunPaperSourceError, RuntimeHTTPError):
            raise
        except Exception as exc:
            raise RunPaperSourceError(str(exc)) from exc

    def read_current_s2_source_refs(self, run_id: str) -> tuple[artifacts.ArtifactRef, ...]:
        """Re-read every exact S2 artifact consumed while resolving the run's case record."""
        try:
            resolved = self._resolver.resolve(run_id)
            if resolved.terminal_source.tenant_id != self._tenant_id:
                raise RunPaperSourceError("run paper tenant binding mismatch")
            refs = [
                resolved.binding_ref,
                resolved.binding.design_record_ref,
                resolved.binding.search_ledger_ref,
            ]
            refs.extend(
                trace.candidate_artifact_ref
                for trace in resolved.search_ledger.candidate_trace
                if trace.candidate_artifact_ref is not None
            )
            return tuple(refs)
        except (CanonicalProfileRefusalError, RunPaperSourceError, RuntimeHTTPError):
            raise
        except Exception as exc:
            raise RunPaperSourceError(str(exc)) from exc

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
        from polisyos.runtime.quality.generation_source import N4_CANDIDATE_PROPOSAL_KIND

        outputs = terminal.manifest.outputs
        if len(outputs) == 1 and outputs[0].kind == N4_CANDIDATE_PROPOSAL_KIND:
            proposal = outputs[0]
            if self._admit_proposal_only is None or not proposal.manifest_profile_sha256:
                raise RunPaperSourceError("proposal-only terminal requires its verified job owner")
            self._admit_proposal_only(proposal, terminal.run_id, terminal.manifest_ref)
            return UnavailableRunPaperCase()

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
        handoff, basis = read_capacity_candidate_projection(self._store, terminal, ref)
        return CapacityCandidateRunPaperCase(
            authority_purpose=handoff.authority_purpose,
            capacity_handoff_ref=ref,
            framing_revision_ref=handoff.framing_revision_ref,
            frame_scope_ref=handoff.frame_scope_ref,
            data_snapshot_ref=handoff.data_snapshot_ref,
            search_ref=handoff.search_ref,
            selected_program_id=handoff.selected_program_id,
            comparison=handoff.comparison,
            measurement_basis=basis,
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
        basis_binding = self._resolve_basis_binding(terminal)
        semantic_projection = build_run_paper_semantic_projection(
            run=paper_run,
            case_record=case_record,
            stage_trace=stage_trace,
            artifact_links=artifact_links,
            source=source,
            basis_binding=basis_binding,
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
            basis_binding=basis_binding,
            replay_pins=pins,
            projection_hash=projection_hash,
            stable_address=stable_address,
            replay_address=replay_address,
            report_href=report_href,
        )

    def _resolve_basis_binding(self, terminal: TerminalCoreRunSource) -> RunPaperBasisBinding:
        """Resolve one exact Decision Packet and current owner Claim head, failing closed."""

        manifest = terminal.manifest
        issues: list[RunPaperBasisIssue] = []
        decision_packet_ref: artifacts.ArtifactRef | None = None
        decision_packet_content_hash: str | None = None
        decision_validity_status = "not_established"
        decision_validity_evaluated_at = None
        decision_validity_review_required: bool | None = None
        decision_validity_superseded_by_ref: str | None = None
        claim_head_ref: artifacts.ArtifactRef | None = None
        claim_head_content_hash: str | None = None
        claim_ledger_ref: artifacts.ArtifactRef | None = None
        claim_ledger_content_hash: str | None = None
        claim_head_generation: int | None = None
        claim_currentness: str | None = None
        claim_bridge_pending: bool | None = None
        completed_batch_denominator_established: bool | None = None
        claim_predicate_class: str | None = None
        claim_lifecycle_limitations: tuple[str, ...] = ()

        packet_refs = tuple(
            ref for ref in manifest.outputs if ref.kind == "scientist.decision_packet"
        )
        if not packet_refs:
            issues.append("decision_packet_absent")
        elif len(packet_refs) != 1:
            issues.append("decision_packet_ambiguous")
        else:
            decision_packet_ref = packet_refs[0]
            if decision_packet_ref.media_type != "application/json" or not self._is_verified_ref(
                decision_packet_ref
            ):
                issues.append("decision_packet_content_unverified")
            else:
                decision_packet_content_hash = str(decision_packet_ref.artifact_id)

        if decision_packet_ref is not None and decision_packet_content_hash is not None:
            reader = self._decision_validity_reader
            owner = self._claim_ledger_owner
            if reader is None or owner is None:
                issues.append("basis_owner_unavailable")
            else:
                validity_current = False
                try:
                    registered_ref = reader.read_registered_packet_ref(
                        str(decision_packet_ref.artifact_id)
                    )
                    if not isinstance(
                        registered_ref, artifacts.ArtifactRef
                    ) or artifacts.artifact_ref_identity_key(
                        registered_ref
                    ) != artifacts.artifact_ref_identity_key(decision_packet_ref):
                        issues.append("decision_packet_not_registered")
                    else:
                        evaluation = reader.read_run_index_projection(decision_packet_ref)
                        if (
                            not isinstance(evaluation, DecisionValidityEvaluation)
                            or evaluation.decision_packet_ref
                            != str(decision_packet_ref.artifact_id)
                            or evaluation.evaluated_at.utcoffset() is None
                        ):
                            issues.append("decision_validity_not_established")
                        else:
                            decision_validity_status = str(evaluation.status.value)
                            decision_validity_evaluated_at = evaluation.evaluated_at
                            decision_validity_review_required = evaluation.review_required
                            decision_validity_superseded_by_ref = evaluation.superseded_by_ref
                            if not evaluation.is_current_for_use():
                                issues.append("decision_validity_not_current")
                            else:
                                validity_current = True

                    if validity_current:
                        snapshot = owner.resolve_current_for_packet(
                            decision_packet_ref=decision_packet_ref
                        )
                        if not isinstance(snapshot, PacketBoundClaimLedgerSnapshot):
                            issues.append("claim_head_not_established")
                        elif artifacts.artifact_ref_identity_key(
                            snapshot.decision_packet_ref
                        ) != artifacts.artifact_ref_identity_key(
                            decision_packet_ref
                        ) or snapshot.decision_packet_content_hash != str(
                            decision_packet_ref.artifact_id
                        ):
                            issues.append("claim_packet_binding_mismatch")
                        else:
                            head = snapshot.head
                            current = snapshot.current_head_projection
                            ledger_ref = head.statement.ledger_artifact_ref
                            if current.run_id != manifest.run_id:
                                issues.append("basis_scope_mismatch")
                            if (
                                current.head_ref != head.head_ref
                                or current.head_content_hash != head.head_content_hash
                                or current.ledger_artifact_ref != ledger_ref
                                or current.ledger_raw_cas_hash != head.statement.ledger_raw_cas_hash
                                or head.statement.ledger_raw_cas_hash != str(ledger_ref.artifact_id)
                                or not self._is_verified_ref(head.head_ref)
                                or not self._is_verified_ref(ledger_ref)
                            ):
                                issues.append("claim_head_not_established")
                            claim_head_ref = head.head_ref
                            claim_head_content_hash = head.head_content_hash
                            claim_ledger_ref = ledger_ref
                            claim_ledger_content_hash = head.statement.ledger_raw_cas_hash
                            claim_head_generation = head.statement.generation
                            claim_currentness = current.claim_currentness
                            claim_bridge_pending = current.claim_bridge_pending
                            completed_batch_denominator_established = (
                                current.completed_batch_denominator_established
                            )
                            claim_predicate_class = current.predicate_class
                            claim_lifecycle_limitations = tuple(
                                f"{item.claim_id}:{item.action}"
                                for item in current.lifecycle_limitations
                            )
                            if (
                                current.claim_currentness != "current"
                                or current.claim_bridge_pending
                                or not current.completed_batch_denominator_established
                                or current.predicate_class != "independently_reconciled"
                            ):
                                issues.append("claim_head_not_current")
                except (
                    AssertionError,
                    AttributeError,
                    KeyError,
                    OSError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                ):
                    issues.append("basis_owner_unavailable")

        canonical_issues = tuple(dict.fromkeys(issues))
        binding_status = (
            "current"
            if not canonical_issues
            else ("limited" if decision_packet_content_hash is not None else "not_established")
        )
        return RunPaperBasisBinding(
            binding_status=binding_status,
            predicate_class="recomputed" if binding_status == "current" else "not_established",
            run_id=manifest.run_id,
            tenant_id=manifest.tenant_id or self._tenant_id,
            cell_id=manifest.cell_id,
            decision_packet_ref=decision_packet_ref,
            decision_packet_content_hash=decision_packet_content_hash,
            decision_validity_status=decision_validity_status,
            decision_validity_evaluated_at=decision_validity_evaluated_at,
            decision_validity_review_required=decision_validity_review_required,
            decision_validity_superseded_by_ref=decision_validity_superseded_by_ref,
            claim_head_ref=claim_head_ref,
            claim_head_content_hash=claim_head_content_hash,
            claim_ledger_ref=claim_ledger_ref,
            claim_ledger_content_hash=claim_ledger_content_hash,
            claim_head_generation=claim_head_generation,
            claim_currentness=claim_currentness,
            claim_bridge_pending=claim_bridge_pending,
            completed_batch_denominator_established=completed_batch_denominator_established,
            claim_predicate_class=claim_predicate_class,
            claim_lifecycle_limitations=claim_lifecycle_limitations,
            issues=canonical_issues,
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
