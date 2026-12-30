"""Project CAS artifacts into redacted HTTP inspection views.

`ArtifactInspectorService` is a read-only runtime boundary: it loads artifact
manifests and payload bytes from CAS, applies preview limits and secret
redaction, and delegates lineage expansion to `LineageService`.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import ValidationError

from polisyos.common.canonical_profile import (
    CanonicalProfileRead,
    CanonicalProfileRefusalError,
    require_declared_profile,
)
from polisyos.common.logger import get_logger
from polisyos.core import scan_secret_and_pii
from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    ArtifactRef,
    CoreJsonManifestBoundedRead,
    CoreJsonReadLimits,
    artifact_manifest_profile_sha256,
    artifact_ref_for_manifest,
    read_core_input_manifest_profile_bounded,
    read_core_json_artifact_bounded,
    read_core_manifest_profile,
    read_core_manifest_profile_bounded,
)
from polisyos.core.artifacts.canonical_profile import CoreJsonReadBoundsRefusalError
from polisyos.core.canon.canon_json import CORE_TAG_POLICY_ID
from polisyos.core.contracts.decision_packet_hte import (
    build_decision_packet_legacy_hte_preview,
)
from polisyos.core.contracts.foundry import MethodArtifactOutputPayload
from polisyos.core.contracts.runtime import (
    ArtifactContentPreview,
    ArtifactLineageView,
    ArtifactManifestView,
    ArtifactSchemaView,
    BenchmarkEvaluationAccountingAttemptPreview,
    BenchmarkEvaluationAccountingPreview,
    CanonReadStatus,
    DecisionPacketAuthoredBlock,
    DecisionPacketCausalProjectionStatus,
    DecisionPacketEffectSize,
    DecisionPacketMetricComparisonRow,
    DecisionPacketMetricSignificance,
    DecisionPacketOutlineEntry,
    DecisionPacketPreview,
    DirectMethodExecutionHTESummary,
    PredictiveCoverageDiagnosticPreview,
    PredictiveCoverageScenarioPreview,
    PreviewMode,
)
from polisyos.ir.analytics import scope_strategic_diagnostics
from polisyos.runtime.http.resource_limits import preview_limit as resolve_preview_limit
from polisyos.runtime.http.resource_limits import raw_semantic_limit
from polisyos.runtime.http.services.citation_language import citation_source_language
from polisyos.runtime.http.services.migration_inspection import (
    MigrationInspectionRefusedError,
    inspect_selected_migration,
    migration_surface,
)
from polisyos.runtime.quality.authority import (
    AuthoritySurfaceDecision,
    authority_surface_decision,
)
from polisyos.runtime.quality.technical_inspection_evidence import TECHNICAL_INSPECTION_PURPOSE

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactManifest, CoreJsonArtifactBoundedRead, InputRef
    from polisyos.core.artifacts.ids import ArtifactID
    from polisyos.core.artifacts.protocol import ArtifactStore
    from polisyos.core.contracts import DistributionalHistogramPreview
    from polisyos.ir import ArtifactSelector
    from polisyos.ir import ArtifactStore as IRArtifactStore
    from polisyos.ir.analytics import CausalEffectReport

    from .lineage import LineageService

RedactionHook = Callable[[Any, PreviewMode], Any]
_SENSITIVE_KIND_MARKERS = ("secret", "token", "credential", "password", "key_material")
_REDACTED_PREVIEW = "[REDACTED]"
_MAX_PREDICTIVE_COVERAGE_SOURCE_BYTES = 2_000_000
_MAX_CAUSAL_REPORT_PREVIEW_BYTES = 2_000_000
_CAUSAL_REPORT_PREVIEW_FIELDS = frozenset(
    {
        "method",
        "status",
        "status_reason",
        "estimand",
        "point_estimate",
        "confidence_interval",
        "inference_method",
        "diagnostics",
        "p_value",
        "placebo_p_value",
    }
)
_CANDIDATE_DESCRIPTIVE_PROJECTION_SCAN_SCOPE = "dashboard/public/export packets"
_BENCHMARK_EVALUATION_KIND_PREFIX = "scientist.autotune."
_BENCHMARK_EVALUATION_KIND_SUFFIX = ".evaluation"
_BENCHMARK_EVALUATION_SCHEMA_NAME = "polisyos.scientist.methods.autotune.BenchmarkEvaluation"


class BenchmarkEvaluationAccountingRefusedError(ValueError):
    """The exact selected benchmark evaluation could not support safe accounting."""


def is_benchmark_evaluation_artifact_kind(kind: str) -> bool:
    """Return whether a CAS kind identifies the canonical benchmark-evaluation family."""
    return (
        kind.startswith(_BENCHMARK_EVALUATION_KIND_PREFIX)
        and kind.endswith(_BENCHMARK_EVALUATION_KIND_SUFFIX)
        and bool(
            kind[len(_BENCHMARK_EVALUATION_KIND_PREFIX) : -len(_BENCHMARK_EVALUATION_KIND_SUFFIX)]
        )
    )


INSPECTOR_JSON_MAX_DEPTH = 128
INSPECTOR_JSON_MAX_ELEMENTS = 100_000
INSPECTOR_MANIFEST_MAX_BYTES = 1_000_000
INSPECTOR_BOUNDED_READ_POLICY_ID = "artifact-inspector-bounded-read@1"
SCHEMA_INSPECTION_POLICY_ID = "artifact-schema-preview@1"


logger = get_logger(__name__)


def _artifact_ref_for_manifest(manifest: ArtifactManifest) -> ArtifactRef:
    """Return the exact CAS view selected for an inspector operation."""
    return artifact_ref_for_manifest(manifest)


def _read_inspector_semantic_json(
    store: ArtifactStore,
    selected_ref: ArtifactRef,
    *,
    max_payload_bytes: int,
    manifest_read: CoreJsonManifestBoundedRead | None = None,
) -> CanonicalProfileRead:
    """Read JSON under the fixed Core policy and exact bounded selected CAS view."""
    if type(max_payload_bytes) is not int or max_payload_bytes < 1:
        raise ValueError("inspector_json_read_limit_invalid")
    header = manifest_read or read_core_manifest_profile_bounded(
        store, selected_ref, max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES
    )
    profile = header.declaration.profile
    if profile is not None and profile.version == "0.3.0":
        # Kind only routes to the defining source. Unsupported .3 owners refuse
        # before opening payload; this Inspector has no generic .3 admission.
        if selected_ref.kind != MethodArtifactOutputPayload.ARTIFACT_KIND:
            raise CanonicalProfileRefusalError("canon_profile_reader_policy_mismatch")
        from polisyos.foundry.execute import read_method_artifact_output_bounded

        owned = read_method_artifact_output_bounded(
            store, selected_ref, max_bytes=max_payload_bytes
        )
        return owned.profile_read
    bounded = read_core_json_artifact_bounded(
        store,
        selected_ref,
        limits=CoreJsonReadLimits(
            max_bytes=max_payload_bytes,
            max_depth=INSPECTOR_JSON_MAX_DEPTH,
            max_elements=INSPECTOR_JSON_MAX_ELEMENTS,
            max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES,
        ),
        manifest_read=header,
    )
    profiled = bounded.profile_read
    if profiled.reader_policy_id != CORE_TAG_POLICY_ID:
        raise CanonicalProfileRefusalError("canon_profile_reader_policy_mismatch")
    return profiled


def _read_inspector_non_json_preview(
    store: ArtifactStore,
    selected_ref: ArtifactRef,
    manifest: ArtifactManifest,
    *,
    manifest_read: CoreJsonManifestBoundedRead | None = None,
) -> tuple[bytes, int]:
    """Verify and return the size-bounded non-JSON bytes required by the surface gate."""
    header = manifest_read or read_core_manifest_profile_bounded(
        store,
        selected_ref,
        max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES,
        allow_profile_absent=True,
    )
    if header.effective_ref != selected_ref or header.manifest != manifest:
        raise CanonicalProfileRefusalError("canon_profile_selected_manifest_changed")

    bounded_open = getattr(store, "open_member_bounded", None)
    if not callable(bounded_open):
        raise CanonicalProfileRefusalError("artifact_preview_bounded_stream_unavailable")

    expected_size = manifest.byte_size
    admission_limit = raw_semantic_limit()
    if expected_size > admission_limit:
        raise CanonicalProfileRefusalError("artifact_preview_raw_admission_limit_exceeded")
    attempt = bounded_open(
        selected_ref,
        "blob",
        max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES,
        expected_manifest_sha256=hashlib.sha256(header.raw_manifest_bytes).hexdigest(),
        max_member_bytes=admission_limit,
    )
    admitted = bytearray()
    with attempt as source:
        if source.member_size_bytes != expected_size:
            raise ArtifactIntegrityError("cas_preview_member_size_mismatch")
        while chunk := source.read(64 * 1024):
            if type(chunk) is not bytes:
                raise ArtifactIntegrityError("cas_preview_member_chunk_invalid")
            if len(chunk) > admission_limit - len(admitted):
                raise ArtifactIntegrityError("cas_preview_member_admission_limit_exceeded")
            admitted.extend(chunk)

    usage = attempt.usage
    if (
        type(usage.payload_integrity_verified) is not bool
        or not usage.payload_integrity_verified
        or usage.observed_payload_size != expected_size
        or usage.observed_payload_bytes != expected_size
    ):
        raise ArtifactIntegrityError("cas_preview_member_integrity_not_established")
    return bytes(admitted), expected_size


def _is_predictive_coverage_source_byte_cap_refusal(
    error: CoreJsonReadBoundsRefusalError,
) -> bool:
    """Recognize only a complete Core owner measurement of this preview's byte cap.

    The Core bounded reader can establish the same byte-limit refusal either by
    checking the selected member size before streaming or while enforcing its
    streaming bound. The stage is diagnostic; the typed limit and exact owner
    measurements determine whether this preview can safely return no diagnostic.
    """
    limits = error.limits
    observed_payload_bytes = error.observed_payload_bytes
    observed_payload_size = error.observed_payload_size
    cap = _MAX_PREDICTIVE_COVERAGE_SOURCE_BYTES
    return (
        error.code == "canon_profile_bounded_bytes_exceeded"
        and error.limit_name == "max_bytes"
        and type(limits) is CoreJsonReadLimits
        and limits.max_bytes == cap
        and limits.max_manifest_bytes == INSPECTOR_MANIFEST_MAX_BYTES
        and error.max_manifest_bytes == INSPECTOR_MANIFEST_MAX_BYTES
        and error.limit_value == cap
        and error.source_usage_complete is True
        and type(error.observed_manifest_selection_bytes) is int
        and error.observed_manifest_selection_bytes >= 0
        and type(error.observed_manifest_verification_bytes) is int
        and error.observed_manifest_verification_bytes >= 0
        and type(observed_payload_bytes) is int
        and 0 <= observed_payload_bytes <= cap
        and type(observed_payload_size) is int
        and observed_payload_size > cap
        and observed_payload_bytes < observed_payload_size
        and error.observed_source_bytes is not None
        and error.payload_integrity_verified is False
        and error.cleanup_failure_stage is None
        and error.cleanup_exception_type is None
        and error.cleanup_exception_code is None
    )


def _coverage_number(value: object) -> float | None:
    """Return a finite numeric value without coercing strings or booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except OverflowError:
        return None
    return numeric if math.isfinite(numeric) else None


