"""Decision-packet outcome projections."""

from __future__ import annotations

import math
from datetime import UTC, datetime

from polisyos.core.artifacts import (
    ArtifactRef,
    artifact_ref_identity_key,
)
from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.canon import CanonSpec, content_hash, to_canonical_bytes
from polisyos.core.contracts import (
    DistributionalReportRef,
    SimulationResult,
)
from polisyos.ir import (
    ABMAlignmentReportRef,
    AbstractionCertificateRef,
    DistributionalEffectBundleRef,
    WelfareBundleRef,
    load_abm_alignment_report,
    load_abstraction_certificate,
    load_distributional_effect_bundle,
    load_distributional_report,
    load_hte_result,
    load_ordinal_poverty_report,
    load_policy_recommendation,
    load_welfare_bundle,
    normalize_artifact_ref,
)
from polisyos.ir.analytics import reconcile_modeled_cohort_denominator
from polisyos.scientist.feedback.core import build_monitoring_contract_from_packet
from polisyos.scientist.methods.backtesting import load_backtest_report_for_consumption
from polisyos.scientist.nodes.builtins.decide.decision_packet.basis_sections import (
    _load_normative_arbitration,
)
from polisyos.scientist.nodes.builtins.decide.decision_packet.uncertainty_sections import (
    _load_selected_interval,
)
from polisyos.scientist.nodes.builtins.decide.decision_packet.validation import (
    _DECISION_PACKET_LOAD_ERRORS,
    _record_decision_packet_section_degraded,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_ABM_ALIGNMENT_REPORT_REF,
    ARTIFACT_ABSTRACTION_CERTIFICATE_REF,
    ARTIFACT_BACKTEST_REPORT_REF,
    ARTIFACT_CALIBRATION_VALIDATION_BUNDLE_REF,
    ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF,
    ARTIFACT_DISTRIBUTIONAL_REPORT_REF,
    ARTIFACT_ECONOMETRIC_ENVELOPE_REF,
    ARTIFACT_ECONOMETRIC_EVIDENCE_REF,
    ARTIFACT_ECONOMETRIC_RESULT_REF,
    ARTIFACT_FINITE_STATE_ABSTRACTION_MAP_REF,
    ARTIFACT_HTE_RESULT_REF,
    ARTIFACT_METRICS_REF,
    ARTIFACT_POLICY_RECOMMENDATION_REF,
    ARTIFACT_SIMULATION_RESULT_REF,
    ARTIFACT_WELFARE_BUNDLE_REF,
    INPUT_DATA_SNAPSHOT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.policy_design.phase3 import resolve_phase3_gate


def _build_abm_alignment_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    report_ref = artifacts_index.get(ARTIFACT_ABM_ALIGNMENT_REPORT_REF)
    if report_ref is None:
        return None

    payload: dict[str, object] = {"report_ref": str(report_ref.artifact_id)}
    try:
        report = load_abm_alignment_report(
            _ensure_ir_artifact_store(ctx.store),
            ABMAlignmentReportRef(artifact_id=report_ref.artifact_id),
        )
        status_counts: dict[str, int] = {}
        for result in report.alignment_results.values():
            key = result.status.value
            status_counts[key] = status_counts.get(key, 0) + 1

        payload.update(
            {
                "overall_consistent": report.overall_consistent,
                "n_mappings": len(report.mappings),
                "n_results": len(report.alignment_results),
                "status_counts": status_counts,
                "phase_transitions": [
                    item.model_dump(mode="json") for item in report.phase_transitions
                ],
                "warnings": list(report.warnings),
            }
        )
    except _DECISION_PACKET_LOAD_ERRORS as exc:
        payload["parse_warning"] = "abm_alignment_report_parse_failed"
        _record_decision_packet_section_degraded(
            packet_payload,
            operation="load_abm_alignment_report",
            reason="abm_alignment_report_load_failed",
            exc=exc,
            ref=report_ref,
            artifact_key=ARTIFACT_ABM_ALIGNMENT_REPORT_REF,
        )

    return payload


def _build_abstraction_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    certificate_ref = artifacts_index.get(ARTIFACT_ABSTRACTION_CERTIFICATE_REF)
    if certificate_ref is None:
        return None

    payload: dict[str, object] = {
        "certificate_ref": str(certificate_ref.artifact_id),
        "abstraction_map_ref": None,
        "indexed_abstraction_map_ref": None,
        "abstraction_map_binding_status": "not_established",
    }
    map_ref = artifacts_index.get(ARTIFACT_FINITE_STATE_ABSTRACTION_MAP_REF)
    if map_ref is not None:
        payload["indexed_abstraction_map_ref"] = str(map_ref.artifact_id)
    try:
        certificate = load_abstraction_certificate(
            _ensure_ir_artifact_store(ctx.store),
            AbstractionCertificateRef(artifact_id=certificate_ref.artifact_id),
        )
        certificate_map_ref = ArtifactRef(
            artifact_id=certificate.abstraction_map_ref.artifact_id,
            kind=certificate.abstraction_map_ref.kind,
            media_type=certificate.abstraction_map_ref.media_type,
            manifest_profile_sha256=certificate.abstraction_map_ref.manifest_profile_sha256,
        )
        payload["abstraction_map_ref"] = str(certificate_map_ref.artifact_id)
        if map_ref is None:
            payload["abstraction_map_binding_status"] = "certificate_only"
        elif artifact_ref_identity_key(certificate_map_ref) == artifact_ref_identity_key(map_ref):
            payload["abstraction_map_binding_status"] = "matched"
        else:
            payload["abstraction_map_binding_status"] = "mismatch"
        payload.update(
            {
                "preservation_type": certificate.preservation_type.value,
                "preserved_queries": list(certificate.preserved_queries),
                "error_bound": certificate.error_bound,
                "validation_notes": list(certificate.validation_notes),
                "metadata": dict(certificate.metadata),
            }
        )
    except _DECISION_PACKET_LOAD_ERRORS as exc:
        payload["parse_warning"] = "abstraction_certificate_parse_failed"
        _record_decision_packet_section_degraded(
            packet_payload,
            operation="load_abstraction_certificate",
            reason="abstraction_certificate_load_failed",
            exc=exc,
            ref=certificate_ref,
            artifact_key=ARTIFACT_ABSTRACTION_CERTIFICATE_REF,
        )
    return payload


def _build_hte_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    hte_ref = artifacts_index.get(ARTIFACT_HTE_RESULT_REF)
    if hte_ref is None:
        return None
    from polisyos.core.contracts import HTEResultRef

    payload: dict[str, object] = {"result_ref": str(hte_ref.artifact_id)}
    try:
        result = load_hte_result(
            _ensure_ir_artifact_store(ctx.store),
            HTEResultRef(artifact_id=hte_ref.artifact_id),
        )
        payload.update(
            {
                "method": result.method.value,
                "ate": result.ate,
                "ate_ci_lower": result.ate_ci_lower,
                "ate_ci_upper": result.ate_ci_upper,
                "n_samples": result.n_samples,
                "n_features": result.n_features,
                "n_subgroups": len(result.subgroup_effects),
                "top_features": [
                    item.model_dump(mode="json")
                    for item in sorted(result.feature_importances, key=lambda x: x.importance_rank)[
                        :5
                    ]
                ],
                "warnings": result.metadata.get("warnings", []),
            }
        )
    except _DECISION_PACKET_LOAD_ERRORS as exc:
        payload["parse_warning"] = "hte_result_parse_failed"
        _record_decision_packet_section_degraded(
            packet_payload,
            operation="load_hte_result",
            reason="hte_result_load_failed",
            exc=exc,
            ref=hte_ref,
            artifact_key=ARTIFACT_HTE_RESULT_REF,
        )
    return payload


def _build_targeting_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    recommendation_ref = artifacts_index.get(ARTIFACT_POLICY_RECOMMENDATION_REF)
    if recommendation_ref is None:
        return None
    from polisyos.core.contracts import PolicyRecommendationRef

    payload: dict[str, object] = {"recommendation_ref": str(recommendation_ref.artifact_id)}
    try:
        recommendation = load_policy_recommendation(
            _ensure_ir_artifact_store(ctx.store),
            PolicyRecommendationRef(artifact_id=recommendation_ref.artifact_id),
        )
        payload.update(
            {
                "budget_constraint": recommendation.budget_constraint,
                "optimization_objective": recommendation.optimization_objective,
                "n_targeted_units": recommendation.n_targeted_units,
                "n_total_units": recommendation.n_total_units,
                "total_expected_effect": recommendation.total_expected_effect,
                "total_cost": recommendation.total_cost,
                "targeting_efficiency": recommendation.targeting_efficiency,
                "rules": [
                    rule.model_dump(mode="json")
                    for rule in sorted(recommendation.targeting_rules, key=lambda r: r.priority)
                ],
            }
        )
    except _DECISION_PACKET_LOAD_ERRORS as exc:
        payload["parse_warning"] = "policy_recommendation_parse_failed"
        _record_decision_packet_section_degraded(
            packet_payload,
            operation="load_policy_recommendation",
            reason="policy_recommendation_load_failed",
            exc=exc,
            ref=recommendation_ref,
            artifact_key=ARTIFACT_POLICY_RECOMMENDATION_REF,
        )
    return payload


def _forecast_uncertainty_projection(
    ctx: ExecutionContext,
    report: object,
    backtest_ref: ArtifactRef,
) -> dict[str, object]:
    """Project selected forecast uncertainty without granting action authority."""
    metadata = getattr(report, "metadata", {})
    raw_bundle_ref = metadata.get("uncertainty_bundle_ref") if isinstance(metadata, dict) else None
    if raw_bundle_ref is None:
        return {"status": "not_provided", "action_suitability": "not_established"}

    try:
        from polisyos.ir import (
            ForecastingUncertaintyBundleRef,
            load_forecasting_uncertainty_bundle,
        )

        bundle_ref = ForecastingUncertaintyBundleRef.model_validate(raw_bundle_ref)
        if bundle_ref.manifest_profile_sha256 is None:
            raise ValueError("forecast_uncertainty_selected_profile_missing")
        report_profile = backtest_ref.manifest_profile_sha256
        if report_profile is None:
            raise ValueError("backtest_report_selected_profile_missing")
        manifest = ctx.store.get_manifest_by_profile(backtest_ref.artifact_id, report_profile)
        uncertainty_edges = [edge for edge in manifest.inputs if edge.role == "uncertainty_bundle"]
        if (
            len(uncertainty_edges) != 1
            or str(uncertainty_edges[0].artifact_id) != str(bundle_ref.artifact_id)
            or uncertainty_edges[0].manifest_profile_sha256 != bundle_ref.manifest_profile_sha256
        ):
            raise ValueError("forecast_uncertainty_report_edge_mismatch")

        bundle = load_forecasting_uncertainty_bundle(
            _ensure_ir_artifact_store(ctx.store), bundle_ref
        )

        def finite_scalar(value: object) -> int | float | None:
            if type(value) not in {int, float} or not math.isfinite(value):
                return None
            return value

        intervals: list[dict[str, object]] = []
        for interval in bundle.prediction_interval:
            diagnostics = interval.diagnostics
            row: dict[str, object] = {
                "horizon": interval.horizon,
                "constructor": interval.constructor.value,
                "coverage_target": interval.coverage_target,
                "calibration_count": diagnostics.get("calibration_count"),
                "holdout_count": diagnostics.get("holdout_count"),
                "required_rank": diagnostics.get("calibration_required_rank"),
                "used_rank": diagnostics.get("calibration_used_rank"),
                "finite_sample_coverage_bound": diagnostics.get("finite_sample_coverage_bound"),
                "rank_attainable": diagnostics.get("calibration_rank_attainable"),
                "holdout_used_for_selection": diagnostics.get("holdout_used_for_selection"),
            }
            scalar_values = {
                name: finite_scalar(getattr(interval, name)) for name in ("point", "lower", "upper")
            }
            if all(value is not None for value in scalar_values.values()):
                row.update(scalar_values)
            else:
                row["scalar_values_projected"] = False
            intervals.append(row)

        temporal_by_horizon: dict[str, object] = {}
        raw_temporal = bundle.metadata.get("temporal_holdout_by_horizon")
        if isinstance(raw_temporal, dict):
            for horizon, split in sorted(raw_temporal.items(), key=lambda item: str(item[0])):
                if not isinstance(split, dict):
                    continue
                calibration_origins = split.get("calibration_origin_ends")
                holdout_origins = split.get("holdout_origin_ends")
                calibration_seq = (
                    calibration_origins if isinstance(calibration_origins, (list, tuple)) else ()
                )
                holdout_seq = holdout_origins if isinstance(holdout_origins, (list, tuple)) else ()
                temporal_by_horizon[str(horizon)] = {
                    "calibration_count": split.get("calibration_count"),
                    "holdout_count": split.get("holdout_count"),
                    "calibration_origin_start": calibration_seq[0] if calibration_seq else None,
                    "calibration_origin_end": calibration_seq[-1] if calibration_seq else None,
                    "holdout_origin_start": holdout_seq[0] if holdout_seq else None,
                    "holdout_origin_end": holdout_seq[-1] if holdout_seq else None,
                    "holdout_used_for_selection": split.get("holdout_used_for_selection"),
                }

        coverage = bundle.coverage_diagnostic
        gate_eligible = (
            bool(bundle.prediction_interval)
            and bundle.horizon_policy.gate_eligible
            and all(
                any(
                    rule.gate_eligible
                    and rule.horizon_start <= interval.horizon <= rule.horizon_end
                    for rule in bundle.horizon_policy.rules
                )
                for interval in bundle.prediction_interval
            )
        )
        status = (
            "candidate"
            if gate_eligible and bundle.interval_semantics.value != "heuristic_range"
            else "limited"
        )
        return {
            "status": status,
            "bundle_ref": {
                "artifact_id": str(bundle_ref.artifact_id),
                "kind": bundle_ref.kind,
                "media_type": bundle_ref.media_type,
                "manifest_profile_sha256": bundle_ref.manifest_profile_sha256,
            },
            "method_fqn": bundle.method_fqn,
            "target_id": bundle.target_id,
            "interval_semantics": bundle.interval_semantics.value,
            "calibration_method": bundle.calibration_method.value,
            "nominal_coverage": bundle.nominal_coverage,
            "intervals": intervals,
            "empirical_coverage_by_horizon": {
                str(horizon): value
                for horizon, value in coverage.empirical_coverage_by_horizon.items()
            },
            "coverage_gap_by_horizon": {
                str(horizon): value for horizon, value in coverage.coverage_gap_by_horizon.items()
            },
            "coverage_sample_count_by_horizon": {
                str(horizon): count for horizon, count in coverage.sample_count_by_horizon.items()
            },
            "temporal_validation_scope": bundle.metadata.get("temporal_validation_scope"),
            "temporal_holdout_by_horizon": temporal_by_horizon,
            "independent_history_count": bundle.metadata.get("independent_history_count"),
            "horizons_within_history_independent": bundle.metadata.get(
                "horizons_within_history_independent"
            ),
            "external_future_outcome_evidence": bundle.metadata.get(
                "external_future_outcome_evidence"
            ),
            "holdout_used_for_selection": bundle.metadata.get("holdout_used_for_selection"),
            "regime_flags": list(coverage.regime_flags),
            "horizon_policy_gate_eligible": gate_eligible,
            "gate_limitation": bundle.metadata.get("gate_limitation"),
            "horizon_policy_rules": [
                {
                    "horizon_start": rule.horizon_start,
                    "horizon_end": rule.horizon_end,
                    "diagnostic_state": rule.diagnostic_state.value,
                    "gate_eligible": rule.gate_eligible,
                    "note": rule.note,
                }
                for rule in bundle.horizon_policy.rules
            ],
            "action_suitability": "not_established",
        }
    except _DECISION_PACKET_LOAD_ERRORS:
        return {
            "status": "unsupported",
            "reason": "forecast_uncertainty_binding_or_load_failed",
            "action_suitability": "not_established",
        }


def _build_backtest_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    backtest_ref = artifacts_index.get(ARTIFACT_BACKTEST_REPORT_REF)
    if backtest_ref is None:
        return None
    from polisyos.core.contracts import BacktestReportRef

    payload: dict[str, object] = {"report_ref": str(backtest_ref.artifact_id)}
    try:
        report = load_backtest_report_for_consumption(
            ctx.store,
            BacktestReportRef(
                artifact_id=backtest_ref.artifact_id,
                manifest_profile_sha256=backtest_ref.manifest_profile_sha256,
            ),
        )
        from polisyos.scientist.governance.backtest_matrix import (
            verify_backtest_diagnostic_projection,
            verify_backtest_trust_projection,
        )

        diagnostic_projection = verify_backtest_diagnostic_projection(report)
        diagnostics_source_bound = diagnostic_projection.metric_diagnostics is not None
        trust_projection = verify_backtest_trust_projection(report)
        trust_source_bound = trust_projection.eligible
        degraded_reasons = list(report.degraded_reasons)
        if not trust_source_bound:
            reason = f"backtest_trust_unavailable:{trust_projection.reason}"
            if reason not in degraded_reasons:
                degraded_reasons.append(reason)
        if not diagnostics_source_bound:
            reason = "metric_diagnostics_not_source_bound"
            if diagnostic_projection.reason:
                reason = diagnostic_projection.reason
            if reason not in degraded_reasons:
                degraded_reasons.append(reason)
        payload.update(
            {
                "report_id": report.report_id,
                "n_scenarios": report.n_scenarios,
                "n_metrics_evaluated": report.n_metrics_evaluated,
                "overall_rmse": report.overall_rmse,
                "overall_mae": report.overall_mae,
                "overall_mape": report.overall_mape,
                "overall_coverage_probability": report.overall_coverage_probability,
                "overall_bias_direction": report.overall_bias_direction.value,
                "detected_biases": diagnostic_projection.detected_biases,
                "backtest_report_status": "available",
                "metric_diagnostics_status": (
                    "unavailable"
                    if not diagnostics_source_bound
                    else diagnostic_projection.status
                    if report.metric_diagnostics
                    else "empty"
                ),
                "metric_diagnostics": diagnostic_projection.metric_diagnostics,
                "metric_diagnostics_reason": diagnostic_projection.reason,
                "prediction_mode_requested": report.prediction_mode_requested,
                "prediction_mode_effective": report.prediction_mode_effective,
                "degraded": report.degraded
                or not diagnostics_source_bound
                or not trust_source_bound,
                "degraded_reasons": degraded_reasons,
                "trust_score_status": trust_projection.status,
                "trust_score_reason": trust_projection.reason,
                "trust_eligible": trust_source_bound,
                "trust_score": trust_projection.score,
                "trust_grade": trust_projection.grade,
            }
        )
        model_intervals = [
            {
                "scenario_id": scenario.scenario_id,
                "interval_type": scenario.interval_type,
                "nominal_confidence_level": scenario.nominal_confidence_level,
                "interval_evaluated_count": scenario.interval_evaluated_count,
                "interval_hit_count": scenario.interval_hit_count,
                "simulation_result_ref": scenario.metadata["native_prediction_interval_ref"],
                "scope": "compiled_model_conditional_on_selected_state",
                "observational_calibration": "not_established",
            }
            for scenario in report.scenarios
            if "native_forecast_ref" in scenario.metadata
            and "native_prediction_interval_ref" in scenario.metadata
        ]
        if model_intervals:
            payload["model_conditional_prediction_intervals"] = model_intervals
        forecast_uncertainty = _forecast_uncertainty_projection(ctx, report, backtest_ref)
        payload["forecast_uncertainty"] = forecast_uncertainty
        payload["forecast_uncertainty_status"] = forecast_uncertainty["status"]
        if forecast_uncertainty["status"] == "unsupported":
            reason = "forecast_uncertainty_binding_or_load_failed"
            if reason not in degraded_reasons:
                degraded_reasons.append(reason)
            payload["degraded"] = True
            payload["degraded_reasons"] = degraded_reasons
    except _DECISION_PACKET_LOAD_ERRORS as exc:
        payload["backtest_report_status"] = "unavailable"
        payload["metric_diagnostics_status"] = "unavailable"
        payload["metric_diagnostics"] = None
        payload["trust_score_status"] = "unavailable"
        payload["trust_score_reason"] = "backtest_report_load_failed"
        payload["trust_eligible"] = False
        payload["trust_score"] = None
        payload["trust_grade"] = None
        payload["degraded"] = True
        payload["degraded_reasons"] = ["backtest_report_load_failed"]
        payload["parse_warning"] = "backtest_report_parse_failed"
        _record_decision_packet_section_degraded(
            packet_payload,
            operation="load_backtest_report",
            reason="backtest_report_load_failed",
            exc=exc,
            ref=backtest_ref,
            artifact_key=ARTIFACT_BACKTEST_REPORT_REF,
        )
    return payload


def _build_calibration_validation_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    bundle_ref = artifacts_index.get(ARTIFACT_CALIBRATION_VALIDATION_BUNDLE_REF)
    if bundle_ref is None:
        return None
    payload: dict[str, object] = {"ref": str(bundle_ref.artifact_id)}
    try:
        from polisyos.scientist.governance.calibration_validation import (
            load_calibration_validation_bundle,
        )

        bundle = load_calibration_validation_bundle(ctx.store, bundle_ref)
        readout = dict(bundle.readout_summary())
        backtest_payload = packet_payload.get("backtest") if packet_payload is not None else None
        direct_backtest = backtest_payload if isinstance(backtest_payload, dict) else None
        direct_ref = artifacts_index.get(ARTIFACT_BACKTEST_REPORT_REF)
        nested_ref = bundle.backtest_report_ref
        nested_identity = (
            None
            if nested_ref is None
            else artifact_ref_identity_key(
                ArtifactRef(
                    artifact_id=nested_ref.artifact_id,
                    kind=nested_ref.kind,
                    media_type=nested_ref.media_type,
                    manifest_profile_sha256=nested_ref.manifest_profile_sha256,
                )
            )
        )
        if (
            direct_backtest is not None
            and direct_ref is not None
            and nested_identity is not None
            and artifact_ref_identity_key(direct_ref) != nested_identity
        ):
            direct_backtest.pop("model_conditional_prediction_intervals", None)
            direct_backtest.update(
                {
                    "backtest_report_status": "unavailable",
                    "metric_diagnostics_status": "unavailable",
                    "metric_diagnostics": None,
                    "parse_warning": "backtest_report_binding_mismatch",
                    "n_scenarios": None,
                    "n_metrics_evaluated": None,
                    "overall_rmse": None,
                    "overall_mae": None,
                    "overall_mape": None,
                    "overall_coverage_probability": None,
                    "overall_bias_direction": None,
                    "detected_biases": [],
                    "trust_eligible": False,
                    "trust_score": None,
                    "trust_grade": None,
                    "degraded": True,
                    "degraded_reasons": ["decision_packet_backtest_report_binding_mismatch"],
                    "source_json_snapshot_binding_status": "unavailable",
                }
            )
            readout.update(
                {
                    "backtest_report_status": "unavailable",
                    "backtest_report_reason": "decision_packet_backtest_report_binding_mismatch",
                    "backtest_metric_diagnostics_status": "unavailable",
                    "backtest_metric_diagnostics": None,
                    "eligible_for_promotion": False,
                    "source_json_snapshot_binding_status": "unavailable",
                    "source_json_snapshot_binding_reason": "decision_packet_backtest_report_binding_mismatch",
                }
            )
        elif (
            direct_backtest is not None
            and bundle.purpose == "candidate_diagnostic"
            and readout.get("source_json_snapshot_binding_status") != "available"
        ):
            binding_status = readout.get("source_json_snapshot_binding_status", "not_established")
            binding_reason = readout.get("source_json_snapshot_binding_reason")
            direct_backtest.update(
                {
                    "source_json_snapshot_binding_status": binding_status,
                    "metric_diagnostics_status": "unavailable",
                    "metric_diagnostics": None,
                    "metric_diagnostics_reason": binding_reason,
                    "detected_biases": [],
                    "trust_eligible": False,
                    "trust_score": None,
                    "trust_grade": None,
                    "degraded": True,
                }
            )
            if readout.get("backtest_report_status") != "available":
                direct_backtest.update(
                    {
                        "backtest_report_status": "unavailable",
                        "parse_warning": "candidate_source_input_binding_unavailable",
                    }
                )
        payload.update(
            {
                "status": bundle.status,
                "purpose": bundle.purpose,
                "governance_verdict": bundle.governance_verdict,
                "backtest_report_ref": readout.get("backtest_report_ref"),
                "backtest_report_status": readout.get("backtest_report_status"),
                "backtest_metric_diagnostics_status": readout.get(
                    "backtest_metric_diagnostics_status"
                ),
                "backtest_metric_diagnostics": readout.get("backtest_metric_diagnostics"),
                "backtest_metric_diagnostics_reason": readout.get(
                    "backtest_metric_diagnostics_reason"
                ),
                "source_json_snapshot_binding_status": readout.get(
                    "source_json_snapshot_binding_status"
                ),
                "source_json_snapshot_binding_reason": readout.get(
                    "source_json_snapshot_binding_reason"
                ),
                "source_json_snapshot_reads": readout.get("source_json_snapshot_reads", {}),
                "summary": readout,
                "governance_accountability_ref": (
                    None
                    if bundle.governance_accountability_ref is None
                    else str(bundle.governance_accountability_ref.artifact_id)
                ),
                "governance_accountability_summary": dict(bundle.governance_accountability_summary),
            }
        )
    except _DECISION_PACKET_LOAD_ERRORS as exc:
        payload["parse_warning"] = "calibration_validation_bundle_parse_failed"
        _record_decision_packet_section_degraded(
            packet_payload,
            operation="load_calibration_validation_bundle",
            reason="calibration_validation_bundle_load_failed",
            exc=exc,
            ref=bundle_ref,
            artifact_key=ARTIFACT_CALIBRATION_VALIDATION_BUNDLE_REF,
        )
    return payload


def _build_feedback_loop(
    *,
    ctx: ExecutionContext,
    state: ExperimentState,
    packet_payload: dict[str, object],
    decision_lineage_key: str,
) -> tuple[dict[str, object], str | None]:
    generated_at = packet_payload.get("generated_at")
    anchor_at = str(state.params.get("deployment_at") or generated_at or "")
    contract = build_monitoring_contract_from_packet(
        run_id=state.run_id,
        decision_lineage_key=decision_lineage_key,
        anchor_at=_parse_anchor_at(anchor_at),
        packet_payload=packet_payload,
        override=(
            state.params.get("monitoring_contract_override")
            if isinstance(state.params.get("monitoring_contract_override"), dict)
            else None
        ),
    )
    draft_suggestion = None
    if contract is not None:
        contract_payload = contract.model_dump(mode="json")
        draft_suggestion = {
            "status": "draft_only",
            "reason": "human_consent_and_verified_cost_assessment_required",
            "monitoring_contract_digest": content_hash(
                to_canonical_bytes(contract_payload, CanonSpec(forbid_floats=False)),
                prefix=True,
            ),
            "contract": contract_payload,
        }

    backtest_section = (
        packet_payload.get("backtest") if isinstance(packet_payload.get("backtest"), dict) else {}
    )
    return (
        {
            "anchor_at": anchor_at,
            "monitoring_contract_ref": None,
            "monitoring_order_status": "not_ordered",
            "draft_suggestion": draft_suggestion,
            "latest_monitoring_report_ref": None,
            "latest_compare_report_ref": None,
            "latest_reissue_plan_ref": None,
            "backtest_mode_effective": backtest_section.get("prediction_mode_effective"),
            "backtest_trust_eligible": backtest_section.get("trust_eligible"),
        },
        None,
    )


def _parse_anchor_at(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return datetime.now(UTC)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _build_distributional_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    bundle_ref = artifacts_index.get(ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF)
    report_ref = artifacts_index.get(ARTIFACT_DISTRIBUTIONAL_REPORT_REF)
    if report_ref is None and bundle_ref is None:
        return None

    payload: dict[str, object] = {
        "report_ref": str(report_ref.artifact_id) if report_ref is not None else None,
        "effect_bundle_ref": str(bundle_ref.artifact_id) if bundle_ref is not None else None,
    }
    if report_ref is not None:
        try:
            selector = normalize_artifact_ref(report_ref)
            report = load_distributional_report(
                _ensure_ir_artifact_store(ctx.store),
                DistributionalReportRef.model_validate(selector),
            )
            partition = report.winners_losers
            dimension = partition.canonical_dimension
            selected_breakdowns = (
                [breakdown for breakdown in report.breakdowns if breakdown.dimension == dimension]
                if dimension is not None
                else []
            )
            # The partition stores a dimension, not a breakdown identity. If that dimension
            # occurs more than once, the report does not identify which denominator it uses.
            partition_breakdown = selected_breakdowns[0] if len(selected_breakdowns) == 1 else None
            outcome_basis = None
            if partition_breakdown is not None:
                from polisyos.foundry.analysis import build_winners_losers_table

                expected_partition = build_winners_losers_table(
                    [partition_breakdown], canonical_dimension=dimension
                )
                # Compare typed source values and bucket membership, without making row order
                # (used only for ranking) part of the aggregate outcome basis.
                partition_matches = all(
                    len(rows) == len(expected_rows)
                    and {row.cohort_id: row for row in rows}
                    == {row.cohort_id: row for row in expected_rows}
                    for rows, expected_rows in (
                        (partition.winners, expected_partition.winners),
                        (partition.losers, expected_partition.losers),
                        (partition.neutral, expected_partition.neutral),
                    )
                )
                selector_artifact_id = selector.get("artifact_id")
                selector_profile = selector.get("manifest_profile_sha256")
                if partition_matches and selector_artifact_id and selector_profile:
                    outcome_basis = {
                        "kind": "modeled_cohort_partition",
                        "dimension": partition_breakdown.dimension.value,
                        "metric_id": partition_breakdown.primary_metric,
                        "report_artifact_id": selector_artifact_id,
                        "report_manifest_profile_sha256": selector_profile,
                        "winners_cohort_ids": [entry.cohort_id for entry in partition.winners],
                        "losers_cohort_ids": [entry.cohort_id for entry in partition.losers],
                        "neutral_cohort_ids": [entry.cohort_id for entry in partition.neutral],
                        **(
                            {"source_simulation_ref": report.source_simulation_ref}
                            if report.source_simulation_ref is not None
                            else {}
                        ),
                    }
            projected_breakdowns: list[dict[str, object]] = []
            for breakdown in report.breakdowns:
                share_basis = None
                if outcome_basis is not None and partition_breakdown is breakdown:
                    share_basis = reconcile_modeled_cohort_denominator(breakdown.cohorts)
                    if share_basis is not None:
                        outcome_basis.update(
                            {
                                "denominator_count": str(share_basis[0]),
                                "denominator_scope": "selected_modeled_agent_rows",
                                "population_coverage_status": "not_established",
                            }
                        )
                projected_breakdowns.append(
                    {
                        "dimension": breakdown.dimension.value,
                        "dimension_label": breakdown.dimension_label,
                        "primary_metric": breakdown.primary_metric,
                        "primary_metric_unit": breakdown.primary_metric_unit.value,
                        "gini_before": breakdown.gini_before,
                        "gini_after": breakdown.gini_after,
                        "gini_delta": breakdown.gini_delta,
                        "denominator_count": share_basis[0] if share_basis is not None else None,
                        "denominator_scope": (
                            "selected_modeled_agent_rows" if share_basis is not None else None
                        ),
                        "population_coverage_status": ("not_established"),
                        "cohorts": [
                            {
                                "cohort_id": cohort.cohort_id,
                                "cohort_label": cohort.cohort_label,
                                "population_share": cohort.population_share,
                                "member_count": (
                                    share_basis[1][index] if share_basis is not None else None
                                ),
                                "delta": cohort.metric_deltas.get(breakdown.primary_metric),
                                "impact_direction": cohort.impact_direction.value,
                                "is_vulnerable": cohort.is_vulnerable,
                            }
                            for index, cohort in enumerate(breakdown.cohorts)
                        ],
                    }
                )
            payload.update(
                {
                    "report_selector_ref": selector,
                    "source_simulation_ref": report.source_simulation_ref,
                    "methodology": report.methodology,
                    "outcome_basis": outcome_basis,
                    "overall_gini_before": report.overall_gini_before,
                    "overall_gini_after": report.overall_gini_after,
                    "overall_gini_delta": report.overall_gini_delta,
                    "palma_ratio_before": report.palma_ratio_before,
                    "palma_ratio_after": report.palma_ratio_after,
                    "palma_ratio_delta": report.palma_ratio_delta,
                    "winners_count": len(partition.winners) if outcome_basis else None,
                    "losers_count": len(partition.losers) if outcome_basis else None,
                    "neutral_count": len(partition.neutral) if outcome_basis else None,
                    "winners_share": partition.total_winners_share if outcome_basis else None,
                    "losers_share": partition.total_losers_share if outcome_basis else None,
                    "neutral_share": sum(entry.population_share for entry in partition.neutral)
                    if outcome_basis
                    else None,
                    "vulnerable_losers_count": len(partition.vulnerable_losers)
                    if outcome_basis
                    else None,
                    "ordinal_poverty_summary": dict(report.ordinal_poverty_summary),
                    "breakdowns": projected_breakdowns,
                }
            )
        except _DECISION_PACKET_LOAD_ERRORS as exc:
            payload["parse_warning"] = "distributional_report_parse_failed"
            _record_decision_packet_section_degraded(
                packet_payload,
                operation="load_distributional_report",
                reason="distributional_report_load_failed",
                exc=exc,
                ref=report_ref,
                artifact_key=ARTIFACT_DISTRIBUTIONAL_REPORT_REF,
            )

    if bundle_ref is not None:
        try:
            bundle = load_distributional_effect_bundle(
                _ensure_ir_artifact_store(ctx.store),
                DistributionalEffectBundleRef.model_validate(bundle_ref.model_dump()),
            )
            proof_kernel = bundle.metadata.get("proof_kernel")
            payload.update(
                {
                    "distributional_query_kind": bundle.distributional_query_kind,
                    "justification": bundle.justification.value,
                    "marginal_law_justification": (
                        bundle.marginal_law_justification.value
                        if bundle.marginal_law_justification is not None
                        else None
                    ),
                    "coupling_justification": (
                        bundle.coupling_justification.value
                        if bundle.coupling_justification is not None
                        else None
                    ),
                    "distributional_bounds_count": len(bundle.distributional_bounds_refs),
                    "causal_assumption_count": len(bundle.causal_assumption_refs),
                    "readiness_cap": bundle.readiness_cap,
                    "marginal_law_proof_ref": (
                        str(bundle.marginal_law_proof_ref.artifact_id)
                        if bundle.marginal_law_proof_ref is not None
                        else None
                    ),
                    "distributional_proof_ref": (
                        str(bundle.distributional_proof_ref.artifact_id)
                        if bundle.distributional_proof_ref is not None
                        else None
                    ),
                    "coupling_proof_ref": (
                        str(bundle.coupling_proof_ref.artifact_id)
                        if bundle.coupling_proof_ref is not None
                        else None
                    ),
                    "proof_kernel_status": (
                        str(proof_kernel.get("status"))
                        if isinstance(proof_kernel, dict) and proof_kernel.get("status") is not None
                        else None
                    ),
                    "proof_kernel_theorem_family": (
                        str(proof_kernel.get("theorem_family"))
                        if isinstance(proof_kernel, dict)
                        and proof_kernel.get("theorem_family") is not None
                        else None
                    ),
                    "ordinal_poverty_ref": (
                        str(bundle.ordinal_poverty_ref.artifact_id)
                        if bundle.ordinal_poverty_ref is not None
                        else None
                    ),
                }
            )
            if bundle.ordinal_poverty_ref is not None:
                try:
                    ordinal_report = load_ordinal_poverty_report(
                        _ensure_ir_artifact_store(ctx.store), bundle.ordinal_poverty_ref
                    )
                    payload.update(
                        {
                            "ordinal_poverty_methodology": ordinal_report.methodology,
                            "ordinal_poverty_deltas": dict(ordinal_report.deltas),
                        }
                    )
                except _DECISION_PACKET_LOAD_ERRORS as exc:
                    payload["ordinal_poverty_parse_warning"] = "ordinal_poverty_report_load_failed"
                    _record_decision_packet_section_degraded(
                        packet_payload,
                        operation="load_ordinal_poverty_report",
                        reason="ordinal_poverty_report_load_failed",
                        exc=exc,
                        ref=bundle.ordinal_poverty_ref,
                        artifact_key=ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF,
                    )
        except _DECISION_PACKET_LOAD_ERRORS as exc:
            _record_decision_packet_section_degraded(
                packet_payload,
                operation="load_distributional_effect_bundle",
                reason="distributional_effect_bundle_load_failed",
                exc=exc,
                ref=bundle_ref,
                artifact_key=ARTIFACT_DISTRIBUTIONAL_EFFECT_BUNDLE_REF,
            )

    return payload


def _build_welfare_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    from polisyos.core.artifacts import load_core_json_artifact

    bundle_ref = artifacts_index.get(ARTIFACT_WELFARE_BUNDLE_REF)
    if bundle_ref is None:
        sim_result_ref = artifacts_index.get(ARTIFACT_SIMULATION_RESULT_REF)
        if sim_result_ref is not None:
            try:
                sim_result = SimulationResult.model_validate(
                    load_core_json_artifact(ctx.store, sim_result_ref)
                )
                if sim_result.welfare_bundle_ref is not None:
                    bundle_ref = sim_result.welfare_bundle_ref
            except _DECISION_PACKET_LOAD_ERRORS as exc:
                _record_decision_packet_section_degraded(
                    packet_payload,
                    operation="load_simulation_result_for_welfare",
                    reason="simulation_result_welfare_lookup_failed",
                    exc=exc,
                    ref=sim_result_ref,
                    artifact_key=ARTIFACT_SIMULATION_RESULT_REF,
                )
    if bundle_ref is None:
        return None

    payload: dict[str, object] = {
        "bundle_ref": str(bundle_ref.artifact_id),
    }
    try:
        welfare = load_welfare_bundle(
            _ensure_ir_artifact_store(ctx.store),
            WelfareBundleRef.model_validate(bundle_ref.model_dump()),
        )
        payload.update(
            {
                "welfare_measure": welfare.welfare_measure,
                "model_class": welfare.model_class,
                "ge_multiplier_semantics": welfare.ge_multiplier_semantics,
                "point_estimate": welfare.point_estimate,
                "credible_interval": (
                    None
                    if welfare.credible_interval is None
                    else [welfare.credible_interval[0], welfare.credible_interval[1]]
                ),
                "credible_width": (
                    None
                    if welfare.credible_interval is None
                    else welfare.credible_interval[1] - welfare.credible_interval[0]
                ),
                "robust_interval": (
                    None
                    if welfare.robust_interval is None
                    else [welfare.robust_interval[0], welfare.robust_interval[1]]
                ),
                "robust_width": (
                    None
                    if welfare.robust_interval is None
                    else welfare.robust_interval[1] - welfare.robust_interval[0]
                ),
                "interval_semantics": welfare.interval_semantics.value,
                "channel_decomposition_ref": (
                    str(welfare.channel_decomposition_ref.artifact_id)
                    if welfare.channel_decomposition_ref is not None
                    else None
                ),
                "channel_decomposition": (
                    {}
                    if welfare.channel_decomposition_ref is not None
                    else dict(welfare.channel_decomposition)
                ),
                "subgroup_welfare": dict(welfare.subgroup_welfare),
                "equilibrium_multiplicity": welfare.equilibrium_multiplicity.model_dump(
                    mode="json"
                ),
                "method_used": welfare.method_used.value,
                "status": welfare.status.value,
                "warnings": list(welfare.warnings),
                "warning_count": len(welfare.warnings),
                "pe_uncertainty_count": len(welfare.pe_uncertainty_refs),
                "ge_uncertainty_ref": (
                    str(welfare.ge_uncertainty_ref.artifact_id)
                    if welfare.ge_uncertainty_ref is not None
                    else None
                ),
                "dependence_structure_ref": (
                    str(welfare.dependence_structure_ref.artifact_id)
                    if welfare.dependence_structure_ref is not None
                    else None
                ),
                "ge_model_ref": (
                    str(welfare.ge_model_ref.artifact_id)
                    if welfare.ge_model_ref is not None
                    else None
                ),
                "method_config_ref": (
                    str(welfare.method_config_ref.artifact_id)
                    if welfare.method_config_ref is not None
                    else None
                ),
                "sample_bundle_ref": (
                    str(welfare.sample_bundle_ref.artifact_id)
                    if welfare.sample_bundle_ref is not None
                    else None
                ),
                "sensitivity_diagnostics_ref": (
                    str(welfare.sensitivity_diagnostics_ref.artifact_id)
                    if welfare.sensitivity_diagnostics_ref is not None
                    else None
                ),
                "diagnostics": dict(welfare.diagnostics),
            }
        )
        if welfare.channel_decomposition_ref is not None:
            # No role-owner contracts are established, so do not read/project this candidate.
            payload["channel_decomposition_authority_status"] = "not_established"
            payload["channel_decomposition_artifact"] = {
                "identification_status": "blocked",
                "blocking_reasons": ["upstream_input_owner_not_established"],
                "authority_status": "not_established",
            }
    except _DECISION_PACKET_LOAD_ERRORS as exc:
        payload["parse_warning"] = "welfare_bundle_load_failed"
        _record_decision_packet_section_degraded(
            packet_payload,
            operation="load_welfare_bundle",
            reason="welfare_bundle_load_failed",
            exc=exc,
            ref=bundle_ref,
            artifact_key=ARTIFACT_WELFARE_BUNDLE_REF,
        )
    return payload


def _build_phase3_section(
    ctx: ExecutionContext,
    state: ExperimentState,
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object]:
    gate = resolve_phase3_gate(ctx, state)
    payload: dict[str, object] = gate.model_dump(mode="json")
    payload["blocking_reason_count"] = len(gate.blocking_reasons)
    payload["refusal_status"] = "clear" if gate.gate_passed else "blocked"
    if packet_payload is not None:
        packet_payload["phase3_gate_passed"] = gate.gate_passed
    return payload


def _build_tradeoff_certificate_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    result = _load_normative_arbitration(ctx, artifacts_index, packet_payload=packet_payload)
    if result is None:
        return None
    return {
        "selected_policy": result.tradeoff_certificate.selected_policy.value,
        "selected_option": result.tradeoff_certificate.selected_option.value,
        "winners": list(result.tradeoff_certificate.winners),
        "losers": list(result.tradeoff_certificate.losers),
        "residual_dissent": [
            item.model_dump(mode="json") for item in result.tradeoff_certificate.residual_dissent
        ],
        "rights_violations": list(result.tradeoff_certificate.rights_violations),
        "hard_constraint_violations": list(result.tradeoff_certificate.hard_constraint_violations),
        "notes": list(result.tradeoff_certificate.notes),
    }


def _build_econometrics_section(
    ctx: ExecutionContext,
    artifacts_index: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object] | None:
    from polisyos.core.artifacts import load_core_json_artifact

    result_ref = artifacts_index.get(ARTIFACT_ECONOMETRIC_RESULT_REF)
    evidence_ref = artifacts_index.get(ARTIFACT_ECONOMETRIC_EVIDENCE_REF)
    envelope_ref = artifacts_index.get(ARTIFACT_ECONOMETRIC_ENVELOPE_REF)
    if result_ref is None and evidence_ref is None and envelope_ref is None:
        return None

    payload: dict[str, object] = {
        "result_ref": str(result_ref.artifact_id) if result_ref is not None else None,
        "evidence_ref": str(evidence_ref.artifact_id) if evidence_ref is not None else None,
        "envelope_ref": str(envelope_ref.artifact_id) if envelope_ref is not None else None,
    }

    if result_ref is not None:
        try:
            result_obj = load_core_json_artifact(ctx.store, result_ref)
            if isinstance(result_obj, dict):
                payload["result"] = result_obj.get("result", result_obj)
                if "envelope" in result_obj:
                    payload["envelope"] = result_obj["envelope"]
            else:
                payload["result_type"] = type(result_obj).__name__
        except _DECISION_PACKET_LOAD_ERRORS as exc:
            payload["result_parse_warning"] = "econometric_result_parse_failed"
            _record_decision_packet_section_degraded(
                packet_payload,
                operation="load_econometric_result",
                reason="econometric_result_load_failed",
                exc=exc,
                ref=result_ref,
                artifact_key=ARTIFACT_ECONOMETRIC_RESULT_REF,
            )

    if envelope_ref is not None:
        try:
            interval = _load_selected_interval(ctx, normalize_artifact_ref(envelope_ref))
            payload["envelope_summary"] = {
                **interval,
                "point_estimate": interval["point"],
                "confidence_interval": [interval["lower"], interval["upper"]],
            }
        except _DECISION_PACKET_LOAD_ERRORS as exc:
            payload["envelope_parse_warning"] = "econometric_envelope_parse_failed"
            _record_decision_packet_section_degraded(
                packet_payload,
                operation="load_econometric_envelope",
                reason="econometric_envelope_load_failed",
                exc=exc,
                ref=envelope_ref,
                artifact_key=ARTIFACT_ECONOMETRIC_ENVELOPE_REF,
            )

    return payload
