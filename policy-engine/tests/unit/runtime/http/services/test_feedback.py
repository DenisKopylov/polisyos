from __future__ import annotations

from typing import Any

import pytest

import polisyos.scientist.feedback.core as feedback_core
from polisyos.core.artifacts import artifact_ref_for_manifest
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import InputRef
from polisyos.core.contracts.fabric import DataSnapshotRef
from polisyos.core.contracts.runtime import ReissueRunRequest
from polisyos.core.security import tenant_scope
from polisyos.runtime.http.services.feedback import FeedbackService
from polisyos.scientist.nodes.builtins.state_keys import INPUT_PARAMETER_OVERRIDE_BUNDLE_REF


def test_reissue_request_requires_a_profile_bound_snapshot() -> None:
    with pytest.raises(ValueError, match="reissue_basis_selected_profile_required"):
        ReissueRunRequest(
            data_snapshot_ref=DataSnapshotRef(
                artifact_id="sha256:" + "1" * 64,
            )
        )


def test_feedback_evaluation_does_not_change_a_sibling_runs_packet_or_feedback(
    runtime_api_env,
    monkeypatch,
) -> None:
    context = runtime_api_env["app"].state.runtime_api_ctx
    run_index = context.run_index
    selected_run = run_index.get_run(runtime_api_env["core_run_id"])
    sibling_run = run_index.get_run(runtime_api_env["core_run_id_secondary"])
    assert selected_run.decision_packet_ref is not None
    assert sibling_run.decision_packet_ref is not None
    assert selected_run.decision_packet_ref.artifact_id != (
        sibling_run.decision_packet_ref.artifact_id
    )
    owner_tenant_id = sibling_run.summary.tenant_id
    owner_cell_id = sibling_run.summary.cell_id
    assert owner_tenant_id is not None
    assert owner_cell_id is not None
    assert selected_run.summary.tenant_id == owner_tenant_id
    assert selected_run.summary.cell_id == owner_cell_id

    service = FeedbackService(store=context.store, run_index=run_index)
    metric_calculation_count = 0
    actuals_payload_read_count = 0
    original_compare = feedback_core.compare_observed_metric
    original_load_actuals = service._feedback._load_actuals_payload

    def _count_metric_calculations(*args: Any, **kwargs: Any) -> Any:
        nonlocal metric_calculation_count
        metric_calculation_count += 1
        return original_compare(*args, **kwargs)

    def _count_actuals_payload_reads(payload: Any) -> Any:
        nonlocal actuals_payload_read_count
        actuals_payload_read_count += 1
        return original_load_actuals(payload)

    monkeypatch.setattr(feedback_core, "compare_observed_metric", _count_metric_calculations)
    monkeypatch.setattr(service._feedback, "_load_actuals_payload", _count_actuals_payload_reads)
    with tenant_scope(None, tenant_id=owner_tenant_id, cell_id=owner_cell_id):
        sibling_packet_before = context.store.get_bytes(sibling_run.decision_packet_ref)
        sibling_feedback_before = service.get_run_feedback(sibling_run)
        selected_feedback, monitoring_ref, compare_ref, reissue_ref = service.evaluate_run_feedback(
            selected_run
        )
        assert monitoring_ref is not None
        assert compare_ref is not None
        monitoring_manifest = context.store.get_manifest(ArtifactID.model_validate(monitoring_ref))
        compare_manifest = context.store.get_manifest(ArtifactID.model_validate(compare_ref))
        monitoring_selected_ref = artifact_ref_for_manifest(monitoring_manifest)
        compare_selected_ref = artifact_ref_for_manifest(compare_manifest)
        assert compare_manifest.kind == "scientist.decision_compare_report"
        assert compare_manifest.producer is not None
        assert compare_manifest.producer.component == "polisyos.scientist.feedback.core"
        assert compare_manifest.producer.version == "1.0.0"
        assert monitoring_manifest.producer == feedback_core._MONITORING_REPORT_PRODUCER
        assert context.store.verify(compare_selected_ref).ok
        assert context.store.verify(monitoring_selected_ref).ok
        assert {
            (item.role, str(item.artifact_id), item.manifest_profile_sha256)
            for item in compare_manifest.inputs
        } == {
            ("left_decision_packet", str(selected_run.decision_packet_ref.artifact_id), None),
            ("right_decision_packet", str(selected_run.decision_packet_ref.artifact_id), None),
            (
                "monitoring_report",
                monitoring_ref,
                monitoring_selected_ref.manifest_profile_sha256,
            ),
        }
        loaded_monitoring = service._feedback._load_model(
            monitoring_ref,
            feedback_core.DecisionMonitoringReport,
        )
        assert selected_feedback.monitoring_contract_ref is not None
        selected_contract_ref = str(selected_feedback.monitoring_contract_ref.artifact_id)
        unproven_monitoring = loaded_monitoring.model_copy(
            update={"notes": [*loaded_monitoring.notes, "legacy-producer-missing"]}
        )
        unproven_monitoring_ref = service._feedback._put_model(
            unproven_monitoring,
            kind="scientist.decision_monitoring_report",
            schema_name="polisyos.scientist.DecisionMonitoringReport",
            schema_version=unproven_monitoring.schema_version,
            inputs=[
                InputRef(
                    artifact_id=ArtifactID.model_validate(
                        selected_run.decision_packet_ref.artifact_id
                    ),
                    role="decision_packet",
                ),
                InputRef(
                    artifact_id=ArtifactID.model_validate(selected_contract_ref),
                    role="monitoring_contract",
                ),
            ],
        )
        assert (
            service._feedback._load_reusable_monitoring_report(
                str(unproven_monitoring_ref.artifact_id),
                run_id=selected_run.run_id,
                packet_ref=str(selected_run.decision_packet_ref.artifact_id),
                contract_ref=selected_contract_ref,
            )
            is None
        )
        two_packet_report, two_packet_ref = service._feedback.compare_packets(
            left_run_id=selected_run.run_id,
            left_packet_ref=str(selected_run.decision_packet_ref.artifact_id),
            left_packet_payload=service._load_json(selected_run.decision_packet_ref),
            right_run_id=sibling_run.run_id,
            right_packet_ref=str(sibling_run.decision_packet_ref.artifact_id),
            right_packet_payload=service._load_json(sibling_run.decision_packet_ref),
            monitoring_report=loaded_monitoring,
            monitoring_report_ref=monitoring_ref,
        )
        assert (
            service._feedback._load_reusable_compare_report(
                two_packet_ref,
                left_run_id=selected_run.run_id,
                left_packet_ref=str(selected_run.decision_packet_ref.artifact_id),
                right_run_id=sibling_run.run_id,
                right_packet_ref=str(sibling_run.decision_packet_ref.artifact_id),
                monitoring_report_ref=monitoring_ref,
            )
            == two_packet_report
        )
        assert (
            service._feedback._load_reusable_compare_report(
                two_packet_ref,
                left_run_id=selected_run.run_id,
                left_packet_ref=str(selected_run.decision_packet_ref.artifact_id),
                right_run_id="different-run",
                right_packet_ref=str(sibling_run.decision_packet_ref.artifact_id),
                monitoring_report_ref=monitoring_ref,
            )
            is None
        )
        plain_report, plain_ref = service._feedback.compare_packets(
            left_run_id=selected_run.run_id,
            left_packet_ref=str(selected_run.decision_packet_ref.artifact_id),
            left_packet_payload=service._load_json(selected_run.decision_packet_ref),
            right_run_id=sibling_run.run_id,
            right_packet_ref=str(sibling_run.decision_packet_ref.artifact_id),
            right_packet_payload=service._load_json(sibling_run.decision_packet_ref),
        )
        assert (
            service._feedback._load_reusable_compare_report(
                plain_ref,
                left_run_id=selected_run.run_id,
                left_packet_ref=str(selected_run.decision_packet_ref.artifact_id),
                right_run_id=sibling_run.run_id,
                right_packet_ref=str(sibling_run.decision_packet_ref.artifact_id),
                monitoring_report_ref=None,
            )
            == plain_report
        )
        assert selected_run.experiment_state_ref is not None
        source_state = service._load_json(selected_run.experiment_state_ref)
        prepared = service.prepare_reissue(selected_run)
        assert prepared.state_payload["inputs"] == source_state["inputs"]
        assert prepared.state_payload["params"]["reissued_from_run_id"] == selected_run.run_id
        assert prepared.state_payload["params"]["reissue_plan_ref"] == reissue_ref
        assert INPUT_PARAMETER_OVERRIDE_BUNDLE_REF not in prepared.state_payload["inputs"]
        unprofiled_basis = DataSnapshotRef(
            artifact_id=ArtifactID.model_validate(monitoring_ref),
        )
        with pytest.raises(ValueError, match="reissue_basis_selected_profile_required"):
            service.prepare_reissue(selected_run, data_snapshot_ref=unprofiled_basis)
        basis_update = DataSnapshotRef(
            artifact_id=ArtifactID.model_validate(monitoring_ref),
            manifest_profile_sha256="sha256:" + "a" * 64,
        )
        monkeypatch.setattr(service, "_validate_reissue_data_snapshot", lambda *_: None)
        prepared_with_basis = service.prepare_reissue(
            selected_run,
            data_snapshot_ref=basis_update,
        )
        assert prepared_with_basis.basis_update_ref == basis_update
        assert prepared_with_basis.state_payload["inputs"][
            "data_snapshot_ref"
        ] == basis_update.model_dump(mode="json")
        assert source_state["inputs"] == prepared.state_payload["inputs"]
        feedback_kinds = {
            "scientist.decision_monitoring_report",
            "scientist.decision_compare_report",
            "scientist.decision_reissue_plan",
            "foundry.calibration_config",
        }

        def _feedback_artifact_ids() -> set[str]:
            return {
                str(artifact_id)
                for artifact_id in context.store.iter_artifact_ids()
                if context.store.get_manifest(artifact_id).kind in feedback_kinds
            }

        artifacts_after_first_evaluation = _feedback_artifact_ids()
        calculations_after_first_evaluation = metric_calculation_count
        actuals_reads_after_first_evaluation = actuals_payload_read_count
        cached_feedback, cached_monitoring_ref, cached_compare_ref, cached_reissue_ref = (
            service.evaluate_run_feedback(selected_run)
        )
        artifacts_after_repeat = _feedback_artifact_ids()
        assert metric_calculation_count == calculations_after_first_evaluation
        assert actuals_payload_read_count == actuals_reads_after_first_evaluation == 1
        assert artifacts_after_repeat == artifacts_after_first_evaluation
        legacy_compare = service._feedback._load_model(
            compare_ref,
            feedback_core.DecisionCompareReport,
        ).model_copy(
            update={"notes": ["monitoring_report_ref:" + monitoring_ref, "legacy-unbound"]}
        )
        legacy_compare_ref = service._feedback._put_model(
            legacy_compare,
            kind="scientist.decision_compare_report",
            schema_name="polisyos.scientist.DecisionCompareReport",
            schema_version=legacy_compare.schema_version,
            inputs=[
                InputRef(
                    artifact_id=ArtifactID.model_validate(
                        selected_run.decision_packet_ref.artifact_id
                    ),
                    role="left_decision_packet",
                ),
                InputRef(
                    artifact_id=ArtifactID.model_validate(
                        selected_run.decision_packet_ref.artifact_id
                    ),
                    role="right_decision_packet",
                ),
            ],
        )
        legacy_compare_id = str(legacy_compare_ref.artifact_id)
        assert (
            service._feedback._load_reusable_compare_report(
                legacy_compare_id,
                left_run_id=selected_run.run_id,
                left_packet_ref=str(selected_run.decision_packet_ref.artifact_id),
                right_run_id=selected_run.run_id,
                right_packet_ref=str(selected_run.decision_packet_ref.artifact_id),
                monitoring_report_ref=monitoring_ref,
            )
            is None
        )
        service._feedback._decision_validity.update_feedback_refs(
            str(selected_run.decision_packet_ref.artifact_id),
            compare_report_ref=legacy_compare_id,
        )
        _, recomputed_monitoring_ref, recomputed_compare_ref, recomputed_reissue_ref = (
            service.evaluate_run_feedback(selected_run)
        )
        sibling_feedback_after = service.get_run_feedback(sibling_run)
        sibling_packet_after = context.store.get_bytes(sibling_run.decision_packet_ref)
        selected_packet_ref = str(selected_run.decision_packet_ref.artifact_id)
        sibling_packet_ref = str(sibling_run.decision_packet_ref.artifact_id)
        monitoring_contract_ref = selected_contract_ref
        stale_monitoring_report = service._feedback._load_model(
            monitoring_ref,
            feedback_core.DecisionMonitoringReport,
        ).model_copy(
            update={
                "run_id": sibling_run.run_id,
                "decision_packet_ref": sibling_packet_ref,
                "refuted_metric_ids": ["forged_sibling_metric"],
            }
        )
        stale_monitoring_ref = service._feedback._put_model(
            stale_monitoring_report,
            kind="scientist.decision_monitoring_report",
            schema_name="polisyos.scientist.DecisionMonitoringReport",
            schema_version=stale_monitoring_report.schema_version,
            inputs=[
                InputRef(
                    artifact_id=ArtifactID.model_validate(sibling_packet_ref),
                    role="decision_packet",
                ),
                InputRef(
                    artifact_id=ArtifactID.model_validate(monitoring_contract_ref),
                    role="monitoring_contract",
                ),
            ],
            producer=feedback_core._MONITORING_REPORT_PRODUCER,
        )
        stale_monitoring_id = str(stale_monitoring_ref.artifact_id)
        service._feedback._decision_validity.update_feedback_refs(
            selected_packet_ref,
            monitoring_report_ref=stale_monitoring_id,
        )
        stale_feedback = service.get_run_feedback(selected_run)
        assert stale_feedback.monitoring_report is None
        assert stale_feedback.monitoring_report_ref is None
        assert stale_feedback.compare_report is None
        assert stale_feedback.compare_report_ref is None
        assert stale_feedback.reissue_plan is None
        assert stale_feedback.reissue_plan_ref is None
        assert stale_feedback.readout.status == "unknown"
        assert stale_feedback.readout.affected_metric_ids == []
        assert "monitoring_report_lineage_not_established" in stale_feedback.readout.limitations
        assert "monitoring_report_lineage_not_established" in stale_feedback.notes
        repaired_feedback, repaired_monitoring_ref, _, _ = service.evaluate_run_feedback(
            selected_run
        )

    assert selected_feedback.run_id == selected_run.run_id
    assert monitoring_ref is not None
    assert compare_ref is not None
    assert reissue_ref is not None
    assert recomputed_monitoring_ref == monitoring_ref
    assert recomputed_compare_ref == compare_ref
    assert recomputed_compare_ref != legacy_compare_id
    assert recomputed_reissue_ref is not None
    assert repaired_monitoring_ref is not None
    assert repaired_monitoring_ref != stale_monitoring_id
    assert repaired_feedback.monitoring_report is not None
    assert repaired_feedback.monitoring_report.run_id == selected_run.run_id
    assert repaired_feedback.monitoring_report.decision_packet_ref == selected_packet_ref
    assert cached_feedback.monitoring_report == selected_feedback.monitoring_report
    assert cached_monitoring_ref == monitoring_ref
    assert cached_compare_ref == compare_ref
    assert cached_reissue_ref == reissue_ref
    assert metric_calculation_count > calculations_after_first_evaluation
    assert actuals_payload_read_count == 2
    assert selected_feedback.readout.last_checked_at is not None
    assert selected_feedback.readout.affected_metric_ids
    assert selected_feedback.readout.monitoring_subscription_status == "not_established"
    assert selected_feedback.readout.actual_cost_status == "not_established"
    assert selected_feedback.monitoring_report_ref is not None
    assert selected_feedback.monitoring_report_ref.kind == "scientist.decision_monitoring_report"
    assert selected_feedback.monitoring_report_ref.manifest_profile_sha256 is not None
    assert sibling_packet_after == sibling_packet_before
    assert sibling_feedback_after.run_id == sibling_run.run_id
    assert sibling_feedback_after.feedback_loop == sibling_feedback_before.feedback_loop
    assert sibling_feedback_after.monitoring_contract == sibling_feedback_before.monitoring_contract
    assert sibling_feedback_after.monitoring_report == sibling_feedback_before.monitoring_report
    assert sibling_feedback_after.compare_report == sibling_feedback_before.compare_report
    assert sibling_feedback_after.reissue_plan == sibling_feedback_before.reissue_plan
    assert sibling_feedback_after.readout.monitoring_subscription_status == "not_established"
    assert sibling_feedback_after.readout.last_checked_at is None
    assert sibling_feedback_after.readout.next_review_at is None
    assert sibling_feedback_after.readout.actual_cost is None
    assert "actual_cost_not_metered" in sibling_feedback_after.readout.limitations