def _coverage_count(value: object) -> int | None:
    """Return a non-negative integer count without accepting bool-as-int."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _predictive_coverage_preview(
    payload: object,
    manifest: ArtifactManifest,
    *,
    canon_read_status: CanonReadStatus,
) -> PredictiveCoverageDiagnosticPreview | None:
    """Recompute one persisted predictive interval report without grading it."""
    schema = manifest.artifact_schema
    if (
        manifest.kind != "ir.backtest_report"
        or manifest.media_type != "application/json"
        or schema is None
        or schema.name != "ir.backtest_report"
        or schema.version != "1.0"
    ):
        return None

    shared = {
        "source_artifact_id": str(manifest.artifact_id),
        "source_manifest_profile_sha256": artifact_manifest_profile_sha256(manifest),
        "source_schema_version": "1.0",
        "metric": "predictive_interval_coverage",
        "assessment": "limited",
        "source_materialization": "reader_materialized",
        "canon_read_status": canon_read_status,
        "producer_attestation_status": "not_established",
        "s10_metric_mapping_status": "not_established",
        "s10_threshold_status": "not_established",
        "issuer_status": "not_established",
        "effective_time_status": "not_established",
        "counterfactual_credibility_status": "not_established",
        "causal_effect_status": "not_established",
        "may_not_use_for": [
            "promotion",
            "publication",
            "policy_selection",
            "causal_effect_claim",
        ],
    }

    def invalid(reason: str) -> PredictiveCoverageDiagnosticPreview:
        return PredictiveCoverageDiagnosticPreview(
            **shared,
            measurement_status="invalid_source",
            reason_code=reason,
            scenarios=[],
        )

    if not isinstance(payload, Mapping):
        return invalid("malformed_report_shape")
    metadata = payload.get("metadata")
    degraded_reasons = payload.get("degraded_reasons")
    if (
        payload.get("schema_version") != "1.0"
        or not isinstance(metadata, Mapping)
        or metadata.get("estimand") != "predictive_interval_coverage"
        or metadata.get("authority_scope") != "predictive_only"
        or metadata.get("bridge_status") != "bridge_pending"
        or payload.get("trust_eligible") is not False
        or payload.get("trust_score") is not None
        or payload.get("degraded") is not True
        or not isinstance(degraded_reasons, list)
        or "trust_screening:predictive_only_bridge_pending" not in degraded_reasons
    ):
        return invalid("predictive_scope_not_established")

    scenarios = payload.get("scenarios")
    declared_scenario_count = _coverage_count(payload.get("n_scenarios"))
    if (
        not isinstance(scenarios, list)
        or declared_scenario_count is None
        or declared_scenario_count != len(scenarios)
        or len(scenarios) != 1
    ):
        return invalid("unsupported_report_scope")

    # This bounded diagnostic does not verify native trajectories or replica
    # cohorts. Keep the report inspectable, but do not calculate coverage from
    # their unverified comparisons or trust optional scenario markers alone.
    native_fields = {
        "native_forecast_ref",
        "native_replica_projection",
        "native_request_ref",
        "native_forecast_purpose",
        "native_workflow_status",
        "native_workflow_failures",
        "native_foundry_step_count",
        "native_randomness_scope",
        "native_limitations",
        "native_requested_replicas",
        "native_started_replicas",
        "native_requested_count_status",
        "native_started_count_status",
    }
    native_modes = ("scientist_candidate", "scientist_unavailable")
    if (
        any(
            edge.role.startswith(("native_forecast:", "replica_cohort:"))
            for edge in manifest.inputs
        )
        or payload.get("prediction_mode_effective") in native_modes
        or any(
            isinstance(reason, str) and (reason.startswith("native_") or ": native_" in reason)
            for reason in degraded_reasons
        )
        or any(
            isinstance(scenario, Mapping)
            and isinstance(scenario.get("metadata"), Mapping)
            and (
                bool(native_fields.intersection(scenario["metadata"]))
                or scenario["metadata"].get("prediction_source_effective") in native_modes
            )
            for scenario in scenarios
        )
    ):
        return PredictiveCoverageDiagnosticPreview(
            **shared,
            measurement_status="not_measured",
            reason_code="unsupported_report_scope",
            scenarios=[],
        )

    summaries: list[PredictiveCoverageScenarioPreview] = []
    for scenario in scenarios:
        if not isinstance(scenario, Mapping):
            return invalid("malformed_report_shape")
        scenario_id = scenario.get("scenario_id")
        requested = _coverage_count(scenario.get("requested_count"))
        compared = _coverage_count(scenario.get("compared_count"))
        missing = _coverage_count(scenario.get("missing_count"))
        invalid_count = _coverage_count(scenario.get("invalid_count"))
        interval_requested = _coverage_count(scenario.get("interval_requested_count"))
        interval_available = _coverage_count(scenario.get("interval_available_count"))
        interval_evaluated = _coverage_count(scenario.get("interval_evaluated_count"))
        interval_hits = _coverage_count(scenario.get("interval_hit_count"))
        comparisons = scenario.get("outcome_comparisons")
        if (
            not isinstance(scenario_id, str)
            or not scenario_id
            or requested is None
            or compared is None
            or missing is None
            or invalid_count is None
            or interval_requested is None
            or interval_available is None
            or interval_evaluated is None
            or interval_hits is None
            or not isinstance(comparisons, list)
            or requested != compared + missing + invalid_count
            or compared != len(comparisons)
            or missing != 0
            or invalid_count != 0
            or interval_requested != requested
            or interval_available > interval_requested
            or interval_evaluated > interval_available
            or interval_hits > interval_evaluated
        ):
            return invalid("malformed_interval_counts")

        metric_names: set[str] = set()
        recomputed_available = 0
        recomputed_evaluated = 0
        recomputed_hits = 0
        for comparison in comparisons:
            if not isinstance(comparison, Mapping):
                return invalid("malformed_report_shape")
            metric_name = comparison.get("metric_name")
            y_true = _coverage_number(comparison.get("y_true"))
            lower_raw = comparison.get("ci_lower")
            upper_raw = comparison.get("ci_upper")
            if not isinstance(metric_name, str) or not metric_name or y_true is None:
                return invalid("malformed_report_shape")
            metric_names.add(metric_name)
            if lower_raw is None and upper_raw is None:
                if comparison.get("within_ci") is not None:
                    return invalid("malformed_interval_counts")
                continue
            lower = _coverage_number(lower_raw)
            upper = _coverage_number(upper_raw)
            if lower is None or upper is None or lower > upper:
                return invalid("malformed_interval_counts")
            hit = lower <= y_true <= upper
            if comparison.get("within_ci") is not hit:
                return invalid("malformed_interval_counts")
            recomputed_available += 1
            recomputed_evaluated += 1
            recomputed_hits += int(hit)

        if (
            len(metric_names) != 1
            or recomputed_available != interval_available
            or recomputed_evaluated != interval_evaluated
            or recomputed_hits != interval_hits
        ):
            return invalid("malformed_interval_counts")

        hit_rate = recomputed_hits / recomputed_evaluated if recomputed_evaluated else None
        stored_hit_rate = scenario.get("interval_hit_rate")
        stored_coverage = scenario.get("coverage_probability")
        if hit_rate is None:
            if stored_hit_rate is not None or stored_coverage is not None:
                return invalid("stored_hit_rate_mismatch")
        else:
            stored_hit = _coverage_number(stored_hit_rate)
            stored_coverage_value = _coverage_number(stored_coverage)
            if (
                stored_hit is None
                or stored_coverage_value is None
                or not math.isclose(stored_hit, hit_rate, rel_tol=0.0, abs_tol=1e-12)
                or not math.isclose(stored_coverage_value, hit_rate, rel_tol=0.0, abs_tol=1e-12)
            ):
                return invalid("stored_hit_rate_mismatch")

        nominal_raw = scenario.get("nominal_confidence_level")
        nominal = None if nominal_raw is None else _coverage_number(nominal_raw)
        interval_type = scenario.get("interval_type")
        if (nominal_raw is not None and (nominal is None or not 0.0 < nominal < 1.0)) or (
            interval_type is not None and not isinstance(interval_type, str)
        ):
            return invalid("malformed_report_shape")
        summaries.append(
            PredictiveCoverageScenarioPreview(
                scenario_id=scenario_id,
                metric_name=next(iter(metric_names)),
                interval_requested_count=interval_requested,
                interval_available_count=interval_available,
                interval_evaluated_count=interval_evaluated,
                interval_hit_count=interval_hits,
                nominal_confidence_level=nominal,
                interval_type=interval_type,
                observed_hit_rate=hit_rate,
            )
        )

    # Even a structurally consistent legacy report can replace its comparison
    # rows while retaining selected source edges. This bounded preview does not
    # reconcile those rows to the selected forecast and held-out source values.
    # Keep shape/corruption diagnostics above, but do not publish row-only
    # arithmetic as measured observations.
    return PredictiveCoverageDiagnosticPreview(
        **shared,
        measurement_status="not_measured",
        reason_code="unsupported_report_scope",
        scenarios=[],
    )


class ArtifactSurfaceAdmissionError(RuntimeError):
    """Raised when the composed authority gate blocks an inspector read."""

    def __init__(self, decision: AuthoritySurfaceDecision) -> None:
        self.decision = decision
        super().__init__(
            f"artifact surface admission blocked for {decision.surface}: {decision.reason}"
        )


def _as_float(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return float(stripped)
        except ValueError:
            return None
    return None


def _normalize_text_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    items: list[str] = []
    for item in value:
        if isinstance(item, str):
            stripped = item.strip()
            if stripped:
                items.append(stripped)
    return items


def _normalize_effect_method(value: object) -> str | None:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered:
            return None
        if "bootstrap" in lowered:
            return "bootstrap"
        if lowered in {"paired_t", "delong_auc", "mcnemar_exact", "mcnemar_chi2"}:
            return "analytic"
        return lowered
    return None


def _normalize_effect_size(
    *,
    effect_value: object,
    ci_low: object = None,
    ci_high: object = None,
    method: object = None,
) -> DecisionPacketEffectSize | None:
    point = _as_float(effect_value)
    low = _as_float(ci_low)
    high = _as_float(ci_high)
    ci_95 = (low, high) if low is not None and high is not None else None
    normalized_method = _normalize_effect_method(method)
    if point is None and ci_95 is None and normalized_method is None:
        return None
    return DecisionPacketEffectSize(
        point=point,
        ci_95=ci_95,
        method=normalized_method,
    )


def _comparison_lookup(
    rows: object,
) -> dict[str, dict[str, object]]:
    lookup: dict[str, dict[str, object]] = {}
    if not isinstance(rows, list):
        return lookup
    for row in rows:
        if not isinstance(row, dict):
            continue
        metric_id = row.get("metric_id")
        if isinstance(metric_id, str) and metric_id not in lookup:
            lookup[metric_id] = row
    return lookup


def _normalize_outline(value: object) -> list[DecisionPacketOutlineEntry]:
    if not isinstance(value, list):
        return []
    items: list[DecisionPacketOutlineEntry] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        section_id = entry.get("section_id")
        title = entry.get("title")
        section_type = entry.get("section_type")
        if not isinstance(section_id, str) or not isinstance(title, str):
            continue
        items.append(
            DecisionPacketOutlineEntry(
                section_id=section_id,
                title=title,
                section_type=section_type if isinstance(section_type, str) else None,
            )
        )
    return items


def _normalize_metric_significance(
    value: object,
    *,
    comparison_rows: object,
) -> dict[str, DecisionPacketMetricSignificance]:
    if not isinstance(value, dict):
        return {}
    comparisons = _comparison_lookup(comparison_rows)
    normalized: dict[str, DecisionPacketMetricSignificance] = {}
    for metric_id, entry in value.items():
        if not isinstance(metric_id, str) or not isinstance(entry, dict):
            continue
        comparison = comparisons.get(metric_id, {})
        effect_size = _normalize_effect_size(
            effect_value=entry.get("effect_size"),
            ci_low=comparison.get("ci_low"),
            ci_high=comparison.get("ci_high"),
            method=comparison.get("resampling_method") or entry.get("test_id"),
        )
        normalized[metric_id] = DecisionPacketMetricSignificance(
            baseline_model_id=entry.get("baseline_model_id")
            if isinstance(entry.get("baseline_model_id"), str)
            else None,
            candidate_model_id=entry.get("candidate_model_id")
            if isinstance(entry.get("candidate_model_id"), str)
            else None,
            metric_direction=entry.get("metric_direction")
            if isinstance(entry.get("metric_direction"), str)
            else None,
            baseline_value=_as_float(entry.get("baseline_value")),
            candidate_value=_as_float(entry.get("candidate_value")),
            delta_value=_as_float(entry.get("delta_value")),
            test_id=entry.get("test_id") if isinstance(entry.get("test_id"), str) else None,
            test_label=entry.get("test_label")
            if isinstance(entry.get("test_label"), str)
            else None,
            p_value=_as_float(entry.get("p_value")),
            p_adj=_as_float(entry.get("p_adj")),
            alpha=_as_float(entry.get("alpha")),
            significant=entry.get("significant")
            if isinstance(entry.get("significant"), bool)
            else None,
            effect_size=effect_size,
            assumption_warnings=_normalize_text_list(entry.get("assumption_warnings")),
            calibration_warnings=_normalize_text_list(entry.get("calibration_warnings")),
        )
    return normalized


def _normalize_metric_comparison_rows(
    value: object,
) -> list[DecisionPacketMetricComparisonRow]:
    if not isinstance(value, list):
        return []
    rows: list[DecisionPacketMetricComparisonRow] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        metric_id = entry.get("metric_id")
        if not isinstance(metric_id, str):
            continue
        rows.append(
            DecisionPacketMetricComparisonRow(
                metric_id=metric_id,
                metric_direction=entry.get("metric_direction")
                if isinstance(entry.get("metric_direction"), str)
                else None,
                baseline_model_id=entry.get("baseline_model_id")
                if isinstance(entry.get("baseline_model_id"), str)
                else None,
                candidate_model_id=entry.get("candidate_model_id")
                if isinstance(entry.get("candidate_model_id"), str)
                else None,
                baseline_value=_as_float(entry.get("baseline_value")),
                candidate_value=_as_float(entry.get("candidate_value")),
                delta_value=_as_float(entry.get("delta_value")),
                family_id=entry.get("family_id")
                if isinstance(entry.get("family_id"), str)
                else None,
                family_scope=entry.get("family_scope")
                if isinstance(entry.get("family_scope"), str)
                else None,
                sample_size_effective=(
                    int(entry["sample_size_effective"])
                    if isinstance(entry.get("sample_size_effective"), int)
                    else None
                ),
                resampling_method=entry.get("resampling_method")
                if isinstance(entry.get("resampling_method"), str)
                else None,
                test_id=entry.get("test_id") if isinstance(entry.get("test_id"), str) else None,
                test_label=entry.get("test_label")
                if isinstance(entry.get("test_label"), str)
                else None,
                statistic=_as_float(entry.get("statistic")),
                effect_size=_normalize_effect_size(
                    effect_value=entry.get("effect_size"),
                    ci_low=entry.get("ci_low"),
                    ci_high=entry.get("ci_high"),
                    method=entry.get("resampling_method") or entry.get("test_id"),
                ),
                p_value=_as_float(entry.get("p_value")),
                p_adj=_as_float(entry.get("p_adj")),
                alpha=_as_float(entry.get("alpha")),
                significant=entry.get("significant")
                if isinstance(entry.get("significant"), bool)
                else None,
                assumption_warnings=_normalize_text_list(entry.get("assumption_warnings")),
                calibration_warnings=_normalize_text_list(entry.get("calibration_warnings")),
            )
        )
    return rows


def _normalize_authored_blocks(value: object) -> list[DecisionPacketAuthoredBlock]:
    if not isinstance(value, list):
        return []
    blocks: list[DecisionPacketAuthoredBlock] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        content = entry.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        sources_value = entry.get("sources")
        sources: list[dict[str, str]] = []
        if isinstance(sources_value, list):
            for source in sources_value:
                if not isinstance(source, dict):
                    continue
                ref = source.get("ref")
                if not isinstance(ref, str) or not ref.strip():
                    continue
                kind = source.get("kind")
                sources.append(
                    {
                        "ref": ref,
                        "kind": kind if isinstance(kind, str) and kind.strip() else "source",
                    }
                )
        language = citation_source_language(entry)
        if language is not None and len(sources) == 1:
            sources[0]["language"] = language
        blocks.append(
            DecisionPacketAuthoredBlock(
                id=entry.get("id") if isinstance(entry.get("id"), str) else None,
                content=content,
                author=entry.get("author")
                if isinstance(entry.get("author"), str)
                and entry.get("author") in {"citation", "human", "drafter", "formalizer", "critic"}
                else None,
                author_agent_version=entry.get("author_agent_version")
                if isinstance(entry.get("author_agent_version"), str)
                else None,
                sources=sources,
                timestamp=entry.get("timestamp")
                if isinstance(entry.get("timestamp"), str)
                else None,
                confidence=_as_float(entry.get("confidence")),
                reviewed_by_human=entry.get("reviewed_by_human")
                if isinstance(entry.get("reviewed_by_human"), bool)
                else None,
            )
        )
    return blocks


def _is_modern_hte_summary(payload: Mapping[str, object]) -> bool:
    return any(
        key in payload
        for key in (
            "schema_version",
            "kind",
            "method_fqn",
            "method_abi_digest",
            "owned_attempt_anchor_ref",
            "hte_outcome_ref",
            "resource_evidence",
        )
    )


@dataclass(frozen=True, slots=True)
class _SelectedCausalReportBytes:
    """Supply just one bounded capture to the IR report reader."""

    header: CoreJsonManifestBoundedRead
    payload: bytes

    def _require_selection(self, selector: ArtifactSelector) -> None:
        if selector != self.header.effective_ref.model_dump(mode="json"):
            raise ValueError("decision_packet_causal_report_selection_mismatch")

    def get_manifest_bytes(self, selector: ArtifactSelector) -> bytes:
        self._require_selection(selector)
        return self.header.raw_manifest_bytes

    def get_manifest(self, selector: ArtifactSelector) -> ArtifactManifest:
        self._require_selection(selector)
        return self.header.manifest

    def get_bytes(self, selector: ArtifactSelector) -> bytes:
        self._require_selection(selector)
        return self.payload


def _selected_causal_input_manifest(
    store: ArtifactStore,
    manifest: ArtifactManifest,
    role: str,
    can_read_source: Callable[[InputRef], bool],
) -> CoreJsonManifestBoundedRead:
    edges = [edge for edge in manifest.inputs if edge.role == role]
    if len(edges) != 1 or edges[0].manifest_profile_sha256 is None or not can_read_source(edges[0]):
        raise ValueError("selected_causal_input_unavailable")
    return read_core_input_manifest_profile_bounded(
        store, edges[0], max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES
    )


def _read_selected_causal_input(
    store: ArtifactStore,
    manifest: ArtifactManifest,
    role: str,
    can_read_source: Callable[[InputRef], bool],
) -> tuple[CoreJsonManifestBoundedRead, dict[str, Any]]:
    selected = _selected_causal_input_manifest(store, manifest, role, can_read_source)
    read = _read_inspector_semantic_json(
        store,
        selected.effective_ref,
        max_payload_bytes=_MAX_CAUSAL_REPORT_PREVIEW_BYTES,
        manifest_read=selected,
    )
    value = require_declared_profile(read)
    if not isinstance(value, dict):
        raise ValueError("selected_causal_input_not_an_object")
    return selected, value


def _selected_causal_outcome_representation(
    store: ArtifactStore,
    source: CoreJsonManifestBoundedRead,
    source_payload: dict[str, Any],
    report: CausalEffectReport,
    can_read_source: Callable[[InputRef], bool],
) -> dict[str, Any] | None:
    """Read the declared outcome measurement attached to the actual method input."""
    from polisyos.ir.observation import (
        OBSERVATION_METHOD_INPUT_KIND,
        ObservationMethodInputEnvelope,
    )

    if source.manifest.kind != OBSERVATION_METHOD_INPUT_KIND:
        return None

    from polisyos.core.artifacts import validate_core_model_bounded_read
    from polisyos.core.contracts import (
        VariableRepresentation,
        VariableSemanticDefinition,
        variable_representation_manifest_inputs,
    )
    from polisyos.foundry.data_plane import materialize_method_contract
    from polisyos.foundry.methods.causal import PanelObservationalData

    envelope = ObservationMethodInputEnvelope.model_validate(source_payload)
    if envelope.contract_target.contract_id != PanelObservationalData.contract_id:
        return None
    data = materialize_method_contract(
        contract_target=envelope.contract_target,
        contract_payload=envelope.contract_payload,
    )
    if not isinstance(data, PanelObservationalData):
        return None

    def read_selected(manifest: ArtifactManifest, role: str) -> CoreJsonArtifactBoundedRead:
        selected = _selected_causal_input_manifest(store, manifest, role, can_read_source)
        return read_core_json_artifact_bounded(
            store,
            selected.effective_ref,
            limits=CoreJsonReadLimits(
                max_bytes=_MAX_CAUSAL_REPORT_PREVIEW_BYTES,
                max_depth=INSPECTOR_JSON_MAX_DEPTH,
                max_elements=INSPECTOR_JSON_MAX_ELEMENTS,
                max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES,
            ),
            manifest_read=selected,
        )

    selected_representation = read_selected(source.manifest, "outcome_representation")
    representation = validate_core_model_bounded_read(
        VariableRepresentation, selected_representation
    )
    selected_manifest = selected_representation.manifest
    if (
        tuple(selected_manifest.inputs) != variable_representation_manifest_inputs(representation)
        or representation.quantity_kind != "outcome"
        or representation.unit_id is None
        or representation.scale_to_unit is None
    ):
        return None

    selected_definition = read_selected(selected_manifest, "semantic_definition")
    validate_core_model_bounded_read(VariableSemanticDefinition, selected_definition)

    native_null = report.method_params.get("null_effect")
    native_rejection = report.method_params.get("null_rejected")
    has_null = (
        report.method_params.get("null_statistic") == "centered_studentized_scalar"
        and isinstance(native_null, float)
        and math.isfinite(native_null)
    )
    return {
        "representation_ref": selected_representation.effective_ref.model_dump(mode="json"),
        "semantic_definition_ref": selected_definition.effective_ref.model_dump(mode="json"),
        "unit_id": representation.unit_id,
        "scale_to_unit": str(representation.scale_to_unit),
        "population_ref": representation.population_ref,
        "time_support": representation.time_support,
        "temporal_granularity": representation.temporal_granularity,
        "null_effect": native_null if has_null else None,
        "null_rejected": native_rejection if has_null and type(native_rejection) is bool else None,
    }


def _selected_did_report_basis(
    store: ArtifactStore,
    selected_report: CoreJsonManifestBoundedRead,
    report: CausalEffectReport,
    can_read_source: Callable[[InputRef], bool],
) -> dict[str, Any]:
    """Verify the persisted candidates' identity without rerunning the method."""
    from polisyos.ir.analytics import CausalEffectReport

    method_result, method_payload = _read_selected_causal_input(
        store, selected_report.manifest, "causal_method_result", can_read_source
    )
    schema = method_result.manifest.artifact_schema
    if (
        method_result.manifest.kind != "scientist.method_result.causal.inference.did"
        or schema is None
        or (schema.name, schema.version) != ("polisyos.scientist.MethodResult", "0.1.0")
    ):
        raise ValueError("selected_causal_method_result_unsupported")
    saved = CausalEffectReport.model_validate(method_payload.get("report"))
    # Scientist may attach advisory metadata to the final report. Its reported
    # estimand, uncertainty and diagnostic claims must still be the method's.
    if saved.model_dump(mode="json", exclude={"metadata", "sutva_violation_risk"}) != (
        report.model_dump(mode="json", exclude={"metadata", "sutva_violation_risk"})
    ):
        raise ValueError("selected_causal_method_result_mismatch")
    source, source_payload = _read_selected_causal_input(
        store, method_result.manifest, "input:causal_observational_data", can_read_source
    )
    try:
        measurement = _selected_causal_outcome_representation(
            store, source, source_payload, report, can_read_source
        )
    except (OSError, KeyError, TypeError, ValueError):
        measurement = None
    return {
        "report_manifest_profile_sha256": selected_report.effective_ref.manifest_profile_sha256,
        "method_result_ref": method_result.effective_ref.model_dump(mode="json"),
        "observational_source_ref": source.effective_ref.model_dump(mode="json"),
        "measurement_status": "source_declared" if measurement is not None else "not_established",
        "outcome_representation": measurement,
        "confidence_level": report.confidence_level,
        "n_treated": report.n_treated,
        "n_control": report.n_control,
        "pre_periods": report.pre_periods,
        "post_periods": report.post_periods,
    }


