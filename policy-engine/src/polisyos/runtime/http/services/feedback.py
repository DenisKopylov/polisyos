"""Expose monitoring, compare, and reissue workflows for decision feedback."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    artifact_manifest_profile_sha256,
    artifact_ref_for_manifest,
    read_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import DataSnapshot, DataSnapshotRef
from polisyos.core.contracts.feedback import (
    DecisionCompareReport,
    DecisionMonitoringContract,
    DecisionMonitoringReport,
    DecisionReissuePlan,
    MonitoringVerdict,
)
from polisyos.core.contracts.foundry import (
    EquilibriumMultiplicityReport,
    FeedbackSolveResult,
)
from polisyos.core.contracts.runtime import (
    RunCompareView,
    RunEquilibriaView,
    RunFeedbackMetricCoverage,
    RunFeedbackReadout,
    RunFeedbackView,
)
from polisyos.core.run.context import new_run_id
from polisyos.scientist.feedback.core import DecisionFeedbackService

if TYPE_CHECKING:
    from pydantic import BaseModel

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.core.artifacts.protocol import ArtifactStore

    from .run_index import IndexedRunRecord, RunIndexService


@dataclass(frozen=True)
class PreparedReissue:
    """Carry a candidate run id, prepared experiment-state payload, and feedback refs."""

    reissued_run_id: str
    state_payload: dict[str, Any]
    monitoring_report_ref: str | None
    compare_report_ref: str | None
    reissue_plan_ref: str | None
    basis_update_ref: DataSnapshotRef | None = None


class FeedbackService:
    """Bridge runtime run records with Scientist decision-feedback artifacts."""

    def __init__(self, *, store: ArtifactStore, run_index: RunIndexService) -> None:
        self._store = store
        self._run_index = run_index
        self._feedback = DecisionFeedbackService(store)

    def get_run_feedback(self, run: IndexedRunRecord) -> RunFeedbackView:
        """Return monitoring/compare/reissue state linked to one run.

        Runs without a decision packet return a soft diagnostic note instead of
        raising so the `/feedback` API can still render partial state.
        """
        if run.decision_packet_ref is None:
            return RunFeedbackView(
                run_id=run.run_id,
                source_kind=run.source_kind,
                decision_packet_ref=None,
                notes=["decision_packet_missing"],
            )
        packet_ref = str(run.decision_packet_ref.artifact_id)
        packet_payload = self._load_json(run.decision_packet_ref)
        refs = self._feedback.load_feedback_refs(packet_ref)
        monitoring_contract_ref = refs.monitoring_contract_ref or self._feedback_ref_from_packet(
            packet_payload,
            "monitoring_contract_ref",
        )
        monitoring_report_ref = refs.monitoring_report_ref or self._feedback_ref_from_packet(
            packet_payload,
            "latest_monitoring_report_ref",
        )
        compare_report_ref = refs.compare_report_ref or self._feedback_ref_from_packet(
            packet_payload,
            "latest_compare_report_ref",
        )
        reissue_plan_ref = refs.reissue_plan_ref or self._feedback_ref_from_packet(
            packet_payload,
            "latest_reissue_plan_ref",
        )
        monitoring_contract_ref_view, contract_ref_note = self._resolve_feedback_ref(
            monitoring_contract_ref,
            expected_kind="scientist.decision_monitoring_contract",
            note_code="monitoring_contract_ref_unavailable",
        )
        monitoring_report_ref_view, report_ref_note = self._resolve_feedback_ref(
            monitoring_report_ref,
            expected_kind="scientist.decision_monitoring_report",
            note_code="monitoring_report_ref_unavailable",
        )
        compare_report_ref_view, compare_ref_note = self._resolve_feedback_ref(
            compare_report_ref,
            expected_kind="scientist.decision_compare_report",
            note_code="compare_report_ref_unavailable",
        )
        reissue_plan_ref_view, plan_ref_note = self._resolve_feedback_ref(
            reissue_plan_ref,
            expected_kind="scientist.decision_reissue_plan",
            note_code="reissue_plan_ref_unavailable",
        )
        monitoring_contract = self._load_optional_model(
            monitoring_contract_ref_view,
            DecisionMonitoringContract,
        )
        monitoring_report = self._load_optional_model(
            monitoring_report_ref_view,
            DecisionMonitoringReport,
        )
        compare_report = self._load_optional_model(compare_report_ref_view, DecisionCompareReport)
        reissue_plan = self._load_optional_model(reissue_plan_ref_view, DecisionReissuePlan)
        monitoring_lineage_invalid = monitoring_report_ref is not None and (
            monitoring_report_ref_view is None
        )
        if monitoring_report_ref_view is not None:
            source_read_ref, source_read_bound = self._monitoring_source_read_ref(
                monitoring_report_ref_view
            )
            bound_monitoring_report = (
                self._feedback._load_reusable_monitoring_report(
                    str(monitoring_report_ref_view.artifact_id),
                    run_id=run.run_id,
                    packet_ref=packet_ref,
                    contract_ref=(
                        str(monitoring_contract_ref_view.artifact_id)
                        if monitoring_contract_ref_view is not None
                        else ""
                    ),
                    source_read_ref=source_read_ref,
                )
                if (
                    monitoring_contract_ref_view is not None
                    and monitoring_contract is not None
                    and (not source_read_bound or source_read_ref is not None)
                )
                else None
            )
            if bound_monitoring_report is None:
                monitoring_lineage_invalid = True
                monitoring_report_ref_view = None
                monitoring_report = None
                report_ref_note = "monitoring_report_lineage_not_established"
            else:
                monitoring_report = bound_monitoring_report

        if monitoring_lineage_invalid:
            compare_report_ref_view = None
            compare_report = None
            compare_ref_note = "compare_report_monitoring_lineage_not_established"
            reissue_plan_ref_view = None
            reissue_plan = None
            plan_ref_note = "reissue_plan_monitoring_lineage_not_established"
        elif compare_report_ref_view is not None:
            bound_compare_report = self._feedback._load_reusable_compare_report(
                str(compare_report_ref_view.artifact_id),
                left_run_id=run.run_id,
                left_packet_ref=packet_ref,
                right_run_id=run.run_id,
                right_packet_ref=packet_ref,
                monitoring_report_ref=(
                    str(monitoring_report_ref_view.artifact_id)
                    if monitoring_report_ref_view is not None
                    else None
                ),
            )
            if bound_compare_report is None:
                compare_report_ref_view = None
                compare_report = None
                compare_ref_note = "compare_report_lineage_not_established"
            else:
                compare_report = bound_compare_report

        if not monitoring_lineage_invalid and reissue_plan_ref_view is not None:
            bound_reissue_plan = (
                self._feedback._load_reusable_reissue_plan(
                    str(reissue_plan_ref_view.artifact_id),
                    source_run_id=run.run_id,
                    packet_ref=packet_ref,
                    monitoring_report_ref=(
                        str(monitoring_report_ref_view.artifact_id)
                        if monitoring_report_ref_view is not None
                        else None
                    ),
                    compare_report_ref=(
                        str(compare_report_ref_view.artifact_id)
                        if compare_report_ref_view is not None
                        else None
                    ),
                )
                if monitoring_report_ref_view is not None and compare_report_ref_view is not None
                else None
            )
            if bound_reissue_plan is None:
                reissue_plan_ref_view = None
                reissue_plan = None
                plan_ref_note = "reissue_plan_lineage_not_established"
            else:
                reissue_plan = bound_reissue_plan
        decision_validity = self._feedback_state_summary(packet_ref, packet_payload)
        readout = self._build_feedback_readout(
            monitoring_contract=monitoring_contract,
            monitoring_report=monitoring_report,
            reissue_plan=reissue_plan,
            decision_validity=decision_validity,
        )
        if monitoring_lineage_invalid:
            readout = readout.model_copy(
                update={
                    "status": "unknown",
                    "last_checked_at": None,
                    "metric_observation_coverage": None,
                    "affected_metric_ids": [],
                    "next_actions": (
                        ["evaluate_feedback"] if monitoring_contract is not None else []
                    ),
                    "limitations": [
                        *readout.limitations,
                        "monitoring_report_lineage_not_established",
                    ],
                }
            )
        return RunFeedbackView(
            run_id=run.run_id,
            source_kind=run.source_kind,
            decision_packet_ref=run.decision_packet_ref,
            monitoring_contract_ref=monitoring_contract_ref_view,
            monitoring_report_ref=monitoring_report_ref_view,
            compare_report_ref=compare_report_ref_view,
            reissue_plan_ref=reissue_plan_ref_view,
            feedback_loop=(
                packet_payload.get("feedback_loop")
                if isinstance(packet_payload.get("feedback_loop"), Mapping)
                else None
            ),
            monitoring_contract=monitoring_contract,
            monitoring_report=monitoring_report,
            compare_report=compare_report,
            reissue_plan=reissue_plan,
            decision_validity=decision_validity,
            readout=readout,
            notes=[
                note
                for note in (
                    contract_ref_note,
                    report_ref_note,
                    compare_ref_note,
                    plan_ref_note,
                )
                if note is not None
            ]
            + self._feedback_readout_notes(
                monitoring_contract_ref=monitoring_contract_ref_view,
                monitoring_contract=monitoring_contract,
                monitoring_report_ref=monitoring_report_ref_view,
                monitoring_report=monitoring_report,
                compare_report_ref=compare_report_ref_view,
                compare_report=compare_report,
                reissue_plan_ref=reissue_plan_ref_view,
                reissue_plan=reissue_plan,
            ),
        )

    def get_run_equilibria(self, run: IndexedRunRecord) -> RunEquilibriaView:
        """Return the Foundry multiplicity report attached to one run, when present."""

        report_ref = self._find_ref_by_kind(
            run.details.root_artifacts,
            "foundry.equilibrium_multiplicity_report",
        )
        notes: list[str] = []
        if report_ref is None:
            feedback_result_ref = self._find_ref_by_kind(
                run.details.root_artifacts,
                "foundry.feedback_result",
            )
            if feedback_result_ref is not None:
                feedback_result = self._load_optional_model(
                    feedback_result_ref,
                    FeedbackSolveResult,
                )
                if (
                    feedback_result is not None
                    and feedback_result.multiplicity_report_ref is not None
                ):
                    report_ref = feedback_result.multiplicity_report_ref

        report = None
        if report_ref is None:
            notes.append("equilibrium_multiplicity_report_missing")
        else:
            report = self._load_optional_model(report_ref, EquilibriumMultiplicityReport)
            if report is None:
                notes.append("equilibrium_multiplicity_report_load_failed")

        return RunEquilibriaView(
            run_id=run.run_id,
            source_kind=run.source_kind,
            report_ref=report_ref,
            report=report,
            notes=notes,
        )

    def evaluate_run_feedback(
        self,
        run: IndexedRunRecord,
    ) -> tuple[RunFeedbackView, str | None, str | None, str | None]:
        """Return selected feedback, evaluating packet data when no source report exists.

        Raises:
            ValueError: If the run has no decision packet.
        """
        if run.decision_packet_ref is None:
            raise ValueError("decision_packet_missing")
        packet_ref = str(run.decision_packet_ref.artifact_id)
        packet_payload = self._load_json(run.decision_packet_ref)
        refs = self._feedback.load_feedback_refs(packet_ref)
        selected_report_ref = refs.monitoring_report_ref or self._feedback_ref_from_packet(
            packet_payload,
            "latest_monitoring_report_ref",
        )
        if selected_report_ref is not None:
            selected_source_read_ref, source_read_bound = self._monitoring_source_read_ref(
                selected_report_ref
            )
            if source_read_bound:
                view = self.get_run_feedback(run)
                if selected_source_read_ref is None or view.monitoring_report is None:
                    raise ValueError("feedback_monitoring_source_report_not_established")
                return (
                    view,
                    (
                        str(view.monitoring_report_ref.artifact_id)
                        if view.monitoring_report_ref is not None
                        else None
                    ),
                    (
                        str(view.compare_report_ref.artifact_id)
                        if view.compare_report_ref is not None
                        else None
                    ),
                    (
                        str(view.reissue_plan_ref.artifact_id)
                        if view.reissue_plan_ref is not None
                        else None
                    ),
                )
        _, refs = self._feedback.evaluate_packet(
            run_id=run.run_id,
            packet_ref=packet_ref,
            packet_payload=packet_payload,
        )
        view = self.get_run_feedback(run)
        return (
            view,
            refs.monitoring_report_ref,
            refs.compare_report_ref,
            refs.reissue_plan_ref,
        )

    def _monitoring_source_read_ref(
        self,
        report_ref: ArtifactRef | str,
    ) -> tuple[ArtifactRef | None, bool]:
        """Read the exact selected source-read edge from one persisted report.

        The boolean reports whether a source-read edge is present or could not be
        inspected. A source-backed report must never silently fall back to packet
        payload actuals when its selected event is unavailable or malformed.
        """
        try:
            manifest = self._store.get_manifest(report_ref)
            edges = [item for item in manifest.inputs if item.role == "monitoring_source_read"]
            if not edges:
                return None, False
            if len(edges) != 1 or edges[0].manifest_profile_sha256 is None:
                return None, True
            selected_manifest = self._store.get_manifest(edges[0].artifact_id)
            selected_ref = artifact_ref_for_manifest(selected_manifest)
            if (
                selected_ref.kind != "runtime.decision_monitoring_source_read"
                or selected_ref.media_type != "application/json"
                or selected_ref.manifest_profile_sha256 is None
                or selected_ref.artifact_id != edges[0].artifact_id
                or selected_ref.manifest_profile_sha256 != edges[0].manifest_profile_sha256
                or not self._store.verify(selected_ref).ok
            ):
                return None, True
        except (OSError, RuntimeError, TypeError, ValueError):
            return None, True
        return selected_ref, True

    def compare_runs(
        self,
        left_run: IndexedRunRecord,
        right_run: IndexedRunRecord,
    ) -> RunCompareView:
        """Compare two decision packets and return the persisted diff report.

        Raises:
            ValueError: If either run is missing a decision packet.
        """
        if left_run.decision_packet_ref is None or right_run.decision_packet_ref is None:
            raise ValueError("decision_packet_missing")
        left_packet_ref = str(left_run.decision_packet_ref.artifact_id)
        right_packet_ref = str(right_run.decision_packet_ref.artifact_id)
        report, _ = self._feedback.compare_packets(
            left_run_id=left_run.run_id,
            left_packet_ref=left_packet_ref,
            left_packet_payload=self._load_json(left_run.decision_packet_ref),
            right_run_id=right_run.run_id,
            right_packet_ref=right_packet_ref,
            right_packet_payload=self._load_json(right_run.decision_packet_ref),
        )
        return RunCompareView(
            left_run_id=left_run.run_id,
            right_run_id=right_run.run_id,
            report=report,
        )

    def prepare_reissue(
        self,
        run: IndexedRunRecord,
        *,
        data_snapshot_ref: DataSnapshotRef | None = None,
    ) -> PreparedReissue:
        """Prepare a new experiment-state payload based on the feedback reissue plan.

        Raises:
            ValueError: If the source run has no experiment state, no reissue
                plan, or the plan payload cannot be loaded.
        """
        feedback_view, monitoring_report_ref, compare_report_ref, reissue_plan_ref = (
            self.evaluate_run_feedback(run)
        )
        if run.experiment_state_ref is None:
            raise ValueError("experiment_state_missing")
        if reissue_plan_ref is None:
            raise ValueError("reissue_plan_missing")
        original_state = self._load_json(run.experiment_state_ref)
        plan = self._load_optional_model(reissue_plan_ref, DecisionReissuePlan)
        if plan is None:
            raise ValueError("reissue_plan_load_failed")

        inputs = (
            _mapping_dict(original_state.get("inputs"))
            if isinstance(original_state, Mapping)
            else {}
        )
        params = (
            _mapping_dict(original_state.get("params"))
            if isinstance(original_state, Mapping)
            else {}
        )
        budgets = (
            _mapping_dict(original_state.get("budgets"))
            if isinstance(original_state, Mapping)
            else {}
        )
        if data_snapshot_ref is not None:
            current_ref = _existing_data_snapshot_ref(inputs.get("data_snapshot_ref"))
            if current_ref is not None and str(current_ref.artifact_id) == str(
                data_snapshot_ref.artifact_id
            ):
                raise ValueError("reissue_basis_unchanged")
            self._validate_reissue_data_snapshot(run, data_snapshot_ref)
            inputs["data_snapshot_ref"] = data_snapshot_ref.model_dump(mode="json")
        new_run = new_run_id()
        params["reissued_from_run_id"] = run.run_id
        params["reissue_plan_ref"] = reissue_plan_ref
        if data_snapshot_ref is not None:
            params["reissue_basis_update_ref"] = data_snapshot_ref.model_dump(mode="json")
        if feedback_view.monitoring_report is not None:
            params["feedback_refuted_metric_ids"] = list(
                feedback_view.monitoring_report.refuted_metric_ids
            )
        return PreparedReissue(
            reissued_run_id=new_run,
            state_payload={
                "run_id": new_run,
                "inputs": inputs,
                "params": params,
                "budgets": budgets,
                "execution_profile": original_state.get("execution_profile")
                if isinstance(original_state, Mapping)
                else None,
            },
            monitoring_report_ref=monitoring_report_ref,
            compare_report_ref=compare_report_ref,
            reissue_plan_ref=reissue_plan_ref,
            basis_update_ref=data_snapshot_ref,
        )

    def _validate_reissue_data_snapshot(
        self,
        run: IndexedRunRecord,
        reference: DataSnapshotRef,
    ) -> None:
        """Resolve and reconcile one exact snapshot in the source run's owner scope."""
        if type(reference) is not DataSnapshotRef or reference.manifest_profile_sha256 is None:
            raise ValueError("reissue_basis_selected_profile_required")
        if reference.kind != DataSnapshot.ARTIFACT_KIND:
            raise ValueError("reissue_basis_kind_mismatch")
        verification = self._store.verify(reference)
        if not verification.ok:
            raise ValueError("reissue_basis_profile_unverified")
        manifest = self._store.get_manifest(reference)
        if (
            str(manifest.artifact_id) != str(reference.artifact_id)
            or manifest.kind != reference.kind
            or manifest.media_type != reference.media_type
            or artifact_manifest_profile_sha256(manifest) != reference.manifest_profile_sha256
        ):
            raise ValueError("reissue_basis_profile_mismatch")
        run_tenant_id = run.details.tenant_id
        run_cell_id = run.details.cell_id
        tenant_context = manifest.tenant_context
        if (
            not run_tenant_id
            or tenant_context is None
            or tenant_context.tenant_id != run_tenant_id
            or tenant_context.cell_id != run_cell_id
        ):
            raise ValueError("reissue_basis_owner_scope_mismatch")
        snapshot = validate_core_model_json_artifact(DataSnapshot, self._store, reference)
        if snapshot.data_ref.manifest_profile_sha256 is None:
            raise ValueError("reissue_basis_data_profile_unselected")
        from polisyos.runtime.quality.data_snapshot_lineage import (
            validate_data_snapshot_owner_lineage,
        )

        lineage = validate_data_snapshot_owner_lineage(self._store, reference, snapshot)
        if lineage.required_admissibility_blockers:
            raise ValueError("reissue_basis_lineage_not_established")

    def _feedback_state_summary(
        self,
        packet_ref: str,
        packet_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._feedback.get_decision_validity_summary(
            packet_ref,
            packet_payload=dict(packet_payload),
        )

    @staticmethod
    def _build_feedback_readout(
        *,
        monitoring_contract: DecisionMonitoringContract | None,
        monitoring_report: DecisionMonitoringReport | None,
        reissue_plan: DecisionReissuePlan | None,
        decision_validity: Mapping[str, Any],
    ) -> RunFeedbackReadout:
        """Project measured monitoring facts without inventing subscription or cost state."""
        status = "unknown"
        validity_status = decision_validity.get("status")
        validity_status = getattr(validity_status, "value", validity_status)
        if decision_validity.get("review_required") is True or validity_status in {
            "review_required",
            "requires_human_review",
        }:
            status = "review_required"
        elif validity_status in {"stale", "superseded", "reissued", "withdrawn", "revoked"}:
            status = validity_status
        elif validity_status == "warning":
            status = "degraded"
        elif monitoring_report is not None:
            if monitoring_report.degraded_reasons or (
                monitoring_report.overall_verdict == MonitoringVerdict.DEGRADED
            ):
                status = "degraded"
            elif monitoring_report.overall_verdict in {
                MonitoringVerdict.PENDING,
                MonitoringVerdict.INSUFFICIENT_DATA,
            }:
                status = "stale"

        metric_coverage = None
        if monitoring_report is not None:
            contract_metrics = (
                {item.metric_id: item for item in monitoring_contract.metrics}
                if monitoring_contract is not None
                else {}
            )
            expected_metric_ids = (
                list(contract_metrics)
                if contract_metrics
                else [item.metric_id for item in monitoring_report.metrics]
            )
            results_by_id = {item.metric_id: item for item in monitoring_report.metrics}
            if contract_metrics:
                insufficient_metric_ids = [
                    metric_id
                    for metric_id in expected_metric_ids
                    if metric_id not in results_by_id
                    or results_by_id[metric_id].actual_value is None
                    or results_by_id[metric_id].observed_count
                    < contract_metrics[metric_id].min_observations
                    or results_by_id[metric_id].verdict == MonitoringVerdict.INSUFFICIENT_DATA
                ]
            else:
                insufficient_metric_ids = [
                    item.metric_id
                    for item in monitoring_report.metrics
                    if item.actual_value is None
                    or item.verdict == MonitoringVerdict.INSUFFICIENT_DATA
                ]
            expected_count = len(expected_metric_ids)
            sufficient_count = max(expected_count - len(insufficient_metric_ids), 0)
            metric_coverage = RunFeedbackMetricCoverage(
                expected_metric_count=expected_count,
                sufficient_observation_metric_count=sufficient_count,
                insufficient_metric_ids=insufficient_metric_ids,
                ratio=(sufficient_count / expected_count if expected_count else None),
            )

        affected_metric_ids = list(
            dict.fromkeys(
                (
                    *(monitoring_report.refuted_metric_ids if monitoring_report else ()),
                    *(reissue_plan.refuted_metric_ids if reissue_plan else ()),
                    *(reissue_plan.revised_metric_ids if reissue_plan else ()),
                )
            )
        )
        next_actions: list[str] = []
        if monitoring_report is None and monitoring_contract is not None:
            next_actions.append("evaluate_feedback")
        elif status == "review_required" or affected_metric_ids:
            if reissue_plan is not None:
                next_actions.extend(("review_reissue_plan", "authorize_reissue"))
            else:
                next_actions.append("evaluate_feedback")
        elif status in {"stale", "degraded"}:
            next_actions.extend(("review_source_basis", "evaluate_feedback"))
        return RunFeedbackReadout(
            status=status,
            last_checked_at=(monitoring_report.evaluated_at if monitoring_report else None),
            metric_observation_coverage=metric_coverage,
            affected_metric_ids=affected_metric_ids,
            next_actions=next_actions,
            limitations=[
                "monitoring_subscription_state_not_persisted",
                "next_review_schedule_not_established",
                "actual_cost_not_metered",
                "claim_level_impact_not_available",
                "metric_coverage_counts_observation_thresholds_only",
            ],
        )

    @staticmethod
    def _feedback_readout_notes(
        *,
        monitoring_contract_ref: ArtifactRef | str | None,
        monitoring_contract: DecisionMonitoringContract | None,
        monitoring_report_ref: ArtifactRef | str | None,
        monitoring_report: DecisionMonitoringReport | None,
        compare_report_ref: ArtifactRef | str | None,
        compare_report: DecisionCompareReport | None,
        reissue_plan_ref: ArtifactRef | str | None,
        reissue_plan: DecisionReissuePlan | None,
    ) -> list[str]:
        """Return an exact readback failure note for any selected unresolved feedback ref."""
        notes: list[str] = []
        for ref, value, reason in (
            (monitoring_contract_ref, monitoring_contract, "monitoring_contract_unavailable"),
            (monitoring_report_ref, monitoring_report, "monitoring_report_unavailable"),
            (compare_report_ref, compare_report, "compare_report_unavailable"),
            (reissue_plan_ref, reissue_plan, "reissue_plan_unavailable"),
        ):
            if ref is not None and value is None:
                notes.append(reason)
        return notes

    def _resolve_feedback_ref(
        self,
        ref: ArtifactRef | str | None,
        *,
        expected_kind: str,
        note_code: str,
    ) -> tuple[ArtifactRef | None, str | None]:
        """Resolve a feedback pointer to its selected manifest before exposing it."""
        if ref is None:
            return None, None
        try:
            manifest = self._store.get_manifest(ref)
        except CanonicalProfileRefusalError:
            raise
        except (OSError, RuntimeError, TypeError, ValueError):
            return None, note_code
        selected_ref = artifact_ref_for_manifest(manifest)
        submitted_kind = getattr(ref, "kind", expected_kind)
        submitted_profile = getattr(ref, "manifest_profile_sha256", None)
        if (
            manifest.kind != expected_kind
            or selected_ref.kind != expected_kind
            or submitted_kind != expected_kind
            or (
                submitted_profile is not None
                and selected_ref.manifest_profile_sha256 != submitted_profile
            )
        ):
            return None, note_code
        return selected_ref, None

    def _load_optional_model(
        self, ref: ArtifactRef | str | None, model_cls: type[BaseModel]
    ) -> Any | None:
        if ref is None:
            return None
        try:
            return model_cls.model_validate(self._load_json(ref))
        except CanonicalProfileRefusalError:
            raise
        except Exception:
            return None

    def _load_json(self, ref: ArtifactRef | str) -> Any:
        return read_core_json_artifact(self._store, ref).value

    @staticmethod
    def _feedback_ref_from_packet(
        packet_payload: Mapping[str, Any], key: str
    ) -> ArtifactRef | str | None:
        feedback_loop = packet_payload.get("feedback_loop")
        if not isinstance(feedback_loop, Mapping):
            return None
        value = feedback_loop.get(key)
        if isinstance(value, Mapping):
            from polisyos.core.artifacts import ArtifactID, ArtifactRef

            ref_fields = {
                "artifact_id",
                "kind",
                "media_type",
                "manifest_profile_sha256",
            }
            present_ref_fields = ref_fields.intersection(value)
            if not present_ref_fields:
                return None
            try:
                if set(value) == {"artifact_id"}:
                    return str(ArtifactID.model_validate(value["artifact_id"]))
                return ArtifactRef.model_validate(value)
            except (TypeError, ValueError) as exc:
                raise CanonicalProfileRefusalError("canon_profile_feedback_ref_invalid") from exc
        if isinstance(value, str):
            return value
        return None

    @staticmethod
    def _find_ref_by_kind(refs: list[ArtifactRef], kind: str) -> ArtifactRef | None:
        for ref in refs:
            if ref.kind == kind:
                return ref
        return None


def _mapping_dict(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): item for key, item in value.items()}


def _existing_data_snapshot_ref(value: object) -> DataSnapshotRef | None:
    """Read the source state's selected snapshot identity without inferring one."""
    if value is None:
        return None
    if isinstance(value, str):
        value = {"artifact_id": value}
    try:
        reference = DataSnapshotRef.model_validate(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("reissue_existing_data_snapshot_ref_invalid") from exc
    if type(reference) is not DataSnapshotRef:
        raise ValueError("reissue_existing_data_snapshot_ref_untyped")
    return reference


__all__ = ["FeedbackService", "PreparedReissue"]
