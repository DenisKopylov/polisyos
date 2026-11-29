"""Decision-packet uncertainty projections."""

from __future__ import annotations

from collections.abc import Mapping
from typing import NotRequired, TypedDict

from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.contracts import (
    DataSnapshot,
    SimulationResult,
    UncertaintyEnvelopeRef,
)
from polisyos.ir import load_uncertainty_envelope, normalize_artifact_ref
from polisyos.ir.analytics.uncertainty import UncertaintyEnvelope
from polisyos.scientist.nodes.builtins.decide.decision_packet.validation import (
    _DECISION_PACKET_LOAD_ERRORS,
    _record_decision_packet_section_degraded,
)
from polisyos.scientist.nodes.builtins.simulate.uncertainty_source_projection import (
    load_science_simulation_result_uncertainty_admission,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_ENVELOPE_REF,
    ARTIFACT_ECONOMETRIC_ENVELOPE_REF,
    ARTIFACT_SIMULATION_RESULT_REF,
    INPUT_DATA_SNAPSHOT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext


class _DecisionPacketInterval(TypedDict):
    lower: float
    upper: float
    point: float
    confidence_level: float | None
    interval_semantics: str
    propagation_method: str
    inference_method: NotRequired[str]
    source: str
    envelope_ref: dict[str, str]


def _build_uncertainty_section(
    ctx: ExecutionContext,
    state_inputs: dict[str, ArtifactRef],
    state_artifacts: dict[str, ArtifactRef],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, object]:
    from polisyos.core.artifacts import (
        load_core_json_artifact,
        validate_core_model_json_artifact,
    )

    envelope_refs: set[str] = set()
    legacy_bounds_refs: set[str] = set()
    output_envelope_refs: dict[str, str] = {}
    output_envelope_selectors: dict[str, dict[str, str]] = {}
    warnings: list[str] = []

    data_snapshot_ref = state_inputs.get(INPUT_DATA_SNAPSHOT_REF)
    if data_snapshot_ref is not None:
        try:
            snapshot = validate_core_model_json_artifact(DataSnapshot, ctx.store, data_snapshot_ref)
            if snapshot.uncertainty_envelope_ref is not None:
                envelope_refs.add(str(snapshot.uncertainty_envelope_ref.artifact_id))
            if snapshot.uncertainty_ref is not None:
                legacy_bounds_refs.add(str(snapshot.uncertainty_ref.artifact_id))
        except _DECISION_PACKET_LOAD_ERRORS as exc:
            warnings.append("data_snapshot_uncertainty_parse_failed")
            _record_decision_packet_section_degraded(
                packet_payload,
                operation="load_uncertainty_data_snapshot",
                reason="uncertainty_data_snapshot_load_failed",
                exc=exc,
                ref=data_snapshot_ref,
                artifact_key=INPUT_DATA_SNAPSHOT_REF,
            )

    simulation_result_ref = state_artifacts.get(ARTIFACT_SIMULATION_RESULT_REF)
    simulation_result_selector_ref: dict[str, str] | None = None
    if simulation_result_ref is not None:
        try:
            simulation_result_selector_ref = normalize_artifact_ref(simulation_result_ref)
            payload = load_core_json_artifact(ctx.store, simulation_result_ref)
            sim_result = SimulationResult.model_validate(payload)
            if sim_result.uncertainty_envelopes:
                for metric_id, ref in sim_result.uncertainty_envelopes.items():
                    ref_str = str(ref.artifact_id)
                    output_envelope_refs[str(metric_id)] = ref_str
                    output_envelope_selectors[str(metric_id)] = normalize_artifact_ref(ref)
                    envelope_refs.add(ref_str)
        except _DECISION_PACKET_LOAD_ERRORS as exc:
            warnings.append("simulation_result_uncertainty_parse_failed")
            _record_decision_packet_section_degraded(
                packet_payload,
                operation="load_uncertainty_simulation_result",
                reason="uncertainty_simulation_result_load_failed",
                exc=exc,
                ref=simulation_result_ref,
                artifact_key=ARTIFACT_SIMULATION_RESULT_REF,
            )

    causal_env_ref = state_artifacts.get(ARTIFACT_CAUSAL_ENVELOPE_REF)
    if causal_env_ref is not None:
        envelope_refs.add(str(causal_env_ref.artifact_id))
    econometric_env_ref = state_artifacts.get(ARTIFACT_ECONOMETRIC_ENVELOPE_REF)
    if econometric_env_ref is not None:
        envelope_refs.add(str(econometric_env_ref.artifact_id))

    return {
        "envelope_refs": sorted(envelope_refs),
        "legacy_bounds_refs": sorted(legacy_bounds_refs),
        "output_envelope_refs": output_envelope_refs,
        "output_envelope_selector_refs": output_envelope_selectors,
        "simulation_result_ref": (
            str(simulation_result_ref.artifact_id) if simulation_result_ref is not None else None
        ),
        "simulation_result_selector_ref": simulation_result_selector_ref,
        "causal_envelope_ref": str(causal_env_ref.artifact_id)
        if causal_env_ref is not None
        else None,
        "causal_envelope_selector_ref": normalize_artifact_ref(causal_env_ref)
        if causal_env_ref is not None
        else None,
        "econometric_envelope_ref": str(econometric_env_ref.artifact_id)
        if econometric_env_ref is not None
        else None,
        "econometric_envelope_selector_ref": normalize_artifact_ref(econometric_env_ref)
        if econometric_env_ref is not None
        else None,
        "envelope_count": len(envelope_refs),
        "legacy_bounds_count": len(legacy_bounds_refs),
        "output_envelope_count": len(output_envelope_refs),
        "warnings": warnings,
    }


def _build_uncertainty_bounds(
    ctx: ExecutionContext,
    uncertainty_section: dict[str, object],
    *,
    packet_payload: dict[str, object] | None = None,
) -> dict[str, float] | None:
    output_refs = uncertainty_section.get("output_envelope_refs")
    if not isinstance(output_refs, dict):
        return None

    intervals = _output_envelope_intervals(
        ctx,
        uncertainty_section,
        output_refs,
        packet_payload=packet_payload,
    )
    for source in ("causal", "econometric"):
        artifact_key = f"{source}_envelope_ref"
        envelope_id = uncertainty_section.get(artifact_key)
        selector = uncertainty_section.get(f"{source}_envelope_selector_ref", envelope_id)
        if not isinstance(selector, (Mapping, str)):
            continue
        try:
            intervals[f"{source}_effect"] = _load_selected_interval(ctx, selector)
        except _DECISION_PACKET_LOAD_ERRORS as exc:
            _record_decision_packet_section_degraded(
                packet_payload,
                operation=f"load_uncertainty_{source}_envelope",
                reason=f"uncertainty_{source}_envelope_load_failed",
                exc=exc,
                artifact_id=envelope_id if isinstance(envelope_id, str) else None,
                artifact_key=f"uncertainty.{artifact_key}",
            )

    if intervals:
        uncertainty_section["intervals_by_metric"] = intervals
    bounds: dict[str, float] = {}
    for metric_id, interval in intervals.items():
        bounds[f"{metric_id}_lower"] = interval["lower"]
        bounds[f"{metric_id}_upper"] = interval["upper"]
        bounds[f"{metric_id}_point"] = interval["point"]
        if interval["confidence_level"] is not None:
            bounds[f"{metric_id}_ci_level"] = interval["confidence_level"]
    return bounds or None


def _output_envelope_intervals(
    ctx: ExecutionContext,
    uncertainty_section: dict[str, object],
    output_refs: dict[object, object],
    *,
    packet_payload: dict[str, object] | None,
) -> dict[str, _DecisionPacketInterval]:
    intervals: dict[str, _DecisionPacketInterval] = {}
    raw_selectors = uncertainty_section.get("output_envelope_selector_refs")
    output_selectors = raw_selectors if isinstance(raw_selectors, dict) else {}
    if "simulation_result_selector_ref" in uncertainty_section:
        simulation_result_selector = uncertainty_section.get("simulation_result_selector_ref")
    else:
        # Legacy section payloads carry only an ID and therefore select the default view.
        simulation_result_selector = uncertainty_section.get("simulation_result_ref")
    for metric_id, ref_str in output_refs.items():
        if not isinstance(metric_id, str) or not isinstance(ref_str, str):
            continue
        if not isinstance(simulation_result_selector, (str, Mapping)):
            limitation_codes = ("simulation_result_ref_missing",)
            admission = None
        else:
            admission = load_science_simulation_result_uncertainty_admission(
                ctx.store,
                simulation_result_selector,
                metric_id,
            )
            limitation_codes = admission.limitation_codes
        if admission is None or not admission.admitted or admission.envelope is None:
            limitations = ",".join(limitation_codes) or "admission_not_established"
            warnings = uncertainty_section.get("warnings")
            if isinstance(warnings, list):
                warning = f"uncertainty_output_admission_limited:{metric_id}:{limitations}"
                if warning not in warnings:
                    warnings.append(warning)
            _record_decision_packet_section_degraded(
                packet_payload,
                operation="admit_uncertainty_output_envelope",
                reason="uncertainty_output_admission_limited",
                exc=ValueError(limitations),
                artifact_id=ref_str,
                artifact_key=f"uncertainty.output_envelope_refs.{metric_id}",
            )
            continue
        envelope_ref = output_selectors.get(metric_id) or normalize_artifact_ref(
            UncertaintyEnvelopeRef(artifact_id=ArtifactID.model_validate(ref_str))
        )
        intervals[metric_id] = _project_interval(admission.envelope, envelope_ref)
    return intervals


def _load_selected_interval(
    ctx: ExecutionContext, selector: str | Mapping[str, object]
) -> _DecisionPacketInterval:
    ref = (
        UncertaintyEnvelopeRef(artifact_id=ArtifactID.model_validate(selector))
        if isinstance(selector, str)
        else UncertaintyEnvelopeRef.model_validate(selector)
    )
    env = load_uncertainty_envelope(_ensure_ir_artifact_store(ctx.store), ref)
    if env.metadata.get("failure_envelope") is True or env.metadata.get("empty_estimates") is True:
        raise ValueError("estimator_interval_unavailable")
    return _project_interval(env, normalize_artifact_ref(ref))


def _project_interval(
    env: UncertaintyEnvelope, envelope_ref: dict[str, str]
) -> _DecisionPacketInterval:
    interval: _DecisionPacketInterval = {
        "lower": env.ci_lower,
        "upper": env.ci_upper,
        "point": env.point_estimate,
        "confidence_level": env.confidence_level
        if "confidence_level" in env.model_fields_set
        else None,
        "interval_semantics": env.interval_semantics.value,
        "propagation_method": env.propagation_method.value,
        "source": env.source.value,
        "envelope_ref": envelope_ref,
    }
    inference_method = env.metadata.get("inference_method")
    if isinstance(inference_method, str) and inference_method.strip():
        interval["inference_method"] = inference_method
    return interval