def _decision_packet_causal_projection(
    store: ArtifactStore,
    manifest: ArtifactManifest,
    payload: object,
    *,
    can_read_source: Callable[[InputRef], bool] | None,
    require_selected_method_result: bool = False,
) -> tuple[DecisionPacketCausalProjectionStatus, dict[str, Any] | None]:
    """Reconcile report fields selected by the packet.

    Ancillary causal refs, refutations, and transport remain in the raw preview.
    """
    if not isinstance(payload, dict) or payload.get("causal") is None:
        return "absent", None
    causal = payload["causal"]
    if not isinstance(causal, dict):
        return "not_established", None
    if causal.get("report_ref") is None and not _CAUSAL_REPORT_PREVIEW_FIELDS.intersection(causal):
        return "absent", None

    edges = [edge for edge in manifest.inputs if edge.role == "artifact.causal_report_ref"]
    if len(edges) != 1 or causal.get("report_ref") != str(edges[0].artifact_id):
        return "not_established", None
    edge = edges[0]
    artifacts = payload.get("artifacts")
    if isinstance(artifacts, dict) and (
        "causal_report_ref" in artifacts and artifacts["causal_report_ref"] != str(edge.artifact_id)
    ):
        return "not_established", None
    if can_read_source is None or not can_read_source(edge):
        return "not_established", None

    from polisyos.ir import CausalEffectReportRef, load_causal_effect_report

    try:
        if edge.manifest_profile_sha256 is not None:
            source = read_core_input_manifest_profile_bounded(
                store, edge, max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES
            )
        else:
            default = read_core_manifest_profile_bounded(
                store, edge.artifact_id, max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES
            )
            selected_edge = edge.model_copy(
                update={"manifest_profile_sha256": default.effective_ref.manifest_profile_sha256}
            )
            if not can_read_source(selected_edge):
                return "not_established", None
            source = read_core_manifest_profile_bounded(
                store, default.effective_ref, max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES
            )
            if source.manifest != default.manifest:
                return "not_established", None
        selected = source.effective_ref
        report_ref = CausalEffectReportRef.model_validate(selected.model_dump(mode="json"))
        bounded = _read_inspector_semantic_json(
            store,
            selected,
            max_payload_bytes=_MAX_CAUSAL_REPORT_PREVIEW_BYTES,
            manifest_read=source,
        )
        # The public loader's store type also covers writes. Its read path uses
        # only the three reader methods and never reopens the live CAS here.
        report = load_causal_effect_report(
            cast("IRArtifactStore", _SelectedCausalReportBytes(source, bounded.raw_payload_bytes)),
            report_ref,
        )
    except (OSError, KeyError, TypeError, ValueError):
        return "not_established", None

    # Diagnostic details and successful estimation carry no identification grant.
    authority_markers = (
        causal.get("identification_authority"),
        *(item.details.get("identification_authority") for item in report.diagnostics),
    )
    if (report.status.value == "input_invalid" and report.point_estimate is not None) or any(
        marker is not None and marker is not False for marker in authority_markers
    ):
        return "not_established", None

    saved = report.model_dump(mode="json", include=_CAUSAL_REPORT_PREVIEW_FIELDS)
    interval = report.reported_confidence_interval
    reported = {**saved, "confidence_interval": list(interval) if interval is not None else None}
    offered = {key: causal.get(key) for key in saved}
    # Older packets copied the source bounds verbatim. Reconcile that form
    # against the selected report, then serve only the qualified projection.
    offered_json = json.dumps(offered, sort_keys=True)
    if offered_json != json.dumps(reported, sort_keys=True) and offered_json != json.dumps(
        saved, sort_keys=True
    ):
        return "not_established", None
    status: DecisionPacketCausalProjectionStatus = (
        "reconciled" if edge.manifest_profile_sha256 is not None else "legacy_default"
    )
    projection = {"report_ref": str(edge.artifact_id), **reported}
    if require_selected_method_result:
        if status != "reconciled":
            return "not_established", None
        try:
            projection.update(_selected_did_report_basis(store, source, report, can_read_source))
        except (OSError, KeyError, TypeError, ValueError):
            return "not_established", None
    return status, projection


