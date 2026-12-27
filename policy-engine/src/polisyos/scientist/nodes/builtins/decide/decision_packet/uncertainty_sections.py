"""Decision-packet uncertainty projections."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Literal, NotRequired, TypedDict

from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.contracts import (
    DataSnapshot,
    SimulationResult,
    UncertaintyEnvelopeRef,
)
from polisyos.ir import (
    CausalQuery,
    UncertaintyEnvelope,
    load_uncertainty_envelope,
    normalize_artifact_ref,
)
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
    gate_eligible: NotRequired[bool]
    metric_id: NotRequired[str]
    envelope_ref: dict[str, str]
    structural_model_sensitivity: NotRequired[_StructuralModelSensitivity]


class _StructuralModelEstimate(TypedDict):
    scm_ref: dict[str, object]
    graph_ref: dict[str, object]
    query: dict[str, object]
    mean_difference: float | None
    direction: Literal["target_higher", "comparator_higher", "equal"] | None
    replay_seed: int | None


class _StructuralModelSensitivity(TypedDict):
    status: Literal["conditional_range", "single_model", "scope_unmatched"]
    observation_scope: Literal["same_selected_observations", "declared_model_only", "unmatched"]
    observation_basis_sha256: str | None
    observation_basis_provenance: Literal[
        "selected_observation_basis_fingerprinted",
        "legacy_basis_fingerprint_not_retained",
        "declared_models_only",
        "scope_unmatched",
    ]
    model_count: int
    structural_count: int
    range: tuple[float, float] | None
    range_semantics: Literal["member_mean_difference_given_declared_models"] | None
    gate_eligible: Literal[False]
    metric_id: NotRequired[str]
    range_unit_basis: NotRequired[Literal["same_as_pooled_interval"]]
    estimates: list[_StructuralModelEstimate]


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
            metric_id = f"{source}_effect"
            intervals[metric_id] = _load_selected_interval(ctx, selector, metric_id=metric_id)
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
        selected_ref = UncertaintyEnvelopeRef.model_validate(envelope_ref)
        interval = _bind_structural_model_lineage(
            ctx.store,
            selected_ref,
            _project_interval(admission.envelope, envelope_ref),
        )
        intervals[metric_id] = _bind_structural_model_metric(interval, metric_id)
    return intervals


def _load_selected_interval(
    ctx: ExecutionContext,
    selector: str | Mapping[str, object],
    *,
    metric_id: str | None = None,
) -> _DecisionPacketInterval:
    ref = (
        UncertaintyEnvelopeRef(artifact_id=ArtifactID.model_validate(selector))
        if isinstance(selector, str)
        else UncertaintyEnvelopeRef.model_validate(selector)
    )
    env = load_uncertainty_envelope(_ensure_ir_artifact_store(ctx.store), ref)
    if env.metadata.get("failure_envelope") is True or env.metadata.get("empty_estimates") is True:
        raise ValueError("estimator_interval_unavailable")
    interval = _bind_structural_model_lineage(
        ctx.store,
        ref,
        _project_interval(env, normalize_artifact_ref(ref)),
    )
    return _bind_structural_model_metric(interval, metric_id) if metric_id is not None else interval


def _bind_structural_model_metric(
    interval: _DecisionPacketInterval,
    metric_id: str,
) -> _DecisionPacketInterval:
    """Bind member ranges to the exact metric and unit of their parent envelope."""
    interval["metric_id"] = metric_id
    sensitivity = interval.get("structural_model_sensitivity")
    if sensitivity is not None:
        estimates = sensitivity["estimates"]
        query = estimates[0]["query"] if estimates else {}
        source_metric_id = query.get("outcome_variable")
        if isinstance(source_metric_id, str):
            sensitivity["metric_id"] = source_metric_id
            sensitivity["range_unit_basis"] = "same_as_pooled_interval"
    return interval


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
        "gate_eligible": env.gate_eligible,
        "envelope_ref": envelope_ref,
    }
    inference_method = env.metadata.get("inference_method")
    if isinstance(inference_method, str) and inference_method.strip():
        interval["inference_method"] = inference_method
    structural_sensitivity = _project_structural_model_sensitivity(env.metadata)
    if structural_sensitivity is not None:
        if (
            env.source.value != "ensemble"
            or env.interval_semantics.value != "heuristic_range"
            or env.gate_eligible
        ):
            raise ValueError("uncertainty_structural_sensitivity_authority_mismatch")
        interval["structural_model_sensitivity"] = structural_sensitivity
    return interval


def _project_structural_model_sensitivity(
    metadata: Mapping[str, object],
) -> _StructuralModelSensitivity | None:
    """Retain exact conditional member means separately from the pooled envelope."""
    if "conditional_model_comparison" not in metadata:
        return None
    raw = metadata["conditional_model_comparison"]
    if not isinstance(raw, Mapping):
        raise ValueError("uncertainty_structural_comparison_invalid")

    status = raw.get("status")
    observation_scope = raw.get("observation_scope")
    if not isinstance(status, str) or status not in {
        "conditional_range",
        "single_model",
        "scope_unmatched",
    }:
        raise ValueError("uncertainty_structural_comparison_invalid")
    if not isinstance(observation_scope, str) or observation_scope not in {
        "same_selected_observations",
        "declared_model_only",
        "unmatched",
    }:
        raise ValueError("uncertainty_structural_comparison_invalid")

    model_count = raw.get("model_count")
    structural_count = raw.get("structural_count")
    estimates_raw = raw.get("estimates")
    if (
        type(model_count) is not int
        or model_count < 1
        or type(structural_count) is not int
        or structural_count < 1
        or not isinstance(estimates_raw, list)
        or not estimates_raw
        or len(estimates_raw) < model_count
        or structural_count > model_count
    ):
        raise ValueError("uncertainty_structural_comparison_invalid")

    query_raw = raw.get("query")
    if not isinstance(query_raw, Mapping):
        raise ValueError("uncertainty_structural_comparison_invalid")
    query_model = CausalQuery.model_validate(query_raw)
    if query_model.contrast is None or query_model.contrast.comparator.kind != "interventional":
        raise ValueError("uncertainty_structural_comparison_query_mismatch")
    query = query_model.model_dump(mode="json")
    estimates: list[_StructuralModelEstimate] = []
    for estimate_raw in estimates_raw:
        if not isinstance(estimate_raw, Mapping):
            raise ValueError("uncertainty_structural_comparison_invalid")
        try:
            scm_ref = ArtifactRef.model_validate(estimate_raw.get("scm_ref"))
            graph_ref = ArtifactRef.model_validate(estimate_raw.get("graph_ref"))
            estimate_query = CausalQuery.model_validate(estimate_raw.get("query"))
        except (TypeError, ValueError) as exc:
            raise ValueError("uncertainty_structural_comparison_invalid") from exc
        mean_difference_raw = estimate_raw.get("mean_difference")
        if mean_difference_raw is None:
            mean_difference = None
        elif type(mean_difference_raw) in {int, float} and math.isfinite(
            float(mean_difference_raw)
        ):
            mean_difference = float(mean_difference_raw)
        else:
            raise ValueError("uncertainty_structural_comparison_invalid")
        direction = estimate_raw.get("direction")
        if direction is not None and (
            not isinstance(direction, str)
            or direction not in {"target_higher", "comparator_higher", "equal"}
        ):
            raise ValueError("uncertainty_structural_comparison_invalid")
        replay_seed = estimate_raw.get("replay_seed")
        if replay_seed is not None and type(replay_seed) is not int:
            raise ValueError("uncertainty_structural_comparison_invalid")
        if estimate_query.model_dump(mode="json") != query:
            raise ValueError("uncertainty_structural_comparison_query_mismatch")
        estimates.append(
            {
                "scm_ref": scm_ref.model_dump(mode="json"),
                "graph_ref": graph_ref.model_dump(mode="json"),
                "query": query,
                "mean_difference": mean_difference,
                "direction": direction,
                "replay_seed": replay_seed,
            }
        )

    if len({str(item["scm_ref"]["artifact_id"]) for item in estimates}) != model_count:
        raise ValueError("uncertainty_structural_comparison_invalid")

    range_raw = raw.get("range")
    if range_raw is None:
        comparison_range = None
    elif (
        isinstance(range_raw, (tuple, list))
        and len(range_raw) == 2
        and all(type(item) in {int, float} and math.isfinite(float(item)) for item in range_raw)
        and float(range_raw[0]) <= float(range_raw[1])
    ):
        comparison_range = (float(range_raw[0]), float(range_raw[1]))
    else:
        raise ValueError("uncertainty_structural_comparison_invalid")

    basis_sha256 = raw.get("observation_basis_sha256")
    if basis_sha256 is not None and (
        not isinstance(basis_sha256, str)
        or len(basis_sha256) != 64
        or any(char not in "0123456789abcdef" for char in basis_sha256)
    ):
        raise ValueError("uncertainty_structural_comparison_invalid")
    if status == "scope_unmatched":
        if observation_scope != "unmatched" or comparison_range is not None or basis_sha256:
            raise ValueError("uncertainty_structural_comparison_invalid")
        basis_provenance = "scope_unmatched"
    elif observation_scope == "same_selected_observations":
        basis_provenance = (
            "selected_observation_basis_fingerprinted"
            if basis_sha256 is not None
            else "legacy_basis_fingerprint_not_retained"
        )
    elif observation_scope == "declared_model_only" and basis_sha256 is None:
        basis_provenance = "declared_models_only"
    else:
        raise ValueError("uncertainty_structural_comparison_invalid")

    range_semantics = raw.get("range_semantics")
    if range_semantics is None and comparison_range is not None:
        # Older persisted rows used this exact member-mean-difference calculation.
        range_semantics = "member_mean_difference_given_declared_models"
    if range_semantics is not None and (
        not isinstance(range_semantics, str)
        or range_semantics != "member_mean_difference_given_declared_models"
    ):
        raise ValueError("uncertainty_structural_comparison_invalid")
    if status == "scope_unmatched" and range_semantics is not None:
        raise ValueError("uncertainty_structural_comparison_invalid")
    member_values = [
        item["mean_difference"] for item in estimates if item["mean_difference"] is not None
    ]
    complete_estimates = len(member_values) == len(estimates)
    if status == "single_model":
        if model_count != 1:
            raise ValueError("uncertainty_structural_comparison_range_mismatch")
        if comparison_range is None:
            if range_semantics is not None:
                raise ValueError("uncertainty_structural_comparison_invalid")
        elif not complete_estimates or comparison_range != (
            min(member_values),
            max(member_values),
        ):
            raise ValueError("uncertainty_structural_comparison_range_mismatch")
    elif status == "conditional_range":
        if model_count < 2:
            raise ValueError("uncertainty_structural_comparison_invalid")
        if comparison_range is None:
            if complete_estimates or range_semantics is not None:
                raise ValueError("uncertainty_structural_comparison_range_mismatch")
        elif not complete_estimates or comparison_range != (
            min(member_values),
            max(member_values),
        ):
            raise ValueError("uncertainty_structural_comparison_range_mismatch")

    return {
        "status": status,
        "observation_scope": observation_scope,
        "observation_basis_sha256": basis_sha256,
        "observation_basis_provenance": basis_provenance,
        "model_count": model_count,
        "structural_count": structural_count,
        "range": comparison_range,
        "range_semantics": range_semantics,
        "gate_eligible": False,
        "estimates": estimates,
    }


def _bind_structural_model_lineage(
    store: object,
    ref: UncertaintyEnvelopeRef,
    interval: _DecisionPacketInterval,
) -> _DecisionPacketInterval:
    """Bind every projected member reference to its selected envelope manifest edge."""
    sensitivity = interval.get("structural_model_sensitivity")
    if sensitivity is None:
        return interval
    get_manifest = getattr(store, "get_manifest", None)
    if not callable(get_manifest):
        raise ValueError("uncertainty_structural_comparison_manifest_unavailable")
    manifest = get_manifest(ref)
    # Reconcile the entire producer set, including omitted members and
    # duplicate roles pointing at a different artifact. Other receipts (e.g.
    # query_result) do not substitute for the model and graph of a member.
    member_edges = [
        edge
        for edge in manifest.inputs
        if edge.role.startswith("member_") and edge.role.endswith((".scm_ref", ".graph_ref"))
    ]
    by_role = {edge.role: edge for edge in member_edges}
    expected_roles = {
        f"member_{index}.{field}"
        for index in range(len(sensitivity["estimates"]))
        for field in ("scm_ref", "graph_ref")
    }
    if len(member_edges) != len(expected_roles) or set(by_role) != expected_roles:
        raise ValueError("uncertainty_structural_comparison_manifest_mismatch")
    estimates: list[_StructuralModelEstimate] = []
    for index, estimate in enumerate(sensitivity["estimates"]):
        bound: dict[str, dict[str, object]] = {}
        for field, role, expected_kind in (
            ("scm_ref", f"member_{index}.scm_ref", "ir.structural_causal_model_spec"),
            ("graph_ref", f"member_{index}.graph_ref", "ir.causal_graph_model"),
        ):
            selected = ArtifactRef.model_validate(estimate[field])
            input_ref = by_role[role]
            if (
                str(input_ref.artifact_id) != str(selected.artifact_id)
                or input_ref.manifest_profile_sha256 is None
                or selected.kind != expected_kind
                or (
                    selected.manifest_profile_sha256 is not None
                    and selected.manifest_profile_sha256 != input_ref.manifest_profile_sha256
                )
            ):
                raise ValueError("uncertainty_structural_comparison_manifest_mismatch")
            bound[field] = selected.model_copy(
                update={"manifest_profile_sha256": input_ref.manifest_profile_sha256}
            ).model_dump(mode="json")
        estimates.append({**estimate, **bound})
    sensitivity["estimates"] = estimates
    interval["structural_model_sensitivity"] = sensitivity
    return interval