def _build_decision_packet_preview(
    payload: object,
    *,
    causal_projection_status: DecisionPacketCausalProjectionStatus = "absent",
    causal_projection: dict[str, Any] | None = None,
) -> DecisionPacketPreview | None:
    if not isinstance(payload, dict):
        return None
    normalized = dict(payload)
    strategic = payload.get("strategic")
    if isinstance(strategic, dict):
        normalized["strategic"] = scope_strategic_diagnostics(strategic)
    normalized["causal_projection_status"] = causal_projection_status
    normalized["causal"] = causal_projection
    hte_projection_status: Literal["absent", "typed", "legacy_limited", "invalid"] = "absent"
    typed_hte: DirectMethodExecutionHTESummary | None = None
    limited_hte = None
    if "hte" in payload:
        hte_payload = payload["hte"]
        if hte_payload is None:
            hte_projection_status = "absent"
        elif not isinstance(hte_payload, dict):
            hte_projection_status = "invalid"
        elif _is_modern_hte_summary(hte_payload):
            try:
                hte_json = json.dumps(
                    hte_payload,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
                typed_hte = DirectMethodExecutionHTESummary.model_validate_json(
                    hte_json,
                    strict=True,
                )
            except (TypeError, ValueError, ValidationError):
                hte_projection_status = "invalid"
            else:
                hte_projection_status = "typed"
        else:
            try:
                limited_hte = build_decision_packet_legacy_hte_preview(hte_payload)
            except (TypeError, ValueError, ValidationError):
                hte_projection_status = "invalid"
            else:
                hte_projection_status = "legacy_limited"
    normalized["hte"] = typed_hte
    normalized["hte_projection_status"] = hte_projection_status
    normalized["hte_legacy_limited"] = limited_hte
    normalized["document_outline"] = _normalize_outline(payload.get("document_outline"))
    normalized["metric_validation_comparison_rows"] = _normalize_metric_comparison_rows(
        payload.get("metric_validation_comparison_rows")
    )
    normalized["metric_significance_by_metric"] = _normalize_metric_significance(
        payload.get("metric_significance_by_metric"),
        comparison_rows=payload.get("metric_validation_comparison_rows"),
    )
    normalized["blocks"] = _normalize_authored_blocks(payload.get("blocks"))
    normalized["narrative_blocks"] = _normalize_authored_blocks(payload.get("narrative_blocks"))
    normalized["evidence_summary_blocks"] = _normalize_authored_blocks(
        payload.get("evidence_summary_blocks")
    )
    return DecisionPacketPreview.model_validate(normalized)


class ArtifactInspectorService:
    """Serve manifest/content/schema/lineage projections for one CAS artifact.

    The service never mutates CAS state. Missing artifacts and invalid artifact
    references surface as the underlying `ArtifactStore` exceptions so HTTP
    route handlers can translate them into RFC 7807 responses.
    """

    def __init__(
        self,
        *,
        store: ArtifactStore,
        lineage_service: LineageService,
        default_max_preview_bytes: int = 64 * 1024,
        redaction_hooks: dict[str, RedactionHook] | None = None,
    ) -> None:
        self._store = store
        self._lineage_service = lineage_service
        self._default_max_preview_bytes = resolve_preview_limit(
            max(default_max_preview_bytes, 1024)
        )
        self._redaction_hooks = dict(redaction_hooks or {})

    def get_manifest_view(
        self,
        artifact_id: ArtifactID,
        *,
        manifest: ArtifactManifest | None = None,
    ) -> ArtifactManifestView:
        """Return the manifest metadata used by `/artifacts/{id}/manifest`.

        Args:
            artifact_id: Canonical CAS artifact identifier.

        Returns:
            A normalized manifest projection with schema, producer, input, and
            integrity metadata.

        Raises:
            FileNotFoundError: If the artifact or its manifest sidecar is
                missing from CAS.
        """
        explicit_selection = manifest is not None
        manifest = manifest or self._store.get_manifest(artifact_id)
        payload = manifest.model_dump(mode="json")
        history = None
        if migration_surface(manifest):
            if not explicit_selection or manifest.artifact_id != artifact_id:
                raise MigrationInspectionRefusedError("selected_migration_profile_required")
            history = inspect_selected_migration(self._store, manifest)
        else:
            self._assert_surface_admission_allowed(
                payload,
                artifact_id=artifact_id,
                manifest=manifest,
                surface="artifact",
                scope="CAS manifests",
            )
        schema = manifest.artifact_schema
        producer = manifest.producer
        view = ArtifactManifestView(
            migration_history=history,
            artifact_id=str(manifest.artifact_id),
            manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
            kind=manifest.kind,
            media_type=manifest.media_type,
            byte_size=int(manifest.byte_size),
            created_at=manifest.created_at,
            schema_name=schema.name if schema is not None else None,
            schema_version=schema.version if schema is not None else None,
            producer_component=str(producer.component) if producer is not None else None,
            producer_version=producer.version if producer is not None else None,
            inputs=list(manifest.inputs),
            integrity_sha256=manifest.integrity.sha256,
        )
        if migration_surface(manifest):
            self._assert_candidate_descriptive_surface_allowed(
                view.model_dump(mode="json"),
                artifact_id=artifact_id,
                manifest=manifest,
                representation="migration-metadata",
            )
        return view

    def get_predictive_coverage_diagnostic(
        self,
        artifact_id: ArtifactID,
        *,
        manifest: ArtifactManifest | None = None,
    ) -> PredictiveCoverageDiagnosticPreview | None:
        """Recompute a limited diagnostic from one exact persisted report view.

        Unsupported kind/schema and oversized reports return ``None`` so the
        HTTP layer can refuse rather than substituting a different report. A
        malformed but supported report returns the existing typed
        ``invalid_source`` diagnostic.
        """
        if manifest is None:
            selected_manifest, declaration = read_core_manifest_profile(self._store, artifact_id)
        else:
            selected_ref = _artifact_ref_for_manifest(manifest)
            selected_manifest, declaration = read_core_manifest_profile(
                self._store,
                selected_ref,
                manifest_profile_sha256=selected_ref.manifest_profile_sha256,
            )
            if selected_manifest != manifest:
                raise CanonicalProfileRefusalError("canon_profile_selected_manifest_changed")
        if declaration.status != "declared":
            raise CanonicalProfileRefusalError("canon_profile_not_verified")
        if selected_manifest.artifact_id != artifact_id:
            raise CanonicalProfileRefusalError("canon_profile_selection_unverified")
        schema = selected_manifest.artifact_schema
        if (
            selected_manifest.kind != "ir.backtest_report"
            or selected_manifest.media_type != "application/json"
            or schema is None
            or schema.name != "ir.backtest_report"
            or schema.version != "1.0"
            or selected_manifest.byte_size > _MAX_PREDICTIVE_COVERAGE_SOURCE_BYTES
        ):
            return None

        selected_ref = _artifact_ref_for_manifest(selected_manifest)
        canon_read_status: CanonReadStatus = "not_evaluated"
        try:
            profiled = _read_inspector_semantic_json(
                self._store,
                selected_ref,
                max_payload_bytes=_MAX_PREDICTIVE_COVERAGE_SOURCE_BYTES,
            )
            payload = profiled.value
            canon_read_status = profiled.status
        except CoreJsonReadBoundsRefusalError as exc:
            if _is_predictive_coverage_source_byte_cap_refusal(exc):
                return None
            raise
        except CanonicalProfileRefusalError:
            raise
        except (
            OverflowError,
            RecursionError,
            TypeError,
            UnicodeDecodeError,
            ValueError,
        ):
            payload = None
        return _predictive_coverage_preview(
            payload,
            selected_manifest,
            canon_read_status=canon_read_status,
        )

    def get_content_preview(
        self,
        artifact_id: ArtifactID,
        *,
        max_bytes: int | None = None,
        manifest: ArtifactManifest | None = None,
        manifest_read: CoreJsonManifestBoundedRead | None = None,
        allow_candidate_predictive_diagnostic_surface: bool = False,
        distributional_histogram_projection: DistributionalHistogramPreview | None = None,
        allow_candidate_distributional_histogram_surface: bool = False,
        technical_inspection_evidence_ref: ArtifactRef | None = None,
        can_read_causal_report: Callable[[InputRef], bool] | None = None,
        candidate_causal_preview: bool = False,
        can_read_benchmark_accounting_source: Callable[[ArtifactRef], bool] | None = None,
    ) -> ArtifactContentPreview:
        """Return a bounded, redacted content preview for an artifact payload.

        JSON content and schema-key inspection use the exact selected Core
        bounded-member reader with byte, depth, element, and manifest limits.
        Non-JSON content uses a complete bounded selected-member read for the
        authority and secret/PII gate while retaining only the requested preview.

        Args:
            artifact_id: Canonical CAS artifact identifier.
            max_bytes: Optional per-request preview byte limit, clamped to the
                deployment preview profile.
            allow_candidate_predictive_diagnostic_surface: Explicitly admit the
                reader-materialized predictive diagnostic sidecar. Defaults off.
            distributional_histogram_projection: Route-verified, source-bound
                projection for one selected distribution leaf. When supplied,
                the ordinary JSON preview is withheld.
            allow_candidate_distributional_histogram_surface: Admit the exact
                descriptive projection when its selected source is fully
                verified and the only missing signal is the ordinary authority
                surface signal. Defaults off.
            technical_inspection_evidence_ref: Exact selected evidence for the fixed
                technical-inspection purpose, reverified at this read.
            can_read_causal_report: Caller-supplied access check for each linked
                causal source, including the exact profile selected by its edge.
            candidate_causal_preview: Read only the reconciled causal result of a
                selected candidate packet. Raw content and other sections are withheld.
            can_read_benchmark_accounting_source: Tenant check for each exact source
                ref before any attempt-level benchmark accounting is returned.

        Returns:
            A content preview DTO with mode, truncation metadata, and sanitized
            payload content.

        Raises:
            FileNotFoundError: If the artifact bytes or manifest sidecar do not
                exist from CAS.
            CanonicalProfileRefusalError: If the selected Core profile is invalid,
                the JSON payload exceeds the bounded inspection policy, or a
                non-JSON payload exceeds the full-content admission limit.
        """
        if manifest is None:
            if manifest_read is None:
                manifest_read = read_core_manifest_profile_bounded(
                    self._store,
                    artifact_id,
                    max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES,
                    allow_profile_absent=True,
                )
            manifest = manifest_read.manifest
        selected_ref = _artifact_ref_for_manifest(manifest)
        preview_limit = _normalize_preview_limit(
            max_bytes,
            default_value=self._default_max_preview_bytes,
        )
        is_json = _is_json_media_type(manifest.media_type)
        requires_source_owner = (
            manifest.canon is not None
            and manifest.canon.version == "0.3.0"
            and (
                manifest.kind == MethodArtifactOutputPayload.ARTIFACT_KIND
                or (
                    manifest.artifact_schema is not None
                    and manifest.artifact_schema.name
                    == MethodArtifactOutputPayload.ARTIFACT_SCHEMA_NAME
                )
            )
        )
        # Unknown non-JSON cohorts retain raw inspection, explicitly without
        # canonical interpretation; known Method selectors require their owner.
        has_uninterpreted_profile = manifest.canon is not None and manifest.canon.version == "0.3.0"
        canon_read_status: CanonReadStatus = (
            "not_evaluated" if is_json or has_uninterpreted_profile else "not_applicable"
        )
        profiled_payload: Any = None
        if is_json or requires_source_owner:
            profiled = _read_inspector_semantic_json(
                self._store,
                selected_ref,
                max_payload_bytes=preview_limit,
                manifest_read=manifest_read,
            )
            data = profiled.raw_payload_bytes
            profiled_payload = profiled.value
            canon_read_status = profiled.status
            admission_payload = data
            byte_size = len(data)
        else:
            data, byte_size = _read_inspector_non_json_preview(
                self._store,
                selected_ref,
                manifest,
                manifest_read=manifest_read,
            )
            admission_payload = data
        truncated = byte_size > preview_limit
        preview_bytes = data[:preview_limit]

        mode: PreviewMode = "binary"
        preview: Any = None

        if is_json:
            mode = "json"
            preview = profiled_payload
        elif _is_text_media_type(manifest.media_type) or not truncated:
            text = _decode_text(preview_bytes)
            if text is not None:
                mode = "text"
                preview = text

        if mode != "json" and preview is None:
            mode = "binary"
            preview = preview_bytes.hex()

        if distributional_histogram_projection is not None:
            if (
                manifest.kind != "ir.discrete_distribution_summary"
                or mode != "json"
                or truncated
                or distributional_histogram_projection.authority_scope != "descriptive_only"
            ):
                raise ValueError("distributional histogram projection does not match selection")
            if (
                allow_candidate_distributional_histogram_surface
                and distributional_histogram_projection.measurement_status != "measured"
            ):
                raise ValueError("candidate histogram admission requires measured source proof")
            preview = None

        decision_packet_preview = None
        benchmark_evaluation_accounting = None
        if is_benchmark_evaluation_artifact_kind(manifest.kind):
            schema = manifest.artifact_schema
            if (
                mode != "json"
                or truncated
                or schema is None
                or schema.name != _BENCHMARK_EVALUATION_SCHEMA_NAME
                or schema.version is None
            ):
                raise BenchmarkEvaluationAccountingRefusedError(
                    "benchmark_evaluation_accounting_selection_invalid"
                )
            from polisyos.runtime.quality.design_axes.universality_assurance import (
                build_benchmark_evaluation_accounting_projection,
            )

            try:
                projection = build_benchmark_evaluation_accounting_projection(
                    store=self._store,
                    evaluation_ref=selected_ref,
                    can_read_source=can_read_benchmark_accounting_source,
                )
            except Exception as exc:
                raise BenchmarkEvaluationAccountingRefusedError(
                    "benchmark_evaluation_accounting_readback_unverified"
                ) from exc
            details_visible = projection.details_visibility == "complete"
            benchmark_evaluation_accounting = BenchmarkEvaluationAccountingPreview(
                evaluation_ref=selected_ref,
                details_visibility=projection.details_visibility,
                suite_ref=projection.suite_ref if details_visible else None,
                split_manifest_ref=projection.split_manifest_ref if details_visible else None,
                rule_ref=projection.rule_ref if details_visible else None,
                linked_evidence_refs=tuple(projection.linked_evidence_refs)
                if details_visible
                else (),
                suite_id=projection.suite_id if details_visible else None,
                suite_version=projection.suite_version if details_visible else None,
                run_mode=projection.run_mode if details_visible else None,
                repeat_index=projection.repeat_index if details_visible else None,
                code_revision=projection.code_revision if details_visible else None,
                model_revision=projection.model_revision if details_visible else None,
                evaluation_status=projection.evaluation_status,
                sample_count=projection.sample_count,
                expected_attempt_count=projection.expected_attempt_count,
                attempts=(
                    tuple(
                        BenchmarkEvaluationAccountingAttemptPreview(
                            attempt_index=row.attempt_index,
                            outcome=row.outcome,
                            model_invocations=row.model_invocations,
                            tool_invocations=row.tool_invocations,
                            cas_reads=row.cas_reads,
                            cas_writes=row.cas_writes,
                            usage_source_ref=row.usage_source_ref,
                            cost_event_ids=tuple(row.cost_event_ids),
                            cost_event_origins=row.cost_event_origins,
                            cost_event_settlement_statuses=row.cost_event_settlement_statuses,
                            provider_cost_usd=row.provider_cost_usd,
                            provider_cost_status=row.provider_cost_status,
                        )
                        for row in projection.attempts
                    )
                    if details_visible
                    else ()
                ),
                outcome_counts=dict(projection.outcome_counts),
                accounting_completeness=projection.accounting_completeness,
                provider_cost_usd=projection.provider_cost_usd if details_visible else None,
                provider_cost_status=projection.provider_cost_status
                if details_visible
                else "unknown",
                unpriced_tool_or_cas_use=(
                    projection.unpriced_tool_or_cas_use or not details_visible
                ),
                hidden_access_status=projection.hidden_access_status,
                custody_status=projection.custody_status,
                independent_reconciliation_status=projection.independent_reconciliation_status,
                audit_api_surface_status="candidate_projection_only",
            )
            self._assert_candidate_descriptive_surface_allowed(
                benchmark_evaluation_accounting.model_dump(mode="json"),
                artifact_id=artifact_id,
                manifest=manifest,
                representation="benchmark-evaluation-accounting",
            )
            preview = None
        if candidate_causal_preview:
            if (
                manifest.kind != "scientist.decision_packet"
                or mode != "json"
                or truncated
                or canon_read_status != "declared_bytes_conformant"
                or technical_inspection_evidence_ref is not None
            ):
                raise CanonicalProfileRefusalError("candidate_causal_preview_selection_invalid")
            self._assert_candidate_descriptive_surface_allowed(
                preview,
                artifact_id=artifact_id,
                manifest=manifest,
                representation="candidate-causal-preview",
            )
            status, causal = _decision_packet_causal_projection(
                self._store,
                manifest,
                preview,
                can_read_source=can_read_causal_report,
                require_selected_method_result=True,
            )
            decision_packet_preview = DecisionPacketPreview(
                causal_projection_status=status,
                causal=causal,
            )
            preview = None
        elif distributional_histogram_projection is not None:
            if allow_candidate_distributional_histogram_surface:
                self._assert_candidate_descriptive_surface_allowed(
                    distributional_histogram_projection.model_dump(mode="json"),
                    artifact_id=artifact_id,
                    manifest=manifest,
                    representation="distributional-histogram",
                )
            else:
                self._assert_surface_admission_allowed(
                    distributional_histogram_projection.model_dump(mode="json"),
                    artifact_id=artifact_id,
                    manifest=manifest,
                    surface="artifact",
                    scope=_CANDIDATE_DESCRIPTIVE_PROJECTION_SCAN_SCOPE,
                    technical_inspection_evidence_ref=technical_inspection_evidence_ref,
                )
        elif benchmark_evaluation_accounting is not None:
            # The exact guarded candidate projection was admitted above.
            pass
        else:
            self._assert_surface_admission_allowed(
                preview if mode == "json" else admission_payload,
                artifact_id=artifact_id,
                manifest=manifest,
                surface="artifact",
                scope="raw artifact content/download routes",
                technical_inspection_evidence_ref=technical_inspection_evidence_ref,
            )
        if distributional_histogram_projection is None and not candidate_causal_preview:
            preview = _apply_redaction_hook(
                hooks=self._redaction_hooks,
                artifact_kind=manifest.kind,
                mode=mode,
                preview=preview,
            )
            preview = _apply_secret_pii_redaction(
                preview,
                artifact_id=str(artifact_id),
            )
        predictive_coverage_diagnostic = (
            _predictive_coverage_preview(
                preview,
                manifest,
                canon_read_status=canon_read_status,
            )
            if (
                distributional_histogram_projection is None
                and allow_candidate_predictive_diagnostic_surface
                and benchmark_evaluation_accounting is None
                and mode == "json"
                and not truncated
            )
            else None
        )
        if (
            not candidate_causal_preview
            and manifest.kind == "scientist.decision_packet"
            and mode == "json"
        ):
            causal_status, causal_projection = _decision_packet_causal_projection(
                self._store, manifest, preview, can_read_source=can_read_causal_report
            )
            decision_packet_preview = _build_decision_packet_preview(
                preview, causal_projection_status=causal_status, causal_projection=causal_projection
            )

        return ArtifactContentPreview(
            artifact_id=str(artifact_id),
            manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
            kind=manifest.kind,
            media_type=manifest.media_type,
            mode=mode,
            canon_read_status=canon_read_status,
            size_bytes=byte_size,
            max_bytes=preview_limit,
            truncated=truncated,
            preview=preview,
            decision_packet_preview=decision_packet_preview,
            predictive_coverage_diagnostic=predictive_coverage_diagnostic,
            distributional_histogram=distributional_histogram_projection,
            benchmark_evaluation_accounting=benchmark_evaluation_accounting,
        )

    def get_schema_view(
        self,
        artifact_id: ArtifactID,
        *,
        manifest: ArtifactManifest | None = None,
        manifest_read: CoreJsonManifestBoundedRead | None = None,
        technical_inspection_evidence_ref: ArtifactRef | None = None,
    ) -> ArtifactSchemaView:
        """Return schema metadata plus top-level JSON keys when available.

        Args:
            artifact_id: Canonical CAS artifact identifier.
            technical_inspection_evidence_ref: Exact selected evidence for the fixed
                technical-inspection purpose, reverified at this read.

        Returns:
            A schema projection derived from the manifest and a bounded
            inspection of JSON payload keys.

        Raises:
            FileNotFoundError: If the artifact manifest or bytes are missing.
            CanonicalProfileRefusalError: If selected JSON exceeds the bounded
                inspection policy or fails Core profile conformance.
        """
        if manifest is None:
            if manifest_read is None:
                manifest_read = read_core_manifest_profile_bounded(
                    self._store,
                    artifact_id,
                    max_manifest_bytes=INSPECTOR_MANIFEST_MAX_BYTES,
                )
            manifest = manifest_read.manifest
        schema = manifest.artifact_schema

        selected_ref = _artifact_ref_for_manifest(manifest)
        top_keys: list[str] = []
        is_json = _is_json_media_type(manifest.media_type)
        requires_source_owner = (
            manifest.canon is not None
            and manifest.canon.version == "0.3.0"
            and (
                manifest.kind == MethodArtifactOutputPayload.ARTIFACT_KIND
                or (
                    manifest.artifact_schema is not None
                    and manifest.artifact_schema.name
                    == MethodArtifactOutputPayload.ARTIFACT_SCHEMA_NAME
                )
            )
        )
        # Unknown non-JSON cohorts retain raw inspection, explicitly without
        # canonical interpretation; known Method selectors require their owner.
        has_uninterpreted_profile = manifest.canon is not None and manifest.canon.version == "0.3.0"
        canon_read_status: CanonReadStatus = (
            "not_evaluated" if is_json or has_uninterpreted_profile else "not_applicable"
        )
        if is_json or requires_source_owner:
            schema_limit = _normalize_preview_limit(
                None, default_value=self._default_max_preview_bytes
            )
            try:
                profiled = _read_inspector_semantic_json(
                    self._store,
                    selected_ref,
                    max_payload_bytes=schema_limit,
                    manifest_read=manifest_read,
                )
                canon_read_status = profiled.status
                payload = profiled.value
                if isinstance(payload, dict):
                    top_keys = sorted(str(key) for key in payload)
            except CanonicalProfileRefusalError:
                raise
            except (TypeError, ValueError) as exc:
                logger.debug(
                    "Failed to load schema preview payload for %s: %s",
                    artifact_id,
                    exc,
                )
                top_keys = []
        view = ArtifactSchemaView(
            artifact_id=str(artifact_id),
            manifest_profile_sha256=artifact_manifest_profile_sha256(manifest),
            kind=manifest.kind,
            media_type=manifest.media_type,
            canon_read_status=canon_read_status,
            schema_name=schema.name if schema is not None else None,
            schema_version=schema.version if schema is not None else None,
            top_level_keys=top_keys,
        )
        self._assert_surface_admission_allowed(
            view.model_dump(mode="json"),
            artifact_id=artifact_id,
            manifest=manifest,
            surface="artifact",
            scope="dashboard/public/export packets",
            technical_inspection_evidence_ref=technical_inspection_evidence_ref,
        )
        return view

    def get_lineage_view(
        self,
        artifact_id: ArtifactID,
        *,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        manifest: ArtifactManifest | None = None,
        manifest_profile_sha256: str | None = None,
    ) -> ArtifactLineageView:
        """Build an upstream lineage graph rooted at one artifact.

        Args:
            artifact_id: Root artifact to inspect.
            max_depth: Optional traversal depth override.
            max_nodes: Optional graph size override.
            manifest: Exact resolved root manifest when a profile is selected.
            manifest_profile_sha256: The selected root profile, or `None` for
                an explicitly legacy/default lookup.

        Returns:
            A lineage graph with completeness and corruption flags.
        """
        selected_manifest = manifest or self._store.get_manifest(artifact_id)
        selected_ref = _artifact_ref_for_manifest(selected_manifest)
        if migration_surface(selected_manifest):
            if (
                manifest is None
                or selected_ref.artifact_id != artifact_id
                or selected_ref.manifest_profile_sha256 != manifest_profile_sha256
            ):
                raise MigrationInspectionRefusedError("selected_migration_profile_required")
        else:
            self._assert_surface_admission_allowed(
                {
                    "lineage_root_artifact_id": str(artifact_id),
                    "selected_manifest": selected_manifest.model_dump(mode="json"),
                },
                artifact_id=artifact_id,
                artifact_ref=selected_ref,
                surface="lineage",
                scope="dashboard/public/export packets",
            )
        lineage = self._lineage_service.build_for_artifact_ids(
            [selected_ref],
            max_depth=max_depth,
            max_nodes=max_nodes,
            **(
                {"migration_audit_ref": selected_ref}
                if migration_surface(selected_manifest)
                else {}
            ),
        )
        if migration_surface(selected_manifest):
            self._assert_candidate_descriptive_surface_allowed(
                lineage.model_dump(mode="json"),
                artifact_id=artifact_id,
                manifest=selected_manifest,
                representation="migration-lineage",
            )
        return lineage

    def _assert_surface_admission_allowed(
        self,
        payload: object,
        *,
        artifact_id: ArtifactID,
        surface: str,
        scope: str,
        manifest: ArtifactManifest | None = None,
        artifact_ref: ArtifactRef | None = None,
        technical_inspection_evidence_ref: ArtifactRef | None = None,
    ) -> None:
        decision = authority_surface_decision(
            payload,
            surface=surface,
            purpose=(
                TECHNICAL_INSPECTION_PURPOSE
                if technical_inspection_evidence_ref is not None
                else None
            ),
            technical_inspection_evidence_ref=technical_inspection_evidence_ref,
            artifact_ref_or_route=f"artifact-inspector://{artifact_id}/{surface}",
            secret_pii_scope=scope,
            block_on_secret_findings=True,
            artifact_store=self._store,
            artifact_id=artifact_id,
            artifact_ref=(
                artifact_ref
                or (_artifact_ref_for_manifest(manifest) if manifest is not None else None)
            ),
            require_cas_integrity=True,
        )
        if decision.blocking or decision.visible_downgrade:
            raise ArtifactSurfaceAdmissionError(decision)

    def _assert_candidate_descriptive_surface_allowed(
        self,
        payload: object,
        *,
        artifact_id: ArtifactID,
        manifest: ArtifactManifest,
        representation: str,
    ) -> None:
        """Allow only a verified candidate projection with one missing base signal."""
        decision = authority_surface_decision(
            payload,
            surface="dashboard",
            purpose="dashboard_display",
            artifact_ref_or_route=f"artifact-inspector://{artifact_id}/{representation}",
            secret_pii_scope=_CANDIDATE_DESCRIPTIVE_PROJECTION_SCAN_SCOPE,
            block_on_secret_findings=True,
            artifact_store=self._store,
            artifact_id=artifact_id,
            artifact_ref=_artifact_ref_for_manifest(manifest),
            require_cas_integrity=True,
            missing_authority_disposition="downgrade",
            missing_boundary_disposition="downgrade",
        )
        base_rows = [row for row in decision.authority_contributors if row.basis == "base_surface"]
        selected_rows = [
            row for row in decision.authority_contributors if row.basis == "selected_manifest"
        ]
        exact_missing_base_signal = (
            len(base_rows) == 1
            and base_rows[0].status == "downgraded"
            and base_rows[0].reason == "authority_surface_signal_missing"
            and not base_rows[0].blocking
        )
        selected_manifest_allows_artifact = all(
            row.status == "allowed" and not row.blocking for row in selected_rows
        )
        if (
            decision.blocking
            or not exact_missing_base_signal
            or not selected_manifest_allows_artifact
            or decision.integrity_status != "verified"
            or decision.secret_pii_finding_kinds
            or decision.time_source_dispositions
            or decision.s12_issue_codes
            or decision.candidate_firewall_issue_codes
        ):
            raise ArtifactSurfaceAdmissionError(decision)


def _normalize_preview_limit(max_bytes: int | None, *, default_value: int) -> int:
    if max_bytes is None:
        return resolve_preview_limit(default_value)
    return resolve_preview_limit(max(int(max_bytes), 1024))


def _decode_text(payload: bytes) -> str | None:
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_json_media_type(media_type: str) -> bool:
    normalized = media_type.lower()
    return normalized == "application/json" or normalized.endswith("+json")


def _is_text_media_type(media_type: str) -> bool:
    normalized = media_type.lower()
    return normalized.startswith("text/")


def _apply_redaction_hook(
    *,
    hooks: dict[str, RedactionHook],
    artifact_kind: str,
    mode: PreviewMode,
    preview: Any,
) -> Any:
    lowered_kind = artifact_kind.lower()
    if any(marker in lowered_kind for marker in _SENSITIVE_KIND_MARKERS):
        return _REDACTED_PREVIEW

    hook = hooks.get(artifact_kind) or hooks.get("*")
    if hook is None:
        return preview
    try:
        return hook(preview, mode)
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        logger.warning("Redaction hook failed for kind=%s mode=%s: %s", artifact_kind, mode, exc)
        return _REDACTED_PREVIEW


def _apply_secret_pii_redaction(preview: Any, *, artifact_id: str) -> Any:
    try:
        result = scan_secret_and_pii(
            preview,
            scope="raw artifact content/download routes",
            artifact_ref_or_route=f"artifact-preview://{artifact_id}",
            redact=True,
            block_on_findings=False,
        )
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        logger.warning("Secret/PII preview scan failed for %s: %s", artifact_id, exc)
        return _REDACTED_PREVIEW
    return result.redacted_payload
