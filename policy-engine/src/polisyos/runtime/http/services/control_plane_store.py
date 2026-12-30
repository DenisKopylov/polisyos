"""Persist durable control jobs, worker leases, and outbox events in SQLite/PostgreSQL."""

from __future__ import annotations

import hashlib
import importlib
import json
import secrets
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, ContextManager, Literal, cast, get_args

from polisyos.runtime.http.services._control_llm_queue import PROFILE_KEY, Occupancy, QueueEntry
from polisyos.runtime.http.services._control_job_lease_sql import (
    _control_sqlite_connection,
    _control_sqlite_timeout,
    _control_sqlite_write,
    _existing_control_sqlite_path,
    _iso,
    _LeaseWrite,
    _renew_control_job_lease,
    _utc_now,
)
from polisyos.runtime.http.services.run_operation_idempotency import (
    RuntimeOperationIntentClaim,
    RuntimeOperationIntentKey,
    RuntimeOperationIntentRecord,
    RuntimeOperationIntentSnapshot,
    RuntimeOperationIntentStatus,
)

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts.control import (
    ControlFailureEnvelope,
    ControlJobKind,
    ControlJobPauseRequest,
    ControlJobResponse,
    ControlJobResumeRequest,
    ControlJobState,
    ControlQualityFailure,
    ControlQualityGate,
    ExecutionProfile,
    OperatorDiagnostic,
    RunLaunchResponse,
)
from polisyos.core.contracts import (
    CONTROL_PRE_ADMISSION_SETTLEMENT_REQUIRED_PROFILES,
    NO_CALL_REASON_VALUES,
    PRODUCER_CALL_STATE_VALUES,
    ProtectedPromotionEffectReceipt,
    ProtectedPromotionRequest,
    ProtectedPromotionResult,
    ProtectedPromotionScope,
    validate_producer_call_observation,
)
from polisyos.core.contracts.runtime import ApiMeta, MODEL_INPUT_INVENTORY_PAGE_SIZE

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.core.security import AccessScope
    from polisyos.core.contracts.owned_attempt_anchor import SelectedArtifactRef
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputEvaluationBasisV1,
        GenericModelInputEvaluationDecisionV1,
        GenericModelInputInitialEvaluation,
        GenericModelInputInitialEvaluationBasis,
        GenericModelInputInitialEvaluationDecision,
        GenericModelInputSelectedEvaluation,
    )
    from polisyos.core.contracts import (
        ControlPreAdmissionAttemptStatus,
        ProducerCallState,
        NoCallReason,
    )
    from polisyos.core.contracts.owned_attempt_anchor import OwnedAttemptAnchorRef
    from polisyos.runtime.quality.native_settled_draft import (
        NativeSettledDraftRecovery,
        NativeSettledN4Recovery,
    )
    from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
        PreparedCandidateExperimentReentryCustody,
    )
    from polisyos.runtime.http.services.control_registry_providers import (
        AdvisoryMemoryRetentionProfile,
    )
    from polisyos.runtime.quality.acquisition_route_loop import (
        AcquisitionCandidateExperimentTerminalReceipt,
        AcquisitionRouteLoopReceiptV2,
    )

    from .model_input_successor_action import ModelInputUseActionCheckpoint

from polisyos.runtime.http.services.control.response_shapes import (
    _operator_diagnostic_from_failure_payload,
    _operator_diagnostic_from_quality_payload,
    build_control_job_projection_shape,
)
from polisyos.runtime.http.services.scenario_heads import ScenarioHeadRecord
from polisyos.runtime.http.services.framing_proposal_store import (
    FramingProposalAdmission,
    FramingProposalHeadRecord,
)
from polisyos.runtime.quality.diagnostic_events import (
    DiagnosticEvent,
    DiagnosticEventContractError,
    classify_duplicate_event,
)
from polisyos.runtime.quality.event_log import _PreparedDiagnosticEvent, _payload_bytes
from polisyos.runtime.http.services._control_contracts import _ControlJobAdmissionDiagnosticBinding
from polisyos.runtime.quality.evidence_spine_handoff import (
    append_evidence_spine_handoff,
    control_plane_handoff,
)

from polisyos.runtime.quality.promotion_permit import (
    N9PromotionAppointment,
    N9ProtectedPromotionPermit,
    ProtectedPromotionHead,
    ProtectedPromotionRefusalError,
    read_promotion_selection,
)


_INVENTORY_SCAN_BATCH_SIZE = 32

_NATIVE_CUSTODY_RECOVERY_EVENT = "native_acquisition_custody_recovery_requested"
_NATIVE_DRAFT_RECOVERY_PURPOSE = "resume_native_from_settled_draft"
_NATIVE_N4_RECOVERY_PURPOSE = "resume_native_from_settled_n4"
_NATIVE_MODEL_INPUT_RESULT_CUSTODY_EVENT = "native_model_input_use_result_custody_settled"
_NATIVE_MODEL_INPUT_RESULT_CUSTODY_FAILURE = (
    "generic_native_model_input_use_checkpoint_history_not_replayed"
)
_CANDIDATE_TERMINAL_CUSTODY_EVENT = "candidate_experiment_terminal_custody_settled"
_PRE_ADMISSION_INTENT_V1 = "polisyos.runtime.control_pre_admission_intent.v1"
_PRE_ADMISSION_INTENT_V2 = "polisyos.runtime.control_pre_admission_intent.v2"
_PRE_ADMISSION_USER_ROLES = frozenset({"admin", "analyst"})
_PRE_ADMISSION_INTENT_FIELDS = frozenset(
    {
        "schema_version",
        "request_content_sha256",
        "tenant_id",
        "cell_id",
        "actor_subject",
        "effective_execution_profile",
        "authorization_permission",
        "authorization_resource_sha256",
    }
)
_WORKFLOW_LAUNCH_PURPOSE = "control.workflow_launch.v1"
_LEASE_ELIGIBLE_CONTROL_JOB = (
    "state = 'pending' OR "
    "(state = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)"
)
_WORKFLOW_LAUNCH_SCOPE = "control.runs"
_WORKFLOW_LAUNCH_BINDING = "workflow_launch_intent"
_WORKFLOW_LAUNCH_AUTHORIZATION_RECEIPT_KEY = "workflow_launch_authorization_receipt"
_DECISION_MONITORING_JOB_BINDING = "decision_monitoring_job_binding"
_CANDIDATE_REENTRY_CUSTODY_EVENT = "candidate_experiment_reentry_custody_settled"
_ORDINARY_TERMINAL_CUSTODY_EVENT = "ordinary_acquisition_terminal_custody_settled"

_PROTECTED_PROMOTION_HEAD_DDL = """
    CREATE TABLE IF NOT EXISTS runtime_protected_promotion_heads (
        scope_ref TEXT PRIMARY KEY,
        head_json TEXT NOT NULL
    )
"""
_PROTECTED_PROMOTION_EFFECT_DDL = """
    CREATE TABLE IF NOT EXISTS runtime_protected_promotion_effects (
        scope_ref TEXT NOT NULL REFERENCES runtime_protected_promotion_heads(scope_ref),
        attempt_id TEXT NOT NULL,
        receipt_ref TEXT NOT NULL UNIQUE,
        receipt_json TEXT NOT NULL,
        permit_json TEXT NOT NULL,
        admitted_head_json TEXT NOT NULL,
        PRIMARY KEY (scope_ref, attempt_id)
    )
"""

_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC = "control.decision_validity.hte_source_update"
_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC = "control.scientist.n4_advisory_memory_retention"
_CONTROL_ORDERED_OUTBOX_TOPICS = frozenset(
    {
        "control.search.hte_completed",
        _COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
        _N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
    }
)
_CANDIDATE_EXPERIMENT_EXECUTE_ACTION_KIND = (
    "runtime.evidence.acquisition.candidate_experiment.execute"
)
_CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND = "runtime.evidence.candidate_experiment.reuse"
_CANDIDATE_EXPERIMENT_REUSE_REQUEST_FIELDS = frozenset(
    {
        "route_id",
        "predecessor_terminal_ref",
        "predecessor_action_ref",
        "source_ref",
        "n5_input_ref",
        "n5_execution_ref",
        "n5_result_ref",
        "policy_ref",
        "idempotency_key",
        "human_decision_record_ref",
    }
)


def _completed_hte_source_invalidation_dedupe_key(
    *,
    source_run_id: str,
    source_job_id: str,
    source_attempt: int,
    completed_event_id: int,
    completed_event_payload_sha256: str,
) -> str:
    """Return the stable key for one owner-selected HTE completion binding."""
    if (
        type(source_run_id) is not str
        or not source_run_id
        or type(source_job_id) is not str
        or not source_job_id
        or type(source_attempt) is not int
        or source_attempt < 1
        or type(completed_event_id) is not int
        or completed_event_id < 1
        or type(completed_event_payload_sha256) is not str
        or not completed_event_payload_sha256.startswith("sha256:")
        or len(completed_event_payload_sha256) != len("sha256:") + 64
        or any(
            character not in "0123456789abcdef"
            for character in completed_event_payload_sha256.removeprefix("sha256:")
        )
    ):
        raise ValueError("completed_hte_source_event_identity_invalid")
    binding = {
        "schema_version": "polisyos.runtime.completed_hte_source_invalidation.v1",
        "source_run_id": source_run_id,
        "source_job_id": source_job_id,
        "source_attempt": source_attempt,
        "completed_event_id": completed_event_id,
        "completed_event_payload_sha256": completed_event_payload_sha256,
    }
    raw = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"hte_completed_source_run_update:{hashlib.sha256(raw).hexdigest()}"


def _protected_promotion_now() -> datetime:
    """Compare signed permit boundaries at their original subsecond precision."""
    return datetime.now(timezone.utc)


def _human_decision_iso(dt: datetime) -> str:
    """Serialize DS9 reservation time without collapsing CAS boundaries."""

    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    return None


def _required_aware_datetime(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise TypeError(f"{field_name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _native_interrupted_json_row(row: Mapping[str, Any] | sqlite3.Row) -> dict[str, Any]:
    """Normalize real SQLite/PostgreSQL timestamp columns for private v3 events."""
    result = dict(row)
    for name in ("created_at", "started_at", "finished_at", "lease_expires_at", "updated_at"):
        value = result.get(name)
        if value is None:
            continue
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("native_interrupted_custody_timestamp_invalid") from exc
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("native_interrupted_custody_timestamp_invalid")
        result[name] = _iso(value)
    return result


def _native_interrupted_matches_prior_job(prior: object, interrupted: dict[str, Any]) -> bool:
    """Bind the interruption to the v2 job's stable creation inputs."""
    if not isinstance(prior, dict):
        return False
    old = _native_interrupted_json_row(prior)
    fields = (
        "job_id",
        "job_kind",
        "run_id",
        "pipeline_id",
        "requested_profile",
        "effective_profile",
        "policy_flags_json",
        "payload_ref",
        "submitted_by",
        "created_at",
        "method_execution_selection_json",
    )
    return all(
        name in old
        and name in interrupted
        and _json_values_equal_strict(old[name], interrupted[name])
        for name in fields
    )


def _is_sha256_ref(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith("sha256:"):
        return False
    digest = value[7:]
    return len(digest) == 64 and all(character in "0123456789abcdef" for character in digest)


def _framing_proposal_ref_json(value: ArtifactRef | None) -> str | None:
    """Serialize the full selected framing artifact locator for exact CAS checks."""
    if value is None:
        return None
    if type(value) is not ArtifactRef or not _is_sha256_ref(value.manifest_profile_sha256):
        raise ValueError("framing_proposal_ref_requires_selected_manifest")
    return json.dumps(
        value.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _framing_proposal_ref_from_json(value: object) -> ArtifactRef:
    """Reopen one durable framing reference and require its selected manifest."""
    if not isinstance(value, str):
        raise ValueError("framing_proposal_ref_storage_missing")
    try:
        ref = ArtifactRef.model_validate(json.loads(value), strict=True)
    except (TypeError, ValueError) as exc:
        raise ValueError("framing_proposal_ref_storage_malformed") from exc
    if type(ref) is not ArtifactRef or not _is_sha256_ref(ref.manifest_profile_sha256):
        raise ValueError("framing_proposal_ref_storage_unselected")
    return ref


def _framing_proposal_scope(
    *, tenant_id: str, cell_id: str, actor_subject: str, case_id: str
) -> tuple[str, str, str, str]:
    """Validate and return the exact proposal owner key."""
    scope = (tenant_id, cell_id, actor_subject, case_id)
    if any(type(value) is not str or not value or value != value.strip() for value in scope):
        raise ValueError("framing_proposal_scope_invalid")
    return scope


def _is_unique_constraint_violation(exc: BaseException) -> bool:
    """Recognize unique-index conflicts across the supported SQL drivers."""
    if isinstance(exc, sqlite3.IntegrityError):
        return "unique constraint failed" in str(exc).casefold()
    return getattr(exc, "sqlstate", None) == "23505" or getattr(exc, "pgcode", None) == "23505"


def _job_event_topic(event_type: str) -> str:
    normalized = event_type.strip().lower()
    if normalized.startswith("job_"):
        normalized = normalized[4:]
    return f"control.job.{normalized}"


def _job_failure_event_error_message(error_message: str) -> str:
    return error_message[:500]


def _job_dead_letter_error_message(error_message: str | None) -> str:
    return (error_message or "control job failed")[:2000]


def _progress_carrier_ref(
    *,
    progress: Mapping[str, Any] | None,
    job_id: str,
    payload_ref: str | None = None,
) -> str:
    if isinstance(progress, Mapping):
        handoffs = progress.get("evidence_spine_handoffs")
        if isinstance(handoffs, list):
            for handoff in handoffs:
                if isinstance(handoff, Mapping):
                    carrier_ref = _string_or_none(handoff.get("carrier_ref"))
                    if carrier_ref is not None:
                        return carrier_ref
        carrier_ref = _string_or_none(progress.get("evidence_spine_carrier_ref"))
        if carrier_ref is not None:
            return carrier_ref
    return payload_ref or f"control-job:{job_id}:carrier"


_CONTROL_JOB_KINDS = frozenset(get_args(ControlJobKind))
_CONTROL_JOB_STATES = frozenset(get_args(ControlJobState))
_NL_N5_CHECKPOINT_KIND = "runtime.control.nl_candidate_n5_checkpoint"
_NLContinuationEvent = Literal[
    "job_pause_requested", "job_paused", "job_resume_requested", "job_resume_claimed"
]
_EXECUTION_PROFILES = frozenset(get_args(ExecutionProfile))
_SERIOUS_EXECUTION_PROFILES = frozenset({"research", "governed", "production"})
# Backward-compatible name for consumers; the Literal contract above is canonical.
CONTROL_PRE_ADMISSION_NO_CALL_FAILURE_CODES = NO_CALL_REASON_VALUES
_CONTROL_EXECUTION_SCOPE_SCHEMA_VERSION = "polisyos.runtime.control_execution_scope.v1"
_CONTROL_EXECUTION_SCOPE_KEYS = frozenset(
    {
        "schema_version",
        "status",
        "tenant_id",
        "cell_id",
        "actor_subject",
        "actor_authenticated",
        "actor_roles",
    }
)
_CONTROL_EXECUTION_SCOPE_SENTINELS = frozenset(
    {
        "",
        "anonymous",
        "cell-unknown",
        "none",
        "not-established",
        "null",
        "tenant-unknown",
        "unknown",
    }
)
_CONTROL_JOB_ADMISSION_STABLE_FIELDS = (
    "job_id",
    "run_id",
    "job_kind",
    "pipeline_id",
    "payload_ref",
    "submitted_by",
    "requested_execution_profile",
    "effective_execution_profile",
    "policy_flags",
    "capability_manifest_ref",
)
_CONTROL_OUTBOX_ENVELOPE_FIELDS = frozenset(
    {"job_id", "job_kind", "run_id", "pipeline_id", "effective_execution_profile"}
)


def _is_prefixed_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 71
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _pre_admission_attempt_id(
    tenant_id: str, cell_id: str, actor_subject: str, key_digest: str
) -> str:
    parts = (
        "control.nl_pre_admission.v1",
        "control.runs.nl",
        tenant_id,
        cell_id,
        actor_subject,
        key_digest,
    )
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:32]


def _pre_admission_intent_schema_valid(binding: Mapping[str, Any]) -> bool:
    version = binding.get("schema_version")
    if version == _PRE_ADMISSION_INTENT_V1:
        return binding.keys() == _PRE_ADMISSION_INTENT_FIELDS
    return (
        version == _PRE_ADMISSION_INTENT_V2
        and binding.keys()
        == _PRE_ADMISSION_INTENT_FIELDS | {"actor_issuer_sha256", "actor_user_recovery"}
        and _is_prefixed_sha256(binding.get("actor_issuer_sha256"))
        and type(binding.get("actor_user_recovery")) is bool
    )


def _json_values_equal_strict(left: object, right: object) -> bool:
    """Compare decoded JSON values with exact primitive types and order-free objects."""

    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        if any(not isinstance(key, str) for key in left) or any(
            not isinstance(key, str) for key in right
        ):
            return False
        if left.keys() != right.keys():
            return False
        return all(_json_values_equal_strict(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_values_equal_strict(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    return left == right


ExecutionScopeStatus = Literal["established", "not_established"]
ManifestPointerState = Literal["admission_current", "refreshed_current", "missing_current"]

_RUNTIME_QUALITY_REF_GATES = (
    {
        "ref_key": "normative_applicability_report_ref",
        "gate_name": "normative_evidence_present",
        "stage": "lex",
        "layer": "lex",
        "pass_message": "Normative applicability evidence is present.",
    },
    {
        "ref_key": "fabric_retrieval_trace_ref",
        "gate_name": "fabric_retrieval_trace_present",
        "stage": "fabric",
        "layer": "fabric_retrieval",
        "pass_message": "Fabric source-selection evidence is present.",
    },
    {
        "ref_key": "foundry_method_report_ref",
        "gate_name": "foundry_method_evidence_present",
        "stage": "foundry",
        "layer": "foundry_methods",
        "pass_message": "Foundry method validity evidence is present.",
    },
    {
        "ref_key": "policy_grounding_matrix_ref",
        "gate_name": "policy_grounding_matrix_present",
        "stage": "policy_output",
        "layer": "scientist_policy_artifacts",
        "pass_message": "Policy grounding matrix is present.",
    },
    {
        "ref_key": "conflict_check_ref",
        "gate_name": "conflict_check_present",
        "stage": "lex",
        "layer": "normative_conflict",
        "pass_message": "Policy conflict check is present.",
    },
    {
        "ref_key": "causal_statistical_validity_report_ref",
        "gate_name": "causal_statistical_validity_present",
        "stage": "foundry",
        "layer": "foundry_causal_validity",
        "pass_message": "Causal/statistical validity benchmark evidence is present.",
    },
    {
        "ref_key": "replay_manifest_ref",
        "gate_name": "replay_manifest_present",
        "stage": "ops",
        "layer": "runtime_replay",
        "pass_message": "Deterministic replay manifest is present.",
    },
    {
        "ref_key": "drift_explanation_ref",
        "gate_name": "drift_explanation_present",
        "stage": "ops",
        "layer": "runtime_replay",
        "pass_message": "Replay drift explanation evidence is present.",
    },
    {
        "ref_key": "resilience_report_ref",
        "gate_name": "resilience_matrix_present",
        "stage": "ops",
        "layer": "runtime_resilience",
        "pass_message": "Load, soak, and resilience matrix evidence is present.",
    },
    {
        "ref_key": "human_review_calibration_report_ref",
        "gate_name": "human_review_calibration_present",
        "stage": "ops",
        "layer": "human_review_calibration",
        "pass_message": "Human-review calibration evidence is present.",
    },
    {
        "ref_key": "privacy_compliance_report_ref",
        "gate_name": "privacy_compliance_report_present",
        "stage": "ops",
        "layer": "privacy_compliance",
        "pass_message": "Privacy, licensing, and compliance evidence is present.",
    },
    {
        "ref_key": "decision_artifact_quality_report_ref",
        "gate_name": "decision_artifact_quality_present",
        "stage": "policy_output",
        "layer": "scientist_decision_artifact",
        "pass_message": "Decision-artifact quality evidence is present.",
    },
)
_SCORECARD_PROGRESS_KEYS = (
    "schema_version",
    "generated_at",
    "execution_status",
    "quality_status",
    "performance_status",
    "approval_state",
    "canary_kind",
    "job_id",
    "run_id",
    "quality_scorecard_ref",
    "quality_evidence_bundle_path",
    "overall_score",
    "stage_scores",
    "quality_gates",
    "blocking_quality_failures",
    "warnings",
    "approval_eligibility",
    "approval_decision",
    "approval_next_action",
    "approval_packet",
    "approval_packet_ref",
    "approval_ready",
    "approval_reasons",
    "evidence_refs",
    "override_evidence",
    "source_truth_conflicts",
)


def _string_or_none(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _operator_next_action(*, layer: str, retryable: bool) -> str:
    if layer == "llm_gateway":
        return (
            "Retry after provider recovery or check gateway credentials, base URL, "
            "model id, and provider status."
        )
    if layer == "fabric_materialization":
        return (
            "Inspect production_data paths, materialization refs, quality diagnostics, "
            "and lineage before retrying."
        )
    if retryable:
        return "Retry the job after the transient dependency or runtime condition recovers."
    return "Inspect the job progress, artifacts, and runtime logs before retrying."


def _derive_failure_envelope(record: ControlJobRecord) -> ControlFailureEnvelope | None:
    failure_payload = record.progress.get("failure")
    if isinstance(failure_payload, Mapping):
        code = _string_or_none(failure_payload.get("code")) or "control_job_failed"
        layer = _string_or_none(failure_payload.get("layer")) or "control_plane"
        phase = _string_or_none(failure_payload.get("phase")) or _string_or_none(
            record.progress.get("phase")
        )
        message = (
            _string_or_none(failure_payload.get("message"))
            or _string_or_none(record.error_message)
            or code
        )
        retryable = bool(failure_payload.get("retryable"))
        artifact_refs = failure_payload.get("artifact_refs")
        variant_failures = failure_payload.get("variant_failures")
        if not isinstance(variant_failures, list):
            variant_failures = failure_payload.get("variants")
        if not isinstance(variant_failures, list):
            variant_failures = []
        operator_diagnostic = _operator_diagnostic_from_failure_payload(
            failure_payload,
            authoritative_runtime_state=record.state,
            fallback_phase=phase,
            fallback_message=message,
            job_id=record.job_id,
        )
        return ControlFailureEnvelope(
            code=code,
            layer=layer,
            phase=phase,
            message=message,
            retryable=retryable,
            next_action=_string_or_none(failure_payload.get("next_action"))
            or _operator_next_action(layer=layer, retryable=retryable),
            model=_string_or_none(failure_payload.get("model")),
            provider=_string_or_none(failure_payload.get("provider")),
            run_id=_string_or_none(failure_payload.get("run_id")) or record.run_id,
            job_id=_string_or_none(failure_payload.get("job_id")) or record.job_id,
            artifact_refs=dict(artifact_refs) if isinstance(artifact_refs, Mapping) else {},
            variant_failures=[dict(item) for item in variant_failures if isinstance(item, Mapping)],
            operator_diagnostic=operator_diagnostic,
        )
    if record.state != "failed" and not record.error_message:
        return None
    message = _string_or_none(record.error_message) or "Control job failed."
    phase = _string_or_none(record.progress.get("phase"))
    return ControlFailureEnvelope(
        code="control_job_failed",
        layer="control_plane",
        phase=phase,
        message=message,
        retryable=False,
        next_action=_operator_next_action(layer="control_plane", retryable=False),
        run_id=record.run_id,
        job_id=record.job_id,
        operator_diagnostic=_operator_diagnostic_from_failure_payload(
            {
                "code": "control_job_failed",
                "layer": "control_plane",
                "phase": phase,
                "message": message,
            },
            authoritative_runtime_state=record.state,
            fallback_phase=phase,
            fallback_message=message,
            job_id=record.job_id,
        ),
    )


def _status_or_none(value: Any) -> str | None:
    status = _string_or_none(value)
    if status is None:
        return None
    normalized = status.lower()
    status_aliases = {
        "passed": "pass",
        "success": "pass",
        "ok": "pass",
        "warning": "warn",
        "degraded": "warn",
        "failed": "fail",
        "error": "fail",
    }
    normalized = status_aliases.get(normalized, normalized)
    if normalized in {"pass", "warn", "fail"}:
        return normalized
    return status


def _quality_scorecard_payload(progress: Mapping[str, Any]) -> Mapping[str, Any] | None:
    for key in ("quality_scorecard", "quality"):
        payload = progress.get(key)
        if isinstance(payload, Mapping):
            return payload
    if any(
        key in progress for key in ("quality_status", "quality_gates", "blocking_quality_failures")
    ):
        return progress
    return None


def _progress_with_quality_scorecard_summary(
    progress: dict[str, Any],
) -> dict[str, Any]:
    existing = progress.get("quality_scorecard")
    has_scorecard_fields = any(key in progress for key in _SCORECARD_PROGRESS_KEYS)
    if not isinstance(existing, Mapping) and not has_scorecard_fields:
        return progress

    normalized = deepcopy(progress)
    summary: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}
    for key in _SCORECARD_PROGRESS_KEYS:
        if key in normalized and key not in summary:
            summary[key] = deepcopy(normalized[key])

    evidence_refs = summary.get("evidence_refs")
    if not isinstance(evidence_refs, Mapping):
        evidence_refs = normalized.get("evidence_refs")
        if isinstance(evidence_refs, Mapping):
            summary["evidence_refs"] = dict(evidence_refs)

    if isinstance(evidence_refs, Mapping):
        scorecard_ref = _string_or_none(
            summary.get("quality_scorecard_ref") or evidence_refs.get("quality_scorecard")
        )
        if scorecard_ref is not None:
            summary["quality_scorecard_ref"] = scorecard_ref
            normalized.setdefault("quality_scorecard_ref", scorecard_ref)

    bundle_path = _string_or_none(
        summary.get("quality_evidence_bundle_path")
        or normalized.get("quality_evidence_bundle_path")
        or normalized.get("evidence_bundle_path")
    )
    if bundle_path is not None:
        summary["quality_evidence_bundle_path"] = bundle_path
        normalized.setdefault("quality_evidence_bundle_path", bundle_path)

    normalized["quality_scorecard"] = summary
    return normalized


def _completion_failure_message(progress: Mapping[str, Any]) -> str | None:
    """Return why this progress must fail instead of being marked completed."""

    authority_path = _string_or_none(progress.get("authority_path"))
    disposition = _string_or_none(progress.get("legacy_path_disposition"))
    authority_result = _string_or_none(progress.get("authority_result"))
    runtime_state = _string_or_none(progress.get("runtime_state"))
    progress_state = _string_or_none(progress.get("state"))
    status = _string_or_none(progress.get("status"))
    failure = progress.get("failure")
    if isinstance(failure, Mapping):
        reason_code = _string_or_none(failure.get("code"))
        failure_message = _string_or_none(failure.get("message"))
    else:
        reason_code = None
        failure_message = None
    if authority_path == "workflow_failure":
        return failure_message or reason_code or "workflow failure cannot complete cleanly"
    if disposition and disposition.startswith("blocked_workflow_failure"):
        return failure_message or reason_code or disposition
    if progress_state == "failed" and authority_result in {
        "repair_required",
        "blocked",
    }:
        return failure_message or reason_code or "failed progress cannot complete cleanly"
    if runtime_state == "blocked" and authority_result in {
        "repair_required",
        "blocked",
    }:
        return failure_message or reason_code or "blocked progress cannot complete cleanly"
    if status in {"fail", "failed", "error"} and authority_result in {
        None,
        "repair_required",
        "blocked",
    }:
        return failure_message or reason_code or "failed workflow status cannot complete cleanly"
    return None


def _coerce_quality_gate(
    payload: Any,
    *,
    record: ControlJobRecord,
    quality_scorecard_ref: str | None = None,
    quality_evidence_bundle_path: str | None = None,
) -> ControlQualityGate | None:
    if not isinstance(payload, Mapping):
        return None
    name = _string_or_none(payload.get("name"))
    status = _status_or_none(payload.get("status"))
    layer = _string_or_none(payload.get("layer")) or "quality_scorecard"
    message = _string_or_none(payload.get("message")) or name or "Quality gate."
    if not name or not status:
        return None
    return ControlQualityGate(
        name=name,
        code=_string_or_none(payload.get("code")),
        status=status,
        layer=layer,
        phase=_string_or_none(payload.get("phase")),
        message=message,
        evidence_ref=_string_or_none(payload.get("evidence_ref")),
        next_action=_string_or_none(payload.get("next_action")),
        next_diagnostic_command=_string_or_none(payload.get("next_diagnostic_command")),
        blocking=bool(payload.get("blocking", True)),
        operator_diagnostic=(
            _operator_diagnostic_from_quality_payload(
                payload,
                authoritative_runtime_state=record.state,
                fallback_phase=_string_or_none(payload.get("phase")),
                job_id=record.job_id,
                quality_scorecard_ref=quality_scorecard_ref,
                quality_evidence_bundle_path=quality_evidence_bundle_path,
            )
            if status == "fail" or bool(payload.get("operator_diagnostic"))
            else None
        ),
    )


def _coerce_quality_failure(
    payload: Any,
    *,
    record: ControlJobRecord,
    quality_scorecard_ref: str | None = None,
    quality_evidence_bundle_path: str | None = None,
) -> ControlQualityFailure | None:
    if not isinstance(payload, Mapping):
        return None
    gate = _string_or_none(payload.get("gate") or payload.get("name"))
    layer = _string_or_none(payload.get("layer")) or "quality_scorecard"
    message = _string_or_none(payload.get("message")) or gate or "Quality failure."
    if not gate:
        return None
    return ControlQualityFailure(
        gate=gate,
        code=_string_or_none(payload.get("code")),
        layer=layer,
        phase=_string_or_none(payload.get("phase")),
        message=message,
        evidence_ref=_string_or_none(payload.get("evidence_ref")),
        next_action=_string_or_none(payload.get("next_action")),
        next_diagnostic_command=_string_or_none(payload.get("next_diagnostic_command")),
        operator_diagnostic=_operator_diagnostic_from_quality_payload(
            payload,
            authoritative_runtime_state=record.state,
            fallback_phase=_string_or_none(payload.get("phase")),
            job_id=record.job_id,
            quality_scorecard_ref=quality_scorecard_ref,
            quality_evidence_bundle_path=quality_evidence_bundle_path,
        ),
    )


def _quality_evidence_missing_gate(record: ControlJobRecord) -> ControlQualityGate:
    payload = {
        "name": "quality_evidence_present",
        "code": "quality_evidence_missing",
        "layer": "quality_scorecard",
        "phase": "scorecard_projection",
        "message": "Completed control job is missing quality scorecard evidence.",
        "upstream_missing_input": "quality_scorecard",
        "downstream_impact": "Readiness, approval, and publication projections remain closed.",
        "next_diagnostic_command": (
            "uv run pytest tests/unit/runtime/http/test_control_plane_store.py -q"
        ),
    }
    return ControlQualityGate(
        name="quality_evidence_present",
        code="quality_evidence_missing",
        status="fail",
        layer="quality_scorecard",
        phase="scorecard_projection",
        message="Completed control job is missing quality scorecard evidence.",
        evidence_ref=None,
        next_action=(
            "Persist quality_status, quality_gates, and blocking_quality_failures "
            "before treating the run as production-successful."
        ),
        blocking=True,
        operator_diagnostic=_operator_diagnostic_from_quality_payload(
            payload,
            authoritative_runtime_state=record.state,
            fallback_phase="scorecard_projection",
            job_id=record.job_id,
        ),
    )


def _nested_get(payload: Any, key: str) -> Any:
    if isinstance(payload, Mapping):
        if key in payload:
            return payload[key]
        for value in payload.values():
            found = _nested_get(value, key)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _nested_get(value, key)
            if found is not None:
                return found
    return None


def _nested_runtime_quality_ref(payload: Any, key: str) -> Any:
    if isinstance(payload, Mapping):
        if key in payload:
            return payload[key]
        for payload_key, value in payload.items():
            if payload_key == "optional_runtime_quality_refs":
                continue
            found = _nested_runtime_quality_ref(value, key)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _nested_runtime_quality_ref(value, key)
            if found is not None:
                return found
    return None


def _runtime_quality_ref_optional_reason(record: ControlJobRecord, ref_key: str) -> str | None:
    optional_refs = _nested_get(record.progress, "optional_runtime_quality_refs")
    if not isinstance(optional_refs, Mapping) or ref_key not in optional_refs:
        return None
    return _string_or_none(optional_refs.get(ref_key)) or "Runtime ref is optional."


def _runtime_quality_ref_missing_gate(
    *,
    record: ControlJobRecord,
    ref_key: str,
    gate_name: str,
    layer: str,
    pass_message: str,
) -> ControlQualityGate | None:
    if _nested_runtime_quality_ref(record.progress, ref_key):
        return None

    optional_reason = _runtime_quality_ref_optional_reason(record, ref_key)
    serious = record.effective_execution_profile in _SERIOUS_EXECUTION_PROFILES
    status = "fail" if serious and optional_reason is None else "warn"
    code_suffix = "missing" if status == "fail" else "optional_missing"
    next_action = f"Persist {ref_key} from the owning runtime layer before production approval."
    if optional_reason is not None:
        next_action = f"Persist {ref_key} when this profile requires it. {optional_reason}"
    return ControlQualityGate(
        name=gate_name,
        code=f"{ref_key}_{code_suffix}",
        status=status,
        layer=layer,
        phase="quality_evidence",
        message=f"{pass_message} Runtime-owned {ref_key} is missing.",
        evidence_ref=None,
        next_action=next_action,
        blocking=status == "fail",
        operator_diagnostic=(
            _operator_diagnostic_from_quality_payload(
                {
                    "name": gate_name,
                    "code": f"{ref_key}_{code_suffix}",
                    "layer": layer,
                    "phase": "quality_evidence",
                    "message": f"{pass_message} Runtime-owned {ref_key} is missing.",
                    "owner": "team-runtime",
                    "upstream_missing_input": ref_key,
                    "downstream_impact": (
                        "Readiness, approval, and publication projections remain closed."
                    ),
                    "next_diagnostic_command": (
                        "uv run pytest tests/unit/runtime/quality/test_scorecard.py -q"
                    ),
                },
                authoritative_runtime_state=record.state,
                fallback_phase="quality_evidence",
                job_id=record.job_id,
            )
            if status == "fail"
            else None
        ),
    )


def _enforce_runtime_quality_refs(
    *,
    record: ControlJobRecord,
    gates: list[ControlQualityGate],
    failures: list[ControlQualityFailure],
) -> tuple[list[ControlQualityGate], list[ControlQualityFailure]]:
    if record.state != "completed":
        return gates, failures

    updated_gates = list(gates)
    by_name = {gate.name: index for index, gate in enumerate(updated_gates)}
    for spec in _RUNTIME_QUALITY_REF_GATES:
        gate_name = str(spec["gate_name"])
        current_gate = updated_gates[by_name[gate_name]] if gate_name in by_name else None
        if current_gate is not None and current_gate.status != "pass":
            continue
        missing_gate = _runtime_quality_ref_missing_gate(
            record=record,
            ref_key=str(spec["ref_key"]),
            gate_name=gate_name,
            layer=str(spec["layer"]),
            pass_message=str(spec["pass_message"]),
        )
        if missing_gate is None:
            continue
        if gate_name in by_name:
            updated_gates[by_name[gate_name]] = missing_gate
        else:
            by_name[gate_name] = len(updated_gates)
            updated_gates.append(missing_gate)

    updated_failures = _blocking_failures_from_gates(updated_gates)
    if not updated_failures:
        updated_failures = failures
    return updated_gates, updated_failures


def _blocking_failures_from_gates(
    gates: list[ControlQualityGate],
) -> list[ControlQualityFailure]:
    return [
        ControlQualityFailure(
            gate=gate.name,
            code=gate.code or gate.name,
            layer=gate.layer,
            phase=gate.phase,
            message=gate.message,
            evidence_ref=gate.evidence_ref,
            next_action=gate.next_action,
            operator_diagnostic=gate.operator_diagnostic,
        )
        for gate in gates
        if gate.blocking and gate.status == "fail"
    ]


def _derive_quality_summary(
    record: ControlJobRecord,
) -> tuple[str | None, list[ControlQualityGate], list[ControlQualityFailure]]:
    scorecard = _quality_scorecard_payload(record.progress)
    if scorecard is not None:
        evidence_refs = scorecard.get("evidence_refs")
        if not isinstance(evidence_refs, Mapping):
            evidence_refs = {}
        quality_scorecard_ref = _string_or_none(
            scorecard.get("quality_scorecard_ref")
            or scorecard.get("scorecard_ref")
            or evidence_refs.get("quality_scorecard")
        )
        quality_evidence_bundle_path = _string_or_none(
            scorecard.get("quality_evidence_bundle_path")
            or scorecard.get("evidence_bundle_path")
            or record.progress.get("quality_evidence_bundle_path")
            or record.progress.get("evidence_bundle_path")
        )
        raw_gates = scorecard.get("quality_gates")
        raw_gates = raw_gates if isinstance(raw_gates, list) else []
        gates = [
            gate
            for gate in (
                _coerce_quality_gate(
                    item,
                    record=record,
                    quality_scorecard_ref=quality_scorecard_ref,
                    quality_evidence_bundle_path=quality_evidence_bundle_path,
                )
                for item in raw_gates
            )
            if gate is not None
        ]
        raw_failures = scorecard.get("blocking_quality_failures")
        raw_failures = raw_failures if isinstance(raw_failures, list) else []
        failures = [
            failure
            for failure in (
                _coerce_quality_failure(
                    item,
                    record=record,
                    quality_scorecard_ref=quality_scorecard_ref,
                    quality_evidence_bundle_path=quality_evidence_bundle_path,
                )
                for item in raw_failures
            )
            if failure is not None
        ]
        if not failures:
            failures = _blocking_failures_from_gates(gates)
        gates, failures = _enforce_runtime_quality_refs(
            record=record,
            gates=gates,
            failures=failures,
        )
        quality_status = _status_or_none(scorecard.get("quality_status"))
        if failures:
            quality_status = "fail"
        elif any(gate.status == "warn" for gate in gates) and not (
            record.effective_execution_profile in _SERIOUS_EXECUTION_PROFILES
            and quality_status not in {None, "pass", "warn"}
        ):
            quality_status = "warn"
        elif quality_status is None:
            if failures:
                quality_status = "fail"
            elif any(gate.status == "warn" for gate in gates):
                quality_status = "warn"
            elif gates:
                quality_status = "pass"
        return quality_status, gates, failures

    if record.state == "completed":
        gate = _quality_evidence_missing_gate(record)
        return "fail", [gate], _blocking_failures_from_gates([gate])
    return None, [], []


def _derive_quality_refs(record: ControlJobRecord) -> tuple[str | None, str | None]:
    scorecard = _quality_scorecard_payload(record.progress)
    if scorecard is None:
        return None, None
    evidence_refs = scorecard.get("evidence_refs")
    if not isinstance(evidence_refs, Mapping):
        evidence_refs = {}
    quality_scorecard_ref = _string_or_none(
        scorecard.get("quality_scorecard_ref")
        or scorecard.get("scorecard_ref")
        or evidence_refs.get("quality_scorecard")
    )
    quality_evidence_bundle_path = _string_or_none(
        scorecard.get("quality_evidence_bundle_path")
        or scorecard.get("evidence_bundle_path")
        or record.progress.get("quality_evidence_bundle_path")
        or record.progress.get("evidence_bundle_path")
    )
    return quality_scorecard_ref, quality_evidence_bundle_path


def _derive_operator_diagnostic(
    *,
    record: ControlJobRecord,
    failure: ControlFailureEnvelope | None,
    quality_gates: list[ControlQualityGate],
    blocking_quality_failures: list[ControlQualityFailure],
) -> OperatorDiagnostic | None:
    raw_diagnostic = record.progress.get("operator_diagnostic")
    if isinstance(raw_diagnostic, Mapping):
        try:
            return OperatorDiagnostic.model_validate(raw_diagnostic)
        except Exception:
            raw_diagnostic = None
    if failure is not None and failure.operator_diagnostic is not None:
        return failure.operator_diagnostic
    for failure_item in blocking_quality_failures:
        if failure_item.operator_diagnostic is not None:
            return failure_item.operator_diagnostic
    for gate in quality_gates:
        if gate.operator_diagnostic is not None:
            return gate.operator_diagnostic
    return None


def _coerce_control_job_kind(value: Any) -> ControlJobKind:
    normalized = str(value or "").strip()
    if normalized not in _CONTROL_JOB_KINDS:
        raise ValueError(f"Unsupported control job kind: {normalized!r}")
    return cast(ControlJobKind, normalized)


def _coerce_control_job_state(value: Any) -> ControlJobState:
    normalized = str(value or "").strip()
    if normalized not in _CONTROL_JOB_STATES:
        raise ValueError(f"Unsupported control job state: {normalized!r}")
    return cast(ControlJobState, normalized)


def _coerce_execution_profile(value: Any) -> ExecutionProfile:
    normalized = str(value or "").strip()
    if normalized not in _EXECUTION_PROFILES:
        raise ValueError(f"Unsupported execution profile: {normalized!r}")
    return cast(ExecutionProfile, normalized)


def _lease_eligibility(
    now: datetime, profile: ExecutionProfile | None
) -> tuple[str, tuple[str | None, ...]]:
    """Constrain both fresh and expired attempts before ordering or taking a row lock."""
    if profile is None:
        return _LEASE_ELIGIBLE_CONTROL_JOB, (_iso(now),)
    if profile not in _EXECUTION_PROFILES:
        raise ValueError("Unsupported worker execution profile")
    return (
        f"({_LEASE_ELIGIBLE_CONTROL_JOB}) AND effective_profile = ?",
        (_iso(now), profile),
    )


def _coerce_optional_execution_profile(value: Any) -> ExecutionProfile | None:
    if value is None:
        return None
    return _coerce_execution_profile(value)


@dataclass(frozen=True)
class ControlJobRecord:
    """Represent one durable background job and its execution/profile metadata."""

    job_id: str
    kind: ControlJobKind
    state: ControlJobState
    run_id: str | None
    pipeline_id: str | None
    requested_execution_profile: ExecutionProfile | None
    effective_execution_profile: ExecutionProfile
    policy_flags: dict[str, Any]
    capability_manifest_ref: str | None
    payload_ref: str | None
    submitted_by: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    lease_owner: str | None
    lease_expires_at: datetime | None
    attempt: int
    error_message: str | None
    progress: dict[str, Any]
    method_execution_selection: dict[str, Any] | None = None

    def same_execution_inputs(self, other: object) -> bool:
        """Compare stable job execution inputs while excluding live telemetry.

        A current manifest pointer and lease expiration can change while the
        same admitted job is running. The creation-time manifest is compared
        by ``ControlJobExecutionAdmission``; this method keeps the job's
        profile, policy, payload, scope-linked identity, and fencing identity
        stable without treating lease renewal, progress, or diagnostics as a
        new execution.
        """
        if type(other) is not ControlJobRecord:
            return False
        return (
            self.job_id == other.job_id
            and self.kind == other.kind
            and self.state == other.state
            and self.run_id == other.run_id
            and self.pipeline_id == other.pipeline_id
            and self.requested_execution_profile == other.requested_execution_profile
            and self.effective_execution_profile == other.effective_execution_profile
            and _json_values_equal_strict(self.policy_flags, other.policy_flags)
            and self.payload_ref == other.payload_ref
            and self.submitted_by == other.submitted_by
            and self.created_at == other.created_at
            and self.started_at == other.started_at
            and self.finished_at == other.finished_at
            and self.lease_owner == other.lease_owner
            and self.attempt == other.attempt
            and _json_values_equal_strict(
                self.method_execution_selection,
                other.method_execution_selection,
            )
        )

    def to_response(self, *, request_id: str | None = None) -> ControlJobResponse:
        """Convert a durable row snapshot into the public `ControlJobResponse` contract."""
        manifest_ref = None
        if self.capability_manifest_ref:
            manifest_ref = ArtifactRef(
                artifact_id=ArtifactID.model_validate(self.capability_manifest_ref),
                kind="runtime.capability_manifest",
                media_type="application/json",
            )
        quality_status, quality_gates, blocking_quality_failures = _derive_quality_summary(self)
        quality_scorecard_ref, quality_evidence_bundle_path = _derive_quality_refs(self)
        failure = _derive_failure_envelope(self)
        projection_shape = build_control_job_projection_shape(
            record=self,
            quality_status=quality_status,
            quality_scorecard_ref=quality_scorecard_ref,
            quality_gates=quality_gates,
            blocking_quality_failures=blocking_quality_failures,
        )
        projection_operator_diagnostic = projection_shape.pop("operator_diagnostic", None)
        operator_diagnostic = projection_operator_diagnostic or _derive_operator_diagnostic(
            record=self,
            failure=failure,
            quality_gates=quality_gates,
            blocking_quality_failures=blocking_quality_failures,
        )
        return ControlJobResponse(
            meta=ApiMeta(request_id=request_id or "control-job"),
            job_id=self.job_id,
            kind=self.kind,
            state=self.state,
            run_id=self.run_id,
            pipeline_id=self.pipeline_id,
            requested_execution_profile=self.requested_execution_profile,
            effective_execution_profile=self.effective_execution_profile,
            capability_manifest_ref=manifest_ref,
            submitted_at=self.created_at,
            started_at=self.started_at,
            finished_at=self.finished_at,
            error_message=self.error_message,
            cancellation_disposition=("publication_fenced" if self.state == "cancelled" else None),
            physical_stop_status=("not_established" if self.state == "cancelled" else None),
            failure=failure,
            execution_status=self.state,
            quality_status=quality_status,
            quality_scorecard_ref=quality_scorecard_ref,
            **projection_shape,
            quality_evidence_bundle_path=quality_evidence_bundle_path,
            quality_gates=quality_gates,
            blocking_quality_failures=blocking_quality_failures,
            operator_diagnostic=operator_diagnostic,
            progress={
                key: value for key, value in self.progress.items() if key != "nl_candidate_pause"
            },
            runtime_quality_artifact_refs=self.progress.get(
                "runtime_quality_artifact_refs",
                {},
            ),
        )


def _control_job_outbox_identity_envelope(
    record: ControlJobRecord,
) -> dict[str, str | None]:
    """Project the producer-owned identity envelope from one durable job row."""
    return {
        "job_id": record.job_id,
        "job_kind": record.kind,
        "run_id": record.run_id,
        "pipeline_id": record.pipeline_id,
        "effective_execution_profile": record.effective_execution_profile,
    }


@dataclass(frozen=True)
class ControlWorkerLeaseRecord:
    """Report one worker heartbeat/lease row exposed by control-plane diagnostics."""

    worker_id: str
    state: str
    backend: str | None
    active_job_id: str | None
    metadata: dict[str, Any]
    heartbeat_at: datetime
    lease_expires_at: datetime
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ControlPreAdmissionAttemptEventRecord:
    """Represent one immutable pre-admission attempt observation."""

    event_id: str
    sequence: int
    event_type: ControlPreAdmissionAttemptStatus
    observed_at: datetime
    producer_event_ids: tuple[str, ...]
    producer_event_observation: ProducerCallState
    producer_no_call_reason: NoCallReason | None
    failure_code: str | None
    job_id: str | None


@dataclass(frozen=True)
class ControlPreAdmissionAttemptRecord:
    """Represent one immutable launch intent and its latest durable observation."""

    attempt_id: str
    intent_sha256: str
    intent_binding: dict[str, Any]
    producer_run_binding: dict[str, Any] | None
    idempotency_key_sha256: str | None
    request_id: str
    run_id: str
    candidate_job_id: str
    job_id: str | None
    tenant_id: str | None
    cell_id: str | None
    actor_subject: str | None
    effective_execution_profile: str
    status: ControlPreAdmissionAttemptStatus
    producer_event_ids: tuple[str, ...]
    producer_event_observation: ProducerCallState
    producer_no_call_reason: NoCallReason | None
    failure_code: str | None
    created_at: datetime
    updated_at: datetime
    history: tuple[ControlPreAdmissionAttemptEventRecord, ...]
    shared_owner: RuntimeOperationIntentRecord


class ControlPreAdmissionIdempotencyConflictError(RuntimeError):
    """Report reuse of one client key for a different immutable intent."""

    def __init__(self, attempt_id: str) -> None:
        self.attempt_id = attempt_id
        super().__init__("control_pre_admission_idempotency_intent_conflict")


@dataclass(frozen=True)
class ControlOutboxRecord:
    """Represent one deduplicated durable outbox event awaiting publication."""

    event_id: str
    topic: str
    event_key: str | None
    state: str
    job_id: str | None
    run_id: str | None
    payload: dict[str, Any]
    created_at: datetime
    published_at: datetime | None
    attempt: int
    error_message: str | None


@dataclass(frozen=True)
class ControlJobExecutionScope:
    """Carry tenant/cell and actor identity admitted by one job-created event."""

    status: ExecutionScopeStatus
    tenant_id: str | None
    cell_id: str | None
    actor_subject: str | None
    actor_authenticated: bool
    actor_roles: tuple[str, ...]


@dataclass(frozen=True)
class ControlJobExecutionAdmission:
    """Bind one live leased job to its immutable creation-time execution scope."""

    job: ControlJobRecord
    scope: ControlJobExecutionScope
    admission_capability_manifest_ref: str | None
    attempt: int
    manifest_pointer_state: ManifestPointerState

    def same_execution_identity(self, other: object) -> bool:
        """Compare immutable execution identity across fresh lease reads.

        Callers must obtain each admission through
        ``current_execution_job_admission`` so the persisted SQL lease is
        revalidated on every read. Renewable lease expiration, worker
        progress, diagnostics, the mutable current manifest pointer, and its
        derived pointer state are deliberately excluded. The admitted
        creation scope and creation-time capability manifest remain bound.
        """
        if type(other) is not ControlJobExecutionAdmission:
            return False
        return (
            self.job.same_execution_inputs(other.job)
            and self.scope == other.scope
            and self.attempt == self.job.attempt == other.attempt == other.job.attempt
            and self.admission_capability_manifest_ref == other.admission_capability_manifest_ref
        )

    def matches_job_record(self, other: object) -> bool:
        """Match a worker-supplied job to this fresh creation-scoped admission."""
        return (
            type(other) is ControlJobRecord
            and self.job.same_execution_inputs(other)
            and self.attempt == self.job.attempt == other.attempt
        )


@dataclass(frozen=True)
class _ControlJobLifecycleSourceEventRecord:
    """Reconcile one persisted lifecycle event row and its exact stored payload."""

    event_id: int
    job_id: str
    event_type: str
    payload: dict[str, Any]
    created_at: datetime
    payload_sha256: str


@dataclass(frozen=True, slots=True)
class _PreparedWorkflowLaunchPublication:
    """Carry the owned intent and original response into ordinary SQL admission."""

    key: RuntimeOperationIntentKey
    owner_token: str
    result_json: str

    def response(self) -> RunLaunchResponse:
        return RunLaunchResponse.model_validate_json(self.result_json, strict=True)

    def creation_binding(self) -> dict[str, str]:
        return _workflow_launch_binding(self.key, self.result_json)


def _workflow_launch_binding(key: RuntimeOperationIntentKey, result_json: str) -> dict[str, str]:
    return {
        "purpose": key.purpose,
        "intent_id": key.intent_id,
        "body_sha256": key.body_sha256,
        "result_sha256": hashlib.sha256(result_json.encode("utf-8")).hexdigest(),
    }


def _workflow_launch_scope_matches(
    key: RuntimeOperationIntentKey, scope: ControlJobExecutionScope
) -> bool:
    return (
        scope.status == "established"
        and scope.actor_authenticated is True
        and scope.tenant_id == key.tenant_id
        and scope.cell_id == key.cell_id
        and scope.actor_subject is not None
        and hashlib.sha256(scope.actor_subject.encode("utf-8")).hexdigest()
        == key.actor_subject_sha256
    )


@dataclass(frozen=True)
class _ControlJobExecutionLifecycleProof:
    """Bind one worker attempt to its persisted lifecycle event under a store transaction."""

    record: ControlJobRecord
    proof_phase: Literal["job_admission", "running", "completed", "failed"]
    worker_id: str | None
    attempt: int | None
    source_event: _ControlJobLifecycleSourceEventRecord


@dataclass(frozen=True)
class ControlDiagnosticEventRecord:
    """Represent one durable append-only runtime diagnostic event record."""

    row_id: int
    event: DiagnosticEvent
    payload_ref: str | None
    payload_inline: dict[str, Any] | None
    payload_sha256: str | None
    created_at: datetime


class ControlJobLeaseLostError(RuntimeError):
    """Raised when a worker attempts to write outside its live job lease."""


class _ControlJobDispatchStoppedError(Exception):
    """Roll back a claim whose dispatcher stopped before commit."""


class ControlJobCancellationConflictError(ControlJobLeaseLostError):
    """A cancellation request's optimistic identity conflicts with durable job state.

    This excludes worker publication lease loss and post-write integrity failures.
    """


class ControlJobExecutionAdmissionError(RuntimeError):
    """Raised when a leased job's creation record cannot establish its identity."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _unknown_control_job_execution_scope() -> ControlJobExecutionScope:
    return ControlJobExecutionScope(
        status="not_established",
        tenant_id=None,
        cell_id=None,
        actor_subject=None,
        actor_authenticated=False,
        actor_roles=(),
    )


def _control_job_execution_scope_from_event(
    payload: dict[str, Any],
) -> ControlJobExecutionScope:
    if "execution_scope" not in payload:
        return _unknown_control_job_execution_scope()
    raw = payload.get("execution_scope")
    if not isinstance(raw, dict) or set(raw) != _CONTROL_EXECUTION_SCOPE_KEYS:
        raise ControlJobExecutionAdmissionError("control_job_execution_scope_malformed")
    if raw.get("schema_version") != _CONTROL_EXECUTION_SCOPE_SCHEMA_VERSION:
        raise ControlJobExecutionAdmissionError("control_job_execution_scope_malformed")
    status = raw.get("status")
    tenant_id = raw.get("tenant_id")
    cell_id = raw.get("cell_id")
    actor_subject = raw.get("actor_subject")
    actor_authenticated = raw.get("actor_authenticated")
    actor_roles = raw.get("actor_roles")
    if (
        not isinstance(status, str)
        or status not in {"established", "not_established"}
        or (tenant_id is not None and not isinstance(tenant_id, str))
        or (cell_id is not None and not isinstance(cell_id, str))
        or (actor_subject is not None and not isinstance(actor_subject, str))
        or type(actor_authenticated) is not bool
        or not isinstance(actor_roles, list)
        or any(not isinstance(role, str) for role in actor_roles)
    ):
        raise ControlJobExecutionAdmissionError("control_job_execution_scope_malformed")
    if status == "not_established":
        if (
            tenant_id is not None
            or cell_id is not None
            or actor_subject is not None
            or actor_authenticated
            or actor_roles
        ):
            raise ControlJobExecutionAdmissionError("control_job_execution_scope_malformed")
        return _unknown_control_job_execution_scope()

    identities = (tenant_id, cell_id, actor_subject)
    if (
        any(
            value is None
            or not value
            or value != value.strip()
            or value.casefold() in _CONTROL_EXECUTION_SCOPE_SENTINELS
            for value in identities
        )
        or not actor_authenticated
    ):
        raise ControlJobExecutionAdmissionError("control_job_execution_scope_incomplete")
    if any(not role or role != role.strip() for role in actor_roles) or actor_roles != sorted(
        set(actor_roles)
    ):
        raise ControlJobExecutionAdmissionError("control_job_execution_scope_malformed")
    return ControlJobExecutionScope(
        status="established",
        tenant_id=tenant_id,
        cell_id=cell_id,
        actor_subject=actor_subject,
        actor_authenticated=True,
        actor_roles=tuple(actor_roles),
    )


@dataclass(frozen=True)
class AcquisitionActionHeadRecord:
    """Pointer-only durable head for one acquisition action generation."""

    tenant_id: str
    cell_id: str
    run_id: str
    source_job_id: str
    route_id: str
    action_generation: int
    head_generation: int
    receipt_ref: str
    receipt_sha256: str
    durable_event_id: str
    coarse_phase: str
    receipt_phase: str
    recovery_state: str
    job_id: str
    predecessor_receipt_ref: str | None
    created_at: datetime

    evaluation_frontier_before_ref: str | None = None
    evaluation_frontier_ref: str | None = None
    receipt_manifest_profile_sha256: str | None = None


@dataclass(frozen=True)
class NativeAcquisitionCustodyRecoveryRecord:
    """One explicit Native recovery request bound to its immutable failed attempt."""

    event: _ControlJobLifecycleSourceEventRecord
    failed_attempt: int | None
    recovery_attempt: int
    head: AcquisitionActionHeadRecord
    payload_ref: str
    execution_scope: ControlJobExecutionScope
    settled_draft: NativeSettledDraftRecovery | None = None
    failed_lease_started_at: datetime | None = None
    approval_expires_at: int | None = None
    interrupted_attempt: int | None = None
    n4_recovery: NativeSettledN4Recovery | None = None


@dataclass(frozen=True)
class PendingAcquisitionActionAuthorizationCAS:
    """Compare-and-swap identity for refreshing a pending acquisition authorization."""

    expected_job_attempt: int
    expected_payload_ref: str
    expected_submitted_by: str
    step_up_expires_at: int | None = None


@dataclass(frozen=True)
class _PreparedAcquisitionActionHeadPublication:
    """SQL-ready publication for a verified requested acquisition phase.

    The phase artifact and event are prepared and reconciled before job creation.
    This value carries only the checked pointers and request binding needed to
    advance the existing action head in the same SQL transaction as the job.
    """

    tenant_id: str
    cell_id: str
    run_id: str
    source_job_id: str
    route_id: str
    action_generation: int
    job_id: str
    action_kind: Literal[
        "runtime.evidence.acquisition.candidate_experiment.execute",
        "runtime.evidence.candidate_experiment.reuse",
    ]
    request_json: str
    decision_ref: str
    payload_ref: str | None
    receipt_ref: str
    receipt_sha256: str
    receipt_manifest_profile_sha256: str
    durable_event_id: str
    coarse_phase: str
    receipt_phase: Literal["requested"]
    recovery_state: str
    predecessor_receipt_ref: str | None
    expected_head_generation: int = 0
    expected_previous_terminal_ref: str | None = None
    expected_previous_terminal_manifest_profile_sha256: str | None = None
    step_up_expires_at: int | None = None


@dataclass(frozen=True, slots=True)
class _PreparedDecisionMonitoringJobPublication:
    """Bind one queued monitoring job to its checked lifecycle owner record."""

    tenant_id: str
    cell_id: str | None
    run_id: str
    lifecycle_job_id: str
    job_id: str
    packet_ref: str
    consent_ref: str
    contract_ref: str
    cost_assessment_ref: str
    lifecycle_job_digest: str
    payload_ref: str | None

    def creation_binding(self) -> dict[str, str | None]:
        """Return the complete stable identity copied into the creation event."""
        return {
            "tenant_id": self.tenant_id,
            "cell_id": self.cell_id,
            "run_id": self.run_id,
            "lifecycle_job_id": self.lifecycle_job_id,
            "job_id": self.job_id,
            "packet_ref": self.packet_ref,
            "consent_ref": self.consent_ref,
            "contract_ref": self.contract_ref,
            "cost_assessment_ref": self.cost_assessment_ref,
            "lifecycle_job_digest": self.lifecycle_job_digest,
            "payload_ref": self.payload_ref,
        }


@dataclass(frozen=True)
class AcquisitionEvaluationFrontierKey:
    """Owner-resolved identity for one candidate/task evaluation selector."""

    tenant_id: str
    cell_id: str
    source_job_id: str
    design_problem_ref: str
    candidate_id: str


@dataclass(frozen=True)
class AcquisitionEvaluationFrontierValue:
    """Content-bound selected evaluation admitted by its source owner."""

    selected_evaluation_witness_ref: str
    selected_evaluation_content_hash: str
    basis_ref: str | None = None
    basis_content_hash: str | None = None
    decision_ref: str | None = None


@dataclass(frozen=True)
class AcquisitionEvaluationFrontierCAS:
    """Expected frontier revision plus optional new selected evaluation."""

    key: AcquisitionEvaluationFrontierKey
    expected_revision: int
    expected_frontier_ref: str | None
    replacement: AcquisitionEvaluationFrontierValue | None


@dataclass(frozen=True)
class AcquisitionEvaluationFrontierRecord:
    """Immutable historical selector version returned by ControlPlaneStore."""

    key: AcquisitionEvaluationFrontierKey
    revision: int
    selected_evaluation_witness_ref: str
    selected_evaluation_content_hash: str
    basis_ref: str | None
    basis_content_hash: str | None
    decision_ref: str | None
    frontier_ref: str


@dataclass(frozen=True)
class GenericModelInputEvaluationFrontierKey:
    """Stable subject identity for the separate Generic ProgramGraph frontier."""

    tenant_id: str
    cell_id: str
    source_job_id: str
    design_problem_ref: str
    candidate_id: str
    family: Literal["generic_program_graph"] = "generic_program_graph"


@dataclass(frozen=True)
class GenericModelInputEvaluationFrontierValue:
    """Selected original Generic N5 evaluation and the basis that retained it."""

    basis_ref: ArtifactRef
    basis_content_hash: str
    selected_evaluation: GenericModelInputSelectedEvaluation | GenericModelInputInitialEvaluation
    selection_decision_ref: ArtifactRef

    @property
    def selected_evaluation_content_hash(self) -> str:
        """Return the canonical hash over exact selected refs and profiles."""
        return _generic_model_input_selected_hash(self.selected_evaluation)


@dataclass(frozen=True)
class GenericModelInputEvaluationFrontierCAS:
    """Compare a Generic frontier and bind one current-use decision atomically."""

    key: GenericModelInputEvaluationFrontierKey
    expected_revision: int
    expected_frontier_ref: str | None
    action_job_id: str
    decision_ref: ArtifactRef
    decision: GenericModelInputEvaluationDecisionV1
    current_basis: GenericModelInputEvaluationBasisV1
    replacement_basis: GenericModelInputEvaluationBasisV1 | None
    replacement: GenericModelInputEvaluationFrontierValue | None


@dataclass(frozen=True)
class GenericModelInputInitialFrontierCAS:
    """Seed a completed ordinary observation without creating an action use."""

    key: GenericModelInputEvaluationFrontierKey
    decision_ref: ArtifactRef
    decision: GenericModelInputInitialEvaluationDecision
    basis: GenericModelInputInitialEvaluationBasis


@dataclass(frozen=True)
class GenericModelInputEvaluationFrontierRecord:
    """Immutable version of one selected Generic model-input evaluation."""

    key: GenericModelInputEvaluationFrontierKey
    revision: int
    basis_ref: ArtifactRef
    basis_content_hash: str
    selected_evaluation: GenericModelInputSelectedEvaluation | GenericModelInputInitialEvaluation
    selected_evaluation_content_hash: str
    selection_decision_ref: ArtifactRef
    frontier_ref: str


@dataclass(frozen=True)
class GenericModelInputEvaluationUseRecord:
    """Current action decision linked to the exact retained frontier version."""

    key: GenericModelInputEvaluationFrontierKey
    action_job_id: str
    run_id: str
    attempt: int
    decision_ref: ArtifactRef
    decision_content_hash: str
    current_basis_ref: ArtifactRef
    comparison_result: Literal["initial", "equivalent", "different", "not_established"]
    predicate_provenance: Literal["recomputed", "not_established"]
    frontier_revision: int
    frontier_ref: str | None


@dataclass(frozen=True)
class AcquisitionActionHeadFrontierCommit:
    """Action-head append and the exact shared frontier version selected with it."""

    head: AcquisitionActionHeadRecord
    frontier: AcquisitionEvaluationFrontierRecord


@dataclass(frozen=True)
class ControlDeadLetterRecord:
    """Represent one terminally failed control job requiring operator review."""

    job_id: str
    kind: ControlJobKind
    run_id: str | None
    pipeline_id: str | None
    attempt: int
    error_message: str
    failed_at: datetime
    acknowledged_at: datetime | None
    acknowledged_by: str | None


def _validate_acquisition_evaluation_frontier_key(
    key: AcquisitionEvaluationFrontierKey,
) -> None:
    if type(key) is not AcquisitionEvaluationFrontierKey:
        raise TypeError("acquisition_evaluation_frontier_key_untyped")
    identities = (key.tenant_id, key.cell_id, key.source_job_id, key.candidate_id)
    if any(type(value) is not str or not value or value != value.strip() for value in identities):
        raise ValueError("acquisition_evaluation_frontier_key_invalid")
    if not _is_sha256_ref(key.design_problem_ref):
        raise ValueError("acquisition_evaluation_frontier_design_problem_ref_invalid")


def _require_candidate_experiment_step_up_fresh(step_up_expires_at: int | None) -> None:
    """Refuse an expired explicit step-up deadline before durable SQL admission."""
    if step_up_expires_at is None:
        return
    if type(step_up_expires_at) is not int or step_up_expires_at <= 0:
        raise ValueError("candidate_experiment_step_up_expiry_invalid")
    if step_up_expires_at <= int(time.time()):
        raise ValueError("candidate_experiment_step_up_expired_before_admission")


class _NativeModelInputUseStepUpExpiredError(ValueError):
    """The exact holder proof cannot authorize this Native queue admission."""


def _require_native_model_input_use_step_up_fresh(expires_at: int | None) -> None:
    if type(expires_at) is not int or expires_at <= int(time.time()):
        raise _NativeModelInputUseStepUpExpiredError(
            "native_model_input_use_step_up_expired_before_admission"
        )


def _validate_pending_acquisition_action_authorization_cas(
    cas: PendingAcquisitionActionAuthorizationCAS,
) -> None:
    if type(cas) is not PendingAcquisitionActionAuthorizationCAS:
        raise TypeError("pending_acquisition_action_authorization_cas_untyped")
    if type(cas.expected_job_attempt) is not int or cas.expected_job_attempt < 0:
        raise ValueError("pending_acquisition_action_authorization_attempt_invalid")
    if any(
        type(value) is not str or not value or value != value.strip()
        for value in (cas.expected_payload_ref, cas.expected_submitted_by)
    ):
        raise ValueError("pending_acquisition_action_authorization_identity_invalid")


def _validate_acquisition_evaluation_frontier_value(
    value: AcquisitionEvaluationFrontierValue,
) -> None:
    if type(value) is not AcquisitionEvaluationFrontierValue:
        raise TypeError("acquisition_evaluation_frontier_value_untyped")
    if not _is_sha256_ref(value.selected_evaluation_witness_ref) or not _is_sha256_ref(
        value.selected_evaluation_content_hash
    ):
        raise ValueError("acquisition_evaluation_frontier_witness_invalid")
    if (value.basis_ref is None) != (value.basis_content_hash is None):
        raise ValueError("acquisition_evaluation_frontier_basis_binding_incomplete")
    if value.basis_ref is not None and (
        not _is_sha256_ref(value.basis_ref) or not _is_sha256_ref(value.basis_content_hash)
    ):
        raise ValueError("acquisition_evaluation_frontier_basis_invalid")
    if value.decision_ref is not None and not _is_sha256_ref(value.decision_ref):
        raise ValueError("acquisition_evaluation_frontier_decision_ref_invalid")


def _validate_acquisition_evaluation_frontier_cas(
    frontier_cas: AcquisitionEvaluationFrontierCAS,
    *,
    require_replacement: bool = False,
) -> None:
    if type(frontier_cas) is not AcquisitionEvaluationFrontierCAS:
        raise TypeError("acquisition_evaluation_frontier_cas_untyped")
    _validate_acquisition_evaluation_frontier_key(frontier_cas.key)
    if type(frontier_cas.expected_revision) is not int or frontier_cas.expected_revision < 0:
        raise ValueError("acquisition_evaluation_frontier_revision_invalid")
    if frontier_cas.expected_revision == 0:
        if frontier_cas.expected_frontier_ref is not None:
            raise ValueError("acquisition_evaluation_frontier_expected_ref_invalid")
    elif not _is_sha256_ref(frontier_cas.expected_frontier_ref):
        raise ValueError("acquisition_evaluation_frontier_expected_ref_invalid")
    if frontier_cas.replacement is not None:
        _validate_acquisition_evaluation_frontier_value(frontier_cas.replacement)
    elif require_replacement:
        raise ValueError("acquisition_evaluation_frontier_replacement_required")


def _acquisition_evaluation_frontier_ref(
    *,
    key: AcquisitionEvaluationFrontierKey,
    revision: int,
    value: AcquisitionEvaluationFrontierValue,
) -> str:
    payload = {
        "schema_version": "polisyos.control.acquisition_evaluation_frontier.v1",
        "tenant_id": key.tenant_id,
        "cell_id": key.cell_id,
        "source_job_id": key.source_job_id,
        "design_problem_ref": key.design_problem_ref,
        "candidate_id": key.candidate_id,
        "revision": revision,
        "selected_evaluation_witness_ref": value.selected_evaluation_witness_ref,
        "selected_evaluation_content_hash": value.selected_evaluation_content_hash,
        "basis_ref": value.basis_ref,
        "basis_content_hash": value.basis_content_hash,
        "decision_ref": value.decision_ref,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _acquisition_evaluation_frontier_record(
    *,
    key: AcquisitionEvaluationFrontierKey,
    revision: int,
    value: AcquisitionEvaluationFrontierValue,
) -> AcquisitionEvaluationFrontierRecord:
    return AcquisitionEvaluationFrontierRecord(
        key=key,
        revision=revision,
        selected_evaluation_witness_ref=value.selected_evaluation_witness_ref,
        selected_evaluation_content_hash=value.selected_evaluation_content_hash,
        basis_ref=value.basis_ref,
        basis_content_hash=value.basis_content_hash,
        decision_ref=value.decision_ref,
        frontier_ref=_acquisition_evaluation_frontier_ref(
            key=key,
            revision=revision,
            value=value,
        ),
    )


def _validate_generic_model_input_frontier_key(
    key: GenericModelInputEvaluationFrontierKey,
) -> None:
    if type(key) is not GenericModelInputEvaluationFrontierKey:
        raise TypeError("generic_model_input_frontier_key_untyped")
    if key.family != "generic_program_graph":
        raise ValueError("generic_model_input_frontier_family_invalid")
    identities = (key.tenant_id, key.cell_id, key.source_job_id, key.candidate_id)
    if any(type(value) is not str or not value or value != value.strip() for value in identities):
        raise ValueError("generic_model_input_frontier_key_invalid")
    if not _is_sha256_ref(key.design_problem_ref):
        raise ValueError("generic_model_input_frontier_design_problem_ref_invalid")


def _generic_model_input_frontier_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _generic_model_input_selected_hash(selected: Any) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            _generic_model_input_frontier_json(selected.model_dump(mode="json")).encode("utf-8")
        ).hexdigest()
    )


def _validate_generic_model_input_frontier_value(
    value: GenericModelInputEvaluationFrontierValue,
) -> None:
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputEvaluationBasisV1,
        GenericModelInputEvaluationDecisionV1,
        GenericModelInputInitialEvaluation,
        GenericModelInputSelectedEvaluation,
    )

    if type(value) is not GenericModelInputEvaluationFrontierValue:
        raise TypeError("generic_model_input_frontier_value_untyped")
    if type(value.basis_ref) is not ArtifactRef or value.basis_ref.manifest_profile_sha256 is None:
        raise ValueError("generic_model_input_frontier_basis_ref_invalid")
    if type(value.selected_evaluation) not in {
        GenericModelInputSelectedEvaluation,
        GenericModelInputInitialEvaluation,
    }:
        raise TypeError("generic_model_input_frontier_selected_evaluation_untyped")
    if type(value.selection_decision_ref) is not ArtifactRef:
        raise TypeError("generic_model_input_frontier_selection_decision_ref_untyped")
    if (
        not _is_sha256_ref(value.basis_content_hash)
        or value.basis_ref.kind != GenericModelInputEvaluationBasisV1.ARTIFACT_KIND
        or value.selection_decision_ref.kind != GenericModelInputEvaluationDecisionV1.ARTIFACT_KIND
        or value.selection_decision_ref.manifest_profile_sha256 is None
        or not _is_sha256_ref(str(value.basis_ref.artifact_id))
        or not _is_sha256_ref(str(value.selection_decision_ref.artifact_id))
    ):
        raise ValueError("generic_model_input_frontier_value_binding_invalid")


def _validate_generic_model_input_frontier_cas(
    cas: GenericModelInputEvaluationFrontierCAS,
    *,
    action_job_id: str | None = None,
) -> None:
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputEvaluationBasisV1,
        GenericModelInputEvaluationDecisionV1,
    )

    if type(cas) is not GenericModelInputEvaluationFrontierCAS:
        raise TypeError("generic_model_input_frontier_cas_untyped")
    _validate_generic_model_input_frontier_key(cas.key)
    if type(cas.expected_revision) is not int or cas.expected_revision < 0:
        raise ValueError("generic_model_input_frontier_revision_invalid")
    if cas.expected_revision == 0:
        if cas.expected_frontier_ref is not None:
            raise ValueError("generic_model_input_frontier_expected_ref_invalid")
    elif not _is_sha256_ref(cas.expected_frontier_ref):
        raise ValueError("generic_model_input_frontier_expected_ref_invalid")
    if type(cas.action_job_id) is not str or not cas.action_job_id.strip():
        raise ValueError("generic_model_input_frontier_action_job_invalid")
    if action_job_id is not None and cas.action_job_id != action_job_id:
        raise ValueError("generic_model_input_frontier_action_job_mismatch")
    if type(cas.decision) is not GenericModelInputEvaluationDecisionV1:
        raise TypeError("generic_model_input_frontier_decision_untyped")
    if type(cas.current_basis) is not GenericModelInputEvaluationBasisV1:
        raise TypeError("generic_model_input_frontier_current_basis_untyped")
    if (
        cas.replacement_basis is not None
        and type(cas.replacement_basis) is not GenericModelInputEvaluationBasisV1
    ):
        raise TypeError("generic_model_input_frontier_replacement_basis_untyped")
    if type(cas.decision_ref) is not ArtifactRef:
        raise TypeError("generic_model_input_frontier_decision_ref_untyped")
    decision = cas.decision
    if (
        decision.action_job_id != cas.action_job_id
        or decision.tenant_id != cas.key.tenant_id
        or decision.cell_id != cas.key.cell_id
        or decision.source_job_id != cas.key.source_job_id
        or decision.design_problem_ref != cas.key.design_problem_ref
        or decision.candidate_id != cas.key.candidate_id
        or decision.expected_frontier_revision != cas.expected_revision
        or decision.expected_frontier_ref != cas.expected_frontier_ref
        or cas.decision_ref.kind != GenericModelInputEvaluationDecisionV1.ARTIFACT_KIND
        or decision.current_basis_ref.kind != GenericModelInputEvaluationBasisV1.ARTIFACT_KIND
        or decision.current_basis_ref.manifest_profile_sha256 is None
        or cas.current_basis.tenant_id != cas.key.tenant_id
        or cas.current_basis.cell_id != cas.key.cell_id
        or cas.current_basis.run_id != decision.run_id
        or cas.current_basis.source_job_id != cas.key.source_job_id
        or cas.current_basis.design_problem_ref != cas.key.design_problem_ref
        or cas.current_basis.design_problem_basis_ref != decision.design_problem_basis_ref
        or cas.current_basis.candidate_id != cas.key.candidate_id
        or cas.current_basis.action_job_id != cas.action_job_id
        or cas.current_basis.route_id != decision.route_id
        or cas.current_basis.semantic_successor_ref != decision.semantic_successor_ref
    ):
        raise ValueError("generic_model_input_frontier_decision_binding_mismatch")
    if cas.decision_ref.manifest_profile_sha256 is None or not _is_sha256_ref(
        str(cas.decision_ref.artifact_id)
    ):
        raise ValueError("generic_model_input_frontier_decision_ref_invalid")
    if cas.decision.decision_kind == "initial":
        if (
            cas.decision.comparison_result is not None
            or cas.decision.prior_basis_ref is not None
            or cas.decision.prior_evaluation is not None
            or cas.decision.predicate_provenance != "recomputed"
            or cas.expected_revision != 0
            or cas.expected_frontier_ref is not None
            or cas.current_basis.basis_role != "evaluated"
            or cas.current_basis.predicate_provenance != "recomputed"
            or cas.current_basis.evaluation is None
            or cas.current_basis.prospective_basis_ref is not None
            or cas.current_basis.comparison_decision_ref is not None
            or cas.replacement is None
            or cas.replacement_basis != cas.current_basis
        ):
            raise ValueError("generic_model_input_frontier_initial_selection_invalid")
    else:
        if (
            cas.decision.comparison_result is None
            or cas.current_basis.evaluation is not None
            or (
                cas.decision.comparison_result != "not_established"
                and cas.current_basis.basis_role != "prospective"
            )
            or (
                cas.decision.comparison_result == "not_established"
                and cas.current_basis.basis_role not in {"prospective", "blocked"}
            )
        ):
            raise ValueError("generic_model_input_frontier_comparison_result_required")
    if cas.replacement is not None:
        _validate_generic_model_input_frontier_value(cas.replacement)
        replacement_basis = cas.replacement_basis
        if replacement_basis is None:
            raise ValueError("generic_model_input_frontier_replacement_basis_required")
        if (
            cas.replacement.basis_content_hash != replacement_basis.content_hash
            or cas.replacement.selection_decision_ref != cas.decision_ref
            or replacement_basis.basis_role != "evaluated"
            or replacement_basis.predicate_provenance != "recomputed"
            or replacement_basis.evaluation != cas.replacement.selected_evaluation
            or replacement_basis.action_job_id != cas.action_job_id
            or replacement_basis.tenant_id != cas.key.tenant_id
            or replacement_basis.cell_id != cas.key.cell_id
            or replacement_basis.run_id != decision.run_id
            or replacement_basis.source_job_id != cas.key.source_job_id
            or replacement_basis.design_problem_ref != cas.key.design_problem_ref
            or replacement_basis.design_problem_basis_ref != decision.design_problem_basis_ref
            or replacement_basis.candidate_id != cas.key.candidate_id
            or replacement_basis.route_id != decision.route_id
            or replacement_basis.semantic_successor_ref != decision.semantic_successor_ref
            or replacement_basis.evaluation.action_job_id != cas.action_job_id
        ):
            raise ValueError("generic_model_input_frontier_replacement_binding_mismatch")
        if decision.decision_kind == "initial":
            if (
                cas.replacement_basis != cas.current_basis
                or cas.replacement.basis_ref != decision.current_basis_ref
                or replacement_basis.prospective_basis_ref is not None
                or replacement_basis.comparison_decision_ref is not None
            ):
                raise ValueError("generic_model_input_frontier_initial_selection_mismatch")
        elif (
            decision.comparison_result not in {"different", "not_established"}
            or cas.current_basis.basis_role != "prospective"
            or replacement_basis.prospective_basis_ref != decision.current_basis_ref
            or replacement_basis.comparison_decision_ref != cas.decision_ref
        ):
            raise ValueError("generic_model_input_frontier_replacement_basis_origin_mismatch")
    elif cas.replacement_basis is not None:
        raise ValueError("generic_model_input_frontier_unexpected_replacement_basis")
    elif decision.decision_kind == "initial" or decision.comparison_result == "different":
        raise ValueError("generic_model_input_frontier_replacement_required")
    elif decision.comparison_result == "equivalent" and (
        cas.current_basis.basis_role != "prospective" or cas.current_basis.evaluation is not None
    ):
        raise ValueError("generic_model_input_frontier_check_only_binding_mismatch")
    elif decision.comparison_result == "not_established" and (
        cas.current_basis.basis_role not in {"prospective", "blocked"}
        or cas.current_basis.evaluation is not None
    ):
        raise ValueError("generic_model_input_frontier_unknown_basis_binding_mismatch")


def _generic_model_input_initial_frontier_value(
    cas: GenericModelInputInitialFrontierCAS,
) -> GenericModelInputEvaluationFrontierValue:
    return GenericModelInputEvaluationFrontierValue(
        basis_ref=cas.decision.current_basis_ref,
        basis_content_hash=cas.basis.content_hash,
        selected_evaluation=cas.basis.initial_observation,
        selection_decision_ref=cas.decision_ref,
    )


def _validate_generic_model_input_initial_frontier_cas(
    cas: GenericModelInputInitialFrontierCAS,
    *,
    job_id: str,
) -> None:
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputInitialEvaluationBasis,
        GenericModelInputInitialEvaluationDecision,
    )

    if type(cas) is not GenericModelInputInitialFrontierCAS:
        raise TypeError("generic_initial_frontier_cas_untyped")
    _validate_generic_model_input_frontier_key(cas.key)
    if (
        type(cas.basis) is not GenericModelInputInitialEvaluationBasis
        or type(cas.decision) is not GenericModelInputInitialEvaluationDecision
    ):
        raise TypeError("generic_initial_frontier_records_untyped")
    # Revalidate hashes even if a caller used model_construct/copy.
    basis = GenericModelInputInitialEvaluationBasis.model_validate_json(cas.basis.model_dump_json())
    decision = GenericModelInputInitialEvaluationDecision.model_validate_json(
        cas.decision.model_dump_json()
    )
    if (
        type(cas.decision_ref) is not ArtifactRef
        or cas.key.source_job_id != job_id
        or basis.source_job_id != job_id
        or decision.source_job_id != job_id
        or basis.initial_observation != decision.initial_observation
        or (
            basis.tenant_id,
            basis.cell_id,
            basis.source_job_id,
            basis.design_problem_ref,
            basis.candidate_id,
        )
        != (
            cas.key.tenant_id,
            cas.key.cell_id,
            cas.key.source_job_id,
            cas.key.design_problem_ref,
            cas.key.candidate_id,
        )
        or (
            decision.tenant_id,
            decision.cell_id,
            decision.run_id,
            decision.design_problem_ref,
            decision.design_problem_basis_ref,
            decision.candidate_id,
        )
        != (
            basis.tenant_id,
            basis.cell_id,
            basis.run_id,
            basis.design_problem_ref,
            basis.design_problem_basis_ref,
            basis.candidate_id,
        )
        or basis.initial_observation.run_id != basis.run_id
    ):
        raise ValueError("generic_initial_frontier_subject_mismatch")
    _validate_generic_model_input_frontier_value(_generic_model_input_initial_frontier_value(cas))


def _generic_model_input_initial_projection(
    cas: GenericModelInputInitialFrontierCAS,
) -> dict[str, Any]:
    value = _generic_model_input_initial_frontier_value(cas)
    return {
        "schema_version": "polisyos.control.generic_initial_observation_checkpoint.v1",
        "family": cas.key.family,
        "subject_kind": "initial_observation",
        "source_job_id": cas.key.source_job_id,
        "design_problem_ref": cas.key.design_problem_ref,
        "candidate_id": cas.key.candidate_id,
        "basis_ref": value.basis_ref.model_dump(mode="json"),
        "basis_content_hash": value.basis_content_hash,
        "decision_ref": cas.decision_ref.model_dump(mode="json"),
        "decision_content_hash": cas.decision.content_hash,
        "selected_evaluation": value.selected_evaluation.model_dump(mode="json"),
        "frontier_revision": 1,
        "frontier_ref": _generic_model_input_frontier_ref(key=cas.key, revision=1, value=value),
        "observed_admission": False,
        "publication_authority": False,
    }


def _generic_model_input_frontier_ref(
    *,
    key: GenericModelInputEvaluationFrontierKey,
    revision: int,
    value: GenericModelInputEvaluationFrontierValue,
) -> str:
    payload = {
        "schema_version": "polisyos.control.generic_model_input_evaluation_frontier.v1",
        "family": key.family,
        "tenant_id": key.tenant_id,
        "cell_id": key.cell_id,
        "source_job_id": key.source_job_id,
        "design_problem_ref": key.design_problem_ref,
        "candidate_id": key.candidate_id,
        "revision": revision,
        "basis_ref": value.basis_ref.model_dump(mode="json"),
        "basis_content_hash": value.basis_content_hash,
        "selected_evaluation": value.selected_evaluation.model_dump(mode="json"),
        "selected_evaluation_content_hash": value.selected_evaluation_content_hash,
        "selection_decision_ref": value.selection_decision_ref.model_dump(mode="json"),
    }
    raw = _generic_model_input_frontier_json(payload).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _generic_model_input_frontier_record(
    *,
    key: GenericModelInputEvaluationFrontierKey,
    revision: int,
    value: GenericModelInputEvaluationFrontierValue,
) -> GenericModelInputEvaluationFrontierRecord:
    return GenericModelInputEvaluationFrontierRecord(
        key=key,
        revision=revision,
        basis_ref=value.basis_ref,
        basis_content_hash=value.basis_content_hash,
        selected_evaluation=value.selected_evaluation,
        selected_evaluation_content_hash=value.selected_evaluation_content_hash,
        selection_decision_ref=value.selection_decision_ref,
        frontier_ref=_generic_model_input_frontier_ref(
            key=key,
            revision=revision,
            value=value,
        ),
    )


def _generic_model_input_use_projection(
    cas: GenericModelInputEvaluationFrontierCAS,
) -> dict[str, Any]:
    revision = cas.expected_revision
    frontier_ref = cas.expected_frontier_ref
    if cas.replacement is not None:
        revision += 1
        frontier_ref = _generic_model_input_frontier_ref(
            key=cas.key,
            revision=revision,
            value=cas.replacement,
        )
    return _generic_model_input_checkpoint(
        family=cas.key.family,
        action_job_id=cas.action_job_id,
        decision_ref=cas.decision_ref,
        decision_content_hash=cas.decision.content_hash,
        current_basis_ref=cas.decision.current_basis_ref,
        replacement_basis_ref=cas.replacement.basis_ref if cas.replacement is not None else None,
        comparison_result="initial"
        if cas.decision.decision_kind == "initial"
        else cas.decision.comparison_result,
        predicate_provenance=cas.decision.predicate_provenance,
        revision=revision,
        frontier_ref=frontier_ref,
    )


def _generic_model_input_checkpoint(
    *,
    family: str,
    action_job_id: str,
    decision_ref: ArtifactRef,
    decision_content_hash: str,
    current_basis_ref: ArtifactRef,
    replacement_basis_ref: ArtifactRef | None,
    comparison_result: str,
    predicate_provenance: str,
    revision: int,
    frontier_ref: str | None,
) -> dict[str, Any]:
    """Render the same checkpoint from a proposed decision or independent SQL readback."""
    return {
        "schema_version": "polisyos.control.generic_model_input_use_checkpoint.v1",
        "family": family,
        "action_job_id": action_job_id,
        "decision_kind": "initial" if comparison_result == "initial" else "comparison",
        "decision_ref": decision_ref.model_dump(mode="json"),
        "decision_content_hash": decision_content_hash,
        "current_basis_ref": current_basis_ref.model_dump(mode="json"),
        "replacement_basis_ref": replacement_basis_ref.model_dump(mode="json")
        if replacement_basis_ref is not None
        else None,
        "comparison_result": comparison_result,
        "predicate_provenance": predicate_provenance,
        "frontier_revision": revision,
        "frontier_ref": frontier_ref,
    }


HumanDecisionReservationState = Literal[
    "reserved",
    "committed",
    "recovery_required",
    "reconciled_empty",
    "reconciled_orphan",
    "expired",
]


@dataclass(frozen=True)
class HumanDecisionReservationRecord:
    """One immutable-generation reservation for a governed action."""

    tenant_id: str
    governed_action_key: str
    reservation_id: str
    reservation_version: int
    binding_sha256: str
    state: HumanDecisionReservationState
    reserved_at: datetime
    lease_expires_at: datetime
    record_valid_until: datetime
    record_ref: str | None
    record_sha256: str | None
    durable_event_id: str | None
    committed_at: datetime | None
    reconciled_at: datetime | None


@dataclass(frozen=True)
class HumanDecisionReservationResult:
    """Return a reservation winner or one typed fail-closed disposition."""

    acquired: bool
    issue_code: (
        Literal[
            "DS9-OVERLAPPING-REISSUE",
            "DS9-RESERVATION-RECOVERY-REQUIRED",
        ]
        | None
    )
    reservation: HumanDecisionReservationRecord


@dataclass
class HumanDecisionWriteFence:
    """Transaction-scoped CAS for one exact reserved decision generation."""

    reservation: HumanDecisionReservationRecord
    _execute: Callable[[str, tuple[Any, ...]], Any]
    _load: Callable[[], Any]
    _finalized: bool = False

    def commit(
        self,
        *,
        record_ref: str,
        record_sha256: str,
        durable_event_id: str,
        committed_at: datetime,
    ) -> HumanDecisionReservationRecord:
        """Commit exact record/event refs while the generation remains fenced."""

        if self._finalized:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        if not _is_sha256_ref(record_ref) or record_ref != record_sha256:
            raise ValueError("human-decision record ref/digest binding is invalid")
        if not durable_event_id.strip():
            raise ValueError("human-decision durable event id is required")
        committed = _required_aware_datetime(committed_at, field_name="committed_at")
        row = self.reservation
        cursor = self._execute(
            """
            UPDATE runtime_human_decision_reservations
            SET state = 'committed', record_ref = ?, record_sha256 = ?,
                durable_event_id = ?, committed_at = ?
            WHERE tenant_id = ? AND governed_action_key = ?
              AND reservation_id = ? AND reservation_version = ?
              AND binding_sha256 = ? AND state = 'reserved'
              AND record_ref IS NULL AND record_sha256 IS NULL
              AND durable_event_id IS NULL AND committed_at IS NULL
              AND reconciled_at IS NULL
              AND lease_expires_at > ? AND record_valid_until > ?
              AND record_valid_until = ?
            """,
            (
                record_ref,
                record_sha256,
                durable_event_id,
                _human_decision_iso(committed),
                row.tenant_id,
                row.governed_action_key,
                row.reservation_id,
                row.reservation_version,
                row.binding_sha256,
                _human_decision_iso(committed),
                _human_decision_iso(committed),
                _human_decision_iso(row.record_valid_until),
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        loaded = self._load()
        if loaded is None:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        result = ControlPlaneStore._row_to_human_decision_reservation(loaded)
        if (
            result.state != "committed"
            or result.record_ref != record_ref
            or result.record_sha256 != record_sha256
            or result.durable_event_id != durable_event_id
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        self._finalized = True
        return result

    def recover(
        self,
        *,
        record_ref: str | None,
        record_sha256: str | None,
        durable_event_id: str | None,
    ) -> HumanDecisionReservationRecord:
        """Persist exact partial refs as recovery-required before releasing the fence."""

        if self._finalized:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        supplied = (record_ref, record_sha256, durable_event_id)
        if any(value is not None for value in supplied) and (
            not all(isinstance(value, str) and value for value in supplied)
            or not _is_sha256_ref(record_ref)
            or record_ref != record_sha256
        ):
            raise ValueError("human-decision orphan record binding is invalid")
        row = self.reservation
        cursor = self._execute(
            """
            UPDATE runtime_human_decision_reservations
            SET state = 'recovery_required', record_ref = ?, record_sha256 = ?,
                durable_event_id = ?
            WHERE tenant_id = ? AND governed_action_key = ?
              AND reservation_id = ? AND reservation_version = ?
              AND binding_sha256 = ? AND state = 'reserved'
              AND record_ref IS NULL AND record_sha256 IS NULL
              AND durable_event_id IS NULL AND committed_at IS NULL
              AND reconciled_at IS NULL
            """,
            (
                record_ref,
                record_sha256,
                durable_event_id,
                row.tenant_id,
                row.governed_action_key,
                row.reservation_id,
                row.reservation_version,
                row.binding_sha256,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        loaded = self._load()
        if loaded is None:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        result = ControlPlaneStore._row_to_human_decision_reservation(loaded)
        if (
            result.state != "recovery_required"
            or result.record_ref != record_ref
            or result.record_sha256 != record_sha256
            or result.durable_event_id != durable_event_id
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        self._finalized = True
        return result


@dataclass
class HumanDecisionRecoveryFence:
    """Transaction-scoped CAS for one exact null-ref crashed generation."""

    reservation: HumanDecisionReservationRecord
    _execute: Callable[[str, tuple[Any, ...]], Any]
    _load: Callable[[], Any]
    _finalized: bool = False

    def reconcile_orphan(
        self,
        *,
        record_ref: str,
        record_sha256: str,
        durable_event_id: str,
        reconciled_at: datetime,
    ) -> HumanDecisionReservationRecord:
        """Attach verified refs and classify the crashed generation as historical."""

        if self._finalized:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        if not _is_sha256_ref(record_ref) or record_ref != record_sha256:
            raise ValueError("human-decision orphan record binding is invalid")
        if not durable_event_id.strip():
            raise ValueError("human-decision durable event id is required")
        reconciled = _required_aware_datetime(
            reconciled_at,
            field_name="reconciled_at",
        )
        row = self.reservation
        cursor = self._execute(
            """
            UPDATE runtime_human_decision_reservations
            SET state = 'reconciled_orphan', record_ref = ?, record_sha256 = ?,
                durable_event_id = ?, reconciled_at = ?
            WHERE tenant_id = ? AND governed_action_key = ?
              AND reservation_id = ? AND reservation_version = ?
              AND binding_sha256 = ? AND record_valid_until = ?
              AND state = 'recovery_required'
              AND record_ref IS NULL AND record_sha256 IS NULL
              AND durable_event_id IS NULL AND committed_at IS NULL
              AND reconciled_at IS NULL
            """,
            (
                record_ref,
                record_sha256,
                durable_event_id,
                _human_decision_iso(reconciled),
                row.tenant_id,
                row.governed_action_key,
                row.reservation_id,
                row.reservation_version,
                row.binding_sha256,
                _human_decision_iso(row.record_valid_until),
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        loaded = self._load()
        if loaded is None:
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        result = ControlPlaneStore._row_to_human_decision_reservation(loaded)
        if (
            result.state != "reconciled_orphan"
            or result.record_ref != record_ref
            or result.record_sha256 != record_sha256
            or result.durable_event_id != durable_event_id
            or result.committed_at is not None
            or result.reconciled_at != reconciled
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        self._finalized = True
        return result


@dataclass(slots=True)
class _ControlJobTransactionAdmission:
    """Actual bound job evidence held only by the admitting SQL transaction."""

    resource: Any
    identity: tuple[str, str, int]
    lease_expires_at: datetime | None
    terminal_state: Literal["completed", "failed", "cancelled"] | None = None
    paused_checkpoint_ref: ArtifactRef | None = None


@dataclass(frozen=True, slots=True)
class NLCandidatePauseSelection:
    """One ordinary candidate pause selected by matching lifecycle and outbox records."""

    checkpoint_ref: ArtifactRef
    originating_attempt: int
    lease_owner: str
    pause_operation_sha256: str


@dataclass(frozen=True, slots=True)
class _ControlJobCreationBasis:
    """Unpublished immutable preparation basis, never an event/authorization receipt."""

    job_id: str
    initial_state: Literal["pending", "failed"]
    prepared_at: datetime
    source_payload_json: str
    source_payload_sha256: str
    creation_owner: object


class ControlPlaneStore:
    """Store control jobs and leases with a backend-specific SQL schema.

    The store appends job lifecycle events, maintains idempotent outbox rows,
    and returns domain records consumed by `ControlPlaneService` and
    `/api/v1/control/*` routes.
    """

    def __init__(
        self,
        *,
        backend: str,
        sqlite_path: str | Path,
        postgres_dsn: str | None = None,
        _bootstrap_schema: bool = True,
    ) -> None:
        self.backend = backend.strip().lower()
        self._sqlite_path = Path(sqlite_path)
        self._sqlite_existing_only = not _bootstrap_schema
        self._postgres_dsn = postgres_dsn
        self._lock = threading.RLock()
        self._human_decision_transaction = threading.local()
        self._creation_plan_owner = object()
        self._job_execution_fence: ContextVar[tuple[str, str, int] | None] = ContextVar(
            "control_job_execution_fence", default=None
        )
        self._job_execution_lifetime: ContextVar[Callable[[], bool] | None] = ContextVar(
            "control_job_execution_lifetime", default=None
        )
        # Controlled documentation fixtures may provide stable event IDs. The
        # production path keeps UUIDv4 IDs unless this private seam is set.
        self._pre_admission_event_id_factory: Callable[[], str] | None = None
        self._sqlite_timeout_seconds = _control_sqlite_timeout()
        if self.backend == "sqlite":
            if _bootstrap_schema:
                self._sqlite_path.parent.mkdir(parents=True, exist_ok=True)
                self._ensure_sqlite_schema()
            else:
                self._sqlite_path = _existing_control_sqlite_path(self._sqlite_path)
        elif self.backend == "postgres":
            if not self._postgres_dsn:
                raise RuntimeError("PostgreSQL control-plane store requires a DSN")
            self._ensure_postgres_schema()
        else:
            raise RuntimeError(f"Unsupported control-plane store backend: {backend!r}")

    def sqlite_lease_renewal_path(self) -> Path | None:
        """Return the existing local database path for a sibling lease renewer."""
        return self._sqlite_path.resolve(strict=True) if self.backend == "sqlite" else None

    @classmethod
    def open_existing_sqlite_for_lease_renewal(cls, sqlite_path: Path) -> ControlPlaneStore:
        """Attach to an existing database without schema setup or file creation."""
        return cls(backend="sqlite", sqlite_path=sqlite_path, _bootstrap_schema=False)

    def job_execution_fence(
        self,
        *,
        job_id: str,
        worker_id: str,
        attempt: int,
        still_active: Callable[[], bool] | None = None,
    ) -> ContextManager[None]:
        """Bind one handler context to a live ``(job, owner, attempt)`` lease.

        Lifecycle writes made by the bound handler inherit this fence. The
        persisted lease check happens while this method is invoked. When the
        caller uses ``GuardedDependencyProxy``, that lookup therefore runs
        inside the dependency guard. Entering the returned context manager
        only binds the already-checked identity to this handler context; each
        fenced SQL mutation still rechecks the persisted lease and any
        delegated renewal lifetime.
        """
        if not job_id.strip() or not worker_id.strip() or type(attempt) is not int:
            raise ValueError("control job execution fence identity is invalid")
        if self._job_execution_fence.get() is not None:
            raise RuntimeError("nested control job execution fences are forbidden")
        if still_active is not None and not still_active():
            raise ControlJobLeaseLostError("control job execution owner is no longer active")
        self._require_current_job_execution_record(
            job_id=job_id,
            worker_id=worker_id,
            attempt=attempt,
        )
        if still_active is not None and not still_active():
            raise ControlJobLeaseLostError("control job execution owner is no longer active")

        @contextmanager
        def _bind_execution_identity() -> Iterator[None]:
            token = self._job_execution_fence.set((job_id, worker_id, attempt))
            lifetime = self._job_execution_lifetime.set(still_active)
            try:
                yield
            finally:
                self._job_execution_lifetime.reset(lifetime)
                self._job_execution_fence.reset(token)

        return _bind_execution_identity()

    def current_execution_job_record(self) -> ControlJobRecord:
        """Resolve the persisted job authorized by this handler's active lease.

        Callers cannot choose an arbitrary job ID and ask for a matching record:
        the job, worker, and attempt come from the active execution fence, then
        the persisted row is re-read and its live lease is checked.
        """

        bound = self._job_execution_fence.get()
        if bound is None:
            raise ControlJobLeaseLostError(
                "control job execution identity is not bound to this handler"
            )
        job_id, worker_id, attempt = bound
        return self._require_current_job_execution_record(
            job_id=job_id,
            worker_id=worker_id,
            attempt=attempt,
        )

    def _current_execution_running_job_proof(
        self,
    ) -> _ControlJobExecutionLifecycleProof:
        """Reconcile the live worker lease with its latest persisted running event."""
        with self._job_transaction():
            bound = self._job_execution_fence.get()
            if bound is None:
                raise ControlJobLeaseLostError(
                    "control job execution identity is not bound to this handler"
                )
            job_id, worker_id, attempt = bound
            record = self._require_current_job_execution_record(
                job_id=job_id,
                worker_id=worker_id,
                attempt=attempt,
            )
            source_event = self._latest_control_job_lifecycle_event_record(
                job_id=job_id,
                event_type="job_running",
            )
            if (
                source_event.payload.get("state") != "running"
                or source_event.payload.get("lease_owner") != worker_id
                or type(source_event.payload.get("attempt")) is not int
                or source_event.payload["attempt"] != attempt
            ):
                raise ControlJobLeaseLostError("control job running event does not bind handler")
            return _ControlJobExecutionLifecycleProof(
                record=record,
                proof_phase="running",
                worker_id=worker_id,
                attempt=attempt,
                source_event=source_event,
            )

    def _reconcile_control_job_creation_envelope(
        self,
        job: ControlJobRecord,
        *,
        expected_actor_issuer_sha256: str | None = None,
    ) -> tuple[ControlJobExecutionScope, str | None]:
        scope, admission_manifest_ref, _ = self._read_control_job_creation_envelope(
            job, expected_actor_issuer_sha256=expected_actor_issuer_sha256
        )
        return scope, admission_manifest_ref

    def _read_control_job_creation_envelope(
        self,
        job: ControlJobRecord,
        *,
        expected_actor_issuer_sha256: str | None = None,
    ) -> tuple[ControlJobExecutionScope, str | None, dict[str, Any]]:
        """Reconcile a persisted job with its unique creation event and outbox copy.

        This is the shared durable owner predicate for live and historical reads.
        It never derives scope from caller payload, progress, ambient context, or a
        mutable manifest pointer.
        """
        try:
            event_payload = self.get_job_created_event_payload(job.job_id)
        except RuntimeError as exc:
            raise ControlJobExecutionAdmissionError(
                "control_job_created_event_unavailable"
            ) from exc
        try:
            outbox_event = self.get_job_created_outbox_event(job.job_id)
        except (RuntimeError, TypeError, json.JSONDecodeError) as exc:
            raise ControlJobExecutionAdmissionError(
                "control_job_created_outbox_unavailable"
            ) from exc
        if outbox_event is None:
            raise ControlJobExecutionAdmissionError("control_job_created_outbox_unavailable")
        if (
            outbox_event.topic != "control.job.created"
            or outbox_event.job_id != job.job_id
            or outbox_event.run_id != job.run_id
        ):
            raise ControlJobExecutionAdmissionError("control_job_created_event_outbox_mismatch")

        outbox_payload = outbox_event.payload
        if not isinstance(outbox_payload, dict):
            raise ControlJobExecutionAdmissionError("control_job_created_event_outbox_mismatch")
        if ("execution_scope" in event_payload) != ("execution_scope" in outbox_payload):
            raise ControlJobExecutionAdmissionError("control_job_created_event_outbox_mismatch")
        for key, value in event_payload.items():
            if key not in outbox_payload or not _json_values_equal_strict(
                outbox_payload[key], value
            ):
                raise ControlJobExecutionAdmissionError("control_job_created_event_outbox_mismatch")
        outbox_only_fields = set(outbox_payload).difference(event_payload)
        if not outbox_only_fields.issubset(_CONTROL_OUTBOX_ENVELOPE_FIELDS):
            raise ControlJobExecutionAdmissionError("control_job_created_event_outbox_mismatch")

        has_typed_scope = "execution_scope" in event_payload
        scope = _control_job_execution_scope_from_event(event_payload)
        outbox_scope = _control_job_execution_scope_from_event(outbox_payload)
        if outbox_scope != scope:
            raise ControlJobExecutionAdmissionError("control_job_created_event_outbox_mismatch")
        expected_fields: dict[str, Any] = {
            "job_id": job.job_id,
            "run_id": job.run_id,
            "job_kind": job.kind,
            "pipeline_id": job.pipeline_id,
            "payload_ref": job.payload_ref,
            "submitted_by": job.submitted_by,
            "requested_execution_profile": job.requested_execution_profile,
            "effective_execution_profile": job.effective_execution_profile,
            "policy_flags": job.policy_flags,
        }
        if has_typed_scope:
            missing_fields = set(_CONTROL_JOB_ADMISSION_STABLE_FIELDS).difference(event_payload)
            if missing_fields:
                raise ControlJobExecutionAdmissionError("control_job_created_stable_field_missing")
        for field_name, expected_value in expected_fields.items():
            if field_name not in event_payload and field_name not in outbox_payload:
                if has_typed_scope:
                    raise ControlJobExecutionAdmissionError(
                        "control_job_created_stable_field_missing"
                    )
                continue
            admitted_value = event_payload.get(field_name, outbox_payload.get(field_name))
            if not _json_values_equal_strict(admitted_value, expected_value):
                raise ControlJobExecutionAdmissionError("control_job_created_stable_field_mismatch")

        if scope.status == "established" and scope.actor_subject != job.submitted_by:
            raise ControlJobExecutionAdmissionError("control_job_execution_actor_subject_mismatch")
        if (
            scope.status == "established"
            and expected_actor_issuer_sha256 is not None
            and event_payload.get("actor_issuer_sha256") != expected_actor_issuer_sha256
        ):
            raise ControlJobExecutionAdmissionError("control_job_execution_actor_issuer_mismatch")

        admission_manifest_ref = event_payload.get(
            "capability_manifest_ref",
            outbox_payload.get("capability_manifest_ref"),
        )
        if admission_manifest_ref is not None and not isinstance(admission_manifest_ref, str):
            raise ControlJobExecutionAdmissionError("control_job_created_stable_field_mismatch")
        if has_typed_scope:
            if not _json_values_equal_strict(outbox_payload, event_payload):
                raise ControlJobExecutionAdmissionError("control_job_created_event_outbox_mismatch")
            for field_name in _CONTROL_JOB_ADMISSION_STABLE_FIELDS:
                if field_name not in event_payload:
                    raise ControlJobExecutionAdmissionError(
                        "control_job_created_stable_field_missing"
                    )

        return scope, admission_manifest_ref, event_payload

    def historical_completed_job_execution_scope(
        self,
        *,
        job_id: str,
        expected_run_id: str,
    ) -> ControlJobExecutionScope:
        """Resolve a completed job's trusted creation-time tenant scope.

        Historical consumers run after the worker lease and ambient tenant context
        have been cleared. This read requires the exact completed job/run identity
        and reuses the durable creation-envelope reconciliation used by live worker
        admission. Unknown legacy scopes remain unusable for owner-scoped reads.
        """
        if (
            type(job_id) is not str
            or not job_id
            or job_id != job_id.strip()
            or type(expected_run_id) is not str
            or not expected_run_id
            or expected_run_id != expected_run_id.strip()
        ):
            raise ControlJobExecutionAdmissionError(
                "control_job_historical_execution_identity_invalid"
            )
        job = self.get_job(job_id)
        if job is None or job.job_id != job_id:
            raise ControlJobExecutionAdmissionError(
                "control_job_historical_execution_job_unavailable"
            )
        if job.state != "completed":
            raise ControlJobExecutionAdmissionError(
                "control_job_historical_execution_job_not_completed"
            )
        if job.run_id != expected_run_id:
            raise ControlJobExecutionAdmissionError("control_job_historical_execution_run_mismatch")
        scope, _ = self._reconcile_control_job_creation_envelope(job)
        if scope.status != "established":
            raise ControlJobExecutionAdmissionError("control_job_execution_scope_not_established")
        return scope

    def current_execution_job_admission(self) -> ControlJobExecutionAdmission:
        """Resolve the leased job's creation-time tenant/cell admission envelope.

        The creation event owns the admitted scope. Legacy events without the
        typed scope remain explicitly unknown; payload, progress, ambient
        context, and the mutable current manifest pointer cannot fill it in.
        """
        job = self.current_execution_job_record()
        scope, admission_manifest_ref = self._reconcile_control_job_creation_envelope(job)

        if job.capability_manifest_ref is None:
            pointer_state: ManifestPointerState = "missing_current"
        elif job.capability_manifest_ref == admission_manifest_ref:
            pointer_state = "admission_current"
        else:
            pointer_state = "refreshed_current"
        return ControlJobExecutionAdmission(
            job=job,
            scope=scope,
            admission_capability_manifest_ref=admission_manifest_ref,
            attempt=job.attempt,
            manifest_pointer_state=pointer_state,
        )

    def verify_llm_producer_admission(
        self,
        *,
        expected: ControlJobExecutionAdmission,
    ) -> ControlJobExecutionAdmission:
        """Verify a current admission in a short database-only transaction."""
        if type(expected) is not ControlJobExecutionAdmission:
            raise TypeError("llm_producer_job_admission_untyped")
        with self._job_transaction():
            current = self.current_execution_job_admission()
            if (
                current.job.kind != "natural_language_run"
                or current.scope.status != "established"
                or current.scope.actor_authenticated is not True
                or not current.scope.actor_subject
                or current.job.job_id != expected.job.job_id
                or current.job.run_id != expected.job.run_id
                or current.job.lease_owner != expected.job.lease_owner
                or current.attempt != expected.attempt
                or current.scope != expected.scope
                or current.job.effective_execution_profile
                != expected.job.effective_execution_profile
                or current.admission_capability_manifest_ref
                != expected.admission_capability_manifest_ref
            ):
                raise ControlJobLeaseLostError("llm_producer_job_admission_changed")
            return current

    def _require_current_job_execution_record(
        self,
        *,
        job_id: str,
        worker_id: str,
        attempt: int,
    ) -> ControlJobRecord:
        """Re-read and validate one exact persisted running lease."""

        record = self.get_job(job_id)
        now = _utc_now()
        if (
            record is None
            or record.state != "running"
            or record.lease_owner != worker_id
            or record.attempt != attempt
            or record.lease_expires_at is None
            or record.lease_expires_at <= now
        ):
            raise ControlJobLeaseLostError(f"control job lease is not current for {job_id}")
        self._require_active_job_execution_lifetime()
        return record

    def _require_active_job_execution_lifetime(self) -> None:
        still_active = self._job_execution_lifetime.get()
        if still_active is not None and not still_active():
            raise ControlJobLeaseLostError("control job execution owner is no longer active")

    def _resolve_job_execution_fence(
        self,
        *,
        job_id: str,
        expected_lease_owner: str | None,
        expected_attempt: int | None,
    ) -> tuple[str, int] | None:
        """Resolve explicit or handler-bound fencing identity for one job write."""
        bound = self._job_execution_fence.get()
        if bound is not None:
            bound_job_id, bound_owner, bound_attempt = bound
            if bound_job_id != job_id:
                raise ControlJobLeaseLostError(
                    f"control job fence is bound to {bound_job_id}, not {job_id}"
                )
            if expected_lease_owner is not None and expected_lease_owner != bound_owner:
                raise ControlJobLeaseLostError("control job owner fence disagrees with handler")
            if expected_attempt is not None and expected_attempt != bound_attempt:
                raise ControlJobLeaseLostError("control job attempt fence disagrees with handler")
            return bound_owner, bound_attempt
        if expected_lease_owner is None and expected_attempt is None:
            return None
        if not expected_lease_owner or type(expected_attempt) is not int or expected_attempt < 1:
            raise ValueError("control job owner and attempt must be supplied together")
        return expected_lease_owner, expected_attempt

    @staticmethod
    def _job_fence_where(
        *,
        job_id: str,
        fence: tuple[str, int] | None,
        now: datetime,
    ) -> tuple[str, tuple[Any, ...]]:
        """Build a parameterized lifecycle-write predicate."""
        if fence is None:
            return "job_id = ? AND state IN ('pending', 'running')", (job_id,)
        owner, attempt = fence
        return (
            "job_id = ? AND state = 'running' AND lease_owner = ? "
            "AND attempt = ? AND lease_expires_at IS NOT NULL AND lease_expires_at > ?",
            (job_id, owner, attempt, _iso(now)),
        )

    @staticmethod
    def _require_fenced_write(
        *,
        job_id: str,
        fence: tuple[str, int] | None,
        affected_rows: int,
    ) -> None:
        """Reject a lost generation instead of silently accepting a no-op."""
        if affected_rows != 1:
            raise ControlJobLeaseLostError(
                f"control job lease no longer permits write for {job_id}"
            )

    def get_scenario_head(self, scenario_id: str) -> ScenarioHeadRecord | None:
        """Return the durable authority row for one scenario id."""
        row = self._fetchone(
            """
            SELECT scenario_id, baseline_run_id, revision, artifact_ref,
                   manifest_hash, updated_at
            FROM runtime_scenario_heads
            WHERE scenario_id = ?
            """,
            (scenario_id,),
        )
        return self._row_to_scenario_head(row) if row is not None else None

    def list_scenario_heads(
        self,
        *,
        baseline_run_id: str | None = None,
    ) -> list[ScenarioHeadRecord]:
        """List durable scenario authority rows in deterministic id order."""
        if baseline_run_id is None:
            rows = self._fetchall(
                """
                SELECT scenario_id, baseline_run_id, revision, artifact_ref,
                       manifest_hash, updated_at
                FROM runtime_scenario_heads
                ORDER BY scenario_id ASC
                """,
                (),
            )
        else:
            rows = self._fetchall(
                """
                SELECT scenario_id, baseline_run_id, revision, artifact_ref,
                       manifest_hash, updated_at
                FROM runtime_scenario_heads
                WHERE baseline_run_id = ?
                ORDER BY scenario_id ASC
                """,
                (baseline_run_id,),
            )
        return [self._row_to_scenario_head(row) for row in rows]

    def compare_and_set_scenario_head(
        self,
        *,
        scenario_id: str,
        baseline_run_id: str,
        expected_revision: int,
        new_revision: int,
        artifact_ref: str,
        manifest_hash: str,
    ) -> bool:
        """Atomically create or advance one scenario authority row.

        Revision zero is an insert-only expectation. Later revisions update only
        the exact existing baseline binding and revision. Every accepted write
        advances the head by exactly one revision.
        """
        if (
            type(expected_revision) is not int
            or type(new_revision) is not int
            or expected_revision < 0
            or new_revision != expected_revision + 1
        ):
            return False

        updated_at = _iso(_utc_now())
        if expected_revision == 0:
            sql = """
                INSERT INTO runtime_scenario_heads (
                    scenario_id, baseline_run_id, revision, artifact_ref,
                    manifest_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (scenario_id) DO NOTHING
            """
            params = (
                scenario_id,
                baseline_run_id,
                new_revision,
                artifact_ref,
                manifest_hash,
                updated_at,
            )
        else:
            sql = """
                UPDATE runtime_scenario_heads
                SET revision = ?, artifact_ref = ?, manifest_hash = ?, updated_at = ?
                WHERE scenario_id = ?
                  AND baseline_run_id = ?
                  AND revision = ?
            """
            params = (
                new_revision,
                artifact_ref,
                manifest_hash,
                updated_at,
                scenario_id,
                baseline_run_id,
                expected_revision,
            )

        if self.backend == "sqlite":
            with self._lock:
                with self._sqlite_mutation_connection() as conn:
                    cursor = conn.execute(sql, params)
                    return cursor.rowcount == 1
        with self._postgres_mutation_cursor() as cur:
            cur.execute(self._translate_sql(sql), params)
            return cur.rowcount == 1

    def get_framing_proposal_head(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
        case_id: str,
    ) -> FramingProposalHeadRecord | None:
        """Return the current exact proposal ref for one owner-scoped framing case."""
        scope = _framing_proposal_scope(
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=actor_subject,
            case_id=case_id,
        )
        row = self._fetchone(
            """
            SELECT revision, proposal_ref_json, updated_at
            FROM runtime_framing_proposal_heads
            WHERE tenant_id = ? AND cell_id = ? AND actor_subject = ? AND case_id = ?
            """,
            scope,
        )
        if row is None or int(row["revision"]) == 0:
            return None
        updated_at = _parse_dt(row["updated_at"])
        if updated_at is None:
            raise ValueError("framing_proposal_head_timestamp_missing")
        return FramingProposalHeadRecord(
            tenant_id=scope[0],
            cell_id=scope[1],
            actor_subject=scope[2],
            case_id=scope[3],
            revision=int(row["revision"]),
            proposal_ref=_framing_proposal_ref_from_json(row["proposal_ref_json"]),
            updated_at=updated_at,
        )

    def reserve_framing_proposal(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
        case_id: str,
        previous_revision_ref: ArtifactRef | None,
        request_key: str,
        request_digest: str,
        lease_ttl_seconds: int = 300,
        replay_only: bool = False,
    ) -> FramingProposalAdmission:
        """Acquire the sole exact-head lease before any candidate compiler call."""
        scope = _framing_proposal_scope(
            tenant_id=tenant_id,
            cell_id=cell_id,
            actor_subject=actor_subject,
            case_id=case_id,
        )
        previous_ref_json = _framing_proposal_ref_json(previous_revision_ref)
        if (
            type(request_key) is not str
            or not request_key
            or request_key != request_key.strip()
            or len(request_key) > 256
            or not _is_sha256_ref(request_digest)
            or type(lease_ttl_seconds) is not int
            or not 1 <= lease_ttl_seconds <= 86_400
        ):
            raise ValueError("framing_proposal_reservation_input_invalid")
        now = _utc_now()
        lease_expires_at = now + timedelta(seconds=lease_ttl_seconds)
        if self.backend == "sqlite":
            with self._sqlite_mutation_connection():
                return self._reserve_framing_proposal_in_transaction(
                    scope=scope,
                    previous_ref_json=previous_ref_json,
                    request_key=request_key,
                    request_digest=request_digest,
                    now=now,
                    lease_expires_at=lease_expires_at,
                    replay_only=replay_only,
                )
        with self._postgres_mutation_cursor():
            return self._reserve_framing_proposal_in_transaction(
                scope=scope,
                previous_ref_json=previous_ref_json,
                request_key=request_key,
                request_digest=request_digest,
                now=now,
                lease_expires_at=lease_expires_at,
                replay_only=replay_only,
            )

    def _reserve_framing_proposal_in_transaction(
        self,
        *,
        scope: tuple[str, str, str, str],
        previous_ref_json: str | None,
        request_key: str,
        request_digest: str,
        now: datetime,
        lease_expires_at: datetime,
        replay_only: bool,
    ) -> FramingProposalAdmission:
        now_text = _iso(now)
        self._execute(
            """
            INSERT INTO runtime_framing_proposal_heads (
                tenant_id, cell_id, actor_subject, case_id, revision,
                proposal_ref_json, updated_at
            ) VALUES (?, ?, ?, ?, 0, NULL, ?)
            ON CONFLICT (tenant_id, cell_id, actor_subject, case_id) DO NOTHING
            """,
            (*scope, now_text),
        )
        lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
        head = self._fetchone(
            """
            SELECT revision, proposal_ref_json
            FROM runtime_framing_proposal_heads
            WHERE tenant_id = ? AND cell_id = ? AND actor_subject = ? AND case_id = ?
            """
            + lock_suffix,
            scope,
        )
        if head is None:
            raise RuntimeError("framing_proposal_head_row_missing")

        existing = self._fetchone(
            """
            SELECT request_digest, previous_revision_ref_json, state, reservation_id,
                   lease_token, lease_expires_at, proposal_ref_json
            FROM runtime_framing_proposal_reservations
            WHERE tenant_id = ? AND cell_id = ? AND actor_subject = ? AND case_id = ?
              AND request_key = ?
            """,
            (*scope, request_key),
        )
        if existing is not None:
            if (
                existing["request_digest"] != request_digest
                or existing["previous_revision_ref_json"] != previous_ref_json
            ):
                return FramingProposalAdmission(
                    status="conflict", reason="request_key_reused_with_changed_binding"
                )
            state = str(existing["state"])
            if state == "committed":
                return FramingProposalAdmission(
                    status="replay",
                    proposal_ref=_framing_proposal_ref_from_json(existing["proposal_ref_json"]),
                )
            if state == "indeterminate":
                return FramingProposalAdmission(
                    status="blocked", reason="proposal_outcome_indeterminate"
                )
            active_until = _parse_dt(existing["lease_expires_at"])
            if active_until is None or active_until <= now:
                self._execute(
                    """
                    UPDATE runtime_framing_proposal_reservations
                    SET state = 'indeterminate', lease_token = NULL, updated_at = ?
                    WHERE reservation_id = ? AND state = 'reserved'
                    """,
                    (now_text, existing["reservation_id"]),
                )
                return FramingProposalAdmission(
                    status="blocked", reason="proposal_lease_expired_indeterminate"
                )
            return FramingProposalAdmission(
                status="blocked", reason="proposal_reservation_in_progress"
            )

        if replay_only:
            return FramingProposalAdmission(status="blocked", reason="framing_replay_not_found")

        current_ref_json = head["proposal_ref_json"]
        if current_ref_json != previous_ref_json:
            return FramingProposalAdmission(status="conflict", reason="previous_revision_stale")

        active = self._fetchall(
            """
            SELECT reservation_id, state, lease_expires_at
            FROM runtime_framing_proposal_reservations
            WHERE tenant_id = ? AND cell_id = ? AND actor_subject = ? AND case_id = ?
              AND state IN ('reserved', 'indeterminate')
            """,
            scope,
        )
        for reservation in active:
            reservation_row = self._fetchone(
                """
                SELECT previous_revision_ref_json, state, lease_expires_at
                FROM runtime_framing_proposal_reservations
                WHERE reservation_id = ?
                """,
                (reservation["reservation_id"],),
            )
            if (
                reservation_row is None
                or reservation_row["previous_revision_ref_json"] != previous_ref_json
            ):
                continue
            if reservation_row["state"] == "reserved":
                active_until = _parse_dt(reservation_row["lease_expires_at"])
                if active_until is None or active_until <= now:
                    self._execute(
                        """
                        UPDATE runtime_framing_proposal_reservations
                        SET state = 'indeterminate', lease_token = NULL, updated_at = ?
                        WHERE reservation_id = ? AND state = 'reserved'
                        """,
                        (now_text, reservation["reservation_id"]),
                    )
            reason = (
                "proposal_outcome_indeterminate"
                if reservation_row["state"] == "indeterminate"
                or (_parse_dt(reservation_row["lease_expires_at"]) or now) <= now
                else "proposal_reservation_in_progress"
            )
            return FramingProposalAdmission(status="blocked", reason=reason)

        reservation_id = uuid.uuid4().hex
        lease_token = secrets.token_hex(32)
        self._execute(
            """
            INSERT INTO runtime_framing_proposal_reservations (
                reservation_id, tenant_id, cell_id, actor_subject, case_id,
                request_key, request_digest, previous_revision_ref_json, state,
                lease_token, lease_expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?, ?)
            """,
            (
                reservation_id,
                *scope,
                request_key,
                request_digest,
                previous_ref_json,
                lease_token,
                _iso(lease_expires_at),
                now_text,
                now_text,
            ),
        )
        return FramingProposalAdmission(
            status="lease_acquired",
            reservation_id=reservation_id,
            lease_token=lease_token,
            lease_expires_at=lease_expires_at,
        )

    def commit_framing_proposal(
        self,
        *,
        reservation_id: str,
        lease_token: str,
        proposal_ref: ArtifactRef,
    ) -> FramingProposalHeadRecord:
        """Atomically publish the new head and its exact request replay ref."""
        if (
            type(reservation_id) is not str
            or not reservation_id
            or type(lease_token) is not str
            or not lease_token
        ):
            raise ValueError("framing_proposal_commit_identity_invalid")
        proposal_ref_json = _framing_proposal_ref_json(proposal_ref)
        if proposal_ref_json is None:
            raise ValueError("framing_proposal_commit_ref_missing")
        initial = self._fetchone(
            "SELECT tenant_id, cell_id, actor_subject, case_id FROM "
            "runtime_framing_proposal_reservations WHERE reservation_id = ?",
            (reservation_id,),
        )
        if initial is None:
            raise ValueError("framing_proposal_reservation_missing")
        scope = _framing_proposal_scope(
            tenant_id=str(initial["tenant_id"]),
            cell_id=str(initial["cell_id"]),
            actor_subject=str(initial["actor_subject"]),
            case_id=str(initial["case_id"]),
        )
        now = _utc_now()
        failure: str | None = None
        result: FramingProposalHeadRecord | None = None
        if self.backend == "sqlite":
            with self._sqlite_mutation_connection():
                result, failure = self._commit_framing_proposal_in_transaction(
                    scope=scope,
                    reservation_id=reservation_id,
                    lease_token=lease_token,
                    proposal_ref=proposal_ref,
                    proposal_ref_json=proposal_ref_json,
                    now=now,
                )
        else:
            with self._postgres_mutation_cursor():
                result, failure = self._commit_framing_proposal_in_transaction(
                    scope=scope,
                    reservation_id=reservation_id,
                    lease_token=lease_token,
                    proposal_ref=proposal_ref,
                    proposal_ref_json=proposal_ref_json,
                    now=now,
                )
        if failure is not None:
            raise ValueError(failure)
        if result is None:
            raise RuntimeError("framing_proposal_commit_result_missing")
        return result

    def _commit_framing_proposal_in_transaction(
        self,
        *,
        scope: tuple[str, str, str, str],
        reservation_id: str,
        lease_token: str,
        proposal_ref: ArtifactRef,
        proposal_ref_json: str,
        now: datetime,
    ) -> tuple[FramingProposalHeadRecord | None, str | None]:
        lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
        head = self._fetchone(
            """
            SELECT revision, proposal_ref_json
            FROM runtime_framing_proposal_heads
            WHERE tenant_id = ? AND cell_id = ? AND actor_subject = ? AND case_id = ?
            """
            + lock_suffix,
            scope,
        )
        reservation = self._fetchone(
            """
            SELECT request_key, request_digest, previous_revision_ref_json, state,
                   lease_token, lease_expires_at, proposal_ref_json, committed_revision,
                   committed_at
            FROM runtime_framing_proposal_reservations
            WHERE reservation_id = ? AND tenant_id = ? AND cell_id = ?
              AND actor_subject = ? AND case_id = ?
            """
            + lock_suffix,
            (reservation_id, *scope),
        )
        if head is None or reservation is None:
            return None, "framing_proposal_reservation_or_head_missing"
        now_text = _iso(now)
        state = str(reservation["state"])
        if state == "committed":
            if reservation["proposal_ref_json"] != proposal_ref_json:
                return None, "framing_proposal_committed_ref_changed"
            committed_at = _parse_dt(reservation["committed_at"])
            if committed_at is None:
                return None, "framing_proposal_committed_time_missing"
            return (
                FramingProposalHeadRecord(
                    tenant_id=scope[0],
                    cell_id=scope[1],
                    actor_subject=scope[2],
                    case_id=scope[3],
                    revision=int(reservation["committed_revision"]),
                    proposal_ref=_framing_proposal_ref_from_json(reservation["proposal_ref_json"]),
                    updated_at=committed_at,
                ),
                None,
            )
        if state != "reserved" or reservation["lease_token"] != lease_token:
            return None, "framing_proposal_reservation_not_owned"
        if (_parse_dt(reservation["lease_expires_at"]) or now) <= now:
            self._execute(
                """
                UPDATE runtime_framing_proposal_reservations
                SET state = 'indeterminate', lease_token = NULL, updated_at = ?
                WHERE reservation_id = ? AND state = 'reserved'
                """,
                (now_text, reservation_id),
            )
            return None, "framing_proposal_lease_expired"
        if head["proposal_ref_json"] != reservation["previous_revision_ref_json"]:
            self._execute(
                """
                UPDATE runtime_framing_proposal_reservations
                SET state = 'indeterminate', lease_token = NULL, updated_at = ?
                WHERE reservation_id = ? AND state = 'reserved'
                """,
                (now_text, reservation_id),
            )
            return None, "framing_proposal_previous_head_changed"

        next_revision = int(head["revision"]) + 1
        if reservation["previous_revision_ref_json"] is None:
            previous_match_sql = "proposal_ref_json IS NULL"
            previous_params: tuple[Any, ...] = ()
        else:
            previous_match_sql = "proposal_ref_json = ?"
            previous_params = (reservation["previous_revision_ref_json"],)
        changed_head = self._execute(
            f"""
            UPDATE runtime_framing_proposal_heads
            SET revision = ?, proposal_ref_json = ?, updated_at = ?
            WHERE tenant_id = ? AND cell_id = ? AND actor_subject = ? AND case_id = ?
              AND revision = ? AND {previous_match_sql}
            """,
            (
                next_revision,
                proposal_ref_json,
                now_text,
                *scope,
                int(head["revision"]),
                *previous_params,
            ),
        )
        if changed_head != 1:
            raise RuntimeError("framing_proposal_head_compare_and_set_failed")
        changed_reservation = self._execute(
            """
            UPDATE runtime_framing_proposal_reservations
            SET state = 'committed', lease_token = NULL, proposal_ref_json = ?,
                committed_revision = ?, committed_at = ?, updated_at = ?
            WHERE reservation_id = ? AND state = 'reserved' AND lease_token = ?
            """,
            (
                proposal_ref_json,
                next_revision,
                now_text,
                now_text,
                reservation_id,
                lease_token,
            ),
        )
        if changed_reservation != 1:
            raise RuntimeError("framing_proposal_replay_commit_failed")
        return (
            FramingProposalHeadRecord(
                tenant_id=scope[0],
                cell_id=scope[1],
                actor_subject=scope[2],
                case_id=scope[3],
                revision=next_revision,
                proposal_ref=proposal_ref.model_copy(deep=True),
                updated_at=now,
            ),
            None,
        )

    def mark_framing_proposal_indeterminate(
        self,
        *,
        reservation_id: str,
        lease_token: str,
    ) -> None:
        """Keep an uncertain same-head compiler result fenced from paid retry."""
        if (
            type(reservation_id) is not str
            or not reservation_id
            or type(lease_token) is not str
            or not lease_token
        ):
            raise ValueError("framing_proposal_indeterminate_identity_invalid")
        initial = self._fetchone(
            "SELECT tenant_id, cell_id, actor_subject, case_id FROM "
            "runtime_framing_proposal_reservations WHERE reservation_id = ?",
            (reservation_id,),
        )
        if initial is None:
            raise ValueError("framing_proposal_reservation_missing")
        scope = _framing_proposal_scope(
            tenant_id=str(initial["tenant_id"]),
            cell_id=str(initial["cell_id"]),
            actor_subject=str(initial["actor_subject"]),
            case_id=str(initial["case_id"]),
        )
        now_text = _iso(_utc_now())
        if self.backend == "sqlite":
            with self._sqlite_mutation_connection():
                self._mark_framing_proposal_indeterminate_in_transaction(
                    scope=scope,
                    reservation_id=reservation_id,
                    lease_token=lease_token,
                    updated_at=now_text,
                )
            return
        with self._postgres_mutation_cursor():
            self._mark_framing_proposal_indeterminate_in_transaction(
                scope=scope,
                reservation_id=reservation_id,
                lease_token=lease_token,
                updated_at=now_text,
            )

    def _mark_framing_proposal_indeterminate_in_transaction(
        self,
        *,
        scope: tuple[str, str, str, str],
        reservation_id: str,
        lease_token: str,
        updated_at: str,
    ) -> None:
        lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
        row = self._fetchone(
            """
            SELECT state, lease_token
            FROM runtime_framing_proposal_reservations
            WHERE reservation_id = ? AND tenant_id = ? AND cell_id = ?
              AND actor_subject = ? AND case_id = ?
            """
            + lock_suffix,
            (reservation_id, *scope),
        )
        if row is None:
            raise ValueError("framing_proposal_reservation_scope_changed")
        if row["state"] in {"indeterminate", "committed"}:
            return
        if row["state"] != "reserved" or row["lease_token"] != lease_token:
            raise ValueError("framing_proposal_reservation_not_owned")
        changed = self._execute(
            """
            UPDATE runtime_framing_proposal_reservations
            SET state = 'indeterminate', lease_token = NULL, updated_at = ?
            WHERE reservation_id = ? AND state = 'reserved' AND lease_token = ?
            """,
            (updated_at, reservation_id, lease_token),
        )
        if changed != 1:
            raise RuntimeError("framing_proposal_indeterminate_write_lost")

    def get_protected_promotion_head(
        self, scope: ProtectedPromotionScope
    ) -> ProtectedPromotionHead | None:
        """Read current scoped authority, selection and predecessor without a write."""
        return self._read_protected_promotion_head(scope, lock=False)

    def _read_protected_promotion_head(
        self, scope: ProtectedPromotionScope, *, lock: bool
    ) -> ProtectedPromotionHead | None:
        sql = "SELECT head_json FROM runtime_protected_promotion_heads WHERE scope_ref = ?"
        if lock and self.backend == "postgres":
            sql += " FOR UPDATE"
        row = self._fetchone(sql, (scope.scope_ref,))
        if row is None:
            return None
        head = ProtectedPromotionHead.model_validate_json(row["head_json"])
        if head.appointment.scope != scope:
            raise ProtectedPromotionRefusalError("protected_promotion_head_scope_mismatch")
        return head

    def _update_protected_promotion_head(self, head: ProtectedPromotionHead) -> None:
        count = self._execute(
            "UPDATE runtime_protected_promotion_heads SET head_json = ? WHERE scope_ref = ?",
            (head.model_dump_json(), head.appointment.scope.scope_ref),
        )
        if count != 1:
            raise ProtectedPromotionRefusalError("protected_promotion_head_disappeared")

    def install_protected_promotion_selection(
        self,
        *,
        appointment: N9PromotionAppointment,
        selected_source_ref: SelectedArtifactRef,
        candidate_ref: SelectedArtifactRef,
        expected_generation: int | None,
    ) -> ProtectedPromotionHead:
        """Register a server-appointed N9 and selected source for a scoped action.

        Deployment selection code owns this operation. Generation CAS composes
        re-selection with revocation.
        """
        appointment.build_verifier()
        scope = appointment.scope
        with self._job_transaction():
            current = self._read_protected_promotion_head(scope, lock=True)
            if expected_generation != (None if current is None else current.authority_generation):
                raise ProtectedPromotionRefusalError(
                    "protected_promotion_authority_generation_changed"
                )
            head = ProtectedPromotionHead(
                appointment=appointment,
                selected_source_ref=selected_source_ref,
                candidate_ref=candidate_ref,
                authority_generation=1 if current is None else current.authority_generation + 1,
                current_effect_ref=None if current is None else current.current_effect_ref,
            )
            if current is None:
                count = self._execute(
                    """
                    INSERT INTO runtime_protected_promotion_heads (scope_ref, head_json)
                    VALUES (?, ?) ON CONFLICT (scope_ref) DO NOTHING
                    """,
                    (scope.scope_ref, head.model_dump_json()),
                )
                if count != 1:
                    raise ProtectedPromotionRefusalError(
                        "protected_promotion_authority_generation_changed"
                    )
            else:
                self._update_protected_promotion_head(head)
            return head

    def revoke_protected_promotion_appointment(
        self, scope: ProtectedPromotionScope, *, expected_generation: int
    ) -> ProtectedPromotionHead:
        """Retire the active generation in the same lock domain as effect commits."""
        with self._job_transaction():
            head = self._read_protected_promotion_head(scope, lock=True)
            if head is None or head.authority_generation != expected_generation or head.revoked:
                raise ProtectedPromotionRefusalError(
                    "protected_promotion_authority_generation_changed"
                )
            revoked = head.model_copy(
                update={"authority_generation": head.authority_generation + 1, "revoked": True}
            )
            self._update_protected_promotion_head(revoked)
            return revoked

    def get_protected_promotion_receipt(
        self, request: ProtectedPromotionRequest
    ) -> ProtectedPromotionEffectReceipt | None:
        """Read the committed attempt identified by the exact original request."""
        receipt = self.get_protected_promotion_attempt(request.scope, attempt_id=request.attempt_id)
        if receipt is not None and receipt.request != request:
            raise ProtectedPromotionRefusalError("protected_promotion_attempt_conflict")
        return receipt

    def get_protected_promotion_attempt(
        self, scope: ProtectedPromotionScope, *, attempt_id: str
    ) -> ProtectedPromotionEffectReceipt | None:
        """Resolve the initial binding and signed permit for an admitted prior attempt."""
        row = self._fetchone(
            """
            SELECT receipt_ref, receipt_json, permit_json, admitted_head_json
            FROM runtime_protected_promotion_effects WHERE scope_ref = ? AND attempt_id = ?
            """,
            (scope.scope_ref, attempt_id),
        )
        if row is None:
            return None
        receipt = ProtectedPromotionEffectReceipt.model_validate_json(row["receipt_json"])
        permit = N9ProtectedPromotionPermit.model_validate_json(row["permit_json"])
        admitted_head = ProtectedPromotionHead.model_validate_json(row["admitted_head_json"])
        if (
            receipt.request.scope != scope
            or receipt.request.attempt_id != attempt_id
            or receipt.receipt_ref != row["receipt_ref"]
            or receipt.permit_ref != permit.permit_ref
            or permit.claims.request != receipt.request
            or permit.claims.authority_generation != receipt.authority_generation
            or permit.claims.issuer_identity != receipt.issuer_identity
        ):
            raise ProtectedPromotionRefusalError("protected_promotion_receipt_binding_invalid")
        permit.verify_live(receipt.request, head=admitted_head, now=receipt.committed_at)
        return receipt

    def commit_protected_promotion(
        self,
        request: ProtectedPromotionRequest,
        *,
        permit: N9ProtectedPromotionPermit,
        source_store: ArtifactStore,
    ) -> ProtectedPromotionResult:
        """Atomically write one protected status and its exact signed permit receipt."""
        if type(permit) is not N9ProtectedPromotionPermit or permit.claims.request != request:
            raise ProtectedPromotionRefusalError("protected_promotion_permit_request_mismatch")
        wrote_effect = False

        def require_current_protected_execution() -> None:
            if request.scope.purpose != "internal_policy_status_promotion":
                return
            from polisyos.runtime.quality.confidence_ledger import (
                ConfidenceLedgerError,
                _require_protected_execution_current,
            )

            try:
                _require_protected_execution_current()
            except ConfidenceLedgerError as exc:
                raise ProtectedPromotionRefusalError(
                    f"confidence_ledger_refused:{exc.code}"
                ) from exc

        def check_expiry_at_commit() -> None:
            if wrote_effect:
                permit.require_current_window(now=_protected_promotion_now())
                require_current_protected_execution()

        with self._job_transaction(commit_admission=check_expiry_at_commit):
            head = self._read_protected_promotion_head(request.scope, lock=True)
            if head is None:
                raise ProtectedPromotionRefusalError("protected_promotion_appointment_unavailable")
            past = self.get_protected_promotion_receipt(request)
            if past is not None:
                return ProtectedPromotionResult(
                    status="replayed", reason="protected_promotion_replayed", receipt=past
                )
            permit.verify_live(request, head=head, now=_protected_promotion_now())
            require_current_protected_execution()
            read_promotion_selection(source_store, request)
            receipt = ProtectedPromotionEffectReceipt(
                request=request,
                permit_ref=permit.permit_ref,
                issuer_identity=permit.claims.issuer_identity,
                authority_generation=head.authority_generation,
                committed_at=_protected_promotion_now(),
            )
            self._execute(
                """
                INSERT INTO runtime_protected_promotion_effects (
                    scope_ref, attempt_id, receipt_ref, receipt_json, permit_json, admitted_head_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    request.scope.scope_ref,
                    request.attempt_id,
                    receipt.receipt_ref,
                    receipt.model_dump_json(),
                    permit.model_dump_json(),
                    head.model_dump_json(),
                ),
            )
            self._update_protected_promotion_head(
                head.model_copy(update={"current_effect_ref": receipt.receipt_ref})
            )
            wrote_effect = True
        return ProtectedPromotionResult(
            status="committed", reason="protected_promotion_committed", receipt=receipt
        )

    def consume_step_up_assertion(
        self,
        *,
        assertion_id: str,
        expires_at: int,
    ) -> bool:
        """Atomically consume one external assertion identifier until expiry."""
        if not isinstance(assertion_id, str) or not assertion_id.strip():
            raise ValueError("assertion_id must be a non-empty string")
        if type(expires_at) is not int:
            raise TypeError("expires_at must be an integer epoch timestamp")
        now = int(_utc_now().timestamp())
        if expires_at <= now:
            return False
        assertion_digest = hashlib.sha256(assertion_id.encode("utf-8")).hexdigest()
        insert_sql = """
            INSERT INTO runtime_step_up_replays (
                assertion_digest, expires_at, consumed_at
            ) VALUES (?, ?, ?)
            ON CONFLICT (assertion_digest) DO NOTHING
        """
        params = (assertion_digest, expires_at, now)
        if self.backend == "sqlite":
            with self._lock:
                with self._sqlite_mutation_connection() as conn:
                    conn.execute(
                        "DELETE FROM runtime_step_up_replays WHERE expires_at <= ?",
                        (now,),
                    )
                    cursor = conn.execute(insert_sql, params)
                    return cursor.rowcount == 1
        with self._postgres_mutation_cursor() as cur:
            cur.execute(
                "DELETE FROM runtime_step_up_replays WHERE expires_at <= %s",
                (now,),
            )
            cur.execute(self._translate_sql(insert_sql), params)
            return cur.rowcount == 1

    def reserve_human_decision_action(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        binding_sha256: str,
        now: datetime,
        lease_seconds: int,
        record_valid_until: datetime,
    ) -> HumanDecisionReservationResult:
        """Atomically reserve the sole live record for one governed action.

        An expired partial attempt is moved to ``recovery_required`` and never
        replaced in the same call.  A committed generation can be replaced only
        after its record validity ends.  The generation number is stable across
        state transitions and advances only for a new reservation.
        """

        self._validate_human_decision_reservation_input(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_id=reservation_id,
            binding_sha256=binding_sha256,
            now=now,
            lease_seconds=lease_seconds,
            record_valid_until=record_valid_until,
        )
        instant = now.astimezone(timezone.utc)
        lease_expires_at = instant + timedelta(seconds=lease_seconds)
        valid_until = record_valid_until.astimezone(timezone.utc)
        if self.backend == "sqlite":
            return self._reserve_human_decision_sqlite(
                tenant_id=tenant_id,
                governed_action_key=governed_action_key,
                reservation_id=reservation_id,
                binding_sha256=binding_sha256,
                now=instant,
                lease_expires_at=lease_expires_at,
                record_valid_until=valid_until,
            )
        return self._reserve_human_decision_postgres(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_id=reservation_id,
            binding_sha256=binding_sha256,
            now=instant,
            lease_expires_at=lease_expires_at,
            record_valid_until=valid_until,
        )

    def get_human_decision_reservation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
    ) -> HumanDecisionReservationRecord | None:
        """Derive the newest reservation generation without a mutable latest row."""

        row = self._fetchone(
            self._human_decision_reservation_select_sql(),
            (tenant_id, governed_action_key),
        )
        return self._row_to_human_decision_reservation(row) if row is not None else None

    def get_human_decision_reservation_generation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_version: int,
    ) -> HumanDecisionReservationRecord | None:
        """Return one exact historical generation by its immutable version."""

        row = self._fetchone(
            self._human_decision_reservation_generation_select_sql(),
            (tenant_id, governed_action_key, reservation_version),
        )
        return self._row_to_human_decision_reservation(row) if row is not None else None

    @contextmanager
    def hold_human_decision_write_fence(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        binding_sha256: str,
        acquired_at: datetime,
        expected_record_valid_until: datetime,
    ) -> Iterator[HumanDecisionWriteFence]:
        """Lock one exact empty reservation through artifact/event finalization."""

        acquired = _required_aware_datetime(acquired_at, field_name="acquired_at")
        expected_valid_until = _required_aware_datetime(
            expected_record_valid_until,
            field_name="expected_record_valid_until",
        )
        if getattr(self._human_decision_transaction, "active", False):
            raise RuntimeError("nested human-decision write fence is forbidden")

        def _validate(row: Any) -> HumanDecisionReservationRecord:
            if row is None:
                raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
            record = self._row_to_human_decision_reservation(row)
            if (
                record.tenant_id != tenant_id
                or record.governed_action_key != governed_action_key
                or record.reservation_id != reservation_id
                or record.reservation_version != reservation_version
                or record.binding_sha256 != binding_sha256
                or record.state != "reserved"
                or record.record_ref is not None
                or record.record_sha256 is not None
                or record.durable_event_id is not None
                or record.committed_at is not None
                or record.reconciled_at is not None
                or record.lease_expires_at <= acquired
                or record.record_valid_until != expected_valid_until
                or record.record_valid_until <= acquired
            ):
                raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
            return record

        params = (tenant_id, governed_action_key, reservation_version)
        if self.backend == "sqlite":
            with self._lock, self._sqlite_mutation_connection() as conn:
                try:
                    reservation = _validate(
                        conn.execute(
                            self._human_decision_reservation_generation_select_sql(),
                            params,
                        ).fetchone()
                    )
                    self._human_decision_transaction.active = True
                    fence = HumanDecisionWriteFence(
                        reservation=reservation,
                        _execute=conn.execute,
                        _load=lambda: conn.execute(
                            self._human_decision_reservation_generation_select_sql(),
                            params,
                        ).fetchone(),
                    )
                    yield fence
                    if not fence._finalized:
                        raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                except Exception:
                    raise
                finally:
                    self._human_decision_transaction.active = False
            return

        with self._postgres_mutation_cursor() as cur:
            reservation = _validate(
                self._postgres_reservation_row(
                    cur,
                    tenant_id=tenant_id,
                    governed_action_key=governed_action_key,
                    reservation_version=reservation_version,
                    for_update=True,
                )
            )
            self._human_decision_transaction.active = True
            try:
                fence = HumanDecisionWriteFence(
                    reservation=reservation,
                    _execute=lambda sql, values: cur.execute(self._translate_sql(sql), values),
                    _load=lambda: self._postgres_reservation_row(
                        cur,
                        tenant_id=tenant_id,
                        governed_action_key=governed_action_key,
                        reservation_version=reservation_version,
                        for_update=False,
                    ),
                )
                yield fence
                if not fence._finalized:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
            finally:
                self._human_decision_transaction.active = False

    @contextmanager
    def hold_human_decision_recovery_fence(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
    ) -> Iterator[HumanDecisionRecoveryFence]:
        """Lock one exact null-ref recovery generation through event restoration."""

        if getattr(self._human_decision_transaction, "active", False):
            raise RuntimeError("nested human-decision recovery fence is forbidden")

        def _validate(row: Any) -> HumanDecisionReservationRecord:
            if row is None:
                raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
            record = self._row_to_human_decision_reservation(row)
            if (
                record.tenant_id != tenant_id
                or record.governed_action_key != governed_action_key
                or record.reservation_id != reservation_id
                or record.reservation_version != reservation_version
                or record.state != "recovery_required"
                or record.record_ref is not None
                or record.record_sha256 is not None
                or record.durable_event_id is not None
                or record.committed_at is not None
                or record.reconciled_at is not None
            ):
                raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
            return record

        params = (tenant_id, governed_action_key, reservation_version)
        if self.backend == "sqlite":
            with self._lock, self._sqlite_mutation_connection() as conn:
                try:
                    reservation = _validate(
                        conn.execute(
                            self._human_decision_reservation_generation_select_sql(),
                            params,
                        ).fetchone()
                    )
                    self._human_decision_transaction.active = True
                    fence = HumanDecisionRecoveryFence(
                        reservation=reservation,
                        _execute=conn.execute,
                        _load=lambda: conn.execute(
                            self._human_decision_reservation_generation_select_sql(),
                            params,
                        ).fetchone(),
                    )
                    yield fence
                    if not fence._finalized:
                        raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                except BaseException:
                    raise
                finally:
                    self._human_decision_transaction.active = False
            return

        with self._postgres_mutation_cursor() as cur:
            reservation = _validate(
                self._postgres_reservation_row(
                    cur,
                    tenant_id=tenant_id,
                    governed_action_key=governed_action_key,
                    reservation_version=reservation_version,
                    for_update=True,
                )
            )
            self._human_decision_transaction.active = True
            try:
                fence = HumanDecisionRecoveryFence(
                    reservation=reservation,
                    _execute=lambda sql, values: cur.execute(self._translate_sql(sql), values),
                    _load=lambda: self._postgres_reservation_row(
                        cur,
                        tenant_id=tenant_id,
                        governed_action_key=governed_action_key,
                        reservation_version=reservation_version,
                        for_update=False,
                    ),
                )
                yield fence
                if not fence._finalized:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
            finally:
                self._human_decision_transaction.active = False

    def mark_human_decision_recovery_required(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        record_ref: str | None = None,
        record_sha256: str | None = None,
        durable_event_id: str | None = None,
    ) -> HumanDecisionReservationRecord:
        """Freeze a partial attempt for explicit artifact/event reconciliation."""

        supplied_record = (record_ref, record_sha256, durable_event_id)
        if any(value is not None for value in supplied_record) and (
            not all(isinstance(value, str) and value for value in supplied_record)
            or not _is_sha256_ref(record_ref)
            or record_ref != record_sha256
        ):
            raise ValueError("human-decision orphan record binding is invalid")
        sql = """
            UPDATE runtime_human_decision_reservations
            SET state = 'recovery_required', record_ref = ?, record_sha256 = ?,
                durable_event_id = ?
            WHERE tenant_id = ? AND governed_action_key = ?
              AND reservation_id = ? AND reservation_version = ?
              AND state = 'reserved'
              AND record_ref IS NULL AND record_sha256 IS NULL
              AND durable_event_id IS NULL AND committed_at IS NULL
              AND reconciled_at IS NULL
        """
        params = (
            record_ref,
            record_sha256,
            durable_event_id,
            tenant_id,
            governed_action_key,
            reservation_id,
            reservation_version,
        )
        if self.backend == "sqlite":
            with self._lock, self._sqlite_mutation_connection() as conn:
                cursor = conn.execute(sql, params)
                if cursor.rowcount != 1:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                row = conn.execute(
                    self._human_decision_reservation_generation_select_sql(),
                    (tenant_id, governed_action_key, reservation_version),
                ).fetchone()
        else:
            with self._postgres_mutation_cursor() as cur:
                cur.execute(self._translate_sql(sql), params)
                if cur.rowcount != 1:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                row = self._postgres_reservation_row(
                    cur,
                    tenant_id=tenant_id,
                    governed_action_key=governed_action_key,
                    reservation_version=reservation_version,
                    for_update=False,
                )
        record = self._row_to_human_decision_reservation(row) if row is not None else None
        if (
            record is None
            or record.reservation_id != reservation_id
            or record.reservation_version != reservation_version
            or record.state != "recovery_required"
            or record.record_ref != record_ref
            or record.record_sha256 != record_sha256
            or record.durable_event_id != durable_event_id
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        return record

    def _reconcile_orphan_human_decision_reservation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        reconciled_at: datetime,
    ) -> HumanDecisionReservationRecord:
        """Mark one independently verified signed orphan as historical."""

        reconciled = _required_aware_datetime(reconciled_at, field_name="reconciled_at")
        sql = """
            UPDATE runtime_human_decision_reservations
            SET state = 'reconciled_orphan', reconciled_at = ?
            WHERE tenant_id = ? AND governed_action_key = ?
              AND reservation_id = ? AND reservation_version = ?
              AND state = 'recovery_required'
              AND record_ref IS NOT NULL AND record_sha256 IS NOT NULL
              AND durable_event_id IS NOT NULL
        """
        self._execute(
            sql,
            (
                _human_decision_iso(reconciled),
                tenant_id,
                governed_action_key,
                reservation_id,
                reservation_version,
            ),
        )
        record = self.get_human_decision_reservation_generation(
            tenant_id=tenant_id,
            governed_action_key=governed_action_key,
            reservation_version=reservation_version,
        )
        if (
            record is None
            or record.reservation_id != reservation_id
            or record.state != "reconciled_orphan"
        ):
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        return record

    def _reconcile_empty_human_decision_reservation(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        reconciled_at: datetime,
    ) -> HumanDecisionReservationRecord:
        """Admit a proven-empty crashed generation so a later call may replace it."""

        reconciled = _required_aware_datetime(reconciled_at, field_name="reconciled_at")
        sql = """
            UPDATE runtime_human_decision_reservations
            SET state = 'reconciled_empty', reconciled_at = ?,
                record_ref = NULL, record_sha256 = NULL,
                durable_event_id = NULL, committed_at = NULL
            WHERE tenant_id = ? AND governed_action_key = ?
              AND reservation_id = ? AND reservation_version = ?
              AND state = 'recovery_required'
              AND record_ref IS NULL AND record_sha256 IS NULL
              AND durable_event_id IS NULL AND committed_at IS NULL
              AND reconciled_at IS NULL
        """
        params = (
            _human_decision_iso(reconciled),
            tenant_id,
            governed_action_key,
            reservation_id,
            reservation_version,
        )
        if self.backend == "sqlite":
            with self._lock, self._sqlite_mutation_connection() as conn:
                cursor = conn.execute(sql, params)
                if cursor.rowcount != 1:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                row = conn.execute(
                    self._human_decision_reservation_generation_select_sql(),
                    (tenant_id, governed_action_key, reservation_version),
                ).fetchone()
        else:
            with self._postgres_mutation_cursor() as cur:
                cur.execute(self._translate_sql(sql), params)
                if cur.rowcount != 1:
                    raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
                row = self._postgres_reservation_row(
                    cur,
                    tenant_id=tenant_id,
                    governed_action_key=governed_action_key,
                    reservation_version=reservation_version,
                    for_update=False,
                )
        if row is None:  # pragma: no cover - exact update and transaction invariant
            raise ValueError("DS9-RESERVATION-RECOVERY-REQUIRED")
        return self._row_to_human_decision_reservation(row)

    def _reserve_human_decision_sqlite(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        binding_sha256: str,
        now: datetime,
        lease_expires_at: datetime,
        record_valid_until: datetime,
    ) -> HumanDecisionReservationResult:
        with self._lock, self._sqlite_mutation_connection() as conn:
            row = conn.execute(
                self._human_decision_reservation_select_sql(),
                (tenant_id, governed_action_key),
            ).fetchone()
            if row is None:
                self._insert_human_decision_reservation(
                    conn.execute,
                    tenant_id=tenant_id,
                    governed_action_key=governed_action_key,
                    reservation_id=reservation_id,
                    reservation_version=1,
                    binding_sha256=binding_sha256,
                    now=now,
                    lease_expires_at=lease_expires_at,
                    record_valid_until=record_valid_until,
                    postgres=False,
                )
                row = conn.execute(
                    self._human_decision_reservation_select_sql(),
                    (tenant_id, governed_action_key),
                ).fetchone()
                return HumanDecisionReservationResult(
                    acquired=True,
                    issue_code=None,
                    reservation=self._row_to_human_decision_reservation(row),
                )
            current = self._row_to_human_decision_reservation(row)
            result = self._classify_or_replace_human_decision_reservation(
                execute=conn.execute,
                load=lambda: conn.execute(
                    self._human_decision_reservation_select_sql(),
                    (tenant_id, governed_action_key),
                ).fetchone(),
                current=current,
                reservation_id=reservation_id,
                binding_sha256=binding_sha256,
                now=now,
                lease_expires_at=lease_expires_at,
                record_valid_until=record_valid_until,
                postgres=False,
            )
            return result

    def _reserve_human_decision_postgres(
        self,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        binding_sha256: str,
        now: datetime,
        lease_expires_at: datetime,
        record_valid_until: datetime,
    ) -> HumanDecisionReservationResult:
        with self._postgres_mutation_cursor() as cur:
            insert_sql = self._human_decision_reservation_insert_sql(
                on_conflict=True,
            )
            cur.execute(
                self._translate_sql(insert_sql),
                self._human_decision_reservation_insert_params(
                    tenant_id=tenant_id,
                    governed_action_key=governed_action_key,
                    reservation_id=reservation_id,
                    reservation_version=1,
                    binding_sha256=binding_sha256,
                    now=now,
                    lease_expires_at=lease_expires_at,
                    record_valid_until=record_valid_until,
                ),
            )
            if cur.rowcount == 1:
                row = self._postgres_reservation_row(
                    cur,
                    tenant_id=tenant_id,
                    governed_action_key=governed_action_key,
                    for_update=False,
                )
                return HumanDecisionReservationResult(
                    acquired=True,
                    issue_code=None,
                    reservation=self._row_to_human_decision_reservation(row),
                )
            row = self._postgres_reservation_row(
                cur,
                tenant_id=tenant_id,
                governed_action_key=governed_action_key,
                for_update=True,
            )
            if row is None:  # pragma: no cover - ON CONFLICT owner row invariant
                raise RuntimeError("human-decision reservation conflict row disappeared")
            current = self._row_to_human_decision_reservation(row)
            return self._classify_or_replace_human_decision_reservation(
                execute=cur.execute,
                load=lambda: self._postgres_reservation_row(
                    cur,
                    tenant_id=tenant_id,
                    governed_action_key=governed_action_key,
                    for_update=False,
                ),
                current=current,
                reservation_id=reservation_id,
                binding_sha256=binding_sha256,
                now=now,
                lease_expires_at=lease_expires_at,
                record_valid_until=record_valid_until,
                postgres=True,
            )

    def _classify_or_replace_human_decision_reservation(
        self,
        *,
        execute: Any,
        load: Any,
        current: HumanDecisionReservationRecord,
        reservation_id: str,
        binding_sha256: str,
        now: datetime,
        lease_expires_at: datetime,
        record_valid_until: datetime,
        postgres: bool,
    ) -> HumanDecisionReservationResult:
        if current.state == "reserved":
            if current.lease_expires_at > now:
                return HumanDecisionReservationResult(
                    acquired=False,
                    issue_code="DS9-OVERLAPPING-REISSUE",
                    reservation=current,
                )
            recovery_sql = """
                UPDATE runtime_human_decision_reservations
                SET state = 'recovery_required'
                WHERE tenant_id = ? AND governed_action_key = ?
                  AND reservation_id = ? AND reservation_version = ?
                  AND state = 'reserved' AND lease_expires_at <= ?
            """
            execute(
                self._translate_sql(recovery_sql) if postgres else recovery_sql,
                (
                    current.tenant_id,
                    current.governed_action_key,
                    current.reservation_id,
                    current.reservation_version,
                    _human_decision_iso(now),
                ),
            )
            recovered = self._row_to_human_decision_reservation(load())
            return HumanDecisionReservationResult(
                acquired=False,
                issue_code="DS9-RESERVATION-RECOVERY-REQUIRED",
                reservation=recovered,
            )
        if current.state == "recovery_required":
            return HumanDecisionReservationResult(
                acquired=False,
                issue_code="DS9-RESERVATION-RECOVERY-REQUIRED",
                reservation=current,
            )
        if current.state == "committed" and current.record_valid_until > now:
            return HumanDecisionReservationResult(
                acquired=False,
                issue_code="DS9-OVERLAPPING-REISSUE",
                reservation=current,
            )
        next_version = current.reservation_version + 1
        if current.state == "committed":
            expire_sql = """
                UPDATE runtime_human_decision_reservations
                SET state = 'expired'
                WHERE tenant_id = ? AND governed_action_key = ?
                  AND reservation_version = ? AND state = 'committed'
                  AND record_valid_until <= ?
            """
            cursor = execute(
                self._translate_sql(expire_sql) if postgres else expire_sql,
                (
                    current.tenant_id,
                    current.governed_action_key,
                    current.reservation_version,
                    _human_decision_iso(now),
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("human-decision committed generation expiry CAS failed")
        cursor = self._insert_human_decision_reservation(
            execute,
            tenant_id=current.tenant_id,
            governed_action_key=current.governed_action_key,
            reservation_id=reservation_id,
            reservation_version=next_version,
            binding_sha256=binding_sha256,
            now=now,
            lease_expires_at=lease_expires_at,
            record_valid_until=record_valid_until,
            postgres=postgres,
        )
        if cursor.rowcount != 1:
            if not postgres:
                raise RuntimeError("human-decision reservation generation insert lost its CAS")
            winner = self._row_to_human_decision_reservation(load())
            return HumanDecisionReservationResult(
                acquired=False,
                issue_code=(
                    "DS9-RESERVATION-RECOVERY-REQUIRED"
                    if winner.state == "recovery_required"
                    else "DS9-OVERLAPPING-REISSUE"
                ),
                reservation=winner,
            )
        replacement = self._row_to_human_decision_reservation(load())
        return HumanDecisionReservationResult(
            acquired=True,
            issue_code=None,
            reservation=replacement,
        )

    @staticmethod
    def _human_decision_reservation_select_sql() -> str:
        return """
            SELECT tenant_id, governed_action_key, reservation_id,
                   reservation_version, binding_sha256, state, reserved_at,
                   lease_expires_at, record_valid_until, record_ref,
                   record_sha256, durable_event_id, committed_at, reconciled_at
            FROM runtime_human_decision_reservations
            WHERE tenant_id = ? AND governed_action_key = ?
            ORDER BY reservation_version DESC
            LIMIT 1
        """

    @staticmethod
    def _human_decision_reservation_generation_select_sql() -> str:
        return """
            SELECT tenant_id, governed_action_key, reservation_id,
                   reservation_version, binding_sha256, state, reserved_at,
                   lease_expires_at, record_valid_until, record_ref,
                   record_sha256, durable_event_id, committed_at, reconciled_at
            FROM runtime_human_decision_reservations
            WHERE tenant_id = ? AND governed_action_key = ?
              AND reservation_version = ?
        """

    @staticmethod
    def _human_decision_reservation_insert_sql(*, on_conflict: bool) -> str:
        suffix = " ON CONFLICT DO NOTHING" if on_conflict else ""
        return (
            "INSERT INTO runtime_human_decision_reservations ("
            "tenant_id, governed_action_key, reservation_id, reservation_version, "
            "binding_sha256, state, reserved_at, lease_expires_at, record_valid_until, "
            "record_ref, record_sha256, durable_event_id, committed_at, reconciled_at"
            ") VALUES (?, ?, ?, ?, ?, 'reserved', ?, ?, ?, NULL, NULL, NULL, NULL, NULL)" + suffix
        )

    @staticmethod
    def _human_decision_reservation_insert_params(
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        binding_sha256: str,
        now: datetime,
        lease_expires_at: datetime,
        record_valid_until: datetime,
    ) -> tuple[Any, ...]:
        return (
            tenant_id,
            governed_action_key,
            reservation_id,
            reservation_version,
            binding_sha256,
            _human_decision_iso(now),
            _human_decision_iso(lease_expires_at),
            _human_decision_iso(record_valid_until),
        )

    def _insert_human_decision_reservation(
        self,
        execute: Any,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        reservation_version: int,
        binding_sha256: str,
        now: datetime,
        lease_expires_at: datetime,
        record_valid_until: datetime,
        postgres: bool,
    ) -> Any:
        sql = self._human_decision_reservation_insert_sql(on_conflict=postgres)
        if postgres:
            sql = self._translate_sql(sql)
        return execute(
            sql,
            self._human_decision_reservation_insert_params(
                tenant_id=tenant_id,
                governed_action_key=governed_action_key,
                reservation_id=reservation_id,
                reservation_version=reservation_version,
                binding_sha256=binding_sha256,
                now=now,
                lease_expires_at=lease_expires_at,
                record_valid_until=record_valid_until,
            ),
        )

    def _postgres_reservation_row(
        self,
        cur: Any,
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_version: int | None = None,
        for_update: bool,
    ) -> dict[str, Any] | None:
        if reservation_version is None:
            sql = self._human_decision_reservation_select_sql()
            params: tuple[Any, ...] = (tenant_id, governed_action_key)
        else:
            sql = self._human_decision_reservation_generation_select_sql()
            params = (tenant_id, governed_action_key, reservation_version)
        if for_update:
            sql += " FOR UPDATE"
        cur.execute(self._translate_sql(sql), params)
        row = cur.fetchone()
        if row is None:
            return None
        columns = [description[0] for description in (cur.description or ())]
        return dict(zip(columns, row, strict=True))

    @staticmethod
    def _row_to_human_decision_reservation(row: Any) -> HumanDecisionReservationRecord:
        return HumanDecisionReservationRecord(
            tenant_id=str(row["tenant_id"]),
            governed_action_key=str(row["governed_action_key"]),
            reservation_id=str(row["reservation_id"]),
            reservation_version=int(row["reservation_version"]),
            binding_sha256=str(row["binding_sha256"]),
            state=cast("HumanDecisionReservationState", str(row["state"])),
            reserved_at=cast("datetime", _parse_dt(row["reserved_at"])),
            lease_expires_at=cast("datetime", _parse_dt(row["lease_expires_at"])),
            record_valid_until=cast("datetime", _parse_dt(row["record_valid_until"])),
            record_ref=_string_or_none(row["record_ref"]),
            record_sha256=_string_or_none(row["record_sha256"]),
            durable_event_id=_string_or_none(row["durable_event_id"]),
            committed_at=_parse_dt(row["committed_at"]),
            reconciled_at=_parse_dt(row["reconciled_at"]),
        )

    @staticmethod
    def _validate_human_decision_reservation_input(
        *,
        tenant_id: str,
        governed_action_key: str,
        reservation_id: str,
        binding_sha256: str,
        now: datetime,
        lease_seconds: int,
        record_valid_until: datetime,
    ) -> None:
        if not tenant_id.strip() or not reservation_id.strip():
            raise ValueError("human-decision reservation identity fields are required")
        if not _is_sha256_ref(governed_action_key) or not _is_sha256_ref(binding_sha256):
            raise ValueError("human-decision reservation hashes are invalid")
        instant = _required_aware_datetime(now, field_name="now")
        valid_until = _required_aware_datetime(
            record_valid_until,
            field_name="record_valid_until",
        )
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("human-decision reservation lease must be positive")
        if valid_until <= instant:
            raise ValueError("human-decision record validity must end after reservation")

    def start_pre_admission_attempt(
        self,
        *,
        attempt_id: str,
        request_id: str,
        run_id: str,
        candidate_job_id: str,
        effective_execution_profile: str,
        intent_binding: Mapping[str, Any],
        producer_run_binding: Mapping[str, Any] | None,
        idempotency_key_sha256: str | None,
    ) -> tuple[ControlPreAdmissionAttemptRecord, bool]:
        """Claim the shared route-scoped intent before a billable provider preflight.

        The R3 row is a typed read model and append-only observation stream. Its
        idempotency authority is the shared runtime operation intent identity.
        """
        if len(attempt_id) != 32 or any(c not in "0123456789abcdef" for c in attempt_id):
            raise ValueError("control_pre_admission_attempt_id_invalid")
        if not all(
            value and value == value.strip() for value in (request_id, run_id, candidate_job_id)
        ):
            raise ValueError("control_pre_admission_identity_not_established")
        if (
            idempotency_key_sha256 is None
            or len(idempotency_key_sha256) != 64
            or any(c not in "0123456789abcdef" for c in idempotency_key_sha256)
        ):
            raise ValueError("control_pre_admission_idempotency_key_required")
        normalized_intent = json.loads(
            json.dumps(
                dict(intent_binding),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        )
        if not _pre_admission_intent_schema_valid(normalized_intent):
            raise ValueError("control_pre_admission_intent_schema_invalid")
        if normalized_intent.get("effective_execution_profile") != effective_execution_profile:
            raise ValueError("control_pre_admission_intent_profile_mismatch")
        request_digest = normalized_intent.get("request_content_sha256")
        resource_digest = normalized_intent.get("authorization_resource_sha256")
        if (
            not isinstance(request_digest, str)
            or len(request_digest) != 71
            or not request_digest.startswith("sha256:")
            or any(character not in "0123456789abcdef" for character in request_digest[7:])
            or normalized_intent.get("authorization_permission") != "runs.launch"
            or not isinstance(resource_digest, str)
            or len(resource_digest) != 71
            or not resource_digest.startswith("sha256:")
            or any(character not in "0123456789abcdef" for character in resource_digest[7:])
        ):
            raise ValueError("control_pre_admission_intent_authorization_basis_invalid")
        tenant_id = normalized_intent.get("tenant_id")
        cell_id = normalized_intent.get("cell_id")
        actor_subject = normalized_intent.get("actor_subject")
        scope_sentinels = {
            "unknown",
            "tenant-unknown",
            "cell-unknown",
            "anonymous",
            "none",
            "null",
        }
        if any(
            not isinstance(value, str)
            or not value
            or value != value.strip()
            or value.casefold() in scope_sentinels
            for value in (tenant_id, cell_id, actor_subject)
        ):
            raise ValueError("control_pre_admission_scope_not_established")
        expected_attempt = _pre_admission_attempt_id(
            tenant_id, cell_id, actor_subject, idempotency_key_sha256
        )
        if attempt_id != expected_attempt:
            raise ValueError("control_pre_admission_attempt_id_not_bound_to_scoped_key")
        normalized_binding = (
            json.loads(
                json.dumps(
                    dict(producer_run_binding),
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            )
            if producer_run_binding is not None
            else None
        )
        if normalized_binding is not None and (
            set(normalized_binding)
            != {
                "schema_version",
                "run_id",
                "tenant_id",
                "cell_id",
                "profile_id",
                "control_job_id",
            }
            or normalized_binding.get("schema_version")
            != "polisyos.scientist.budget_ledger.producer_run_binding.v1"
            or normalized_binding.get("run_id") != run_id
            or normalized_binding.get("control_job_id") != candidate_job_id
            or normalized_binding.get("profile_id") != effective_execution_profile
            or normalized_binding.get("tenant_id") != tenant_id
            or normalized_binding.get("cell_id") != cell_id
        ):
            raise ValueError("control_pre_admission_producer_binding_mismatch")
        canonical_intent = json.dumps(
            normalized_intent, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        intent_sha256 = hashlib.sha256(canonical_intent.encode("utf-8")).hexdigest()
        operation_key = RuntimeOperationIntentKey(
            purpose="control.nl_pre_admission.v1",
            tenant_id=str(tenant_id),
            cell_id=str(cell_id),
            actor_subject_sha256=hashlib.sha256(str(actor_subject).encode("utf-8")).hexdigest(),
            run_id=run_id,
            intent_id=attempt_id,
            body_sha256=intent_sha256,
            scope_kind="route",
            scope_id="control.runs.nl",
        )
        now = _utc_now()
        with self._job_transaction():
            claim = self.begin_runtime_operation_intent(operation_key)
            if claim.disposition == "body_conflict":
                raise ControlPreAdmissionIdempotencyConflictError(claim.record.intent_id)
            if claim.disposition != "owner":
                record = self.get_pre_admission_attempt(claim.record.intent_id)
                if record is None:
                    raise RuntimeError(
                        "shared runtime intent has no typed pre-admission projection"
                    )
                if record.intent_sha256 != intent_sha256:
                    raise ControlPreAdmissionIdempotencyConflictError(record.attempt_id)
                return record, False
            if claim.owner_token is None:
                raise RuntimeError("shared runtime operation owner credential is absent")
            self._execute(
                """
                INSERT INTO control_pre_admission_attempts (
                    attempt_id, intent_sha256, intent_binding_json,
                    producer_run_binding_json, idempotency_key_sha256, owner_token,
                    request_id, run_id, candidate_job_id, job_id, tenant_id,
                    cell_id, actor_subject, effective_execution_profile, status,
                    producer_event_ids_json, producer_event_observation,
                    failure_code, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 'started', '[]',
                    'not_applicable', NULL, ?, ?)
                """,
                (
                    attempt_id,
                    intent_sha256,
                    canonical_intent,
                    json.dumps(normalized_binding, sort_keys=True, separators=(",", ":"))
                    if normalized_binding is not None
                    else None,
                    idempotency_key_sha256,
                    claim.owner_token,
                    request_id,
                    run_id,
                    candidate_job_id,
                    tenant_id,
                    cell_id,
                    actor_subject,
                    effective_execution_profile,
                    _iso(now),
                    _iso(now),
                ),
            )
            self._append_pre_admission_attempt_event(
                attempt_id=attempt_id,
                sequence=1,
                event_type="started",
                producer_event_ids=(),
                producer_event_observation="not_applicable",
                producer_no_call_reason=None,
                failure_code=None,
                job_id=None,
                observed_at=now,
                run_id=run_id,
            )
            record = self.get_pre_admission_attempt(attempt_id)
            if record is None:
                raise RuntimeError("control_pre_admission_attempt_start_not_observed")
            return record, True

    def observe_pre_admission_attempt(
        self,
        *,
        attempt_id: str,
        event_type: ControlPreAdmissionAttemptStatus,
        producer_event_ids: tuple[str, ...] = (),
        producer_event_observation: ProducerCallState = "not_applicable",
        producer_no_call_reason: NoCallReason | None = None,
        failure_code: str | None = None,
        job_id: str | None = None,
    ) -> ControlPreAdmissionAttemptRecord:
        """Append a typed observation and project it atomically to outbox/history."""
        if event_type not in {"settled", "admitted", "refused", "cancelled", "failed"}:
            raise ValueError("control_pre_admission_event_type_invalid")
        if not isinstance(producer_event_ids, tuple) or any(
            not isinstance(ref, str) or not ref or ref != ref.strip() for ref in producer_event_ids
        ):
            raise ValueError("control_pre_admission_producer_event_ref_invalid")
        if len(set(producer_event_ids)) != len(producer_event_ids):
            raise ValueError("control_pre_admission_producer_event_ref_duplicate")
        normalized_refs = tuple(sorted(producer_event_ids))
        validate_producer_call_observation(producer_event_observation, producer_no_call_reason)
        if producer_no_call_reason is not None and failure_code != producer_no_call_reason:
            raise ValueError("control_pre_admission_no_call_reason_failure_code_mismatch")
        if failure_code is not None and (
            not failure_code
            or len(failure_code) > 96
            or any(
                c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
                for c in failure_code
            )
        ):
            raise ValueError("control_pre_admission_failure_code_invalid")
        now = _utc_now()
        with self._job_transaction():
            suffix = " FOR UPDATE" if self.backend == "postgres" else ""
            row = self._fetchone(
                f"SELECT * FROM control_pre_admission_attempts WHERE attempt_id = ?{suffix}",
                (attempt_id,),
            )
            if row is None:
                raise KeyError(attempt_id)
            current = str(row["status"])
            raw_old_refs = row["producer_event_ids_json"]
            if not isinstance(raw_old_refs, str) or not raw_old_refs:
                raise RuntimeError("control_pre_admission_stored_producer_refs_missing")
            old_refs_json = json.loads(raw_old_refs)
            if not isinstance(old_refs_json, list):
                raise RuntimeError("control_pre_admission_stored_producer_refs_invalid")
            old_refs = tuple(old_refs_json)
            if old_refs != tuple(sorted(set(old_refs))) or any(
                not isinstance(ref, str) or not ref or ref != ref.strip() for ref in old_refs
            ):
                raise RuntimeError("control_pre_admission_stored_producer_refs_invalid")
            all_refs = tuple(sorted(set(old_refs).union(normalized_refs)))
            old_observation = row["producer_event_observation"]
            old_reason = row["failure_code"] if old_observation == "no_call" else None
            try:
                validate_producer_call_observation(old_observation, old_reason)
            except (TypeError, ValueError) as exc:
                raise RuntimeError("control_pre_admission_stored_observation_invalid") from exc
            if producer_event_observation not in PRODUCER_CALL_STATE_VALUES:
                raise ValueError("control_pre_admission_observation_invalid")
            observation = (
                "unavailable"
                if "unavailable" in {old_observation, producer_event_observation}
                else "complete"
                if "complete" in {old_observation, producer_event_observation}
                else "no_call"
                if "no_call" in {old_observation, producer_event_observation}
                else "not_applicable"
            )
            profile = str(row["effective_execution_profile"])
            if producer_event_observation == "no_call" and (
                event_type != "refused"
                or current != "started"
                or old_observation != "not_applicable"
                or old_refs
                or normalized_refs
                or producer_no_call_reason not in NO_CALL_REASON_VALUES
                or failure_code != producer_no_call_reason
            ):
                raise ValueError("control_pre_admission_no_call_basis_invalid")
            allowed = {
                "started": {"settled", "refused", "cancelled", "failed"},
                "settled": {"admitted", "refused", "cancelled", "failed"},
            }
            if event_type == "admitted" and current == "started" and profile == "dev":
                allowed["started"].add("admitted")
            if event_type not in allowed.get(current, set()):
                raise ValueError("control_pre_admission_transition_invalid")
            if event_type == "settled" and (
                profile not in CONTROL_PRE_ADMISSION_SETTLEMENT_REQUIRED_PROFILES
                or producer_event_observation != "complete"
                or not normalized_refs
            ):
                raise ValueError("control_pre_admission_settlement_evidence_incomplete")
            if current == "started" and event_type in {
                "refused",
                "cancelled",
                "failed",
            }:
                safe_no_call_refusal = (
                    event_type == "refused" and producer_event_observation == "no_call"
                )
                unresolved_provider_call = (
                    event_type in {"cancelled", "failed"}
                    and producer_event_observation == "unavailable"
                )
                if not safe_no_call_refusal and not unresolved_provider_call:
                    raise ValueError(
                        "control_pre_admission_terminal_requires_settlement_or_no_call"
                    )
            if event_type == "admitted":
                if current == "started" and (
                    profile != "dev"
                    or old_observation != "not_applicable"
                    or producer_event_observation != "not_applicable"
                    or old_refs
                    or normalized_refs
                ):
                    raise ValueError("control_pre_admission_direct_admission_unproven")
                if current == "settled" and (
                    profile not in CONTROL_PRE_ADMISSION_SETTLEMENT_REQUIRED_PROFILES
                    or observation != "complete"
                    or not all_refs
                ):
                    raise ValueError("control_pre_admission_admission_settlement_unproven")
            sequence_row = self._fetchone(
                """SELECT COALESCE(MAX(sequence_no), 0) + 1 AS next_sequence
                   FROM control_pre_admission_attempt_events WHERE attempt_id = ?""",
                (attempt_id,),
            )
            sequence = int(sequence_row["next_sequence"])
            event_job_id = job_id or row["job_id"]
            if event_type == "admitted" and (
                not isinstance(event_job_id, str)
                or not event_job_id
                or event_job_id != event_job_id.strip()
            ):
                raise ValueError("control_pre_admission_admission_job_not_established")
            if producer_event_observation == "complete" and not all_refs:
                raise ValueError("control_pre_admission_complete_observation_without_events")
            if producer_event_observation in {"not_applicable", "no_call"} and normalized_refs:
                raise ValueError("control_pre_admission_non_call_observation_with_event_refs")
            changed = self._execute(
                """
                UPDATE control_pre_admission_attempts
                SET status = ?, producer_event_ids_json = ?,
                    producer_event_observation = ?, failure_code = COALESCE(?, failure_code),
                    job_id = COALESCE(?, job_id), updated_at = ?
                WHERE attempt_id = ? AND status = ?
                """,
                (
                    event_type,
                    json.dumps(all_refs, separators=(",", ":")),
                    observation,
                    failure_code,
                    job_id,
                    _iso(now),
                    attempt_id,
                    current,
                ),
            )
            if changed != 1:
                raise ValueError("control_pre_admission_transition_conflict")
            event_id = self._append_pre_admission_attempt_event(
                attempt_id=attempt_id,
                sequence=sequence,
                event_type=event_type,
                producer_event_ids=all_refs,
                producer_event_observation=observation,
                producer_no_call_reason=producer_no_call_reason,
                failure_code=failure_code,
                job_id=event_job_id,
                observed_at=now,
                run_id=str(row["run_id"]),
            )
            operation_key = self._pre_admission_operation_key(row)
            owner_token = _string_or_none(row["owner_token"])
            if owner_token is None:
                raise RuntimeError("pre-admission projection lost its shared owner credential")
            if event_type == "admitted":
                self.complete_runtime_operation_intent_with_observation(
                    key=operation_key,
                    owner_token=owner_token,
                    result_ref_json=json.dumps(
                        {
                            "attempt_id": attempt_id,
                            "run_id": str(row["run_id"]),
                            "job_id": event_job_id,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    event_id=event_id,
                )
                self._execute(
                    "UPDATE control_pre_admission_attempts SET owner_token = NULL WHERE attempt_id = ?",
                    (attempt_id,),
                )
            elif event_type == "refused":
                transition = (
                    self.require_runtime_operation_recovery
                    if observation == "unavailable"
                    else self.refuse_runtime_operation_intent
                )
                transition(
                    key=operation_key,
                    owner_token=owner_token,
                    reason_code=failure_code or "control_pre_admission_refused",
                )
                self._execute(
                    "UPDATE control_pre_admission_attempts SET owner_token = NULL WHERE attempt_id = ?",
                    (attempt_id,),
                )
            elif event_type in {"cancelled", "failed"}:
                self.require_runtime_operation_recovery(
                    key=operation_key,
                    owner_token=owner_token,
                    reason_code=failure_code or f"control_pre_admission_{event_type}",
                )
                self._execute(
                    "UPDATE control_pre_admission_attempts SET owner_token = NULL WHERE attempt_id = ?",
                    (attempt_id,),
                )
            record = self.get_pre_admission_attempt(attempt_id)
            if record is None:
                raise RuntimeError("control_pre_admission_attempt_update_not_observed")
            return record

    def pre_admission_slot_is_unclaimed(
        self, *, tenant_id: str, cell_id: str, actor_subject: str, key_digest: str
    ) -> bool:
        """Require absence of both the typed projection and its durable operation owner."""
        attempt_id = _pre_admission_attempt_id(tenant_id, cell_id, actor_subject, key_digest)
        row = self._fetchone(
            "SELECT 1 FROM control_pre_admission_attempts WHERE attempt_id = ? "
            "UNION ALL SELECT 1 FROM runtime_operation_intents "
            + self._runtime_operation_intent_where()
            + " LIMIT 1",
            (
                attempt_id,
                "control.nl_pre_admission.v1",
                tenant_id,
                cell_id,
                hashlib.sha256(actor_subject.encode("utf-8")).hexdigest(),
                "route",
                "control.runs.nl",
                attempt_id,
            ),
        )
        return row is None

    def get_pre_admission_attempt_by_idempotency_key(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        actor_subject: str,
        idempotency_key_sha256: str,
    ) -> ControlPreAdmissionAttemptRecord | None:
        """Resolve a route-scoped intent only within the complete authenticated scope."""
        scope = (tenant_id, cell_id, actor_subject)
        if any(
            not isinstance(value, str) or not value or value != value.strip() for value in scope
        ):
            raise ValueError("control_pre_admission_scope_not_established")
        if len(idempotency_key_sha256) != 64 or any(
            character not in "0123456789abcdef" for character in idempotency_key_sha256
        ):
            raise ValueError("control_pre_admission_idempotency_digest_invalid")
        attempt_id = _pre_admission_attempt_id(
            tenant_id, cell_id, actor_subject, idempotency_key_sha256
        )
        record = self.get_pre_admission_attempt(attempt_id)
        if record is None:
            return None
        if (
            record.tenant_id,
            record.cell_id,
            record.actor_subject,
            record.idempotency_key_sha256,
        ) != (tenant_id, cell_id, actor_subject, idempotency_key_sha256):
            return None
        return record

    def get_pre_admission_attempt(
        self,
        attempt_id: str,
    ) -> ControlPreAdmissionAttemptRecord | None:
        """Return the exact durable pre-admission attempt and append-only history."""
        row = self._fetchone(
            "SELECT * FROM control_pre_admission_attempts WHERE attempt_id = ?",
            (attempt_id,),
        )
        if row is None:
            return None
        events = self._fetchall(
            """SELECT * FROM control_pre_admission_attempt_events
               WHERE attempt_id = ? ORDER BY sequence_no""",
            (attempt_id,),
        )
        operation_key = self._pre_admission_operation_key(row)
        shared = self.get_runtime_operation_intent(operation_key)
        if shared.record is None:
            raise RuntimeError("typed pre-admission projection has no shared runtime intent")
        owner = shared.record
        persisted_observation = row["producer_event_observation"]
        persisted_reason = row["failure_code"] if persisted_observation == "no_call" else None
        try:
            validate_producer_call_observation(persisted_observation, persisted_reason)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("pre-admission aggregate observation is invalid") from exc
        expected_state = {
            "started": "pending",
            "settled": "pending",
            "admitted": "completed",
            "refused": (
                "recovery_required" if persisted_observation == "unavailable" else "refused"
            ),
            "cancelled": "recovery_required",
            "failed": "recovery_required",
        }.get(str(row["status"]))
        if expected_state != shared.status:
            raise RuntimeError("typed pre-admission projection diverged from shared owner state")
        owner_token = row["owner_token"]
        if expected_state == "pending":
            if not isinstance(owner_token, str) or not owner_token:
                raise RuntimeError("pending pre-admission projection lost its shared owner token")
        elif owner_token is not None:
            raise RuntimeError("terminal pre-admission projection retained its shared owner token")
        if (
            owner.purpose != operation_key.purpose
            or owner.scope_kind != "route"
            or owner.scope_id != "control.runs.nl"
            or owner.tenant_id != str(row["tenant_id"])
            or owner.cell_id != str(row["cell_id"])
            or owner.actor_subject_sha256 != operation_key.actor_subject_sha256
            or owner.run_id != str(row["run_id"])
            or owner.intent_id != str(row["attempt_id"])
            or owner.body_sha256 != str(row["intent_sha256"])
        ):
            raise RuntimeError("typed pre-admission projection owner binding mismatch")
        try:
            key_digest = str(row["idempotency_key_sha256"])
            if len(key_digest) != 64 or any(
                character not in "0123456789abcdef" for character in key_digest
            ):
                raise ValueError("pre-admission idempotency digest is malformed")
            raw_intent_binding = row["intent_binding_json"]
            if not isinstance(raw_intent_binding, str) or not raw_intent_binding:
                raise ValueError("intent binding is missing")
            intent_binding = json.loads(raw_intent_binding)
            if not isinstance(intent_binding, dict):
                raise ValueError("intent binding must be a JSON object")
            canonical_intent = json.dumps(
                intent_binding, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
            content_sha256 = intent_binding.get("request_content_sha256")
            permission = intent_binding.get("authorization_permission")
            resource_sha256 = intent_binding.get("authorization_resource_sha256")
            binding_is_exact = (
                _pre_admission_intent_schema_valid(intent_binding)
                and permission == "runs.launch"
                and isinstance(resource_sha256, str)
                and len(resource_sha256) == 71
                and resource_sha256.startswith("sha256:")
                and all(character in "0123456789abcdef" for character in resource_sha256[7:])
                and hashlib.sha256(canonical_intent.encode("utf-8")).hexdigest()
                == str(row["intent_sha256"])
                and intent_binding.get("tenant_id") == str(row["tenant_id"])
                and intent_binding.get("cell_id") == str(row["cell_id"])
                and intent_binding.get("actor_subject") == str(row["actor_subject"])
                and intent_binding.get("effective_execution_profile")
                == str(row["effective_execution_profile"])
                and isinstance(content_sha256, str)
                and len(content_sha256) == 71
                and content_sha256.startswith("sha256:")
                and all(character in "0123456789abcdef" for character in content_sha256[7:])
            )
            expected_attempt_id = _pre_admission_attempt_id(
                str(row["tenant_id"]), str(row["cell_id"]), str(row["actor_subject"]), key_digest
            )
            if (
                not binding_is_exact
                or expected_attempt_id != str(row["attempt_id"])
                or str(row["effective_execution_profile"]) not in _EXECUTION_PROFILES
            ):
                raise ValueError("pre-admission binding does not match its route owner")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("typed pre-admission request binding is malformed") from exc
        record = self._row_to_pre_admission_attempt(row, events, owner)
        self._validate_pre_admission_attempt_history(record)
        return record

    def pre_admission_linked_job_evidence(
        self, record: ControlPreAdmissionAttemptRecord
    ) -> tuple[ControlJobRecord, ControlJobExecutionScope, dict[str, Any]] | None:
        """Resolve the exact legacy job and its reconciled creation-time evidence."""
        if record.job_id is None:
            return None
        job = self.get_job(record.job_id)
        if job is None:
            return None
        if (
            job.run_id != record.run_id
            or job.kind != "natural_language_run"
            or not job.payload_ref
            or job.effective_execution_profile != record.effective_execution_profile
        ):
            raise ControlJobExecutionAdmissionError("pre_admission_linked_job_identity_mismatch")
        scope, _, created = self._read_control_job_creation_envelope(job)
        issuer = created.get("actor_issuer_sha256")
        if issuer is None:
            return None
        if not _is_prefixed_sha256(issuer):
            raise ControlJobExecutionAdmissionError("pre_admission_linked_job_issuer_unverified")
        if (
            scope.status != "established"
            or not scope.actor_authenticated
            or (scope.tenant_id, scope.cell_id, scope.actor_subject)
            != (record.tenant_id, record.cell_id, record.actor_subject)
        ):
            raise ControlJobExecutionAdmissionError("pre_admission_linked_job_issuer_unverified")
        return job, scope, created

    @staticmethod
    def _validate_pre_admission_attempt_history(
        record: ControlPreAdmissionAttemptRecord,
    ) -> None:
        """Reconcile every status/event projection before exposing recovery evidence."""
        history = record.history
        if not history or [event.sequence for event in history] != list(range(1, len(history) + 1)):
            raise RuntimeError("pre-admission event history sequence is incomplete")
        if len({event.event_id for event in history}) != len(history):
            raise RuntimeError("pre-admission event history contains duplicate IDs")
        status = ""
        refs: set[str] = set()
        saw_complete = False
        saw_unavailable = False
        saw_no_call = False
        for index, event in enumerate(history):
            if event.event_type not in {
                "started",
                "settled",
                "admitted",
                "refused",
                "cancelled",
                "failed",
            }:
                raise RuntimeError("pre-admission event history has an unknown status")
            try:
                validate_producer_call_observation(
                    event.producer_event_observation, event.producer_no_call_reason
                )
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    "pre-admission event history has an unknown observation"
                ) from exc
            event_refs = tuple(event.producer_event_ids)
            if event_refs != tuple(sorted(set(event_refs))) or any(
                not isinstance(ref, str) or not ref or ref != ref.strip() for ref in event_refs
            ):
                raise RuntimeError("pre-admission event history refs are malformed")
            if event.producer_event_observation == "complete" and not event_refs:
                raise RuntimeError("pre-admission complete observation has no event refs")
            if event.producer_event_observation in {"not_applicable", "no_call"} and event_refs:
                raise RuntimeError("pre-admission no-call observation has event refs")
            if event.producer_event_observation == "no_call" and (
                event.failure_code != event.producer_no_call_reason
                or event.event_type != "refused"
                or status != "started"
                or saw_complete
                or saw_unavailable
                or saw_no_call
                or event.failure_code not in CONTROL_PRE_ADMISSION_NO_CALL_FAILURE_CODES
            ):
                raise RuntimeError(
                    "pre-admission no-call event lacks a trusted pre-call refusal basis"
                )
            if event.job_id is not None and event.job_id != record.candidate_job_id:
                raise RuntimeError("pre-admission event job does not match the immutable candidate")
            if not refs.issubset(set(event_refs)):
                raise RuntimeError("pre-admission event refs are not append-only")
            refs.update(event_refs)
            expected_observation = (
                "unavailable"
                if saw_unavailable or event.producer_event_observation == "unavailable"
                else "complete"
                if saw_complete or event.producer_event_observation == "complete"
                else "no_call"
                if saw_no_call or event.producer_event_observation == "no_call"
                else "not_applicable"
            )
            if event.producer_event_observation != expected_observation:
                raise RuntimeError("pre-admission event observation is not cumulative")
            saw_complete = saw_complete or event.producer_event_observation == "complete"
            saw_unavailable = saw_unavailable or event.producer_event_observation == "unavailable"
            saw_no_call = saw_no_call or event.producer_event_observation == "no_call"
            if index == 0:
                if (
                    event.event_type != "started"
                    or event.producer_event_observation != "not_applicable"
                    or event_refs
                    or event.failure_code is not None
                    or event.producer_no_call_reason is not None
                    or event.job_id is not None
                ):
                    raise RuntimeError("pre-admission history does not begin with an empty start")
            else:
                allowed = {
                    "started": {"settled", "refused", "cancelled", "failed"},
                    "settled": {"admitted", "refused", "cancelled", "failed"},
                }
                if (
                    event.event_type == "admitted"
                    and status == "started"
                    and record.effective_execution_profile == "dev"
                ):
                    allowed["started"].add("admitted")
                if event.event_type not in allowed.get(status, set()):
                    raise RuntimeError("pre-admission event history transition is invalid")
                if event.event_type == "settled" and (
                    record.effective_execution_profile
                    not in CONTROL_PRE_ADMISSION_SETTLEMENT_REQUIRED_PROFILES
                    or event.producer_event_observation != "complete"
                    or not event_refs
                ):
                    raise RuntimeError("pre-admission settled event lacks complete refs")
                if status == "started" and event.event_type in {
                    "refused",
                    "cancelled",
                    "failed",
                }:
                    safe_no_call_refusal = (
                        event.event_type == "refused"
                        and event.producer_event_observation == "no_call"
                    )
                    unresolved_provider_call = (
                        event.event_type in {"cancelled", "failed"}
                        and event.producer_event_observation == "unavailable"
                    )
                    if not safe_no_call_refusal and not unresolved_provider_call:
                        raise RuntimeError(
                            "pre-admission terminal event lacks settlement, no-call, or unresolved evidence"
                        )
                if event.event_type == "admitted":
                    if event.job_id != record.candidate_job_id:
                        raise RuntimeError("pre-admission admission lacks its exact created job")
                    if status == "started" and (
                        record.effective_execution_profile != "dev"
                        or event.producer_event_observation != "not_applicable"
                        or event_refs
                    ):
                        raise RuntimeError(
                            "pre-admission direct admission lacks a dev no-preflight basis"
                        )
                    if status == "settled" and (
                        record.effective_execution_profile
                        not in CONTROL_PRE_ADMISSION_SETTLEMENT_REQUIRED_PROFILES
                        or not saw_complete
                        or not refs
                    ):
                        raise RuntimeError(
                            "pre-admission admission lacks settled producer evidence"
                        )
            if (
                event.event_type in {"refused", "cancelled", "failed"}
                and event.producer_event_observation == "complete"
                and not event_refs
            ):
                raise RuntimeError("pre-admission terminal event lacks its complete producer refs")
            status = event.event_type
        aggregate_observation = (
            "unavailable"
            if saw_unavailable
            else "complete"
            if saw_complete
            else "no_call"
            if saw_no_call
            else "not_applicable"
        )
        if (
            history[-1].event_type != record.status
            or tuple(sorted(refs)) != record.producer_event_ids
            or aggregate_observation != record.producer_event_observation
            or history[-1].producer_no_call_reason != record.producer_no_call_reason
            or (
                record.producer_event_observation == "no_call"
                and record.failure_code != record.producer_no_call_reason
            )
            or history[-1].job_id != record.job_id
            or (record.job_id is not None and record.job_id != record.candidate_job_id)
        ):
            raise RuntimeError("pre-admission attempt and append-only history diverged")
        if record.status in {"refused", "cancelled", "failed"}:
            expected_reason = history[-1].failure_code or f"control_pre_admission_{record.status}"
            if record.shared_owner.reason_code != expected_reason:
                raise RuntimeError("terminal shared owner reason is not joined to its status event")
        if record.status == "admitted":
            if record.shared_owner.event_id != history[-1].event_id:
                raise RuntimeError("completed shared owner is not joined to the admitted event")
            raw_result_ref = record.shared_owner.result_ref_json
            if not isinstance(raw_result_ref, str) or not raw_result_ref:
                raise RuntimeError("completed shared owner result is missing")
            try:
                result_ref = json.loads(raw_result_ref)
            except json.JSONDecodeError as exc:
                raise RuntimeError("completed shared owner result is malformed") from exc
            if result_ref != {
                "attempt_id": record.attempt_id,
                "run_id": record.run_id,
                "job_id": record.job_id,
            }:
                raise RuntimeError(
                    "completed shared owner result does not bind the admitted attempt"
                )

    @staticmethod
    def _pre_admission_operation_key(row: Any) -> RuntimeOperationIntentKey:
        """Reconstruct only the exact route scope stored with this typed projection."""
        return RuntimeOperationIntentKey(
            purpose="control.nl_pre_admission.v1",
            tenant_id=str(row["tenant_id"]),
            cell_id=str(row["cell_id"]),
            actor_subject_sha256=hashlib.sha256(
                str(row["actor_subject"]).encode("utf-8")
            ).hexdigest(),
            run_id=str(row["run_id"]),
            intent_id=str(row["attempt_id"]),
            body_sha256=str(row["intent_sha256"]),
            scope_kind="route",
            scope_id="control.runs.nl",
        )

    def _append_pre_admission_attempt_event(
        self,
        *,
        attempt_id: str,
        sequence: int,
        event_type: ControlPreAdmissionAttemptStatus,
        producer_event_ids: tuple[str, ...],
        producer_event_observation: ProducerCallState,
        producer_no_call_reason: NoCallReason | None,
        failure_code: str | None,
        job_id: str | None,
        observed_at: datetime,
        run_id: str,
    ) -> str:
        event_id = (
            self._pre_admission_event_id_factory()
            if self._pre_admission_event_id_factory is not None
            else uuid.uuid4().hex
        )
        if len(event_id) != 32 or any(
            character not in "0123456789abcdef" for character in event_id
        ):
            raise ValueError("control_pre_admission_event_id_invalid")
        event_payload = {
            "attempt_id": attempt_id,
            "event_id": event_id,
            "sequence": sequence,
            "event_type": event_type,
            "producer_event_ids": list(producer_event_ids),
            "producer_event_observation": producer_event_observation,
            "producer_no_call_reason": producer_no_call_reason,
            "failure_code": failure_code,
            "job_id": job_id,
        }
        self._execute(
            """INSERT INTO control_pre_admission_attempt_events (
                   event_id, attempt_id, sequence_no, event_type, payload_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                event_id,
                attempt_id,
                sequence,
                event_type,
                json.dumps(event_payload, sort_keys=True, separators=(",", ":")),
                _iso(observed_at),
            ),
        )
        self.enqueue_outbox_event(
            topic="control.pre_admission_attempt.observed",
            event_key=f"{attempt_id}:{sequence}",
            run_id=run_id,
            payload=event_payload,
        )
        return event_id

    def _has_active_job_transaction(self) -> bool:
        """Report this Store worker's actual transaction ownership without database I/O."""
        return (
            getattr(self._human_decision_transaction, "sqlite_connection", None) is not None
            or getattr(self._human_decision_transaction, "postgres_cursor", None) is not None
        )

    def prepare_job_creation(
        self,
        *,
        job_id: str,
        initial_state: Literal["pending", "failed"],
        creation_event_payload: dict[str, Any],
    ) -> _ControlJobCreationBasis:
        """Freeze a creation basis without a SQL row, event ID or recorded timestamp.

        Diagnostic CAS work can use this candidate basis outside a writer lock.
        Only create_job can reconcile the subsequently recorded source event and
        outbox before publishing diagnostics/progress. The basis grants no lease,
        current-source admission, authorization or permission.
        """
        if initial_state not in {"pending", "failed"}:
            raise ValueError("control_job_initial_state_invalid")
        payload = {**creation_event_payload, "state": initial_state}
        if payload.get("job_id") != job_id:
            raise ValueError("control_job_creation_basis_job_mismatch")
        payload_json = json.dumps(payload, sort_keys=True)
        return _ControlJobCreationBasis(
            job_id=job_id,
            initial_state=initial_state,
            prepared_at=_utc_now(),
            source_payload_json=payload_json,
            source_payload_sha256="sha256:" + hashlib.sha256(payload_json.encode()).hexdigest(),
            creation_owner=self._creation_plan_owner,
        )

    def _reconcile_admission_diagnostic_basis(
        self,
        *,
        record: ControlJobRecord,
        source: _ControlJobLifecycleSourceEventRecord,
        event: DiagnosticEvent,
        payload: dict[str, Any],
        binding: _ControlJobAdmissionDiagnosticBinding,
    ) -> None:
        """Bind v2 candidate bytes to actual unique creation/outbox rows with SQL only."""
        scope, _ = self._reconcile_control_job_creation_envelope(record)
        source_refs = tuple(
            source.payload[key]
            for key in ("payload_ref", "capability_manifest_ref")
            if source.payload.get(key) is not None
        )
        expected_scope = {
            "schema_version": "polisyos.runtime.control_execution_scope.v1",
            "status": scope.status,
            "source": "job_admission",
            "limitation_code": (
                None
                if scope.status == "established"
                else "control_job_execution_scope_not_established"
            ),
        }
        allowed_types = {
            "polisyos.runtime.diagnostic.cas_write.v1",
            "polisyos.runtime.diagnostic.phase_transition.v1",
            "polisyos.runtime.diagnostic.scope_limited.v1",
        }
        if (
            binding.control_job_id != record.job_id
            or binding.control_run_id != record.run_id
            or binding.source_event_job_state != source.payload.get("state")
            or binding.source_event_payload_sha256 != source.payload_sha256
            or binding.bound_job_record_refs != source_refs
            or source.job_id != record.job_id
            or source.event_type != "job_created"
            or source.event_id < 1
            or source.created_at.tzinfo is None
            or event.job_id != record.job_id
            or event.run_id != str(record.run_id or "run-unknown")
            or event.phase != "job_admission"
            or event.event_type not in allowed_types
            or event.producer_component != "polisyos.runtime.control"
            or (
                event.event_type == "polisyos.runtime.diagnostic.phase_transition.v1"
                and (
                    event.state_after != binding.source_event_job_state
                    or event.event_time != source.created_at
                )
            )
            or event.execution_profile != record.effective_execution_profile
            or event.tenant_id != (scope.tenant_id or "tenant-unknown")
            or event.cell_id != (scope.cell_id or "cell-unknown")
            or "attempt" in payload
            or not _json_values_equal_strict(payload.get("execution_scope"), expected_scope)
        ):
            raise ControlJobExecutionAdmissionError(
                "control_job_admission_diagnostic_basis_mismatch"
            )
        if event.event_type == "polisyos.runtime.diagnostic.cas_write.v1":
            if scope.status != "established":
                raise ControlJobExecutionAdmissionError(
                    "control_job_admission_diagnostic_cas_scope_not_established"
                )
            if event.state_after == "payload_persisted":
                expected_ref = source.payload.get("payload_ref")
                expected_kind = f"runtime.control_job_payload.{record.kind}"
                expected_inputs: tuple[object, ...] = ()
            elif event.state_after == "capability_manifest_persisted":
                expected_ref = source.payload.get("capability_manifest_ref")
                expected_kind = "runtime.capability_manifest"
                expected_inputs = (source.payload.get("payload_ref"),)
            else:
                raise ControlJobExecutionAdmissionError(
                    "control_job_admission_diagnostic_cas_binding_mismatch"
                )
            if (
                not _is_prefixed_sha256(expected_ref)
                or event.artifact_refs != (expected_ref,)
                or event.input_refs != expected_inputs
                or payload.get("artifact_ref") != expected_ref
                or payload.get("artifact_kind") != expected_kind
                or payload.get("projection_authority") != "runtime_event_only"
            ):
                raise ControlJobExecutionAdmissionError(
                    "control_job_admission_diagnostic_cas_binding_mismatch"
                )
        elif event.event_type == "polisyos.runtime.diagnostic.scope_limited.v1" and (
            scope.status != "not_established"
            or event.artifact_refs
            or event.input_refs
            or payload.get("authority_status") != "withheld"
        ):
            raise ControlJobExecutionAdmissionError(
                "control_job_admission_diagnostic_scope_limitation_mismatch"
            )

    def get_job_admission_diagnostic_source_event_record(
        self, *, event_id: str, payload: dict[str, Any]
    ) -> _ControlJobLifecycleSourceEventRecord:
        """Resolve actual event ID/time from a content-bound v2 diagnostic payload.

        The event-log owner resolves CAS bytes before this DB-only read. This
        result describes historical admission, never a current worker proof.
        """
        digest = "sha256:" + hashlib.sha256(_payload_bytes(payload)).hexdigest()
        binding = _ControlJobAdmissionDiagnosticBinding.model_validate_json(
            json.dumps(payload.get("control_job_execution_binding"), sort_keys=True)
        )
        with self._job_transaction():
            diagnostics = self.list_diagnostic_events(event_id=event_id, limit=2)
            if len(diagnostics) != 1 or diagnostics[0].payload_sha256 != digest:
                raise ControlJobExecutionAdmissionError(
                    "control_job_admission_diagnostic_not_bound"
                )
            diagnostic = diagnostics[0]
            record = self.get_job(diagnostic.event.job_id)
            if record is None:
                raise ControlJobExecutionAdmissionError("control_job_admission_job_missing")
            source = self._get_job_created_source_event_record(record.job_id)
            self._reconcile_admission_diagnostic_basis(
                record=record,
                source=source,
                event=diagnostic.event,
                payload=payload,
                binding=binding,
            )
            return source

    def create_job(
        self,
        *,
        job_id: str,
        kind: ControlJobKind,
        run_id: str | None,
        pipeline_id: str | None,
        requested_execution_profile: ExecutionProfile | None,
        effective_execution_profile: ExecutionProfile,
        policy_flags: dict[str, Any],
        capability_manifest_ref: str | None,
        payload_ref: str | None,
        submitted_by: str | None,
        creation_event_payload: dict[str, Any] | None = None,
        initial_state: Literal["pending", "failed"] = "pending",
        initial_error_message: str | None = None,
        initial_progress: dict[str, Any] | None = None,
        creation_basis: _ControlJobCreationBasis | None = None,
        prepared_admission_diagnostics: tuple[_PreparedDiagnosticEvent, ...] = (),
        diagnostic_preparation_failed: bool = False,
        pre_admission_attempt_id: str | None = None,
        pre_admission_outcome: Literal["admitted", "refused"] | None = None,
        pre_admission_producer_event_observation: ProducerCallState | None = None,
        pre_admission_no_call_reason: NoCallReason | None = None,
        pre_admission_failure_code: str | None = None,
        prepared_acquisition_action_head: _PreparedAcquisitionActionHeadPublication | None = None,
        native_step_up_expires_at: int | None = None,
        prepared_workflow_launch: _PreparedWorkflowLaunchPublication | None = None,
        prepared_decision_monitoring_job: _PreparedDecisionMonitoringJobPublication | None = None,
    ) -> ControlJobRecord:
        """Publish one job and prepared admission diagnostics atomically with SQL only.

        Snapshot/registry validation and CAS I/O precede the writer transaction.
        The v2 creation basis never supplies actual event IDs or recorded times;
        this owner records them normally, reconciles the actual source/outbox,
        then appends prepared diagnostics and their initial progress links.
        """
        if initial_state not in {"pending", "failed"}:
            raise ValueError("control_job_initial_state_invalid")
        if initial_state == "failed" and not initial_error_message:
            raise ValueError("control_job_initial_failure_missing")
        if initial_state == "pending" and initial_error_message is not None:
            raise ValueError("control_job_pending_has_initial_failure")
        if native_step_up_expires_at is not None:
            job_prefix = "model-input-use."
            if (
                kind != "acquisition"
                or initial_state != "pending"
                or prepared_acquisition_action_head is not None
                or not job_id.startswith(job_prefix)
                or not _is_sha256_ref("sha256:" + job_id.removeprefix(job_prefix))
                or not _is_sha256_ref(payload_ref)
            ):
                raise ValueError("native_model_input_use_admission_scope_mismatch")
            _require_native_model_input_use_step_up_fresh(native_step_up_expires_at)
        if prepared_acquisition_action_head is not None:
            publication = prepared_acquisition_action_head
            if (
                type(publication) is not _PreparedAcquisitionActionHeadPublication
                or kind != "acquisition"
                or initial_state != "pending"
                or publication.job_id != job_id
                or publication.action_kind
                not in {
                    _CANDIDATE_EXPERIMENT_EXECUTE_ACTION_KIND,
                    _CANDIDATE_EXPERIMENT_REUSE_ACTION_KIND,
                }
                or publication.run_id != run_id
                or publication.payload_ref != payload_ref
                or type(publication.action_generation) is not int
                or publication.action_generation < 1
                or type(publication.expected_head_generation) is not int
                or publication.expected_head_generation != 0
                or publication.receipt_phase != "requested"
                or publication.coarse_phase != "requested"
                or publication.recovery_state != "none"
                or publication.predecessor_receipt_ref is not None
                or not all(
                    type(value) is str and bool(value)
                    for value in (
                        publication.tenant_id,
                        publication.cell_id,
                        publication.run_id,
                        publication.source_job_id,
                        publication.route_id,
                        publication.job_id,
                        publication.request_json,
                        publication.durable_event_id,
                        publication.coarse_phase,
                        publication.recovery_state,
                    )
                )
                or not _is_sha256_ref(publication.decision_ref)
                or not _is_sha256_ref(publication.receipt_ref)
                or publication.receipt_ref != publication.receipt_sha256
                or not _is_sha256_ref(publication.receipt_manifest_profile_sha256)
                or not _is_sha256_ref(publication.route_id)
                or publication.payload_ref is None
                or not _is_sha256_ref(publication.payload_ref)
            ):
                raise ValueError("prepared_acquisition_action_publication_invalid")
            try:
                request_value = json.loads(publication.request_json)
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError("prepared_acquisition_action_request_invalid") from exc
            if (
                not isinstance(request_value, dict)
                or json.dumps(request_value, sort_keys=True, separators=(",", ":"))
                != publication.request_json
            ):
                raise ValueError("prepared_acquisition_action_request_invalid")
            previous_ref = publication.expected_previous_terminal_ref
            previous_profile = publication.expected_previous_terminal_manifest_profile_sha256
            if publication.action_kind == _CANDIDATE_EXPERIMENT_EXECUTE_ACTION_KIND:
                pins = request_value.get("replay_pins")
                selected_previous = (
                    pins.get("predecessor_terminal_ref") if isinstance(pins, dict) else None
                )
                if "predecessor_terminal_ref" in request_value or (
                    "replay_pins" in request_value and not isinstance(pins, dict)
                ):
                    raise ValueError("prepared_acquisition_action_predecessor_invalid")
                if publication.action_generation == 1:
                    if (
                        previous_ref is not None
                        or previous_profile is not None
                        or selected_previous is not None
                    ):
                        raise ValueError("prepared_acquisition_action_predecessor_invalid")
                elif (
                    not _is_sha256_ref(previous_ref)
                    or not _is_sha256_ref(previous_profile)
                    or not isinstance(selected_previous, dict)
                    or selected_previous.get("artifact_id") != previous_ref
                    or selected_previous.get("manifest_profile_sha256") != previous_profile
                    or selected_previous.get("kind")
                    != "runtime_quality.acquisition_route_loop_receipt"
                    or selected_previous.get("media_type") != "application/json"
                ):
                    raise ValueError("prepared_acquisition_action_predecessor_invalid")
            else:
                selected_previous = request_value.get("predecessor_terminal_ref")
                if (
                    publication.action_generation < 2
                    or "replay_pins" in request_value
                    or set(request_value) != _CANDIDATE_EXPERIMENT_REUSE_REQUEST_FIELDS
                    or request_value.get("route_id") != publication.route_id
                    or not isinstance(selected_previous, dict)
                    or set(selected_previous)
                    != {"artifact_id", "kind", "media_type", "manifest_profile_sha256"}
                ):
                    raise ValueError("prepared_acquisition_action_predecessor_invalid")
                try:
                    selected_terminal = ArtifactRef.model_validate(selected_previous)
                except (TypeError, ValueError) as exc:
                    raise ValueError("prepared_acquisition_action_predecessor_invalid") from exc
                if (
                    selected_terminal.model_dump(mode="json") != selected_previous
                    or selected_terminal.kind != "runtime_quality.acquisition_route_loop_receipt"
                    or selected_terminal.media_type != "application/json"
                    or not _is_sha256_ref(str(selected_terminal.artifact_id))
                    or not _is_sha256_ref(selected_terminal.manifest_profile_sha256)
                    or str(selected_terminal.artifact_id) != previous_ref
                    or selected_terminal.manifest_profile_sha256 != previous_profile
                ):
                    raise ValueError("prepared_acquisition_action_predecessor_invalid")
        if (pre_admission_attempt_id is None) != (pre_admission_outcome is None):
            raise ValueError("control_job_pre_admission_link_incomplete")
        if pre_admission_attempt_id is not None and (
            (initial_state == "pending") != (pre_admission_outcome == "admitted")
        ):
            raise ValueError("control_job_pre_admission_outcome_mismatch")
        if creation_basis is not None and self._has_active_job_transaction():
            raise ControlJobExecutionAdmissionError(
                "control_job_prepared_creation_nested_transaction"
            )
        if type(diagnostic_preparation_failed) is not bool:
            raise TypeError("control_job_diagnostic_preparation_status_invalid")
        if prepared_workflow_launch is not None:
            if type(prepared_workflow_launch) is not _PreparedWorkflowLaunchPublication:
                raise TypeError("workflow_launch_publication_untyped")
            launch_key = prepared_workflow_launch.key
            launch_result = prepared_workflow_launch.response()
            if (
                type(launch_key) is not RuntimeOperationIntentKey
                or type(launch_result) is not RunLaunchResponse
                or launch_key.purpose != _WORKFLOW_LAUNCH_PURPOSE
                or launch_key.scope_kind != "route"
                or launch_key.scope_id != _WORKFLOW_LAUNCH_SCOPE
                or launch_key.run_id != run_id
                or launch_result.run_id != run_id
                or launch_result.job_id != job_id
                or launch_result.effective_execution_profile != effective_execution_profile
                or launch_result.status != "accepted"
                or launch_result.observational_run_intent_ref is not None
                or kind != "workflow_run"
                or initial_state != "pending"
                or creation_basis is None
                or pre_admission_attempt_id is not None
                or (creation_event_payload or {}).get(_WORKFLOW_LAUNCH_BINDING)
                != prepared_workflow_launch.creation_binding()
            ):
                raise ValueError("workflow_launch_publication_mismatch")
        monitoring_binding = (creation_event_payload or {}).get(_DECISION_MONITORING_JOB_BINDING)
        if kind == "decision_monitoring":
            publication = prepared_decision_monitoring_job
            if (
                type(publication) is not _PreparedDecisionMonitoringJobPublication
                or initial_state != "pending"
                or publication.job_id != job_id
                or publication.lifecycle_job_id != job_id
                or publication.run_id != run_id
                or publication.payload_ref != payload_ref
                or not all(
                    type(value) is str and bool(value)
                    for value in (
                        publication.tenant_id,
                        publication.run_id,
                        publication.lifecycle_job_id,
                        publication.job_id,
                        publication.packet_ref,
                        publication.consent_ref,
                        publication.contract_ref,
                        publication.cost_assessment_ref,
                        publication.lifecycle_job_digest,
                        publication.payload_ref,
                    )
                )
                or not all(
                    _is_sha256_ref(value)
                    for value in (
                        publication.packet_ref,
                        publication.consent_ref,
                        publication.contract_ref,
                        publication.cost_assessment_ref,
                        publication.lifecycle_job_digest,
                        publication.payload_ref,
                    )
                )
                or monitoring_binding != publication.creation_binding()
            ):
                raise ValueError("decision_monitoring_job_admission_not_established")
        elif prepared_decision_monitoring_job is not None or monitoring_binding is not None:
            raise ValueError("decision_monitoring_job_admission_scope_mismatch")
        if creation_basis is None and (
            prepared_admission_diagnostics or diagnostic_preparation_failed
        ):
            raise ValueError("control_job_diagnostics_require_creation_basis")
        if creation_basis is not None and (
            type(creation_basis) is not _ControlJobCreationBasis
            or creation_basis.creation_owner is not self._creation_plan_owner
            or creation_basis.job_id != job_id
            or creation_basis.initial_state != initial_state
            or creation_basis.source_payload_json
            != json.dumps(
                {**dict(creation_event_payload or {}), "state": initial_state}, sort_keys=True
            )
        ):
            raise ValueError("control_job_creation_basis_mismatch")
        # Registry/filesystem reads, parsing and complete payload hashing happen
        # before the SQL lock. No provider callback enters the transaction.
        prepared_values = []
        for prepared in prepared_admission_diagnostics:
            if type(prepared) is not _PreparedDiagnosticEvent:
                raise TypeError("control_job_diagnostic_preparation_type_invalid")
            event, payload = prepared.publication_values()
            if payload is None:
                raise ValueError("control_job_diagnostic_preparation_payload_missing")
            binding = _ControlJobAdmissionDiagnosticBinding.model_validate_json(
                json.dumps(payload.get("control_job_execution_binding"), sort_keys=True)
            )
            prepared_values.append((prepared, event, payload, binding))
        created_at = _utc_now()
        progress: dict[str, Any] = append_evidence_spine_handoff(
            dict(initial_progress or {}),
            control_plane_handoff(
                handoff_kind="nl_request_creation",
                job_id=job_id,
                producer_ref="runtime.api.nl_request",
                consumer_ref="runtime.control_plane_store",
                input_refs=tuple(
                    ref for ref in (payload_ref, capability_manifest_ref, "control.request") if ref
                ),
                output_refs=(f"control-job:{job_id}",),
                carrier_ref=payload_ref,
                parent_spine_ref=payload_ref or f"control-job:{job_id}:carrier",
            ),
        )
        sql = """
            INSERT INTO control_jobs (
                job_id, job_kind, state, run_id, pipeline_id,
                requested_profile, effective_profile, policy_flags_json,
                capability_manifest_ref, payload_ref, submitted_by,
                created_at, started_at, finished_at,
                lease_owner, lease_expires_at, attempt, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, 0, ?)
        """
        params = (
            job_id,
            kind,
            initial_state,
            run_id,
            pipeline_id,
            requested_execution_profile,
            effective_execution_profile,
            json.dumps(policy_flags, sort_keys=True),
            capability_manifest_ref,
            payload_ref,
            submitted_by,
            _iso(created_at),
            _iso(created_at) if initial_state == "failed" else None,
            initial_error_message,
        )
        created_event_payload = dict(creation_event_payload or {})
        created_event_payload["state"] = initial_state

        def require_live_native_step_up() -> None:
            _require_native_model_input_use_step_up_fresh(native_step_up_expires_at)

        commit_admission = (
            require_live_native_step_up if native_step_up_expires_at is not None else None
        )
        with self._job_transaction(commit_admission=commit_admission):
            if commit_admission is not None:
                commit_admission()
            if prepared_acquisition_action_head is not None:
                publication = prepared_acquisition_action_head
                # This comparison and requested-head insertion share the job
                # transaction. Per-generation head CAS alone cannot prevent a
                # stale request from skipping or borrowing another terminal.
                if self.backend == "postgres":
                    # The completed source job is the existing shared row even
                    # before generation one has any head, and across route ids.
                    self._lock_job_state(publication.source_job_id)
                heads = self.list_acquisition_action_heads_for_source(
                    tenant_id=publication.tenant_id,
                    cell_id=publication.cell_id,
                    run_id=publication.run_id,
                    source_job_id=publication.source_job_id,
                )
                if any(head.route_id != publication.route_id for head in heads) or tuple(
                    head.action_generation for head in heads
                ) != tuple(range(1, publication.action_generation)):
                    raise ValueError("acquisition_action_generation_predecessor_conflict")
                previous = heads[-1] if heads else None
                if (previous is None) != (publication.action_generation == 1) or (
                    previous is not None
                    and (
                        previous.receipt_phase != "terminal"
                        or previous.receipt_ref != publication.expected_previous_terminal_ref
                        or previous.receipt_manifest_profile_sha256
                        != publication.expected_previous_terminal_manifest_profile_sha256
                    )
                ):
                    raise ValueError("acquisition_action_generation_predecessor_conflict")
                _require_candidate_experiment_step_up_fresh(publication.step_up_expires_at)
            self._execute(sql, params)
            self.upsert_progress(job_id=job_id, progress=progress)
            self.append_event(
                job_id=job_id,
                event_type="job_created",
                payload=created_event_payload,
            )
            record = self.get_job(job_id)
            if record is None:
                raise RuntimeError(f"Failed to persist control job {job_id}")
            self._emit_job_outbox_event(
                record=record,
                event_type="job_created",
                payload=created_event_payload,
            )
            if prepared_acquisition_action_head is not None:
                publication = prepared_acquisition_action_head
                head = self.advance_acquisition_action_head(
                    tenant_id=publication.tenant_id,
                    cell_id=publication.cell_id,
                    run_id=publication.run_id,
                    source_job_id=publication.source_job_id,
                    route_id=publication.route_id,
                    action_generation=publication.action_generation,
                    expected_head_generation=publication.expected_head_generation,
                    receipt_ref=publication.receipt_ref,
                    receipt_sha256=publication.receipt_sha256,
                    durable_event_id=publication.durable_event_id,
                    coarse_phase=publication.coarse_phase,
                    receipt_phase=publication.receipt_phase,
                    recovery_state=publication.recovery_state,
                    job_id=publication.job_id,
                    predecessor_receipt_ref=publication.predecessor_receipt_ref,
                    receipt_manifest_profile_sha256=(publication.receipt_manifest_profile_sha256),
                )
                if (
                    head.head_generation != 1
                    or head.receipt_ref != publication.receipt_ref
                    or head.job_id != publication.job_id
                    or head.receipt_manifest_profile_sha256
                    != publication.receipt_manifest_profile_sha256
                ):
                    raise RuntimeError("prepared_acquisition_action_head_readback_failed")
            if creation_basis is not None:
                source = self._get_job_created_source_event_record(job_id)
                if source.payload_sha256 != creation_basis.source_payload_sha256:
                    raise ControlJobExecutionAdmissionError(
                        "control_job_creation_basis_content_mismatch"
                    )
                scope, _ = self._reconcile_control_job_creation_envelope(record)
                diagnostic_ids: list[str] = []
                authority_withheld = False
                for prepared, event, payload, binding in prepared_values:
                    if event.event_type == "polisyos.runtime.diagnostic.phase_transition.v1":
                        # event_time is outside the CAS payload hash. The job
                        # transition occurs now, not at candidate preparation.
                        event = event.model_copy(update={"event_time": source.created_at})
                    self._reconcile_admission_diagnostic_basis(
                        record=record, source=source, event=event, payload=payload, binding=binding
                    )
                    if event.event_id in diagnostic_ids or self.list_diagnostic_events(
                        event_id=event.event_id, limit=1
                    ):
                        raise ControlJobExecutionAdmissionError(
                            "control_job_prepared_diagnostic_already_exists"
                        )
                    self.append_diagnostic_event(
                        event=event,
                        payload_ref=prepared.payload_ref,
                        payload_inline=payload if prepared.inline_payload else None,
                        payload_sha256=prepared.payload_sha256,
                    )
                    diagnostic_ids.append(event.event_id)
                    authority_withheld |= (
                        event.event_type == "polisyos.runtime.diagnostic.scope_limited.v1"
                    )
                diagnostic_progress: dict[str, Any] = {
                    "diagnostic_event_ids": diagnostic_ids,
                    "diagnostic_event_authority": (
                        "scope_limited" if authority_withheld else "progress_reference_only"
                    ),
                    "diagnostic_event_scope_status": scope.status,
                }
                if scope.status == "not_established":
                    diagnostic_progress["diagnostic_event_limitation_code"] = (
                        "control_job_execution_scope_not_established"
                    )
                if diagnostic_preparation_failed:
                    diagnostic_progress["diagnostic_event_preparation_status"] = "limited"
                    diagnostic_progress["diagnostic_event_preparation_limitation_code"] = (
                        "runtime_diagnostic_event_persistence_failed"
                    )
                self._upsert_progress_unchecked(
                    job_id=job_id, progress={**record.progress, **diagnostic_progress}
                )
                record = self.get_job(job_id)
                if record is None:
                    raise RuntimeError(f"Failed to initialize control job {job_id}")
                if prepared_workflow_launch is not None:
                    key = prepared_workflow_launch.key
                    intent = self.get_runtime_operation_intent(key).record
                    if (
                        intent is None
                        or intent.run_id != run_id
                        or not _workflow_launch_scope_matches(key, scope)
                    ):
                        raise ControlJobExecutionAdmissionError(
                            "workflow_launch_owner_creation_mismatch"
                        )
                    self.complete_runtime_operation_intent_with_observation(
                        key=key,
                        owner_token=prepared_workflow_launch.owner_token,
                        result_ref_json=prepared_workflow_launch.result_json,
                        event_id=str(source.event_id),
                    )
            if pre_admission_attempt_id is not None and pre_admission_outcome is not None:
                self.observe_pre_admission_attempt(
                    attempt_id=pre_admission_attempt_id,
                    event_type=pre_admission_outcome,
                    producer_event_observation=(
                        pre_admission_producer_event_observation or "not_applicable"
                    ),
                    producer_no_call_reason=pre_admission_no_call_reason,
                    failure_code=pre_admission_failure_code,
                    job_id=job_id,
                )
            if (
                kind == "natural_language_run"
                and PROFILE_KEY in created_event_payload
                and initial_state == "pending"
            ):
                entries = self._profile_queue_entries(_utc_now())
                entry = next((item for item in entries if item.job_id == job_id), None)
                if entry is None:
                    expired = self.get_job(job_id)
                    if expired is None or expired.error_message != "nl_profile_queue_expired":
                        raise RuntimeError("nl_queue_admission_missing")
                    record = expired
                else:
                    record = self._record_profile_wait(entry, Occupancy(entries).refusal(entry))
        return record

    def resolve_completed_workflow_launch(
        self, key: RuntimeOperationIntentKey
    ) -> RunLaunchResponse:
        """Read the original response bound to the exact job creation and outbox."""
        if (
            type(key) is not RuntimeOperationIntentKey
            or key.purpose != _WORKFLOW_LAUNCH_PURPOSE
            or key.scope_kind != "route"
            or key.scope_id != _WORKFLOW_LAUNCH_SCOPE
        ):
            raise ValueError("workflow_launch_replay_scope_invalid")
        intent = self.get_runtime_operation_intent(key).record
        if (
            intent is None
            or intent.status != "completed"
            or intent.body_sha256 != key.body_sha256
            or intent.result_ref_json is None
        ):
            raise ControlJobExecutionAdmissionError("workflow_launch_result_unresolved")
        result = RunLaunchResponse.model_validate_json(intent.result_ref_json, strict=True)
        job = self.get_job(result.job_id)
        if (
            job is None
            or job.kind != "workflow_run"
            or result.status != "accepted"
            or result.observational_run_intent_ref is not None
            or result.run_id != intent.run_id
            or job.run_id != intent.run_id
            or result.effective_execution_profile != job.effective_execution_profile
        ):
            raise ControlJobExecutionAdmissionError("workflow_launch_result_mismatch")
        event = self._get_job_created_source_event_record(job.job_id)
        scope, _ = self._reconcile_control_job_creation_envelope(job)
        if (
            intent.event_id != str(event.event_id)
            or not _workflow_launch_scope_matches(key, scope)
            or event.payload.get(_WORKFLOW_LAUNCH_BINDING)
            != _workflow_launch_binding(key, intent.result_ref_json)
        ):
            raise ControlJobExecutionAdmissionError("workflow_launch_result_mismatch")
        return result

    def get_job(self, job_id: str) -> ControlJobRecord | None:
        """Return one job record by ID or `None` when absent."""
        row = self._fetchone(
            """
            SELECT
                j.job_id,
                j.job_kind,
                j.state,
                j.run_id,
                j.pipeline_id,
                j.requested_profile,
                j.effective_profile,
                j.policy_flags_json,
                j.capability_manifest_ref,
                j.payload_ref,
                j.submitted_by,
                j.created_at,
                j.started_at,
                j.finished_at,
                j.lease_owner,
                j.lease_expires_at,
                j.attempt,
                j.error_message,
                j.method_execution_selection_json,
                p.progress_json
            FROM control_jobs j
            LEFT JOIN control_job_progress p ON p.job_id = j.job_id
            WHERE j.job_id = ?
            """,
            (job_id,),
        )
        if row is None:
            return None
        return self._row_to_record(row)

    def get_job_by_pipeline(self, pipeline_id: str) -> ControlJobRecord | None:
        """Return the job record associated with one Lex pipeline ID."""
        row = self._fetchone(
            """
            SELECT
                j.job_id,
                j.job_kind,
                j.state,
                j.run_id,
                j.pipeline_id,
                j.requested_profile,
                j.effective_profile,
                j.policy_flags_json,
                j.capability_manifest_ref,
                j.payload_ref,
                j.submitted_by,
                j.created_at,
                j.started_at,
                j.finished_at,
                j.lease_owner,
                j.lease_expires_at,
                j.attempt,
                j.error_message,
                j.method_execution_selection_json,
                p.progress_json
            FROM control_jobs j
            LEFT JOIN control_job_progress p ON p.job_id = j.job_id
            WHERE j.pipeline_id = ?
            """,
            (pipeline_id,),
        )
        if row is None:
            return None
        return self._row_to_record(row)

    def get_latest_job_by_run(self, run_id: str) -> ControlJobRecord | None:
        """Return the newest durable control job associated with one runtime run."""
        row = self._fetchone(
            """
            SELECT
                j.job_id,
                j.job_kind,
                j.state,
                j.run_id,
                j.pipeline_id,
                j.requested_profile,
                j.effective_profile,
                j.policy_flags_json,
                j.capability_manifest_ref,
                j.payload_ref,
                j.submitted_by,
                j.created_at,
                j.started_at,
                j.finished_at,
                j.lease_owner,
                j.lease_expires_at,
                j.attempt,
                j.error_message,
                j.method_execution_selection_json,
                p.progress_json
            FROM control_jobs j
            LEFT JOIN control_job_progress p ON p.job_id = j.job_id
            WHERE j.run_id = ?
            ORDER BY
                (j.finished_at IS NULL) ASC,
                j.finished_at DESC,
                j.created_at DESC,
                COALESCE(
                    (
                        SELECT MAX(e.event_id)
                        FROM control_job_events e
                        WHERE e.job_id = j.job_id
                          AND e.event_type = CASE j.state
                              WHEN 'completed' THEN 'job_completed'
                              WHEN 'failed' THEN 'job_failed'
                              WHEN 'cancelled' THEN 'job_cancelled'
                              ELSE 'job_created'
                          END
                    ),
                    (
                        SELECT MAX(e.event_id)
                        FROM control_job_events e
                        WHERE e.job_id = j.job_id AND e.event_type = 'job_created'
                    ),
                    0
                ) DESC
            LIMIT 1
            """,
            (run_id,),
        )
        if row is None:
            return None
        return self._row_to_record(row)

    def list_jobs_by_run_and_kind(
        self,
        *,
        run_id: str,
        kind: ControlJobKind,
        limit: int,
    ) -> tuple[ControlJobRecord, ...]:
        """Read a bounded, stable job inventory for an exact run and kind.

        This locator does not establish tenant ownership or action authority.
        A caller needing a complete inventory must request one extra row and
        expose truncation when that row is present.
        """
        if not isinstance(run_id, str) or not run_id.strip() or run_id != run_id.strip():
            raise ValueError("control_job_inventory_run_invalid")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("control_job_inventory_limit_invalid")
        normalized_kind = _coerce_control_job_kind(kind)
        rows = self._fetchall(
            """
            SELECT
                j.job_id,
                j.job_kind,
                j.state,
                j.run_id,
                j.pipeline_id,
                j.requested_profile,
                j.effective_profile,
                j.policy_flags_json,
                j.capability_manifest_ref,
                j.payload_ref,
                j.submitted_by,
                j.created_at,
                j.started_at,
                j.finished_at,
                j.lease_owner,
                j.lease_expires_at,
                j.attempt,
                j.error_message,
                j.method_execution_selection_json,
                p.progress_json
            FROM control_jobs j
            LEFT JOIN control_job_progress p ON p.job_id = j.job_id
            WHERE j.run_id = ? AND j.job_kind = ?
            ORDER BY j.job_id
            LIMIT ?
            """,
            (run_id, normalized_kind, limit),
        )
        return tuple(self._row_to_record(row) for row in rows)

    def page_jobs_by_run_and_kind(
        self,
        *,
        run_id: str,
        kind: ControlJobKind,
        limit: int,
        offset: int,
    ) -> tuple[tuple[ControlJobRecord, ...], int, int, str]:
        """Read one page and bind it to the complete run/kind job inventory.

        The returned count is the number of raw jobs in this page. The total
        and generation cover every matching job, including its current
        lifecycle and progress, so a caller can traverse pages without turning
        a partial scan into a complete inventory.
        """
        self._validate_model_input_inventory_page(limit=limit, offset=offset)
        if not isinstance(run_id, str) or not run_id.strip() or run_id != run_id.strip():
            raise ValueError("control_job_inventory_run_invalid")
        normalized_kind = _coerce_control_job_kind(kind)
        columns = (
            "job_id",
            "job_kind",
            "state",
            "run_id",
            "pipeline_id",
            "requested_profile",
            "effective_profile",
            "policy_flags_json",
            "capability_manifest_ref",
            "payload_ref",
            "submitted_by",
            "created_at",
            "started_at",
            "finished_at",
            "lease_owner",
            "lease_expires_at",
            "attempt",
            "error_message",
            "method_execution_selection_json",
            "progress_json",
        )
        sql = """
            SELECT
                j.job_id,
                j.job_kind,
                j.state,
                j.run_id,
                j.pipeline_id,
                j.requested_profile,
                j.effective_profile,
                j.policy_flags_json,
                j.capability_manifest_ref,
                j.payload_ref,
                j.submitted_by,
                j.created_at,
                j.started_at,
                j.finished_at,
                j.lease_owner,
                j.lease_expires_at,
                j.attempt,
                j.error_message,
                j.method_execution_selection_json,
                p.progress_json
            FROM control_jobs j
            LEFT JOIN control_job_progress p ON p.job_id = j.job_id
            WHERE j.run_id = ? AND j.job_kind = ?
            ORDER BY j.job_id
        """
        digest = self._inventory_digest_start(
            "control-job-by-run-kind.v1", (run_id, normalized_kind)
        )
        with self._inventory_read_snapshot() as connection:
            selected, raw_total = self._inventory_stream_page(
                connection=connection,
                sql=sql,
                params=(run_id, normalized_kind),
                columns=columns,
                offset=offset,
                limit=limit,
                digest=digest,
            )
        self._inventory_digest_finish(digest, raw_total)
        return (
            tuple(self._row_to_record(row) for row in selected),
            len(selected),
            raw_total,
            digest.hexdigest(),
        )

    def page_generic_model_input_initial_frontiers_by_source(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        source_job_id: str,
        limit: int,
        offset: int,
    ) -> tuple[tuple[GenericModelInputEvaluationFrontierRecord, ...], int, int, str]:
        """Read initial candidates within a page of the full raw frontier set.

        ``raw_count_on_page`` and ``total_unfiltered`` count every revision-one
        Generic program-graph frontier before filtering to initial observations.
        Page offsets therefore advance over the complete source denominator.
        """
        from polisyos.runtime.quality.acquisition_evaluation import (
            GenericModelInputInitialEvaluation,
        )

        self._validate_model_input_inventory_page(limit=limit, offset=offset)
        if any(
            type(value) is not str or not value or value != value.strip()
            for value in (tenant_id, cell_id, source_job_id)
        ):
            raise ValueError("generic_initial_frontier_source_invalid")
        all_columns = (
            "tenant_id",
            "cell_id",
            "source_job_id",
            "design_problem_ref",
            "candidate_id",
            "family",
            "revision",
            "frontier_ref",
            "basis_ref_json",
            "basis_content_hash",
            "selected_evaluation_json",
            "selected_evaluation_content_hash",
            "selection_decision_ref_json",
            "created_at",
        )
        sql = """
            SELECT tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                   family, revision, frontier_ref, basis_ref_json, basis_content_hash,
                   selected_evaluation_json, selected_evaluation_content_hash,
                   selection_decision_ref_json, created_at
            FROM runtime_generic_model_input_evaluation_frontier_versions
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND family = 'generic_program_graph' AND revision = 1
            ORDER BY design_problem_ref, candidate_id, family, frontier_ref
        """
        digest = self._inventory_digest_start(
            "generic-initial-frontier-by-source.v1", (tenant_id, cell_id, source_job_id)
        )
        with self._inventory_read_snapshot() as connection:
            selected, raw_total = self._inventory_stream_page(
                connection=connection,
                sql=sql,
                params=(tenant_id, cell_id, source_job_id),
                columns=all_columns,
                offset=offset,
                limit=limit,
                digest=digest,
            )
        self._inventory_digest_finish(digest, raw_total)
        records = tuple(self._row_to_generic_model_input_frontier(row) for row in selected)
        initial = tuple(
            record
            for record in records
            if type(record.selected_evaluation) is GenericModelInputInitialEvaluation
        )
        return initial, len(selected), raw_total, digest.hexdigest()

    @staticmethod
    def _validate_model_input_inventory_page(*, limit: int, offset: int) -> None:
        if type(limit) is not int or not 1 <= limit <= MODEL_INPUT_INVENTORY_PAGE_SIZE:
            raise ValueError("model_input_inventory_page_limit_invalid")
        if type(offset) is not int or offset < 0:
            raise ValueError("model_input_inventory_page_offset_invalid")

    @contextmanager
    def _inventory_read_snapshot(self) -> Iterator[Any]:
        """Keep count, ordered rows and page content in one read snapshot."""
        if self.backend == "sqlite":
            with self._lock, self._sqlite_connection() as connection:
                connection.execute("BEGIN")
                try:
                    yield connection
                finally:
                    if connection.in_transaction:
                        connection.rollback()
            return
        if not self._postgres_dsn:
            raise RuntimeError("PostgreSQL control-plane store requires a DSN")
        psycopg = importlib.import_module("psycopg")
        with psycopg.connect(self._postgres_dsn, autocommit=False) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield connection

    def read_generic_model_input_initial_frontiers_for_candidate(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        source_job_id: str,
        candidate_id: str,
    ) -> tuple[tuple[GenericModelInputEvaluationFrontierRecord, ...], int]:
        """Read exact source matches for one candidate with a complete raw count.

        The count includes every revision-one Generic frontier for the exact
        tenant, cell, source job, and candidate across design problems. At most
        two raw matches are decoded, which is enough to distinguish a unique
        candidate from an ambiguous identity without materializing its history.
        """
        from polisyos.runtime.quality.acquisition_evaluation import (
            GenericModelInputInitialEvaluation,
        )

        if any(
            type(value) is not str or not value or value != value.strip()
            for value in (tenant_id, cell_id, source_job_id, candidate_id)
        ):
            raise ValueError("generic_initial_frontier_candidate_invalid")
        count_sql = """
            SELECT COUNT(*) AS raw_count
            FROM runtime_generic_model_input_evaluation_frontier_versions
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND family = 'generic_program_graph' AND revision = 1
              AND candidate_id = ?
        """
        rows_sql = """
            SELECT tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                   family, revision, frontier_ref, basis_ref_json, basis_content_hash,
                   selected_evaluation_json, selected_evaluation_content_hash,
                   selection_decision_ref_json, created_at
            FROM runtime_generic_model_input_evaluation_frontier_versions
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND family = 'generic_program_graph' AND revision = 1
              AND candidate_id = ?
            ORDER BY design_problem_ref, frontier_ref
            LIMIT 2
        """
        params = (tenant_id, cell_id, source_job_id, candidate_id)
        with self._inventory_read_snapshot() as connection:
            count_row = self._inventory_fetch_one(connection, count_sql, params)
            raw_count = int(count_row["raw_count"])
            with self._inventory_cursor(connection, rows_sql, params) as cursor:
                raw_rows = self._inventory_fetch_batch(
                    cursor,
                    (
                        "tenant_id",
                        "cell_id",
                        "source_job_id",
                        "design_problem_ref",
                        "candidate_id",
                        "family",
                        "revision",
                        "frontier_ref",
                        "basis_ref_json",
                        "basis_content_hash",
                        "selected_evaluation_json",
                        "selected_evaluation_content_hash",
                        "selection_decision_ref_json",
                        "created_at",
                    ),
                )
        records = tuple(self._row_to_generic_model_input_frontier(row) for row in raw_rows)
        initial = tuple(
            record
            for record in records
            if type(record.selected_evaluation) is GenericModelInputInitialEvaluation
        )
        return initial, raw_count

    @contextmanager
    def _inventory_cursor(
        self, connection: Any, sql: str, params: tuple[Any, ...]
    ) -> Iterator[Any]:
        """Open a bounded-memory cursor for one inventory scan."""
        if self.backend == "sqlite":
            cursor = connection.cursor()
        else:
            cursor = connection.cursor(name=f"polisyos_inventory_{uuid.uuid4().hex}")
        try:
            cursor.execute(sql if self.backend == "sqlite" else self._translate_sql(sql), params)
            yield cursor
        finally:
            cursor.close()

    def _inventory_stream_page(
        self,
        *,
        connection: Any,
        sql: str,
        params: tuple[Any, ...],
        columns: tuple[str, ...],
        offset: int,
        limit: int,
        digest: Any,
    ) -> tuple[list[dict[str, Any]], int]:
        """Stream a complete source once while retaining only the requested page."""
        selected: list[dict[str, Any]] = []
        raw_total = 0
        with self._inventory_cursor(connection, sql, params) as cursor:
            while True:
                batch = self._inventory_fetch_batch(cursor, columns)
                if not batch:
                    break
                self._inventory_digest_rows(digest, batch, columns)
                page_start = max(offset, raw_total)
                page_end = min(offset + limit, raw_total + len(batch))
                if page_start < page_end:
                    selected.extend(batch[page_start - raw_total : page_end - raw_total])
                raw_total += len(batch)
                if len(batch) < _INVENTORY_SCAN_BATCH_SIZE:
                    break
        return selected, raw_total

    @staticmethod
    def _inventory_fetch_batch(cursor: Any, columns: tuple[str, ...]) -> list[dict[str, Any]]:
        """Convert one fixed-size cursor batch without retaining prior rows."""
        return [
            dict(zip(columns, row, strict=True))
            for row in cursor.fetchmany(_INVENTORY_SCAN_BATCH_SIZE)
        ]

    def _inventory_fetch_one(
        self, connection: Any, sql: str, params: tuple[Any, ...]
    ) -> dict[str, Any]:
        """Read one scalar inventory value inside the active snapshot."""
        if self.backend == "sqlite":
            row = connection.execute(sql, params).fetchone()
            if row is None:
                raise RuntimeError("model_input_inventory_count_missing")
            return {"raw_count": row[0]}
        cursor = connection.execute(self._translate_sql(sql), params)
        try:
            row = cursor.fetchone()
            if row is None:
                raise RuntimeError("model_input_inventory_count_missing")
            return {"raw_count": row[0]}
        finally:
            cursor.close()

    @staticmethod
    def _inventory_digest_start(domain: str, scope: tuple[str, ...]) -> Any:
        digest = hashlib.sha256()
        digest.update(b"policyos.control-plane.inventory.v1\0")
        for value in (domain, *scope):
            raw = value.encode("utf-8")
            digest.update(len(raw).to_bytes(8, "big"))
            digest.update(raw)
        return digest

    @staticmethod
    def _inventory_digest_rows(
        digest: Any, rows: list[dict[str, Any]], columns: tuple[str, ...]
    ) -> None:
        for row in rows:
            digest.update(b"R")
            for column in columns:
                value = row[column]
                if value is None:
                    tag, raw = b"N", b""
                elif type(value) is bytes:
                    tag, raw = b"B", value
                elif type(value) is bool:
                    tag, raw = b"T", b"1" if value else b"0"
                elif type(value) is int:
                    tag, raw = b"I", str(value).encode("ascii")
                elif type(value) is float:
                    tag, raw = b"F", value.hex().encode("ascii")
                elif isinstance(value, datetime):
                    tag, raw = b"D", value.isoformat().encode("utf-8")
                else:
                    tag, raw = b"S", str(value).encode("utf-8")
                digest.update(tag)
                digest.update(len(raw).to_bytes(8, "big"))
                digest.update(raw)

    @staticmethod
    def _inventory_digest_finish(digest: Any, raw_total: int) -> None:
        digest.update(b"COUNT")
        digest.update(raw_total.to_bytes(8, "big"))

    def get_unique_completed_job_by_run_and_kind(
        self,
        *,
        run_id: str,
        kind: ControlJobKind,
    ) -> ControlJobRecord | None:
        """Return the sole completed job for an exact run/kind closure."""

        normalized_kind = _coerce_control_job_kind(kind)
        rows = self._fetchall(
            """
            SELECT
                j.job_id,
                j.job_kind,
                j.state,
                j.run_id,
                j.pipeline_id,
                j.requested_profile,
                j.effective_profile,
                j.policy_flags_json,
                j.capability_manifest_ref,
                j.payload_ref,
                j.submitted_by,
                j.created_at,
                j.started_at,
                j.finished_at,
                j.lease_owner,
                j.lease_expires_at,
                j.attempt,
                j.error_message,
                j.method_execution_selection_json,
                p.progress_json
            FROM control_jobs j
            LEFT JOIN control_job_progress p ON p.job_id = j.job_id
            WHERE j.run_id = ? AND j.job_kind = ? AND j.state = 'completed'
            ORDER BY j.finished_at DESC, j.created_at DESC
            LIMIT 2
            """,
            (run_id, normalized_kind),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError("control_job_completion_ambiguous")
        return self._row_to_record(rows[0])

    def _row_to_acquisition_evaluation_frontier(
        self, row: Any
    ) -> AcquisitionEvaluationFrontierRecord:
        key = AcquisitionEvaluationFrontierKey(
            tenant_id=str(row["tenant_id"]),
            cell_id=str(row["cell_id"]),
            source_job_id=str(row["source_job_id"]),
            design_problem_ref=str(row["design_problem_ref"]),
            candidate_id=str(row["candidate_id"]),
        )
        value = AcquisitionEvaluationFrontierValue(
            selected_evaluation_witness_ref=str(row["selected_evaluation_witness_ref"]),
            selected_evaluation_content_hash=str(row["selected_evaluation_content_hash"]),
            basis_ref=(str(row["basis_ref"]) if row["basis_ref"] is not None else None),
            basis_content_hash=(
                str(row["basis_content_hash"]) if row["basis_content_hash"] is not None else None
            ),
            decision_ref=(str(row["decision_ref"]) if row["decision_ref"] is not None else None),
        )
        _validate_acquisition_evaluation_frontier_key(key)
        _validate_acquisition_evaluation_frontier_value(value)
        revision = int(row["revision"])
        record = _acquisition_evaluation_frontier_record(
            key=key,
            revision=revision,
            value=value,
        )
        if revision < 1 or record.frontier_ref != str(row["frontier_ref"]):
            raise RuntimeError("acquisition_evaluation_frontier_record_corrupt")
        return record

    def get_acquisition_evaluation_frontier_by_ref(
        self, frontier_ref: str
    ) -> AcquisitionEvaluationFrontierRecord | None:
        """Resolve one immutable historical frontier by its store-issued content ref."""

        if not _is_sha256_ref(frontier_ref):
            raise ValueError("acquisition_evaluation_frontier_ref_invalid")
        row = self._fetchone(
            """
            SELECT tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                   revision, frontier_ref, selected_evaluation_witness_ref,
                   selected_evaluation_content_hash, basis_ref, basis_content_hash,
                   decision_ref
            FROM runtime_acquisition_evaluation_frontier_versions
            WHERE frontier_ref = ?
            """,
            (frontier_ref,),
        )
        if row is None:
            return None
        return self._row_to_acquisition_evaluation_frontier(row)

    def read_acquisition_evaluation_frontier(
        self, key: AcquisitionEvaluationFrontierKey
    ) -> AcquisitionEvaluationFrontierRecord | None:
        """Read the current owner selector; missing state stays not established."""

        _validate_acquisition_evaluation_frontier_key(key)
        row = self._fetchone(
            """
            SELECT revision, frontier_ref
            FROM runtime_acquisition_evaluation_frontier_heads
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND design_problem_ref = ? AND candidate_id = ?
            """,
            (
                key.tenant_id,
                key.cell_id,
                key.source_job_id,
                key.design_problem_ref,
                key.candidate_id,
            ),
        )
        if row is None:
            return None
        revision = int(row["revision"])
        frontier_ref = row["frontier_ref"]
        if revision == 0 and frontier_ref is None:
            return None
        if revision < 1 or not _is_sha256_ref(frontier_ref):
            raise RuntimeError("acquisition_evaluation_frontier_head_corrupt")
        record = self.get_acquisition_evaluation_frontier_by_ref(str(frontier_ref))
        if record is None or record.key != key or record.revision != revision:
            raise RuntimeError("acquisition_evaluation_frontier_head_history_mismatch")
        return record

    def _advance_acquisition_evaluation_frontier_in_transaction(
        self,
        frontier_cas: AcquisitionEvaluationFrontierCAS,
        *,
        require_replacement: bool = False,
    ) -> AcquisitionEvaluationFrontierRecord | None:
        """Compare and append one selected evaluation under the owning SQL transaction."""

        _validate_acquisition_evaluation_frontier_cas(
            frontier_cas,
            require_replacement=require_replacement,
        )
        key = frontier_cas.key
        key_values = (
            key.tenant_id,
            key.cell_id,
            key.source_job_id,
            key.design_problem_ref,
            key.candidate_id,
        )
        self._execute(
            """
            INSERT INTO runtime_acquisition_evaluation_frontier_heads (
                tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                revision, frontier_ref
            ) VALUES (?, ?, ?, ?, ?, 0, NULL)
            ON CONFLICT (
                tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id
            ) DO NOTHING
            """,
            key_values,
        )
        lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
        current = self._fetchone(
            """
            SELECT revision, frontier_ref
            FROM runtime_acquisition_evaluation_frontier_heads
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND design_problem_ref = ? AND candidate_id = ?
            """
            + lock_suffix,
            key_values,
        )
        if current is None:
            raise RuntimeError("acquisition_evaluation_frontier_head_not_created")
        current_revision = int(current["revision"])
        current_ref = str(current["frontier_ref"]) if current["frontier_ref"] is not None else None
        if (
            current_revision != frontier_cas.expected_revision
            or current_ref != frontier_cas.expected_frontier_ref
        ):
            raise ValueError("acquisition_evaluation_frontier_conflict")
        if frontier_cas.replacement is None:
            if current_revision == 0 and current_ref is None:
                return None
            if current_revision < 1 or current_ref is None:
                raise ValueError("acquisition_evaluation_frontier_head_corrupt")
            record = self.get_acquisition_evaluation_frontier_by_ref(current_ref)
            if record is None or record.key != key or record.revision != current_revision:
                raise RuntimeError("acquisition_evaluation_frontier_head_history_mismatch")
            return record

        next_revision = current_revision + 1
        record = _acquisition_evaluation_frontier_record(
            key=key,
            revision=next_revision,
            value=frontier_cas.replacement,
        )
        try:
            self._execute(
                """
                INSERT INTO runtime_acquisition_evaluation_frontier_versions (
                    tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                    revision, frontier_ref, selected_evaluation_witness_ref,
                    selected_evaluation_content_hash, basis_ref, basis_content_hash,
                    decision_ref, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    *key_values,
                    next_revision,
                    record.frontier_ref,
                    record.selected_evaluation_witness_ref,
                    record.selected_evaluation_content_hash,
                    record.basis_ref,
                    record.basis_content_hash,
                    record.decision_ref,
                    _iso(_utc_now()),
                ),
            )
        except Exception as exc:
            if _is_unique_constraint_violation(exc):
                raise ValueError("acquisition_evaluation_frontier_conflict") from exc
            raise
        if current_ref is None:
            update_sql = """
                UPDATE runtime_acquisition_evaluation_frontier_heads
                SET revision = ?, frontier_ref = ?
                WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
                  AND design_problem_ref = ? AND candidate_id = ?
                  AND revision = ? AND frontier_ref IS NULL
            """
            update_values = (next_revision, record.frontier_ref, *key_values, current_revision)
        else:
            update_sql = """
                UPDATE runtime_acquisition_evaluation_frontier_heads
                SET revision = ?, frontier_ref = ?
                WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
                  AND design_problem_ref = ? AND candidate_id = ?
                  AND revision = ? AND frontier_ref = ?
            """
            update_values = (
                next_revision,
                record.frontier_ref,
                *key_values,
                current_revision,
                current_ref,
            )
        if self._execute(update_sql, update_values) != 1:
            raise ValueError("acquisition_evaluation_frontier_conflict")
        return record

    def _row_to_generic_model_input_frontier(
        self, row: Any
    ) -> GenericModelInputEvaluationFrontierRecord:
        from polisyos.runtime.quality.acquisition_evaluation import (
            parse_generic_model_input_selected_evaluation,
        )

        key = GenericModelInputEvaluationFrontierKey(
            tenant_id=str(row["tenant_id"]),
            cell_id=str(row["cell_id"]),
            source_job_id=str(row["source_job_id"]),
            design_problem_ref=str(row["design_problem_ref"]),
            candidate_id=str(row["candidate_id"]),
            family=str(row["family"]),
        )
        value = GenericModelInputEvaluationFrontierValue(
            basis_ref=ArtifactRef.model_validate(json.loads(str(row["basis_ref_json"]))),
            basis_content_hash=str(row["basis_content_hash"]),
            selected_evaluation=parse_generic_model_input_selected_evaluation(
                json.loads(str(row["selected_evaluation_json"]))
            ),
            selection_decision_ref=ArtifactRef.model_validate(
                json.loads(str(row["selection_decision_ref_json"]))
            ),
        )
        _validate_generic_model_input_frontier_key(key)
        _validate_generic_model_input_frontier_value(value)
        if value.selected_evaluation_content_hash != str(row["selected_evaluation_content_hash"]):
            raise RuntimeError("generic_model_input_frontier_record_corrupt")
        revision = int(row["revision"])
        record = _generic_model_input_frontier_record(key=key, revision=revision, value=value)
        if revision < 1 or record.frontier_ref != str(row["frontier_ref"]):
            raise RuntimeError("generic_model_input_frontier_record_corrupt")
        return record

    def get_generic_model_input_frontier_by_ref(
        self, frontier_ref: str
    ) -> GenericModelInputEvaluationFrontierRecord | None:
        """Resolve one immutable Generic frontier version by its content ref."""
        if not _is_sha256_ref(frontier_ref):
            raise ValueError("generic_model_input_frontier_ref_invalid")
        row = self._fetchone(
            """
            SELECT tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                   family, revision, frontier_ref, basis_ref_json, basis_content_hash,
                   selected_evaluation_json, selected_evaluation_content_hash,
                   selection_decision_ref_json
            FROM runtime_generic_model_input_evaluation_frontier_versions
            WHERE frontier_ref = ?
            """,
            (frontier_ref,),
        )
        return None if row is None else self._row_to_generic_model_input_frontier(row)

    def list_generic_model_input_initial_frontiers_by_source(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        source_job_id: str,
        limit: int = 128,
    ) -> tuple[tuple[GenericModelInputEvaluationFrontierRecord, ...], bool]:
        """List immutable initial selectors and disclose an incomplete bounded scan.

        This is discovery, not current selection or read permission. The scan
        includes the complete Generic revision-one denominator before filtering
        typed initial subjects, so legacy action rows cannot falsely establish
        completeness for a top-k initial-only projection.
        """
        from polisyos.runtime.quality.acquisition_evaluation import (
            GenericModelInputInitialEvaluation,
        )

        if any(
            type(value) is not str or not value or value != value.strip()
            for value in (tenant_id, cell_id, source_job_id)
        ):
            raise ValueError("generic_initial_frontier_source_invalid")
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError("generic_initial_frontier_limit_invalid")
        rows = self._fetchall(
            """
            SELECT tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                   family, revision, frontier_ref, basis_ref_json, basis_content_hash,
                   selected_evaluation_json, selected_evaluation_content_hash,
                   selection_decision_ref_json
            FROM runtime_generic_model_input_evaluation_frontier_versions
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND family = 'generic_program_graph' AND revision = 1
            ORDER BY design_problem_ref, candidate_id, family, frontier_ref
            LIMIT ?
            """,
            (tenant_id, cell_id, source_job_id, limit + 1),
        )
        records = tuple(self._row_to_generic_model_input_frontier(row) for row in rows[:limit])
        return (
            tuple(
                record
                for record in records
                if type(record.selected_evaluation) is GenericModelInputInitialEvaluation
            ),
            len(rows) > limit,
        )

    def read_generic_model_input_frontier(
        self, key: GenericModelInputEvaluationFrontierKey
    ) -> GenericModelInputEvaluationFrontierRecord | None:
        """Read the current family-scoped Generic model-input selection."""
        _validate_generic_model_input_frontier_key(key)
        row = self._fetchone(
            """
            SELECT revision, frontier_ref
            FROM runtime_generic_model_input_evaluation_frontier_heads
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND design_problem_ref = ? AND candidate_id = ? AND family = ?
            """,
            (
                key.tenant_id,
                key.cell_id,
                key.source_job_id,
                key.design_problem_ref,
                key.candidate_id,
                key.family,
            ),
        )
        if row is None:
            return None
        revision = int(row["revision"])
        frontier_ref = row["frontier_ref"]
        if revision == 0 and frontier_ref is None:
            return None
        if revision < 1 or not _is_sha256_ref(frontier_ref):
            raise RuntimeError("generic_model_input_frontier_head_corrupt")
        record = self.get_generic_model_input_frontier_by_ref(str(frontier_ref))
        if record is None or record.key != key or record.revision != revision:
            raise RuntimeError("generic_model_input_frontier_head_history_mismatch")
        return record

    def get_generic_model_input_use(
        self,
        *,
        key: GenericModelInputEvaluationFrontierKey,
        action_job_id: str,
    ) -> GenericModelInputEvaluationUseRecord | None:
        """Read one current-use decision linked to its exact frontier version."""
        from polisyos.runtime.quality.acquisition_evaluation import (
            GenericModelInputEvaluationBasisV1,
            GenericModelInputEvaluationDecisionV1,
        )

        _validate_generic_model_input_frontier_key(key)
        row = self._fetchone(
            """
            SELECT tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                   family, action_job_id, run_id, attempt, decision_ref_json,
                   decision_content_hash, current_basis_ref_json, comparison_result,
                   predicate_provenance, frontier_revision, frontier_ref
            FROM runtime_generic_model_input_evaluation_uses
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND design_problem_ref = ? AND candidate_id = ? AND family = ?
              AND action_job_id = ?
            """,
            (
                key.tenant_id,
                key.cell_id,
                key.source_job_id,
                key.design_problem_ref,
                key.candidate_id,
                key.family,
                action_job_id,
            ),
        )
        if row is None:
            return None
        use_key = GenericModelInputEvaluationFrontierKey(
            tenant_id=str(row["tenant_id"]),
            cell_id=str(row["cell_id"]),
            source_job_id=str(row["source_job_id"]),
            design_problem_ref=str(row["design_problem_ref"]),
            candidate_id=str(row["candidate_id"]),
            family=str(row["family"]),
        )
        result = str(row["comparison_result"])
        provenance = str(row["predicate_provenance"])
        if (
            result not in {"initial", "equivalent", "different", "not_established"}
            or provenance
            not in {
                "recomputed",
                "not_established",
            }
            or (result == "not_established") != (provenance == "not_established")
        ):
            raise RuntimeError("generic_model_input_use_record_corrupt")
        decision_ref = ArtifactRef.model_validate(json.loads(str(row["decision_ref_json"])))
        basis_ref = ArtifactRef.model_validate(json.loads(str(row["current_basis_ref_json"])))
        decision_hash = str(row["decision_content_hash"])
        if (
            not _is_sha256_ref(decision_hash)
            or decision_ref.kind != GenericModelInputEvaluationDecisionV1.ARTIFACT_KIND
            or decision_ref.manifest_profile_sha256 is None
            or basis_ref.kind != GenericModelInputEvaluationBasisV1.ARTIFACT_KIND
            or basis_ref.manifest_profile_sha256 is None
        ):
            raise RuntimeError("generic_model_input_use_record_corrupt")
        _validate_generic_model_input_frontier_key(use_key)
        frontier_revision = int(row["frontier_revision"])
        frontier_ref = str(row["frontier_ref"]) if row["frontier_ref"] is not None else None
        linked = None
        if frontier_revision == 0:
            if frontier_ref is not None:
                raise RuntimeError("generic_model_input_use_frontier_binding_corrupt")
        else:
            linked = (
                self.get_generic_model_input_frontier_by_ref(frontier_ref)
                if frontier_ref is not None
                else None
            )
            if linked is None or linked.key != use_key or linked.revision != frontier_revision:
                raise RuntimeError("generic_model_input_use_frontier_binding_corrupt")
        use = GenericModelInputEvaluationUseRecord(
            key=use_key,
            action_job_id=str(row["action_job_id"]),
            run_id=str(row["run_id"]),
            attempt=int(row["attempt"]),
            decision_ref=decision_ref,
            decision_content_hash=decision_hash,
            current_basis_ref=basis_ref,
            comparison_result=result,  # type: ignore[arg-type]
            predicate_provenance=provenance,  # type: ignore[arg-type]
            frontier_revision=frontier_revision,
            frontier_ref=frontier_ref,
        )

        self._require_generic_model_input_completion(use, linked)
        return use

    def _require_generic_model_input_completion(
        self,
        use: GenericModelInputEvaluationUseRecord,
        frontier: GenericModelInputEvaluationFrontierRecord | None,
    ) -> None:
        """Reconcile a retained use with the original attempt before returning CAS addresses."""
        job = self.get_job(use.action_job_id)
        terminal = self.get_job_terminal_source_event_record(use.action_job_id)
        outbox = self.get_job_completed_outbox_event(use.action_job_id)
        replacement = (
            frontier.basis_ref
            if frontier is not None and frontier.selection_decision_ref == use.decision_ref
            else None
        )
        projection = _generic_model_input_checkpoint(
            family=use.key.family,
            action_job_id=use.action_job_id,
            decision_ref=use.decision_ref,
            decision_content_hash=use.decision_content_hash,
            current_basis_ref=use.current_basis_ref,
            replacement_basis_ref=replacement,
            comparison_result=use.comparison_result,
            predicate_provenance=use.predicate_provenance,
            revision=use.frontier_revision,
            frontier_ref=use.frontier_ref,
        )
        key = "generic_model_input_current_use"
        if (
            job is None
            or job.state != "completed"
            or (job.run_id, job.attempt) != (use.run_id, use.attempt)
            or terminal.event_type != "job_completed"
            or terminal.payload.get("state") != "completed"
            or not _json_values_equal_strict(terminal.payload.get("attempt"), use.attempt)
            or not _json_values_equal_strict(terminal.payload.get(key), projection)
            or not _json_values_equal_strict(job.progress.get(key), projection)
            or outbox is None
            or outbox.run_id != use.run_id
            or not _json_values_equal_strict(
                outbox.payload,
                {
                    **_control_job_outbox_identity_envelope(job),
                    **terminal.payload,
                    "progress": job.progress,
                },
            )
        ):
            raise RuntimeError("generic_model_input_use_completion_mismatch")

    @staticmethod
    def _generic_model_input_frontier_key_values(
        key: GenericModelInputEvaluationFrontierKey,
    ) -> tuple[str, ...]:
        return (
            key.tenant_id,
            key.cell_id,
            key.source_job_id,
            key.design_problem_ref,
            key.candidate_id,
            key.family,
        )

    def _lock_generic_model_input_frontier_in_transaction(
        self,
        *,
        key: GenericModelInputEvaluationFrontierKey,
        expected_revision: int,
        expected_frontier_ref: str | None,
    ) -> GenericModelInputEvaluationFrontierRecord | None:
        """Lock one exact shared selector after the caller admits its purpose."""
        key_values = self._generic_model_input_frontier_key_values(key)
        self._execute(
            """
            INSERT INTO runtime_generic_model_input_evaluation_frontier_heads (
                tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                family, revision, frontier_ref
            ) VALUES (?, ?, ?, ?, ?, ?, 0, NULL)
            ON CONFLICT (
                tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id, family
            ) DO NOTHING
            """,
            key_values,
        )
        lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
        current = self._fetchone(
            """
            SELECT revision, frontier_ref
            FROM runtime_generic_model_input_evaluation_frontier_heads
            WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
              AND design_problem_ref = ? AND candidate_id = ? AND family = ?
            """
            + lock_suffix,
            key_values,
        )
        if current is None:
            raise RuntimeError("generic_model_input_frontier_head_not_created")
        revision = int(current["revision"])
        current_ref = str(current["frontier_ref"]) if current["frontier_ref"] is not None else None
        if revision != expected_revision or current_ref != expected_frontier_ref:
            raise ValueError("generic_model_input_frontier_conflict")
        current_record: GenericModelInputEvaluationFrontierRecord | None = None
        if revision > 0:
            if current_ref is None:
                raise RuntimeError("generic_model_input_frontier_head_corrupt")
            current_record = self.get_generic_model_input_frontier_by_ref(current_ref)
            if (
                current_record is None
                or current_record.key != key
                or current_record.revision != revision
            ):
                raise RuntimeError("generic_model_input_frontier_head_history_mismatch")

        return current_record

    def _replace_generic_model_input_frontier_in_transaction(
        self,
        *,
        key: GenericModelInputEvaluationFrontierKey,
        revision: int,
        current_ref: str | None,
        replacement: GenericModelInputEvaluationFrontierValue,
    ) -> GenericModelInputEvaluationFrontierRecord:
        """Write one immutable version with the caller's already locked head."""
        key_values = self._generic_model_input_frontier_key_values(key)
        next_revision = revision + 1
        committed_record = _generic_model_input_frontier_record(
            key=key,
            revision=next_revision,
            value=replacement,
        )
        self._execute(
            """
            INSERT INTO runtime_generic_model_input_evaluation_frontier_versions (
                tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                family, revision, frontier_ref, basis_ref_json, basis_content_hash,
                selected_evaluation_json, selected_evaluation_content_hash,
                selection_decision_ref_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                *key_values,
                next_revision,
                committed_record.frontier_ref,
                _generic_model_input_frontier_json(replacement.basis_ref.model_dump(mode="json")),
                replacement.basis_content_hash,
                _generic_model_input_frontier_json(
                    replacement.selected_evaluation.model_dump(mode="json")
                ),
                replacement.selected_evaluation_content_hash,
                _generic_model_input_frontier_json(
                    replacement.selection_decision_ref.model_dump(mode="json")
                ),
                _iso(_utc_now()),
            ),
        )
        if current_ref is None:
            update_sql = """
                UPDATE runtime_generic_model_input_evaluation_frontier_heads
                SET revision = ?, frontier_ref = ?
                WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
                  AND design_problem_ref = ? AND candidate_id = ? AND family = ?
                  AND revision = ? AND frontier_ref IS NULL
            """
            update_values = (
                next_revision,
                committed_record.frontier_ref,
                *key_values,
                revision,
            )
        else:
            update_sql = """
                UPDATE runtime_generic_model_input_evaluation_frontier_heads
                SET revision = ?, frontier_ref = ?
                WHERE tenant_id = ? AND cell_id = ? AND source_job_id = ?
                  AND design_problem_ref = ? AND candidate_id = ? AND family = ?
                  AND revision = ? AND frontier_ref = ?
            """
            update_values = (
                next_revision,
                committed_record.frontier_ref,
                *key_values,
                revision,
                current_ref,
            )
        if self._execute(update_sql, update_values) != 1:
            raise ValueError("generic_model_input_frontier_conflict")
        return committed_record

    def commit_generic_initial_reconciliation(
        self,
        *,
        proof: object,
        prepared_event: _PreparedDiagnosticEvent,
        initial: GenericModelInputInitialFrontierCAS,
    ) -> GenericModelInputEvaluationFrontierRecord:
        """Append one verified historical observation without rewriting its completion.

        The acquisition-evaluation owner first replays the actual source and
        physical-work evidence. This owner independently reconciles the locked
        completed job, immutable creation/completion copies and exact selector,
        then publishes only a diagnostic origin event and frontier revision one.
        No worker lease or current-use permission is created here.
        """
        from polisyos.runtime.http.services.adapters.core_run import (
            derive_control_job_core_run_id,
        )
        from polisyos.runtime.quality.acquisition_evaluation import (
            GenericModelInputInitialReconciliation,
            _generic_initial_reconciliation_selector_event_id,
            _require_verified_generic_initial_reconciliation,
        )
        from polisyos.runtime.quality.n5_execution_basis import exact_n5_content_hash

        if self._job_execution_fence.get() is not None:
            raise ControlJobExecutionAdmissionError(
                "generic_initial_reconciliation_requires_historical_owner"
            )
        publication = _require_verified_generic_initial_reconciliation(
            proof, control_store=self, initial=initial, prepared_event=prepared_event
        )
        _validate_generic_model_input_initial_frontier_cas(
            initial, job_id=publication.source_job_id
        )
        selected = _generic_model_input_frontier_record(
            key=initial.key,
            revision=1,
            value=_generic_model_input_initial_frontier_value(initial),
        )
        event, payload = prepared_event.publication_values()
        selected_refs = (
            publication.source_core_manifest_ref,
            publication.source_compiled_ref,
            publication.reconciliation_ref,
        )
        if (
            (initial.key.tenant_id, initial.key.cell_id, initial.basis.run_id)
            != (publication.tenant_id, publication.cell_id, publication.run_id)
            or type(publication.source_attempt) is not int
            or publication.source_attempt < 1
            or any(
                type(ref) is not ArtifactRef
                or not _is_sha256_ref(str(ref.artifact_id))
                or not _is_sha256_ref(ref.manifest_profile_sha256)
                for ref in selected_refs
            )
            or publication.source_compiled_ref.kind != "runtime.compiled_recursive_generation_cycle"
            or publication.source_compiled_ref.media_type != "application/json"
            or publication.reconciliation_ref.kind
            != GenericModelInputInitialReconciliation.ARTIFACT_KIND
            or publication.reconciliation_ref.media_type != "application/json"
            or not _is_sha256_ref(publication.reconciliation_content_hash)
            or publication.frontier_ref != selected.frontier_ref
            or publication.event_id
            != _generic_initial_reconciliation_selector_event_id(selected.frontier_ref)
            or event.event_id != publication.event_id
            or event.event_source != "polisyos.runtime.acquisition_evaluation"
            or event.producer_component != "polisyos.runtime.acquisition_evaluation"
            or event.producer_version != "1.0"
            or event.event_type != "polisyos.runtime.generic.initial_reconciliation.v1"
            or event.phase != "generic_initial_reconciliation"
            or event.event_subject
            != f"run/{publication.run_id}/candidate/{initial.key.candidate_id}"
            or (event.job_id, event.run_id, event.tenant_id, event.cell_id)
            != (
                publication.source_job_id,
                publication.run_id,
                publication.tenant_id,
                publication.cell_id,
            )
            or event.artifact_refs != (str(publication.reconciliation_ref.artifact_id),)
            or not _json_values_equal_strict(
                payload,
                {
                    "frontier_ref": selected.frontier_ref,
                    "reconciliation_ref": publication.reconciliation_ref.model_dump(mode="json"),
                },
            )
        ):
            raise ValueError("generic_initial_reconciliation_publication_mismatch")
        with self._job_transaction():
            self._lock_job_state(publication.source_job_id)
            job = self.get_job(publication.source_job_id)
            if (
                job is None
                or job.kind != "natural_language_run"
                or job.state != "completed"
                or job.run_id != publication.run_id
                or job.attempt != publication.source_attempt
                or job.lease_owner is not None
                or job.lease_expires_at is not None
                or job.finished_at is None
            ):
                raise ValueError("generic_initial_reconciliation_completion_changed")
            scope = self.historical_completed_job_execution_scope(
                job_id=job.job_id, expected_run_id=publication.run_id
            )
            creation = self._get_job_created_source_event_record(job.job_id)
            terminal = self.get_job_terminal_source_event_record(job.job_id)
            outbox = self.get_job_completed_outbox_event(job.job_id)
            if (
                scope.actor_authenticated is not True
                or (scope.tenant_id, scope.cell_id) != (publication.tenant_id, publication.cell_id)
                or creation.event_id != publication.source_creation_event_id
                or creation.payload_sha256 != publication.source_creation_payload_sha256
                or terminal.event_type != "job_completed"
                or terminal.event_id != publication.source_terminal_event_id
                or terminal.payload_sha256 != publication.source_terminal_payload_sha256
                or type(terminal.payload.get("attempt")) is not int
                or terminal.payload.get("attempt") != job.attempt
                or terminal.payload.get("state") != "completed"
                or outbox is None
                or outbox.event_id != publication.source_completion_outbox_event_id
                or exact_n5_content_hash(outbox.payload)
                != publication.source_completion_outbox_payload_sha256
                or outbox.run_id != job.run_id
                or any(
                    not _json_values_equal_strict(outbox.payload.get(key), value)
                    for key, value in terminal.payload.items()
                )
                or not _json_values_equal_strict(outbox.payload.get("progress"), job.progress)
                or event.execution_profile != job.effective_execution_profile
            ):
                raise ValueError("generic_initial_reconciliation_source_changed")
            expected_core_run = derive_control_job_core_run_id(
                job_id=job.job_id, control_run_id=publication.run_id, attempt=job.attempt
            )
            if (
                publication.source_core_run_id != expected_core_run
                or job.progress.get("core_run_id") != expected_core_run
                or type(job.progress.get("core_run_attempt")) is not int
                or job.progress.get("core_run_attempt") != job.attempt
                or not _json_values_equal_strict(
                    job.progress.get("core_manifest_artifact_ref"),
                    publication.source_core_manifest_ref.model_dump(mode="json"),
                )
                or job.progress.get("manifest_ref")
                != str(publication.source_core_manifest_ref.artifact_id)
                or not _json_values_equal_strict(
                    job.progress.get("compiled_recursive_generation_cycle_artifact_ref"),
                    publication.source_compiled_ref.model_dump(mode="json"),
                )
                or job.progress.get("compiled_recursive_generation_cycle_ref")
                != str(publication.source_compiled_ref.artifact_id)
            ):
                raise ValueError("generic_initial_reconciliation_compiled_source_changed")
            ordinary = job.progress.get("generic_model_input_initial_observations", [])
            if type(ordinary) is not list or any(
                _json_values_equal_strict(row, _generic_model_input_initial_projection(initial))
                for row in ordinary
            ):
                raise ValueError("generic_initial_reconciliation_origin_ambiguous")
            prior = self.list_diagnostic_events(event_id=event.event_id, limit=2)
            if prior:
                if (
                    len(prior) != 1
                    or prior[0].event != event
                    or prior[0].payload_ref != prepared_event.payload_ref
                    or prior[0].payload_sha256 != prepared_event.payload_sha256
                    or (
                        prepared_event.inline_payload
                        and not _json_values_equal_strict(prior[0].payload_inline, payload)
                    )
                ):
                    raise ValueError("generic_initial_reconciliation_selector_conflict")
                existing = self.get_generic_model_input_frontier_by_ref(selected.frontier_ref)
                if existing != selected:
                    raise ValueError("generic_initial_reconciliation_frontier_conflict")
                return existing
            self._lock_generic_model_input_frontier_in_transaction(
                key=initial.key, expected_revision=0, expected_frontier_ref=None
            )
            self.append_diagnostic_event(
                event=event,
                payload_ref=prepared_event.payload_ref,
                payload_inline=payload if prepared_event.inline_payload else None,
                payload_sha256=prepared_event.payload_sha256,
            )
            return self._replace_generic_model_input_frontier_in_transaction(
                key=initial.key,
                revision=0,
                current_ref=None,
                replacement=_generic_model_input_initial_frontier_value(initial),
            )

    def _commit_generic_initial_frontier_in_transaction(
        self,
        cas: GenericModelInputInitialFrontierCAS,
        *,
        job_id: str,
        run_id: str | None,
        fence: tuple[str, int] | None,
    ) -> None:
        """Select a completed NL observation without appointing an action."""
        _validate_generic_model_input_initial_frontier_cas(cas, job_id=job_id)
        if fence is None or self._job_execution_fence.get() != (job_id, fence[0], fence[1]):
            raise ControlJobLeaseLostError("generic_initial_frontier_requires_current_job_fence")
        proof = self._require_current_job_completion_proof()
        completed = proof.record
        if (
            proof.proof_phase != "completed"
            or proof.source_event.event_type != "job_completed"
            or completed.job_id != job_id
            or completed.kind != "natural_language_run"
            or completed.state != "completed"
            or completed.run_id != run_id
            or cas.basis.run_id != run_id
            or completed.attempt != fence[1]
            or run_id is None
        ):
            raise ControlJobExecutionAdmissionError(
                "generic_initial_frontier_completion_not_verified"
            )
        scope = self.historical_completed_job_execution_scope(job_id=job_id, expected_run_id=run_id)
        if (
            scope.status != "established"
            or scope.tenant_id != cas.key.tenant_id
            or scope.cell_id != cas.key.cell_id
        ):
            raise ControlJobExecutionAdmissionError("generic_initial_frontier_scope_mismatch")
        selected = completed.progress.get("generic_model_input_initial_observations")
        projection = _generic_model_input_initial_projection(cas)
        if type(selected) is not list or selected.count(projection) != 1:
            raise ValueError("generic_initial_frontier_completed_output_mismatch")
        self._lock_generic_model_input_frontier_in_transaction(
            key=cas.key,
            expected_revision=0,
            expected_frontier_ref=None,
        )
        self._replace_generic_model_input_frontier_in_transaction(
            key=cas.key,
            revision=0,
            current_ref=None,
            replacement=_generic_model_input_initial_frontier_value(cas),
        )

    def _commit_generic_model_input_frontier_in_transaction(
        self,
        cas: GenericModelInputEvaluationFrontierCAS,
        *,
        job_id: str,
        run_id: str | None,
        fence: tuple[str, int] | None,
    ) -> None:
        """Commit a typed Generic use and optional frontier version in the caller transaction."""
        _validate_generic_model_input_frontier_cas(cas, action_job_id=job_id)
        if fence is None or self._job_execution_fence.get() != (job_id, fence[0], fence[1]):
            raise ControlJobLeaseLostError(
                "generic_model_input_frontier_requires_current_job_fence"
            )
        proof = self._require_current_job_completion_proof()
        completed = proof.record
        if (
            proof.proof_phase != "completed"
            or proof.source_event.event_type != "job_completed"
            or completed.job_id != job_id
            or completed.kind != "acquisition"
            or completed.state != "completed"
            or completed.run_id != run_id
            or cas.decision.run_id != run_id
            or completed.attempt != fence[1]
            or run_id is None
        ):
            raise ControlJobExecutionAdmissionError(
                "generic_model_input_frontier_action_completion_not_verified"
            )
        current_scope = self.historical_completed_job_execution_scope(
            job_id=job_id,
            expected_run_id=run_id,
        )
        source_job = self.get_job(cas.key.source_job_id)
        if (
            current_scope.status != "established"
            or current_scope.tenant_id != cas.key.tenant_id
            or current_scope.cell_id != cas.key.cell_id
            or source_job is None
            or source_job.kind != "natural_language_run"
            or source_job.state != "completed"
            or source_job.run_id != run_id
        ):
            raise ControlJobExecutionAdmissionError(
                "generic_model_input_frontier_source_scope_not_established"
            )
        source_scope = self.historical_completed_job_execution_scope(
            job_id=cas.key.source_job_id,
            expected_run_id=run_id,
        )
        if (
            source_scope.status != "established"
            or source_scope.tenant_id != cas.key.tenant_id
            or source_scope.cell_id != cas.key.cell_id
        ):
            raise ControlJobExecutionAdmissionError(
                "generic_model_input_frontier_source_scope_mismatch"
            )

        current_record = self._lock_generic_model_input_frontier_in_transaction(
            key=cas.key,
            expected_revision=cas.expected_revision,
            expected_frontier_ref=cas.expected_frontier_ref,
        )
        revision = cas.expected_revision
        key_values = self._generic_model_input_frontier_key_values(cas.key)
        decision = cas.decision
        if decision.decision_kind == "initial":
            if (
                current_record is not None
                or revision != 0
                or cas.replacement is None
                or decision.comparison_result is not None
            ):
                raise ValueError("generic_model_input_frontier_initial_conflict")
        elif decision.comparison_result in {"equivalent", "different"} and (
            current_record is None
            or decision.prior_basis_ref != current_record.basis_ref
            or decision.prior_evaluation != current_record.selected_evaluation
        ):
            raise ValueError("generic_model_input_frontier_prior_binding_mismatch")
        if decision.decision_kind == "comparison":
            if decision.comparison_result == "different" and cas.replacement is None:
                raise ValueError("generic_model_input_frontier_replacement_required")
            if decision.comparison_result == "equivalent" and cas.replacement is not None:
                raise ValueError("generic_model_input_frontier_unexpected_replacement")

        committed_record = current_record
        if cas.replacement is not None:
            committed_record = self._replace_generic_model_input_frontier_in_transaction(
                key=cas.key,
                revision=revision,
                current_ref=cas.expected_frontier_ref,
                replacement=cas.replacement,
            )
        current_use = GenericModelInputEvaluationUseRecord(
            key=cas.key,
            action_job_id=job_id,
            run_id=run_id,
            attempt=completed.attempt,
            decision_ref=cas.decision_ref,
            decision_content_hash=decision.content_hash,
            current_basis_ref=decision.current_basis_ref,
            comparison_result=(
                "initial" if decision.decision_kind == "initial" else decision.comparison_result
            ),
            predicate_provenance=decision.predicate_provenance,
            frontier_revision=committed_record.revision if committed_record is not None else 0,
            frontier_ref=committed_record.frontier_ref if committed_record is not None else None,
        )
        try:
            self._execute(
                """
                INSERT INTO runtime_generic_model_input_evaluation_uses (
                    tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                    family, action_job_id, run_id, attempt, decision_ref_json,
                    decision_content_hash, current_basis_ref_json, comparison_result,
                    predicate_provenance, frontier_revision, frontier_ref, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    *key_values,
                    current_use.action_job_id,
                    current_use.run_id,
                    current_use.attempt,
                    _generic_model_input_frontier_json(
                        current_use.decision_ref.model_dump(mode="json")
                    ),
                    current_use.decision_content_hash,
                    _generic_model_input_frontier_json(
                        current_use.current_basis_ref.model_dump(mode="json")
                    ),
                    current_use.comparison_result,
                    current_use.predicate_provenance,
                    current_use.frontier_revision,
                    current_use.frontier_ref,
                    _iso(_utc_now()),
                ),
            )
        except Exception as exc:
            if _is_unique_constraint_violation(exc):
                raise ValueError("generic_model_input_use_conflict") from exc
            raise

    def _require_frontier_action_owner(
        self,
        *,
        key: AcquisitionEvaluationFrontierKey,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        action_job_id: str,
        fence: tuple[str, int] | None,
    ) -> None:
        if (
            key.tenant_id != tenant_id
            or key.cell_id != cell_id
            or key.source_job_id != source_job_id
            or action_job_id == source_job_id
        ):
            raise ValueError("acquisition_evaluation_frontier_action_scope_mismatch")
        bound = self._job_execution_fence.get()
        if (
            fence is None
            or bound is None
            or bound[0] != action_job_id
            or bound[1] != fence[0]
            or bound[2] != fence[1]
        ):
            raise ControlJobLeaseLostError(
                "acquisition_evaluation_frontier_requires_current_job_fence"
            )
        current_job = self.current_execution_job_record()
        if (
            current_job.job_id != action_job_id
            or current_job.kind != "acquisition"
            or current_job.state != "running"
            or current_job.run_id != run_id
        ):
            raise ControlJobLeaseLostError("acquisition_evaluation_frontier_action_job_mismatch")
        action_admission = self.current_execution_job_admission()
        if (
            action_admission.scope.status != "established"
            or action_admission.scope.tenant_id != tenant_id
            or action_admission.scope.cell_id != cell_id
        ):
            raise ControlJobExecutionAdmissionError(
                "acquisition_evaluation_frontier_action_scope_not_established"
            )
        source_job = self.get_job(source_job_id)
        if (
            source_job is None
            or source_job.job_id != source_job_id
            or source_job.kind != "natural_language_run"
            or source_job.state != "completed"
            or source_job.run_id != run_id
        ):
            raise ControlJobExecutionAdmissionError(
                "acquisition_evaluation_frontier_source_job_not_completed"
            )
        source_scope = self.historical_completed_job_execution_scope(
            job_id=source_job_id,
            expected_run_id=run_id,
        )
        if (
            source_scope.status != "established"
            or source_scope.tenant_id != tenant_id
            or source_scope.cell_id != cell_id
        ):
            raise ControlJobExecutionAdmissionError(
                "acquisition_evaluation_frontier_source_scope_mismatch"
            )

    def _lock_acquisition_route_source(self, source_job_id: str) -> None:
        """Serialize route publications with their existing source owner row."""
        if self.backend == "postgres":
            row = self._fetchone(
                "SELECT job_id FROM control_jobs WHERE job_id = ? FOR UPDATE", (source_job_id,)
            )
            if row is None:
                raise ValueError("acquisition_action_source_job_missing")

    def get_acquisition_action_head(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        action_generation: int,
    ) -> AcquisitionActionHeadRecord | None:
        """Return the latest phase pointer for one exact action generation."""

        row = self._fetchone(
            """
            SELECT tenant_id, cell_id, run_id, source_job_id, route_id,
                   action_generation, head_generation, receipt_ref, receipt_sha256,
                   durable_event_id, coarse_phase, receipt_phase, recovery_state,
                   job_id, predecessor_receipt_ref, created_at,
                   evaluation_frontier_before_ref, evaluation_frontier_ref,
                   receipt_manifest_profile_sha256
            FROM runtime_acquisition_action_heads
            WHERE tenant_id = ? AND cell_id = ? AND run_id = ?
              AND source_job_id = ? AND route_id = ? AND action_generation = ?
            ORDER BY head_generation DESC
            LIMIT 1
            """,
            (tenant_id, cell_id, run_id, source_job_id, route_id, action_generation),
        )
        return self._row_to_acquisition_action_head(row) if row is not None else None

    def get_acquisition_action_head_by_receipt(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        action_generation: int,
        receipt_ref: str,
    ) -> AcquisitionActionHeadRecord | None:
        """Return one exact historical action head for a receipt, if unambiguous.

        Receipt lookup is scoped to the complete action identity. Missing,
        ambiguous, or internally misbound rows produce no accepted result.
        """
        rows = self._fetchall(
            """
            SELECT tenant_id, cell_id, run_id, source_job_id, route_id,
                   action_generation, head_generation, receipt_ref, receipt_sha256,
                   durable_event_id, coarse_phase, receipt_phase, recovery_state,
                   job_id, predecessor_receipt_ref, created_at,
                   evaluation_frontier_before_ref, evaluation_frontier_ref,
                   receipt_manifest_profile_sha256
            FROM runtime_acquisition_action_heads
            WHERE tenant_id = ? AND cell_id = ? AND run_id = ?
              AND source_job_id = ? AND route_id = ? AND action_generation = ?
              AND receipt_ref = ?
            ORDER BY head_generation
            """,
            (
                tenant_id,
                cell_id,
                run_id,
                source_job_id,
                route_id,
                action_generation,
                receipt_ref,
            ),
        )
        if len(rows) != 1:
            return None
        row = rows[0]
        if (
            row["receipt_ref"] != receipt_ref
            or row["receipt_sha256"] != receipt_ref
            or not _is_sha256_ref(row["receipt_ref"])
        ):
            return None
        return self._row_to_acquisition_action_head(row)

    def list_acquisition_action_heads(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
    ) -> tuple[AcquisitionActionHeadRecord, ...]:
        """Read every current generation head in one exact route/source scope."""

        rows = self._fetchall(
            """
            SELECT heads.tenant_id, heads.cell_id, heads.run_id, heads.source_job_id,
                   heads.route_id, heads.action_generation, heads.head_generation,
                   heads.receipt_ref, heads.receipt_sha256, heads.durable_event_id,
                   heads.coarse_phase, heads.receipt_phase, heads.recovery_state,
                   heads.job_id, heads.predecessor_receipt_ref, heads.created_at,
                   heads.evaluation_frontier_before_ref, heads.evaluation_frontier_ref,
                   heads.receipt_manifest_profile_sha256
            FROM runtime_acquisition_action_heads AS heads
            WHERE heads.tenant_id = ? AND heads.cell_id = ? AND heads.run_id = ?
              AND heads.source_job_id = ? AND heads.route_id = ?
              AND NOT EXISTS (
                  SELECT 1 FROM runtime_acquisition_action_heads AS later
                  WHERE later.tenant_id = heads.tenant_id
                    AND later.cell_id = heads.cell_id AND later.run_id = heads.run_id
                    AND later.source_job_id = heads.source_job_id
                    AND later.route_id = heads.route_id
                    AND later.action_generation = heads.action_generation
                    AND later.head_generation > heads.head_generation
              )
            ORDER BY heads.action_generation
            """,
            (tenant_id, cell_id, run_id, source_job_id, route_id),
        )
        return tuple(self._row_to_acquisition_action_head(row) for row in rows)

    def list_acquisition_action_heads_for_source(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
    ) -> tuple[AcquisitionActionHeadRecord, ...]:
        """Read current action heads under one exact source-job scope.

        Route ids are selected only from rows already bound to the supplied
        tenant, cell, run, and source job. This is a history locator; it does
        not select or certify a currently admissible route.
        """
        if not all(
            isinstance(value, str) and value.strip()
            for value in (tenant_id, cell_id, run_id, source_job_id)
        ):
            raise ValueError("acquisition_action_source_scope_invalid")
        rows = self._fetchall(
            """
            SELECT heads.tenant_id, heads.cell_id, heads.run_id, heads.source_job_id,
                   heads.route_id, heads.action_generation, heads.head_generation,
                   heads.receipt_ref, heads.receipt_sha256, heads.durable_event_id,
                   heads.coarse_phase, heads.receipt_phase, heads.recovery_state,
                   heads.job_id, heads.predecessor_receipt_ref, heads.created_at,
                   heads.evaluation_frontier_before_ref, heads.evaluation_frontier_ref,
                   heads.receipt_manifest_profile_sha256
            FROM runtime_acquisition_action_heads AS heads
            WHERE heads.tenant_id = ? AND heads.cell_id = ? AND heads.run_id = ?
              AND heads.source_job_id = ?
              AND NOT EXISTS (
                  SELECT 1 FROM runtime_acquisition_action_heads AS later
                  WHERE later.tenant_id = heads.tenant_id
                    AND later.cell_id = heads.cell_id AND later.run_id = heads.run_id
                    AND later.source_job_id = heads.source_job_id
                    AND later.route_id = heads.route_id
                    AND later.action_generation = heads.action_generation
                    AND later.head_generation > heads.head_generation
              )
            ORDER BY heads.route_id, heads.action_generation
            """,
            (tenant_id, cell_id, run_id, source_job_id),
        )
        return tuple(self._row_to_acquisition_action_head(row) for row in rows)

    def advance_acquisition_action_head(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        action_generation: int,
        expected_head_generation: int,
        receipt_ref: str,
        receipt_sha256: str,
        durable_event_id: str,
        coarse_phase: str,
        receipt_phase: str,
        recovery_state: str,
        job_id: str,
        predecessor_receipt_ref: str | None,
        frontier_cas: AcquisitionEvaluationFrontierCAS | None = None,
        pending_authorization_cas: PendingAcquisitionActionAuthorizationCAS | None = None,
        receipt_manifest_profile_sha256: str | None = None,
    ) -> AcquisitionActionHeadRecord:
        """Append one predecessor-consistent action head in the job transaction.

        When a frontier CAS is supplied, its shared candidate/task selector
        transition is part of this same SQL transaction. Legacy callers retain
        the original route-only behavior and must not emit B09 source-retained
        terminals. The authorization-refreshed phase instead requires a CAS over
        one still-pending acquisition job and its exact creation-time identity.
        A selected receipt profile cannot be dropped by a successor; the store
        never infers a profile for a different or historical receipt.
        """

        from polisyos.runtime.quality.acquisition_timing import require_candidate_acquisition_time

        if action_generation < 1 or expected_head_generation < 0:
            raise ValueError("acquisition_action_generation_invalid")
        if pending_authorization_cas is not None:
            _validate_pending_acquisition_action_authorization_cas(pending_authorization_cas)
            if receipt_phase != "authorization_refreshed":
                raise ValueError("pending_acquisition_action_authorization_phase_mismatch")
        elif receipt_phase == "authorization_refreshed":
            raise ValueError("pending_acquisition_action_authorization_cas_required")
        if receipt_phase == "authorization_refreshed" and (
            coarse_phase != "requested" or recovery_state != "none"
        ):
            raise ValueError("acquisition_action_authorization_phase_invalid")
        if receipt_ref != receipt_sha256 or not _is_sha256_ref(receipt_ref):
            raise ValueError("acquisition_action_receipt_binding_invalid")
        if receipt_manifest_profile_sha256 is not None and not _is_sha256_ref(
            receipt_manifest_profile_sha256
        ):
            raise ValueError("acquisition_action_receipt_manifest_profile_invalid")
        if frontier_cas is not None:
            _validate_acquisition_evaluation_frontier_cas(frontier_cas)
            if (
                frontier_cas.key.tenant_id != tenant_id
                or frontier_cas.key.cell_id != cell_id
                or frontier_cas.key.source_job_id != source_job_id
            ):
                raise ValueError("acquisition_evaluation_frontier_action_scope_mismatch")
        fence = self._resolve_job_execution_fence(
            job_id=job_id,
            expected_lease_owner=None,
            expected_attempt=None,
        )
        with self._job_transaction():
            if pending_authorization_cas is not None:
                if fence is not None:
                    raise ControlJobLeaseLostError(
                        "pending acquisition authorization conflicts with a running fence"
                    )
                lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
                locked_job = self._fetchone(
                    f"SELECT job_id FROM control_jobs WHERE job_id = ?{lock_suffix}",
                    (job_id,),
                )
                if locked_job is None:
                    raise ControlJobLeaseLostError(
                        f"pending acquisition authorization job is unavailable: {job_id}"
                    )
                current_job = self.get_job(job_id)
                if (
                    current_job is None
                    or current_job.kind != "acquisition"
                    or current_job.run_id != run_id
                    or current_job.state != "pending"
                    or current_job.lease_owner is not None
                    or current_job.lease_expires_at is not None
                ):
                    raise ControlJobLeaseLostError(
                        f"pending acquisition authorization job changed: {job_id}"
                    )
                creation_scope, _ = self._reconcile_control_job_creation_envelope(current_job)
                if (
                    creation_scope.status != "established"
                    or not creation_scope.actor_authenticated
                    or creation_scope.tenant_id != tenant_id
                    or creation_scope.cell_id != cell_id
                    or creation_scope.actor_subject
                    != pending_authorization_cas.expected_submitted_by
                ):
                    raise ControlJobLeaseLostError(
                        f"pending acquisition authorization scope changed: {job_id}"
                    )
                if (
                    current_job.attempt != pending_authorization_cas.expected_job_attempt
                    or current_job.payload_ref != pending_authorization_cas.expected_payload_ref
                    or current_job.submitted_by != pending_authorization_cas.expected_submitted_by
                ):
                    raise ControlJobLeaseLostError(
                        f"pending acquisition authorization identity changed: {job_id}"
                    )
            if fence is not None:
                where, where_params = self._job_fence_where(
                    job_id=job_id,
                    fence=fence,
                    now=_utc_now(),
                )
                lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
                current_job = self._fetchone(
                    f"SELECT job_id FROM control_jobs WHERE {where}{lock_suffix}",
                    where_params,
                )
                if current_job is None:
                    raise ControlJobLeaseLostError(
                        f"control job lease no longer permits action-head write for {job_id}"
                    )
            if frontier_cas is not None:
                self._require_frontier_action_owner(
                    key=frontier_cas.key,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    run_id=run_id,
                    source_job_id=source_job_id,
                    action_job_id=job_id,
                    fence=fence,
                )
                committed_frontier = self._advance_acquisition_evaluation_frontier_in_transaction(
                    frontier_cas
                )
            else:
                committed_frontier = None
            self._lock_acquisition_route_source(source_job_id)
            current = self.get_acquisition_action_head(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                source_job_id=source_job_id,
                route_id=route_id,
                action_generation=action_generation,
            )
            if (
                (current is None and expected_head_generation != 0)
                or (current is not None and current.head_generation != expected_head_generation)
                or (current is not None and predecessor_receipt_ref != current.receipt_ref)
                or (current is None and predecessor_receipt_ref is not None)
            ):
                raise ValueError("acquisition_action_predecessor_conflict")
            if (
                current is not None
                and current.receipt_manifest_profile_sha256 is not None
                and receipt_manifest_profile_sha256 is None
            ):
                raise ValueError("acquisition_action_receipt_manifest_profile_downgrade")
            if pending_authorization_cas is not None and (
                current is None
                or current.job_id != job_id
                or current.receipt_phase not in {"requested", "authorization_refreshed"}
                or current.receipt_manifest_profile_sha256 is None
                or receipt_manifest_profile_sha256 is None
            ):
                raise ValueError("acquisition_action_authorization_predecessor_invalid")
            prior_receipts = self._fetchall(
                """
                SELECT receipt_manifest_profile_sha256
                FROM runtime_acquisition_action_heads
                WHERE tenant_id = ? AND cell_id = ? AND run_id = ?
                  AND source_job_id = ? AND route_id = ? AND action_generation = ?
                  AND receipt_ref = ?
                """,
                (
                    tenant_id,
                    cell_id,
                    run_id,
                    source_job_id,
                    route_id,
                    action_generation,
                    receipt_ref,
                ),
            )
            if prior_receipts and (
                receipt_manifest_profile_sha256 is not None
                or any(row["receipt_manifest_profile_sha256"] is not None for row in prior_receipts)
            ):
                if any(
                    row["receipt_manifest_profile_sha256"] != receipt_manifest_profile_sha256
                    for row in prior_receipts
                ):
                    raise ValueError("acquisition_action_receipt_manifest_profile_conflict")
                raise ValueError("acquisition_action_receipt_duplicate")
            next_generation = expected_head_generation + 1
            created_at = _utc_now()
            insert_columns = """tenant_id, cell_id, run_id, source_job_id, route_id,
                action_generation, head_generation, receipt_ref, receipt_sha256,
                durable_event_id, coarse_phase, receipt_phase, recovery_state,
                job_id, predecessor_receipt_ref, created_at,
                evaluation_frontier_before_ref, evaluation_frontier_ref,
                receipt_manifest_profile_sha256"""
            values = (
                tenant_id,
                cell_id,
                run_id,
                source_job_id,
                route_id,
                action_generation,
                next_generation,
                receipt_ref,
                receipt_sha256,
                durable_event_id,
                coarse_phase,
                receipt_phase,
                recovery_state,
                job_id,
                predecessor_receipt_ref,
                _iso(created_at),
                frontier_cas.expected_frontier_ref if frontier_cas is not None else None,
                committed_frontier.frontier_ref if committed_frontier is not None else None,
                receipt_manifest_profile_sha256,
            )
            if pending_authorization_cas is not None:
                _require_candidate_experiment_step_up_fresh(
                    pending_authorization_cas.step_up_expires_at
                )
            if receipt_phase == "terminal":
                require_candidate_acquisition_time(job_id=job_id)
            try:
                if fence is None:
                    affected_rows = self._execute(
                        "INSERT INTO runtime_acquisition_action_heads "
                        f"({insert_columns}) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        values,
                    )
                else:
                    where, where_params = self._job_fence_where(
                        job_id=job_id,
                        fence=fence,
                        now=_utc_now(),
                    )
                    affected_rows = self._execute(
                        "INSERT INTO runtime_acquisition_action_heads "
                        f"({insert_columns}) "
                        f"SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? "
                        f"WHERE EXISTS (SELECT 1 FROM control_jobs WHERE {where})",
                        (*values, *where_params),
                    )
                self._require_fenced_write(
                    job_id=job_id,
                    fence=fence,
                    affected_rows=affected_rows,
                )
            except Exception as exc:
                if _is_unique_constraint_violation(exc):
                    raise ValueError("acquisition_action_predecessor_conflict") from exc
                raise
            loaded = self.get_acquisition_action_head(
                tenant_id=tenant_id,
                cell_id=cell_id,
                run_id=run_id,
                source_job_id=source_job_id,
                route_id=route_id,
                action_generation=action_generation,
            )
            if (
                loaded is None
                or loaded.head_generation != next_generation
                or loaded.receipt_ref != receipt_ref
                or loaded.receipt_sha256 != receipt_sha256
                or loaded.evaluation_frontier_ref
                != (committed_frontier.frontier_ref if committed_frontier is not None else None)
                or loaded.evaluation_frontier_before_ref
                != (frontier_cas.expected_frontier_ref if frontier_cas is not None else None)
                or loaded.receipt_manifest_profile_sha256 != receipt_manifest_profile_sha256
            ):
                raise RuntimeError("acquisition_action_head_readback_failed")
            if receipt_phase == "terminal":
                require_candidate_acquisition_time(job_id=job_id)
            return loaded

    def advance_acquisition_action_head_with_frontier(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        run_id: str,
        source_job_id: str,
        route_id: str,
        action_generation: int,
        expected_head_generation: int,
        receipt_ref: str,
        receipt_sha256: str,
        durable_event_id: str,
        coarse_phase: str,
        receipt_phase: str,
        recovery_state: str,
        job_id: str,
        predecessor_receipt_ref: str | None,
        frontier_cas: AcquisitionEvaluationFrontierCAS,
        receipt_manifest_profile_sha256: str | None = None,
    ) -> AcquisitionActionHeadFrontierCommit:
        """Append an action head and condition the shared evaluation frontier atomically."""

        _validate_acquisition_evaluation_frontier_cas(frontier_cas)
        if frontier_cas.replacement is None and frontier_cas.expected_revision == 0:
            raise ValueError("acquisition_evaluation_frontier_check_only_requires_action_head")
        head = self.advance_acquisition_action_head(
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
            source_job_id=source_job_id,
            route_id=route_id,
            action_generation=action_generation,
            expected_head_generation=expected_head_generation,
            receipt_ref=receipt_ref,
            receipt_sha256=receipt_sha256,
            durable_event_id=durable_event_id,
            coarse_phase=coarse_phase,
            receipt_phase=receipt_phase,
            recovery_state=recovery_state,
            job_id=job_id,
            predecessor_receipt_ref=predecessor_receipt_ref,
            frontier_cas=frontier_cas,
            receipt_manifest_profile_sha256=receipt_manifest_profile_sha256,
        )
        if frontier_cas.replacement is None:
            frontier_ref = frontier_cas.expected_frontier_ref
        else:
            frontier_ref = _acquisition_evaluation_frontier_ref(
                key=frontier_cas.key,
                revision=frontier_cas.expected_revision + 1,
                value=frontier_cas.replacement,
            )
        if frontier_ref is None:
            raise RuntimeError("acquisition_evaluation_frontier_result_ref_missing")
        frontier = self.get_acquisition_evaluation_frontier_by_ref(frontier_ref)
        if frontier is None or frontier.key != frontier_cas.key:
            raise RuntimeError("acquisition_evaluation_frontier_result_not_observed")
        return AcquisitionActionHeadFrontierCommit(head=head, frontier=frontier)

    def get_normative_evidence_head(self, job_id: str) -> dict[str, Any] | None:
        """Resolve the latest immutable normative admission event for one exact job."""
        row = self._fetchone(
            "SELECT payload_json FROM control_job_events "
            "WHERE job_id = ? AND event_type = 'normative_evidence_admitted' "
            "ORDER BY event_id DESC LIMIT 1",
            (job_id,),
        )
        if row is None:
            return None
        payload = json.loads(str(row["payload_json"] if isinstance(row, Mapping) else row[0]))
        if not isinstance(payload, dict) or not _is_sha256_ref(payload.get("head_ref")):
            raise ValueError("normative_head_event_invalid")
        return payload

    def append_normative_evidence_head(
        self,
        *,
        job_id: str,
        run_id: str,
        compiled_run_ref: str,
        expected_prior_head_ref: str | None,
        head_ref: str,
    ) -> bool:
        """Compare and append under the owning-job transaction; never rewrite job progress."""
        if not _is_sha256_ref(head_ref) or not _is_sha256_ref(compiled_run_ref):
            raise ValueError("normative_head_ref_invalid")
        if expected_prior_head_ref is not None and not _is_sha256_ref(expected_prior_head_ref):
            raise ValueError("normative_head_predecessor_invalid")

        def append(cur: Any, *, postgres: bool) -> bool:
            def execute(sql: str, params: tuple[object, ...]) -> Any:
                return cur.execute(self._translate_sql(sql) if postgres else sql, params)

            execute(
                "SELECT run_id, job_kind, state FROM control_jobs WHERE job_id = ?"
                + (" FOR UPDATE" if postgres else ""),
                (job_id,),
            )
            job = cur.fetchone()
            if job is None or tuple(job) != (
                run_id,
                "natural_language_run",
                "completed",
            ):
                raise ValueError("normative_evidence_job_mismatch")
            execute(
                "SELECT progress_json FROM control_job_progress WHERE job_id = ?",
                (job_id,),
            )
            progress = cur.fetchone()
            if (
                progress is None
                or json.loads(str(progress[0])).get("compiled_recursive_generation_cycle_ref")
                != compiled_run_ref
            ):
                raise ValueError("normative_evidence_job_source_mismatch")
            execute(
                "SELECT payload_json FROM control_job_events "
                "WHERE job_id = ? AND event_type = 'normative_evidence_admitted' "
                "ORDER BY event_id DESC LIMIT 1",
                (job_id,),
            )
            current = cur.fetchone()
            prior = None if current is None else json.loads(str(current[0]))["head_ref"]
            if prior != expected_prior_head_ref:
                return False
            payload = {
                "head_ref": head_ref,
                "previous_head_ref": expected_prior_head_ref,
                "job_id": job_id,
                "run_id": run_id,
                "compiled_run_ref": compiled_run_ref,
            }
            execute(
                "INSERT INTO control_job_events (job_id, event_type, payload_json, created_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    job_id,
                    "normative_evidence_admitted",
                    json.dumps(payload, sort_keys=True),
                    _iso(_utc_now()),
                ),
            )
            return True

        if self.backend == "sqlite":
            with self._lock, self._sqlite_mutation_connection() as conn:
                try:
                    admitted = append(conn.cursor(), postgres=False)
                    return admitted
                except Exception:
                    raise
        with self._postgres_mutation_cursor() as cur:
            return append(cur, postgres=True)

    def append_event(self, *, job_id: str, event_type: str, payload: dict[str, Any]) -> None:
        """Append one immutable job lifecycle/progress event row."""
        self._execute(
            """
            INSERT INTO control_job_events (job_id, event_type, payload_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                job_id,
                event_type,
                json.dumps(payload, sort_keys=True),
                datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            ),
        )

    def get_job_created_event_payload(self, job_id: str) -> dict[str, Any]:
        """Read exactly one typed job-created event payload from the durable event owner."""
        rows = self._fetchall(
            """
            SELECT payload_json
            FROM control_job_events
            WHERE job_id = ? AND event_type = ?
            ORDER BY event_id ASC
            """,
            (job_id, "job_created"),
        )
        if len(rows) != 1:
            raise RuntimeError("control_job_created_event_count_not_one")
        row = rows[0]
        raw = row[0] if not isinstance(row, Mapping) else row.get("payload_json")
        try:
            payload = json.loads(str(raw))
        except (TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("control_job_created_event_payload_malformed") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("control_job_created_event_payload_not_object")
        return dict(payload)

    def _get_job_created_source_event_record(
        self,
        job_id: str,
    ) -> _ControlJobLifecycleSourceEventRecord:
        """Read the unique job-created event with its immutable row identity and digest."""
        rows = self._fetchall(
            """
            SELECT event_id, job_id, event_type, payload_json, created_at
            FROM control_job_events
            WHERE job_id = ? AND event_type = ?
            ORDER BY event_id ASC
            """,
            (job_id, "job_created"),
        )
        if len(rows) != 1:
            raise ControlJobLeaseLostError("control job created event count is not one")
        return self._control_job_lifecycle_event_record_from_row(
            rows[0],
            expected_job_id=job_id,
            expected_event_type="job_created",
        )

    def _latest_control_job_lifecycle_event_record(
        self,
        *,
        job_id: str,
        event_type: Literal["job_running", "job_completed", "job_failed"],
    ) -> _ControlJobLifecycleSourceEventRecord:
        """Read the newest exact lifecycle event row for one job and event type."""
        row = self._fetchone(
            """
            SELECT event_id, job_id, event_type, payload_json, created_at
            FROM control_job_events
            WHERE job_id = ? AND event_type = ?
            ORDER BY event_id DESC LIMIT 1
            """,
            (job_id, event_type),
        )
        if row is None:
            raise ControlJobLeaseLostError(
                f"control job {event_type.removeprefix('job_')} event is unavailable"
            )
        try:
            return self._control_job_lifecycle_event_record_from_row(
                row,
                expected_job_id=job_id,
                expected_event_type=event_type,
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ControlJobLeaseLostError(
                f"control job {event_type.removeprefix('job_')} event is malformed"
            ) from exc

    def get_job_terminal_source_event_record(
        self,
        job_id: str,
    ) -> _ControlJobLifecycleSourceEventRecord:
        """Read the latest persisted completion/failure event for one job."""
        row = self._fetchone(
            """
            SELECT event_id, job_id, event_type, payload_json, created_at
            FROM control_job_events
            WHERE job_id = ? AND event_type IN (?, ?)
            ORDER BY event_id DESC LIMIT 1
            """,
            (job_id, "job_completed", "job_failed"),
        )
        if row is None:
            raise ControlJobLeaseLostError("control job terminal event is unavailable")
        event_type = row.get("event_type") if isinstance(row, Mapping) else row[2]
        if event_type not in {"job_completed", "job_failed"}:
            raise ControlJobLeaseLostError("control job terminal event type is invalid")
        try:
            return self._control_job_lifecycle_event_record_from_row(
                row,
                expected_job_id=job_id,
                expected_event_type=event_type,
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ControlJobLeaseLostError("control job terminal event is malformed") from exc

    def _get_job_terminal_source_event_for_core_run(
        self,
        *,
        job_id: str,
        control_run_id: str,
        core_run_id: str,
        expected_state: Literal["completed", "failed"],
    ) -> _ControlJobLifecycleSourceEventRecord:
        """Select an immutable terminal attempt without consulting the current head."""
        from polisyos.runtime.http.services.adapters.core_run import derive_control_job_core_run_id

        rows = self._fetchall(
            """
            SELECT event_id, job_id, event_type, payload_json, created_at
            FROM control_job_events
            WHERE job_id = ? AND event_type IN (?, ?)
            ORDER BY event_id ASC
            """,
            (job_id, "job_completed", "job_failed"),
        )
        matches: list[_ControlJobLifecycleSourceEventRecord] = []
        for row in rows:
            event_type = row.get("event_type") if isinstance(row, Mapping) else row[2]
            if event_type not in {"job_completed", "job_failed"}:
                raise ControlJobLeaseLostError("control job terminal history type is invalid")
            try:
                event = self._control_job_lifecycle_event_record_from_row(
                    row, expected_job_id=job_id, expected_event_type=event_type
                )
                attempt = event.payload.get("attempt")
                if type(attempt) is not int or attempt < 1:
                    raise ValueError("terminal attempt is not established")
                if event.payload.get("state") != event_type.removeprefix("job_"):
                    raise ValueError("terminal state disagrees with event type")
                derived = derive_control_job_core_run_id(
                    job_id=job_id, control_run_id=control_run_id, attempt=attempt
                )
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ControlJobLeaseLostError("control job terminal history is malformed") from exc
            if derived == core_run_id:
                matches.append(event)
        if len(matches) != 1 or matches[0].event_type != "job_" + expected_state:
            raise ControlJobLeaseLostError(
                "control job exact Core terminal history not established"
            )
        return matches[0]

    def get_cancelled_job_verified_record(self, job_id: str) -> ControlJobRecord:
        """Reconcile a cancelled row, its creation scope, event, and outbox."""
        with self._job_transaction():
            self._lock_job_state(job_id)
            record = self.get_job(job_id)
            if (
                record is None
                or record.state != "cancelled"
                or record.lease_owner is not None
                or record.lease_expires_at is not None
                or record.finished_at is None
            ):
                raise ControlJobLeaseLostError("cancelled job row not established")
            scope, _ = self._reconcile_control_job_creation_envelope(record)
            cancellation = record.progress.get("cancellation")
            if (
                not isinstance(cancellation, dict)
                or scope.status != "established"
                or cancellation.get("tenant_id") != scope.tenant_id
                or cancellation.get("cell_id") != scope.cell_id
                or cancellation.get("cancelled_attempt") != record.attempt
                or cancellation.get("disposition") != "publication_fenced"
                or cancellation.get("physical_stop_status") != "not_established"
                or not isinstance(cancellation.get("authorized_actor"), str)
                or not cancellation["authorized_actor"]
                or not isinstance(cancellation.get("operation_id"), str)
                or not cancellation["operation_id"]
                or not isinstance(cancellation.get("body_sha256"), str)
                or not cancellation["body_sha256"].startswith("sha256:")
                or len(cancellation["body_sha256"]) != 71
            ):
                raise ControlJobLeaseLostError("cancelled job disposition not established")
            cancelled_owner = cancellation.get("cancelled_lease_owner")
            if cancelled_owner is None:
                if (
                    cancellation.get("expected_lease_owner") is not None
                    or cancellation.get("expected_attempt") is not None
                ):
                    raise ControlJobLeaseLostError("pending cancellation has a lease precondition")
            elif (
                not isinstance(cancelled_owner, str)
                or not cancelled_owner
                or cancellation.get("expected_lease_owner") != cancelled_owner
                or cancellation.get("expected_attempt") != record.attempt
            ):
                raise ControlJobLeaseLostError("cancelled job attempt identity disagrees")
            event_rows = self._fetchall(
                """
                SELECT event_id, job_id, event_type, payload_json, created_at
                FROM control_job_events WHERE job_id = ? AND event_type = ?
                ORDER BY event_id ASC
                """,
                (job_id, "job_cancelled"),
            )
            if len(event_rows) != 1:
                raise ControlJobLeaseLostError("cancelled job source event not unique")
            try:
                event = self._control_job_lifecycle_event_record_from_row(
                    event_rows[0],
                    expected_job_id=job_id,
                    expected_event_type="job_cancelled",
                )
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ControlJobLeaseLostError("cancelled job source event malformed") from exc
            payload = {**cancellation, "state": "cancelled"}
            if event.payload != payload:
                raise ControlJobLeaseLostError("cancelled job source event disagrees")
            outbox_rows = self._fetchall(
                """
                SELECT event_id, topic, event_key, state, job_id, run_id,
                       payload_json, created_at, published_at, attempt, error_message
                FROM control_outbox_events WHERE topic = ? AND event_key = ? AND job_id = ?
                """,
                ("control.job.cancelled", f"{job_id}:job_cancelled", job_id),
            )
            if len(outbox_rows) != 1:
                raise ControlJobLeaseLostError("cancelled job outbox not unique")
            try:
                outbox = self._row_to_outbox_record(outbox_rows[0])
            except (TypeError, ValueError, KeyError) as exc:
                raise ControlJobLeaseLostError("cancelled job outbox malformed") from exc
            expected_payload = {**_control_job_outbox_identity_envelope(record), **payload}
            if outbox.run_id != record.run_id or outbox.payload != expected_payload:
                raise ControlJobLeaseLostError("cancelled job outbox disagrees")
            return record

    def get_job_lifecycle_event_record(
        self,
        *,
        job_id: str,
        event_id: int,
        expected_event_type: Literal["job_running", "job_completed", "job_failed"],
    ) -> _ControlJobLifecycleSourceEventRecord:
        """Read one exact immutable lifecycle row for historical reconciliation."""
        if type(event_id) is not int or event_id < 1:
            raise ValueError("control_job_lifecycle_event_id_invalid")
        row = self._fetchone(
            """
            SELECT event_id, job_id, event_type, payload_json, created_at
            FROM control_job_events
            WHERE job_id = ? AND event_id = ?
            """,
            (job_id, event_id),
        )
        if row is None:
            raise ControlJobLeaseLostError("control job lifecycle event is unavailable")
        try:
            return self._control_job_lifecycle_event_record_from_row(
                row,
                expected_job_id=job_id,
                expected_event_type=expected_event_type,
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ControlJobLeaseLostError("control job lifecycle event is malformed") from exc

    def list_pending_search_hte_completion_events(
        self,
        *,
        limit: int = 50,
        after_created_at: str | None = None,
        after_event_id: str | None = None,
    ) -> list[ControlOutboxRecord]:
        """Read one stable timestamp/identity cursor page of Search deliveries."""
        page_size = max(1, min(int(limit), 100))
        if (after_created_at is None) != (after_event_id is None):
            raise ValueError("control_search_hte_outbox_cursor_incomplete")
        if after_created_at is None:
            cursor_sql = ""
            cursor_params: tuple[Any, ...] = ()
        else:
            cursor_sql = " AND (created_at > ? OR (created_at = ? AND event_id > ?))"
            cursor_params = (after_created_at, after_created_at, after_event_id)
        rows = self._fetchall(
            f"""
            SELECT
                event_id,
                topic,
                event_key,
                state,
                job_id,
                run_id,
                payload_json,
                created_at,
                published_at,
                attempt,
                error_message
            FROM control_outbox_events
            WHERE topic = ? AND state = ?{cursor_sql}
            ORDER BY created_at ASC, event_id ASC
            LIMIT ?
            """,
            ("control.search.hte_completed", "pending", *cursor_params, page_size),
        )
        return [self._row_to_outbox_record(row) for row in rows]

    def get_outbox_topic_delivery_watermark(self, *, topic: str) -> int:
        """Return the frozen monotonic outbox sequence for one exact topic."""
        if type(topic) is not str or not topic.strip():
            raise ValueError("control_outbox_topic_invalid")
        row = self._fetchone(
            "SELECT COALESCE(MAX(delivery.sequence_id), 0) AS watermark "
            "FROM control_search_hte_delivery_order AS delivery "
            "JOIN control_outbox_events AS event ON event.event_id = delivery.event_id "
            "WHERE event.topic = ?",
            (topic,),
        )
        value = row["watermark"] if isinstance(row, Mapping) else row[0]
        if type(value) is not int or value < 0:
            raise RuntimeError("control_outbox_topic_watermark_invalid")
        return value

    def list_pending_outbox_topic_delivery_page(
        self,
        *,
        topic: str,
        limit: int = 25,
        after_sequence_id: int = 0,
        through_sequence_id: int,
    ) -> list[tuple[int, ControlOutboxRecord]]:
        """Read a pending topic page bounded by one durable sequence watermark."""
        if (
            type(topic) is not str
            or not topic.strip()
            or type(limit) is not int
            or type(after_sequence_id) is not int
            or type(through_sequence_id) is not int
            or limit < 1
            or after_sequence_id < 0
            or through_sequence_id < after_sequence_id
        ):
            raise ValueError("control_outbox_topic_page_bounds_invalid")
        rows = self._fetchall(
            """
            SELECT
                event.event_id,
                event.topic,
                event.event_key,
                event.state,
                event.job_id,
                event.run_id,
                event.payload_json,
                event.created_at,
                event.published_at,
                event.attempt,
                event.error_message,
                delivery.sequence_id
            FROM control_search_hte_delivery_order AS delivery
            JOIN control_outbox_events AS event ON event.event_id = delivery.event_id
            WHERE event.topic = ?
              AND event.state = ?
              AND delivery.sequence_id > ?
              AND delivery.sequence_id <= ?
            ORDER BY delivery.sequence_id ASC
            LIMIT ?
            """,
            (topic, "pending", after_sequence_id, through_sequence_id, min(limit, 100)),
        )
        return [(int(row["sequence_id"]), self._row_to_outbox_record(row)) for row in rows]

    def get_outbox_topic_event(
        self,
        *,
        topic: str,
        event_key: str,
        job_id: str,
    ) -> ControlOutboxRecord | None:
        """Read one outbox row by its exact topic, event key, and owning job."""
        rows = self._fetchall(
            """
            SELECT
                event_id, topic, event_key, state, job_id, run_id, payload_json,
                created_at, published_at, attempt, error_message
            FROM control_outbox_events
            WHERE topic = ? AND event_key = ? AND job_id = ?
            ORDER BY created_at ASC, event_id ASC
            """,
            (topic, event_key, job_id),
        )
        if len(rows) > 1:
            raise RuntimeError("control_outbox_topic_event_count_invalid")
        return self._row_to_outbox_record(rows[0]) if rows else None

    def get_search_hte_completion_delivery_watermark(self) -> int:
        """Return the highest durable delivery sequence at a retry-cycle boundary."""
        row = self._fetchone(
            "SELECT COALESCE(MAX(delivery.sequence_id), 0) AS watermark "
            "FROM control_search_hte_delivery_order AS delivery "
            "JOIN control_outbox_events AS event ON event.event_id = delivery.event_id "
            "WHERE event.topic = ?",
            ("control.search.hte_completed",),
        )
        value = row["watermark"] if isinstance(row, Mapping) else row[0]
        if type(value) is not int or value < 0:
            raise RuntimeError("control_search_hte_delivery_watermark_invalid")
        return value

    def list_pending_search_hte_completion_delivery_page(
        self,
        *,
        limit: int = 50,
        after_sequence_id: int = 0,
        through_sequence_id: int,
    ) -> list[tuple[int, ControlOutboxRecord]]:
        """Read a Search-only pending page bounded by one frozen sequence watermark."""
        if (
            type(limit) is not int
            or type(after_sequence_id) is not int
            or type(through_sequence_id) is not int
            or limit < 1
            or after_sequence_id < 0
            or through_sequence_id < after_sequence_id
        ):
            raise ValueError("control_search_hte_delivery_page_bounds_invalid")
        page_size = min(limit, 100)
        rows = self._fetchall(
            """
            SELECT
                event.event_id,
                event.topic,
                event.event_key,
                event.state,
                event.job_id,
                event.run_id,
                event.payload_json,
                event.created_at,
                event.published_at,
                event.attempt,
                event.error_message,
                delivery.sequence_id
            FROM control_search_hte_delivery_order AS delivery
            JOIN control_outbox_events AS event
              ON event.event_id = delivery.event_id
            WHERE event.topic = ?
              AND event.state = ?
              AND delivery.sequence_id > ?
              AND delivery.sequence_id <= ?
            ORDER BY delivery.sequence_id ASC
            LIMIT ?
            """,
            (
                "control.search.hte_completed",
                "pending",
                after_sequence_id,
                through_sequence_id,
                page_size,
            ),
        )
        return [(int(row["sequence_id"]), self._row_to_outbox_record(row)) for row in rows]

    def get_search_hte_completion_outbox_event(
        self,
        *,
        job_id: str,
        completed_event_id: int,
    ) -> ControlOutboxRecord | None:
        """Read the one Search delivery row for an exact completed source event."""
        if type(completed_event_id) is not int or completed_event_id < 1:
            raise ValueError("control_search_hte_completed_event_id_invalid")
        rows = self._fetchall(
            """
            SELECT
                event_id,
                topic,
                event_key,
                state,
                job_id,
                run_id,
                payload_json,
                created_at,
                published_at,
                attempt,
                error_message
            FROM control_outbox_events
            WHERE topic = ? AND event_key = ? AND job_id = ?
            ORDER BY created_at ASC
            """,
            (
                "control.search.hte_completed",
                f"{job_id}:job_completed:{completed_event_id}",
                job_id,
            ),
        )
        if len(rows) > 1:
            raise RuntimeError("control_search_hte_completion_outbox_count_invalid")
        return self._row_to_outbox_record(rows[0]) if rows else None

    def get_job_completed_outbox_event(self, job_id: str) -> ControlOutboxRecord | None:
        """Read exactly one completion outbox row keyed to one ControlJob."""
        rows = self._fetchall(
            """
            SELECT
                event_id,
                topic,
                event_key,
                state,
                job_id,
                run_id,
                payload_json,
                created_at,
                published_at,
                attempt,
                error_message
            FROM control_outbox_events
            WHERE topic = ? AND event_key = ? AND job_id = ?
            ORDER BY created_at ASC
            """,
            ("control.job.completed", f"{job_id}:job_completed", job_id),
        )
        if len(rows) != 1:
            raise RuntimeError("control_job_completed_outbox_count_not_one")
        return self._row_to_outbox_record(rows[0])

    def _enqueue_n4_advisory_memory_retention_delivery(
        self,
        *,
        profile: AdvisoryMemoryRetentionProfile,
        completed_event: _ControlJobLifecycleSourceEventRecord,
        record: ControlJobRecord,
        fence: tuple[str, int] | None,
    ) -> ControlOutboxRecord | None:
        """Durably select one exact server-profiled effect in the completion transaction.

        The optional retention effect never changes the computation's terminal
        result. Missing or mismatched profile/source selection simply withholds
        this outbox row; failures to persist an admitted row still roll back the
        SQL transaction so it cannot be completed without its retry locator.
        """
        from polisyos.core.security import TenantContext
        from polisyos.runtime.http.services.control.generation_cycle import (
            N4AdvisoryMemoryRetentionDeliveryV1,
            N4AdvisoryMemoryRetentionProfileSelectionV1,
        )
        from polisyos.runtime.http.services.control_registry_providers import (
            AdvisoryMemoryRetentionProfile,
        )

        if type(profile) is not AdvisoryMemoryRetentionProfile:
            return None
        if (
            fence is None
            or record.kind != "natural_language_run"
            or record.state != "completed"
            or not record.run_id
            or record.attempt != fence[1]
            or completed_event.event_type != "job_completed"
            or completed_event.job_id != record.job_id
            or completed_event.payload.get("state") != "completed"
            or completed_event.payload.get("attempt") != fence[1]
            or completed_event.payload.get("lease_owner") != fence[0]
        ):
            return None

        try:
            scope, _ = self._reconcile_control_job_creation_envelope(record)
            created = self._get_job_created_source_event_record(record.job_id).payload
            retention_selection = N4AdvisoryMemoryRetentionProfileSelectionV1.model_validate(
                created["n4_advisory_memory_retention_selection"],
                strict=True,
            )
            selected_request_ref = ArtifactRef.model_validate(
                created["nl_request_payload_artifact_ref"], strict=True
            )
            compiled_ref = ArtifactRef.model_validate(
                record.progress["compiled_recursive_generation_cycle_artifact_ref"],
                strict=True,
            )
            configured_registry = profile.lesson_registry
            registry_root = profile.lesson_registry_root.resolve(strict=True)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            del exc
            return None

        if (
            scope.status != "established"
            or not scope.actor_authenticated
            or not scope.actor_subject
            or not scope.tenant_id
            or not scope.cell_id
            or record.payload_ref != str(selected_request_ref.artifact_id)
            or created.get("payload_ref") != record.payload_ref
            or profile.scope != TenantContext(tenant_id=scope.tenant_id, cell_id=scope.cell_id)
            or retention_selection.purpose != profile.purpose
            or retention_selection.tenant_id != scope.tenant_id
            or retention_selection.cell_id != scope.cell_id
            or retention_selection.retention_rule_id != profile.retention_rule_id
            or retention_selection.retention_rule_version != profile.retention_rule_version
            or retention_selection.lesson_registry_root_sha256
            != ("sha256:" + hashlib.sha256(str(registry_root).encode("utf-8")).hexdigest())
            or configured_registry.root != registry_root
            or compiled_ref.kind != "runtime.compiled_recursive_generation_cycle"
            or compiled_ref.media_type != "application/json"
            or compiled_ref.manifest_profile_sha256 is None
            or scope.cell_id is None
        ):
            return None

        try:
            delivery = N4AdvisoryMemoryRetentionDeliveryV1(
                job_id=record.job_id,
                run_id=record.run_id,
                attempt=record.attempt,
                worker_id=fence[0],
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                actor_subject_sha256=(
                    "sha256:" + hashlib.sha256(scope.actor_subject.encode("utf-8")).hexdigest()
                ),
                completed_event_id=completed_event.event_id,
                completed_event_payload_sha256=completed_event.payload_sha256,
                selected_request_ref=selected_request_ref,
                compiled_artifact_ref=compiled_ref,
                retention_rule_id=profile.retention_rule_id,
                retention_rule_version=profile.retention_rule_version,
                lesson_registry_root_sha256=(
                    "sha256:" + hashlib.sha256(str(registry_root).encode("utf-8")).hexdigest()
                ),
            )
        except (TypeError, ValueError):
            return None
        return self.enqueue_outbox_event(
            topic=_N4_ADVISORY_MEMORY_RETENTION_OUTBOX_TOPIC,
            event_key=f"{record.job_id}:job_completed:{completed_event.event_id}",
            job_id=record.job_id,
            run_id=record.run_id,
            payload=delivery.model_dump(mode="json"),
            require_new=True,
        )

    @staticmethod
    def _control_job_lifecycle_event_record_from_row(
        row: Any,
        *,
        expected_job_id: str,
        expected_event_type: str,
    ) -> _ControlJobLifecycleSourceEventRecord:
        """Parse a lifecycle row without normalizing its raw payload bytes."""
        if isinstance(row, Mapping):
            event_id = row.get("event_id")
            job_id = row.get("job_id")
            event_type = row.get("event_type")
            raw_payload = row.get("payload_json")
            raw_created_at = row.get("created_at")
        else:
            event_id, job_id, event_type, raw_payload, raw_created_at = row[:5]
        if (
            type(event_id) is not int
            or event_id < 1
            or job_id != expected_job_id
            or event_type != expected_event_type
            or not isinstance(raw_payload, str)
        ):
            raise ValueError("control_job_lifecycle_event_identity_invalid")
        payload = json.loads(raw_payload)
        if not isinstance(payload, dict):
            raise ValueError("control_job_lifecycle_event_payload_not_object")
        created_at = _parse_dt(raw_created_at)
        if created_at is None or created_at.tzinfo is None:
            raise ValueError("control_job_lifecycle_event_created_at_invalid")
        return _ControlJobLifecycleSourceEventRecord(
            event_id=event_id,
            job_id=job_id,
            event_type=event_type,
            payload=dict(payload),
            created_at=created_at.astimezone(timezone.utc),
            payload_sha256="sha256:" + hashlib.sha256(raw_payload.encode("utf-8")).hexdigest(),
        )

    def get_job_created_outbox_event(self, job_id: str) -> ControlOutboxRecord | None:
        """Read exactly one matching job-created event from the durable outbox owner."""
        rows = self._fetchall(
            """
            SELECT
                event_id,
                topic,
                event_key,
                state,
                job_id,
                run_id,
                payload_json,
                created_at,
                published_at,
                attempt,
                error_message
            FROM control_outbox_events
            WHERE topic = ? AND event_key = ? AND job_id = ?
            ORDER BY created_at ASC
            """,
            ("control.job.created", f"{job_id}:job_created", job_id),
        )
        if len(rows) != 1:
            raise RuntimeError("control_job_created_outbox_count_not_one")
        return self._row_to_outbox_record(rows[0])

    def list_job_state_transitions(self, job_id: str) -> list[str]:
        """Return observed lifecycle states from the append-only job event log."""

        rows = self._fetchall(
            """
            SELECT payload_json
            FROM control_job_events
            WHERE job_id = ?
            ORDER BY event_id ASC
            """,
            (job_id,),
        )
        transitions: list[str] = []
        for row in rows:
            raw = row[0] if not isinstance(row, Mapping) else row.get("payload_json")
            try:
                payload = json.loads(str(raw or "{}"))
            except json.JSONDecodeError:
                continue
            state = str(payload.get("state") or "").strip()
            if state and (not transitions or transitions[-1] != state):
                transitions.append(state)
        return transitions

    def _lock_job_state(self, job_id: str) -> str:
        """Lock the shared job row before any transaction mutates its progress."""
        sqlite = getattr(self._human_decision_transaction, "sqlite_connection", None)
        postgres = getattr(self._human_decision_transaction, "postgres_cursor", None)
        if sqlite is None and postgres is None:
            raise RuntimeError("control_job_row_lock_requires_transaction")
        suffix = " FOR UPDATE" if self.backend == "postgres" else ""
        row = self._fetchone(f"SELECT state FROM control_jobs WHERE job_id = ?{suffix}", (job_id,))
        if row is None:
            raise KeyError(job_id)
        return str(row[0] if not isinstance(row, Mapping) else row.get("state"))

    def upsert_progress(self, *, job_id: str, progress: dict[str, Any]) -> None:
        """Replace progress only while the authoritative job permits publication."""
        with self._job_transaction():
            state = self._lock_job_state(job_id)
            if state == "cancelled":
                raise ControlJobLeaseLostError("cancelled control job rejects progress publication")
            self._upsert_progress_unchecked(job_id=job_id, progress=progress)

    def _upsert_progress_unchecked(self, *, job_id: str, progress: dict[str, Any]) -> None:
        """Write progress inside an owner transaction that already admitted the mutation."""
        now = _iso(_utc_now())
        normalized_progress = _progress_with_quality_scorecard_summary(progress)
        progress_json = json.dumps(normalized_progress, sort_keys=True)
        if self.backend == "sqlite":
            self._execute(
                """
                INSERT INTO control_job_progress (job_id, progress_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    progress_json = excluded.progress_json,
                    updated_at = excluded.updated_at
                """,
                (job_id, progress_json, now),
            )
            return
        self._execute(
            """
            INSERT INTO control_job_progress (job_id, progress_json, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (job_id) DO UPDATE SET
                progress_json = EXCLUDED.progress_json,
                updated_at = EXCLUDED.updated_at
            """,
            (job_id, progress_json, now),
        )

    def current_execution_completed_job_record(self) -> ControlJobRecord:
        """Resolve this handler's exact completed attempt without granting a new lease."""
        return self._current_execution_completed_job_proof().record

    def _current_execution_completed_job_proof(
        self,
    ) -> _ControlJobExecutionLifecycleProof:
        """Resolve the exact completed attempt and durable event under transaction."""
        with self._job_transaction(purpose="completed_proof"):
            return self._require_current_job_completion_proof()

    def current_execution_failed_job_record(self) -> ControlJobRecord:
        """Resolve this handler's exact failed attempt without granting a new lease."""
        return self._current_execution_failed_job_proof().record

    def _current_execution_failed_job_proof(self) -> _ControlJobExecutionLifecycleProof:
        """Resolve the exact failed attempt and durable event under transaction."""
        with self._job_transaction(purpose="failed_proof"):
            return self._require_current_job_failure_proof()

    def _require_current_job_completion_record(self) -> ControlJobRecord:
        """Reconcile the bound attempt with its durable completion event under transaction."""
        return self._require_current_job_terminal_record(state="completed")

    def _require_current_job_failure_record(self) -> ControlJobRecord:
        """Reconcile the bound attempt with its durable failure event under transaction."""
        return self._require_current_job_terminal_record(state="failed")

    def _require_current_job_completion_proof(
        self,
    ) -> _ControlJobExecutionLifecycleProof:
        """Return the exact completion source event and its bound worker attempt."""
        return self._require_current_job_terminal_proof(state="completed")

    def _require_current_job_failure_proof(self) -> _ControlJobExecutionLifecycleProof:
        """Return the exact failure source event and its bound worker attempt."""
        return self._require_current_job_terminal_proof(state="failed")

    def _require_current_job_terminal_record(
        self,
        *,
        state: Literal["completed", "failed"],
    ) -> ControlJobRecord:
        """Reconcile one bound terminal attempt with its exact durable event."""
        return self._require_current_job_terminal_proof(state=state).record

    def _require_current_job_terminal_proof(
        self,
        *,
        state: Literal["completed", "failed"],
    ) -> _ControlJobExecutionLifecycleProof:
        """Return the event-bound worker proof for one exact terminal attempt."""
        bound = self._job_execution_fence.get()
        terminal_name = "completion" if state == "completed" else "failure"
        event_type = "job_completed" if state == "completed" else "job_failed"
        if bound is None:
            raise ControlJobLeaseLostError(f"control job {terminal_name} identity is not bound")
        job_id, worker_id, attempt = bound
        lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
        row = self._fetchone(
            f"SELECT job_id FROM control_jobs WHERE job_id = ?{lock_suffix}", (job_id,)
        )
        record = self.get_job(job_id) if row is not None else None
        if (
            record is None
            or record.state != state
            or record.attempt != attempt
            or record.lease_owner is not None
            or record.lease_expires_at is not None
        ):
            raise ControlJobLeaseLostError(f"control job {state} attempt no longer matches handler")
        try:
            source_event = self._latest_control_job_lifecycle_event_record(
                job_id=job_id,
                event_type=event_type,
            )
        except ControlJobLeaseLostError as exc:
            raise ControlJobLeaseLostError(
                f"control job {terminal_name} event is unavailable"
            ) from exc
        payload = source_event.payload
        if (
            payload.get("state") != state
            or payload.get("lease_owner") != worker_id
            or type(payload.get("attempt")) is not int
            or payload["attempt"] != attempt
        ):
            raise ControlJobLeaseLostError(
                f"control job {terminal_name} event does not bind handler"
            )
        return _ControlJobExecutionLifecycleProof(
            record=record,
            proof_phase=state,
            worker_id=worker_id,
            attempt=attempt,
            source_event=source_event,
        )

    def publish_completed_job_proof(
        self,
        *,
        job_id: str,
        expected_progress: dict[str, Any],
        proof_payload: dict[str, Any],
        proof_ref: str,
    ) -> None:
        """Publish only proof-owned fields for the bound completed attempt.

        Completion clears the running lease. This transition instead checks the
        retained handler identity against the exact completion event, then
        compares the progress snapshot before publishing. A stale handler or a
        concurrent progress writer cannot overwrite a later state.
        """
        if not _is_sha256_ref(proof_ref):
            raise ValueError("control job final proof reference is invalid")
        with self._job_transaction(purpose="completed_proof"):
            record = self._require_current_job_completion_record()
            if record.job_id != job_id:
                raise ControlJobLeaseLostError("control job final proof progress changed")
            bound = self._job_execution_fence.get()
            if bound is None:
                raise ControlJobLeaseLostError("control job completion identity is not bound")
            if (
                proof_payload.get("job_id") != job_id
                or proof_payload.get("run_id") != record.run_id
                or proof_payload.get("worker_id") != bound[1]
            ):
                raise ValueError("control job final proof does not bind completed handler")
            row = self._fetchone(
                "SELECT progress_json FROM control_job_progress WHERE job_id = ?"
                + (" FOR UPDATE" if self.backend == "postgres" else ""),
                (job_id,),
            )
            raw_progress = (
                row[0]
                if row is not None and not isinstance(row, Mapping)
                else (row.get("progress_json") if row is not None else None)
            )
            try:
                progress = json.loads(str(raw_progress or "{}"))
            except (TypeError, json.JSONDecodeError) as exc:
                raise ControlJobLeaseLostError(
                    "control job final proof progress is unavailable"
                ) from exc
            proof_basis_fields = (
                "production_loop_run_proof",
                "production_loop_run_proof_ref",
                "search_exit_contract",
                "search_exit_contract_ref",
                "authority_path",
                "authority_result",
            )
            if not isinstance(progress, dict) or any(
                (key in progress) != (key in expected_progress)
                or not _json_values_equal_strict(progress.get(key), expected_progress.get(key))
                for key in proof_basis_fields
            ):
                raise ControlJobLeaseLostError("control job final proof progress changed")
            if proof_payload.get(
                "control_store_state_transitions"
            ) != self.list_job_state_transitions(job_id):
                raise ControlJobLeaseLostError("control job final proof transition history changed")
            progress["production_loop_run_proof"] = proof_payload
            progress["production_loop_run_proof_ref"] = proof_ref
            artifacts_index = progress.get("artifacts_index")
            if isinstance(artifacts_index, Mapping):
                progress["artifacts_index"] = {
                    **dict(artifacts_index),
                    "production_loop_run_proof_ref": proof_ref,
                }
            quality_scorecard = progress.get("quality_scorecard")
            if isinstance(quality_scorecard, Mapping):
                scorecard = dict(quality_scorecard)
                evidence_refs = scorecard.get("evidence_refs")
                evidence_refs = dict(evidence_refs) if isinstance(evidence_refs, Mapping) else {}
                evidence_refs["production_loop_run_proof_ref"] = proof_ref
                scorecard["evidence_refs"] = evidence_refs
                progress["quality_scorecard"] = scorecard
            progress_json = json.dumps(
                _progress_with_quality_scorecard_summary(progress), sort_keys=True
            )
            affected = self._execute(
                """
                UPDATE control_job_progress SET progress_json = ?, updated_at = ?
                WHERE job_id = ? AND progress_json = ?
                """,
                (progress_json, _iso(_utc_now()), job_id, raw_progress),
            )
            if affected != 1:
                raise ControlJobLeaseLostError("control job final proof progress changed")
            event_payload = {
                "attempt": record.attempt,
                "lease_owner": bound[1],
                "proof_ref": proof_ref,
            }
            self.append_event(
                job_id=job_id,
                event_type="job_proof_finalized",
                payload=event_payload,
            )
            self.enqueue_outbox_event(
                topic="control.job.proof_finalized",
                event_key=f"{job_id}:{record.attempt}:proof_finalized:{proof_ref}",
                job_id=job_id,
                run_id=record.run_id,
                payload={"job_id": job_id, "run_id": record.run_id, **event_payload},
            )

    def oldest_eligible_job_age_seconds(self) -> float:
        """Measure age since creation of the oldest job eligible for a worker lease."""
        now = _utc_now()
        row = self._fetchone(
            f"SELECT MIN(created_at) AS oldest_created_at FROM control_jobs "
            f"WHERE {_LEASE_ELIGIBLE_CONTROL_JOB}",
            (_iso(now),),
        )
        oldest = _parse_dt(row["oldest_created_at"])
        return max(0.0, (now - oldest).total_seconds()) if oldest is not None else 0.0

    def lease_next_job(
        self,
        *,
        worker_id: str,
        lease_seconds: int = 60,
        stop_requested: Callable[[], bool] | None = None,
        execution_profile: ExecutionProfile | None = None,
    ) -> ControlJobRecord | None:
        """Lease an eligible job for the requested effective profile or the shared pool.

        An unscoped worker can serve all profiles. A scoped worker may only claim
        the matching durable profile, even when reclaiming an expired attempt.
        """

        def require_open_dispatch() -> None:
            if stop_requested is not None and stop_requested():
                raise _ControlJobDispatchStoppedError

        try:
            with self._job_transaction(
                commit_admission=require_open_dispatch if stop_requested is not None else None,
            ):
                require_open_dispatch()
                if self.backend == "sqlite":
                    record = self._lease_next_sqlite(
                        worker_id=worker_id,
                        lease_seconds=lease_seconds,
                        execution_profile=execution_profile,
                    )
                else:
                    record = self._lease_next_postgres(
                        worker_id=worker_id,
                        lease_seconds=lease_seconds,
                        execution_profile=execution_profile,
                    )
                if record is not None:
                    progress = append_evidence_spine_handoff(
                        record.progress,
                        control_plane_handoff(
                            handoff_kind="control_plane_job_lease",
                            job_id=record.job_id,
                            producer_ref="runtime.control_plane_store",
                            consumer_ref=f"runtime.control_worker:{worker_id}",
                            input_refs=(f"control-job:{record.job_id}",),
                            output_refs=(f"control-job:{record.job_id}:lease:{record.attempt}",),
                            carrier_ref=_progress_carrier_ref(
                                progress=record.progress,
                                job_id=record.job_id,
                                payload_ref=record.payload_ref,
                            ),
                        ),
                    )
                    if "llm_profile_queue" in record.progress:
                        progress["llm_profile_queue"] = {
                            **record.progress["llm_profile_queue"],
                            "status": "leased",
                        }
                    self.upsert_progress(job_id=record.job_id, progress=progress)
                    record = self.get_job(record.job_id) or record
                    payload = {
                        "state": "running",
                        "lease_owner": worker_id,
                        "lease_expires_at": _iso(record.lease_expires_at),
                        "attempt": record.attempt,
                    }
                    self.append_event(
                        job_id=record.job_id, event_type="job_running", payload=payload
                    )
                    self._emit_job_outbox_event(
                        record=record,
                        event_type="job_running",
                        payload=payload,
                    )
                return record
        except _ControlJobDispatchStoppedError:
            return None

    def withdraw_unstarted_job_lease(self, *, job_id: str, worker_id: str, attempt: int) -> bool:
        """Expire a dispatcher's exact unstarted claim for ordinary queue reclamation."""
        with self._job_transaction():
            now = _utc_now()
            where, params = self._job_fence_where(
                job_id=job_id, fence=(worker_id, attempt), now=now
            )
            expired_at = _iso(now)
            updated = self._execute(
                f"UPDATE control_jobs SET lease_expires_at = ? WHERE {where}",
                (expired_at, *params),
            )
            if updated != 1:
                return False
            record = self.get_job(job_id)
            if record is None:
                raise ControlJobLeaseLostError(f"withdrawn dispatch is unavailable: {job_id}")
            payload = {
                "lease_owner": worker_id,
                "attempt": attempt,
                "lease_expires_at": expired_at,
                "reason_code": "worker_stopped_before_handler",
            }
            self.append_event(job_id=job_id, event_type="job_dispatch_withdrawn", payload=payload)
            self.enqueue_outbox_event(
                topic="control.job.dispatch_withdrawn",
                event_key=f"{job_id}:job_dispatch_withdrawn:attempt:{attempt}",
                job_id=job_id,
                run_id=record.run_id,
                payload={**_control_job_outbox_identity_envelope(record), **payload},
            )
        return True

    def mark_running(self, *, job_id: str, worker_id: str, lease_seconds: int = 60) -> None:
        """Force a specific job into `running` state and assign a lease owner."""
        with self._job_transaction():
            now = _utc_now()
            lease_expires_at = now + timedelta(seconds=max(lease_seconds, 1))
            affected = self._execute(
                """
                UPDATE control_jobs
                SET state = ?, started_at = COALESCE(started_at, ?),
                    lease_owner = ?, lease_expires_at = ?, attempt = attempt + 1
                WHERE job_id = ? AND (state = 'pending' OR
                    (state = 'running' AND lease_expires_at <= ?))
                """,
                (
                    "running",
                    _iso(now),
                    worker_id,
                    _iso(lease_expires_at),
                    job_id,
                    _iso(now),
                ),
            )
            if affected != 1:
                raise ControlJobLeaseLostError(f"control job cannot be marked running: {job_id}")
            record = self.get_job(job_id)
            if record is None or record.state != "running" or record.lease_owner != worker_id:
                raise ControlJobLeaseLostError(f"control job cannot be marked running: {job_id}")
            payload = {
                "state": "running",
                "lease_owner": worker_id,
                "lease_expires_at": _iso(record.lease_expires_at),
                "attempt": record.attempt,
            }
            self.append_event(job_id=job_id, event_type="job_running", payload=payload)
            self._emit_job_outbox_event(
                record=record,
                event_type="job_running",
                payload=payload,
            )

    def complete_job(
        self,
        *,
        job_id: str,
        run_id: str | None = None,
        pipeline_id: str | None = None,
        capability_manifest_ref: str | None = None,
        progress: dict[str, Any] | None = None,
        method_execution_selection: object | None = None,
        method_metric_projection_admission: object | None = None,
        selected_evaluation_frontier_cas: AcquisitionEvaluationFrontierCAS | None = None,
        generic_model_input_frontier_cas: GenericModelInputEvaluationFrontierCAS | None = None,
        generic_model_input_initial_frontiers: tuple[GenericModelInputInitialFrontierCAS, ...] = (),
        n4_advisory_memory_retention_profile: AdvisoryMemoryRetentionProfile | None = None,
        expected_lease_owner: str | None = None,
        expected_attempt: int | None = None,
    ) -> AcquisitionEvaluationFrontierRecord | None:
        """Complete one job and optionally select its owner-verified evaluation atomically."""
        fence = self._resolve_job_execution_fence(
            job_id=job_id,
            expected_lease_owner=expected_lease_owner,
            expected_attempt=expected_attempt,
        )
        if selected_evaluation_frontier_cas is not None:
            _validate_acquisition_evaluation_frontier_cas(
                selected_evaluation_frontier_cas,
                require_replacement=True,
            )
            if selected_evaluation_frontier_cas.key.source_job_id != job_id:
                raise ValueError("acquisition_evaluation_frontier_completion_source_mismatch")
        if generic_model_input_frontier_cas is not None:
            _validate_generic_model_input_frontier_cas(
                generic_model_input_frontier_cas,
                action_job_id=job_id,
            )
            if fence is None:
                raise ControlJobLeaseLostError(
                    "generic_model_input_frontier_requires_current_job_fence"
                )
            progress = dict(progress or {})
            use_projection = _generic_model_input_use_projection(generic_model_input_frontier_cas)
            existing_projection = progress.get("generic_model_input_current_use")
            if existing_projection is not None and existing_projection != use_projection:
                raise ValueError("generic_model_input_frontier_progress_binding_conflict")
            progress["generic_model_input_current_use"] = use_projection
        if type(generic_model_input_initial_frontiers) is not tuple:
            raise TypeError("generic_initial_frontier_collection_untyped")
        if generic_model_input_initial_frontiers:
            if (
                generic_model_input_frontier_cas is not None
                or selected_evaluation_frontier_cas is not None
            ):
                raise ValueError("generic_initial_frontier_completion_purpose_conflict")
            if fence is None:
                raise ControlJobLeaseLostError(
                    "generic_initial_frontier_requires_current_job_fence"
                )
            keys = []
            for initial in generic_model_input_initial_frontiers:
                _validate_generic_model_input_initial_frontier_cas(initial, job_id=job_id)
                keys.append(initial.key)
            if len(set(keys)) != len(keys):
                raise ValueError("generic_initial_frontier_duplicate_subject")
            progress = dict(progress or {})
            initial_projections = [
                _generic_model_input_initial_projection(item)
                for item in generic_model_input_initial_frontiers
            ]
            existing_initial = progress.get("generic_model_input_initial_observations")
            if existing_initial is not None and existing_initial != initial_projections:
                raise ValueError("generic_initial_frontier_progress_binding_conflict")
            progress["generic_model_input_initial_observations"] = initial_projections
        with self._job_transaction():
            return self._complete_job_in_transaction(
                job_id=job_id,
                run_id=run_id,
                pipeline_id=pipeline_id,
                capability_manifest_ref=capability_manifest_ref,
                progress=progress,
                method_execution_selection=method_execution_selection,
                method_metric_projection_admission=method_metric_projection_admission,
                selected_evaluation_frontier_cas=selected_evaluation_frontier_cas,
                generic_model_input_frontier_cas=generic_model_input_frontier_cas,
                generic_model_input_initial_frontiers=generic_model_input_initial_frontiers,
                n4_advisory_memory_retention_profile=n4_advisory_memory_retention_profile,
                fence=fence,
            )

    def _terminal_progress_with_current_source_projection(
        self,
        *,
        job_id: str,
        progress: dict[str, Any],
        fence: tuple[str, int] | None,
    ) -> dict[str, Any]:
        """Carry one current fenced row's typed candidate projections at termination.

        Terminal progress replaces the running snapshot. The owner is rederived
        from the creation admission and worker fence; adjacent typed candidate
        projections are copied only from that same current row. With no owner
        derivable, progress stays unowned and owner-bearing values fail closed.
        This preserves projections, not authority: downstream consumers still
        validate refs, attestations, and phase-barrier evidence.
        """
        from polisyos.runtime.quality.phase_barriers import (
            _execution_owner_binding_from_admission,
            _validated_execution_owner_binding,
        )
        from polisyos.runtime.quality.refs import RuntimeQualityAuthorityRefs
        from polisyos.runtime.quality.report_registry import quality_report_ref_intake_registry
        from polisyos.runtime.quality.run_state import RunIntentBinding

        quality_report_ref_keys, _ = quality_report_ref_intake_registry()

        admission = None
        if fence is not None:
            try:
                admission = self.current_execution_job_admission()
            except ControlJobExecutionAdmissionError:
                admission = None
            except ControlJobLeaseLostError:
                admission = None

        admitted_job = admission.job if admission is not None else None
        admission_matches_fence = (
            (
                admitted_job is not None
                and admitted_job.job_id == job_id
                and admitted_job.state == "running"
                and admitted_job.attempt == fence[1]
                and admission.attempt == fence[1]
                and admitted_job.lease_owner == fence[0]
            )
            if fence is not None
            else False
        )

        current_owner_binding: dict[str, object] | None = None
        if admission_matches_fence and admission is not None and admitted_job is not None:
            current_job = admitted_job
            current_progress = current_job.progress
            current_owner_binding = _execution_owner_binding_from_admission(
                admission,
                expected_job_id=job_id,
                expected_run_id=str(current_job.run_id or ""),
                expected_effective_profile=current_job.effective_execution_profile,
                expected_scope={
                    "tenant_id": admission.scope.tenant_id,
                    "cell_id": admission.scope.cell_id,
                },
            )
        else:
            # This read lets every unavailable-fence/admission path inspect the
            # target row for owner-bearing projections. It does not establish a
            # current worker identity and is never an owner derivation source.
            current_record = self.get_job(job_id)
            current_progress = current_record.progress if current_record is not None else {}

        owner_projection_keys = ("execution_owner_binding", "run_intent_binding")
        if current_owner_binding is None:
            if any(
                key in source
                for source in (current_progress, progress)
                for key in owner_projection_keys
            ):
                raise ControlJobLeaseLostError("control_job_terminal_owner_binding_not_current")
            return progress

        # The exact current owner is recomputable from the immutable creation
        # admission and live worker fence. A prior progress snapshot is not the
        # source of truth, but a present projection must agree with that source.
        if "execution_owner_binding" in current_progress:
            persisted_owner_binding = _validated_execution_owner_binding(
                current_progress["execution_owner_binding"],
                expected=current_owner_binding,
            )
            if persisted_owner_binding != current_owner_binding:
                raise ControlJobLeaseLostError("control_job_terminal_owner_binding_not_current")

        if "execution_owner_binding" in progress:
            supplied_owner_binding = _validated_execution_owner_binding(
                progress["execution_owner_binding"],
                expected=current_owner_binding,
            )
            if supplied_owner_binding != current_owner_binding:
                raise ControlJobLeaseLostError(
                    "control_job_terminal_progress_owner_binding_conflict"
                )

        current_intent_binding: RunIntentBinding | None = None
        if "run_intent_binding" in current_progress:
            try:
                parsed_intent = RunIntentBinding.model_validate(
                    current_progress["run_intent_binding"]
                )
            except (TypeError, ValueError) as exc:
                raise ControlJobLeaseLostError(
                    "control_job_terminal_progress_source_projection_conflict"
                ) from exc
            if (
                parsed_intent.run_id != current_owner_binding["run_id"]
                or parsed_intent.tenant_id != current_owner_binding["tenant_id"]
                or parsed_intent.requested_profile
                != current_owner_binding["requested_execution_profile"]
            ):
                raise ControlJobLeaseLostError(
                    "control_job_terminal_progress_source_projection_conflict"
                )
            current_intent_binding = parsed_intent

        if "run_intent_binding" in progress:
            try:
                supplied_intent = RunIntentBinding.model_validate(progress["run_intent_binding"])
            except (TypeError, ValueError) as exc:
                raise ControlJobLeaseLostError(
                    "control_job_terminal_progress_source_projection_conflict"
                ) from exc
            if current_intent_binding is None or supplied_intent != current_intent_binding:
                raise ControlJobLeaseLostError(
                    "control_job_terminal_progress_source_projection_conflict"
                )

        terminal_progress = dict(progress)
        terminal_progress["execution_owner_binding"] = current_owner_binding
        if current_intent_binding is not None:
            terminal_progress["run_intent_binding"] = current_intent_binding.model_dump(mode="json")

        current_projection_keys = (
            "temporal_scope_request_binding",
            "temporal_scope_context_world_read_bindings",
            "runtime_quality_refs",
            "runtime_quality_artifact_refs",
            "runtime_quality_projection",
            "diagnostic_event_log_ref",
            "diagnostic_events",
            "trust_boundary_attestations",
        )
        current_quality_refs = current_progress.get("runtime_quality_refs")
        current_quality_ref_keys: tuple[str, ...] = ()
        if "runtime_quality_refs" in current_progress:
            current_quality_ref_resolution = RuntimeQualityAuthorityRefs.from_runtime_payloads(
                job_payload={"runtime_quality_refs": current_quality_refs}
            )
            if current_quality_ref_resolution.rejections:
                raise ControlJobLeaseLostError(
                    "control_job_terminal_progress_source_projection_conflict"
                )
            if isinstance(current_quality_refs, Mapping):
                current_quality_ref_keys = tuple(sorted(current_quality_ref_resolution.refs))
                for key in current_quality_ref_keys:
                    if (
                        key in current_progress
                        and current_progress[key] != current_quality_refs[key]
                    ):
                        raise ControlJobLeaseLostError(
                            "control_job_terminal_progress_source_projection_conflict"
                        )
        for key in (
            *current_projection_keys,
            *quality_report_ref_keys,
            *current_quality_ref_keys,
        ):
            source_present = key in current_progress
            supplied_present = key in progress
            if supplied_present and (not source_present or progress[key] != current_progress[key]):
                raise ControlJobLeaseLostError(
                    "control_job_terminal_progress_source_projection_conflict"
                )
            if source_present:
                terminal_progress[key] = deepcopy(current_progress[key])

        phase_projection_only_keys = (
            "runtime_quality_diagnostic_events",
            "runtime_diagnostic_event_status",
            "diagnostic_event_scope_status",
            "runtime_diagnostic_event_limitation_code",
            "diagnostic_event_ids",
            "diagnostic_event_authority",
            "scientist_workflow",
        )
        for key in phase_projection_only_keys:
            terminal_progress.pop(key, None)

        return terminal_progress

    def _complete_job_in_transaction(
        self,
        *,
        job_id: str,
        run_id: str | None,
        pipeline_id: str | None,
        capability_manifest_ref: str | None,
        progress: dict[str, Any] | None,
        method_execution_selection: object | None,
        method_metric_projection_admission: object | None,
        selected_evaluation_frontier_cas: AcquisitionEvaluationFrontierCAS | None,
        generic_model_input_frontier_cas: GenericModelInputEvaluationFrontierCAS | None,
        generic_model_input_initial_frontiers: tuple[GenericModelInputInitialFrontierCAS, ...],
        n4_advisory_memory_retention_profile: AdvisoryMemoryRetentionProfile | None,
        fence: tuple[str, int] | None,
    ) -> AcquisitionEvaluationFrontierRecord | None:
        """Apply one completion and all of its evidence rows in one transaction."""
        if self._lock_job_state(job_id) not in {"pending", "running"}:
            raise ControlJobLeaseLostError("control job cannot complete from terminal state")
        now = _utc_now()
        selection_payload: dict[str, Any] | None = None
        if method_execution_selection is not None:
            from pydantic import TypeAdapter

            from polisyos.core.contracts.runtime import (
                DirectMethodExecutionSelection,
                GraphMethodExecutionSelection,
                MethodExecutionSelection,
            )

            if fence is None:
                raise ControlJobLeaseLostError(
                    "method_execution_selection_requires_current_job_fence"
                )
            selection = TypeAdapter(MethodExecutionSelection).validate_python(
                method_execution_selection
            )
            if not isinstance(
                selection,
                (DirectMethodExecutionSelection, GraphMethodExecutionSelection),
            ):
                raise ValueError("method_execution_selection_discriminator_invalid")
            if (
                selection.job_id != job_id
                or selection.run_id != str(run_id or "")
                or selection.attempt != fence[1]
            ):
                raise ValueError("method_execution_selection_fence_tuple_mismatch")
            current = self._fetchone(
                """
                SELECT job_kind, state, run_id, attempt, lease_owner, lease_expires_at
                FROM control_jobs WHERE job_id = ?
                """,
                (job_id,),
            )
            if current is None:
                raise ControlJobLeaseLostError("method_execution_selection_job_missing")
            if isinstance(current, Mapping):
                current_values = (
                    current.get("job_kind"),
                    current.get("state"),
                    current.get("run_id"),
                    current.get("attempt"),
                    current.get("lease_owner"),
                    current.get("lease_expires_at"),
                )
            else:
                current_values = (
                    current[0],
                    current[1],
                    current[2],
                    current[3],
                    current[4],
                    current[5],
                )
            current_expires_at = _parse_dt(current_values[5])
            if (
                current_values[0] != "workflow_run"
                or current_values[1] != "running"
                or current_values[2] != selection.run_id
                or int(current_values[3] or 0) != fence[1]
                or current_values[4] != fence[0]
                or current_expires_at is None
                or current_expires_at <= now
            ):
                raise ControlJobLeaseLostError("method_execution_selection_current_fence_mismatch")
            if isinstance(selection, GraphMethodExecutionSelection):
                if selection.metric_verification_status == "verified":
                    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
                        is_verified_method_metric_projection_admission,
                    )

                    if not is_verified_method_metric_projection_admission(
                        method_metric_projection_admission
                    ):
                        raise ValueError("method_metric_projection_admission_not_verified")
                    source_tuple = method_metric_projection_admission.source_tuple
                    source_candidate_ref = getattr(
                        method_metric_projection_admission,
                        "source_candidate_ref",
                        None,
                    )
                    projection = selection.method_metric_projection
                    if projection is None:
                        raise ValueError("method_metric_projection_selection_missing")
                    if (
                        source_tuple.job_id != selection.job_id
                        or source_tuple.run_id != selection.run_id
                        or source_tuple.attempt != selection.attempt
                        or source_tuple.method_result_ref != selection.method_result_ref
                        or source_tuple.simulation_result_ref != selection.simulation_result_ref
                        or source_tuple.method_execution_bundle_ref
                        != selection.method_execution_bundle_ref
                        or source_tuple.method_metric_binding_set_ref
                        != selection.method_metric_binding_set_ref
                        or source_candidate_ref != selection.source_candidate_ref
                        or method_metric_projection_admission.vector_ref != projection.vector_ref
                        or method_metric_projection_admission.verifier_revision
                        != projection.verifier_revision
                        or method_metric_projection_admission.verifier_implementation_sha256
                        != projection.verifier_implementation_sha256
                    ):
                        raise ValueError("method_metric_projection_source_tuple_mismatch")
                elif method_metric_projection_admission is not None:
                    raise ValueError("unselected_method_metric_projection_admission")
            elif method_metric_projection_admission is not None:
                raise ValueError("direct_method_has_graph_metric_projection_admission")
            selection_payload = selection.model_dump(mode="json")
            existing = self._fetchone(
                "SELECT method_execution_selection_json FROM control_jobs WHERE job_id = ?",
                (job_id,),
            )
            existing_raw = (
                existing[0]
                if existing is not None and not isinstance(existing, Mapping)
                else (existing.get("method_execution_selection_json") if existing else None)
            )
            if existing_raw is not None:
                try:
                    existing_payload = json.loads(str(existing_raw))
                except (TypeError, json.JSONDecodeError) as exc:
                    raise RuntimeError("method_execution_selection_existing_malformed") from exc
                if existing_payload != selection_payload:
                    raise ValueError("method_execution_selection_immutable_conflict")
        if progress is not None:
            progress = _progress_with_quality_scorecard_summary(progress)
            progress = self._terminal_progress_with_current_source_projection(
                job_id=job_id,
                progress=progress,
                fence=fence,
            )
            completion_failure_message = _completion_failure_message(progress)
            if completion_failure_message is not None:
                if selected_evaluation_frontier_cas is not None:
                    raise ValueError("acquisition_evaluation_frontier_completion_not_successful")
                if generic_model_input_frontier_cas is not None:
                    raise ValueError("generic_model_input_frontier_completion_not_successful")
                self._fail_job_in_transaction(
                    job_id=job_id,
                    error_message=completion_failure_message,
                    capability_manifest_ref=capability_manifest_ref,
                    progress=progress,
                    fence=fence,
                )
                return
            self._upsert_progress_unchecked(job_id=job_id, progress=progress)
        where, where_params = self._job_fence_where(
            job_id=job_id,
            fence=fence,
            now=now,
        )
        affected_rows = self._execute(
            f"""
            UPDATE control_jobs
            SET state = ?, run_id = COALESCE(?, run_id), pipeline_id = COALESCE(?, pipeline_id),
                capability_manifest_ref = COALESCE(?, capability_manifest_ref),
                method_execution_selection_json = COALESCE(method_execution_selection_json, ?),
                finished_at = ?, lease_owner = NULL, lease_expires_at = NULL, error_message = NULL
            WHERE {where}
            """,
            (
                "completed",
                run_id,
                pipeline_id,
                capability_manifest_ref,
                json.dumps(selection_payload, sort_keys=True)
                if selection_payload is not None
                else None,
                _iso(now),
                *where_params,
            ),
        )
        self._require_fenced_write(job_id=job_id, fence=fence, affected_rows=affected_rows)
        self._admit_terminal_publication(job_id=job_id, fence=fence, state="completed")
        event_payload: dict[str, Any] = {"state": "completed"}
        if selection_payload is not None:
            event_payload["method_execution_selection"] = selection_payload
        if generic_model_input_frontier_cas is not None:
            event_payload["generic_model_input_current_use"] = _generic_model_input_use_projection(
                generic_model_input_frontier_cas
            )
        if generic_model_input_initial_frontiers:
            event_payload["generic_model_input_initial_observations"] = [
                _generic_model_input_initial_projection(item)
                for item in generic_model_input_initial_frontiers
            ]
        if fence is not None:
            event_payload.update({"lease_owner": fence[0], "attempt": fence[1]})
        self.append_event(job_id=job_id, event_type="job_completed", payload=event_payload)
        completed_event = self.get_job_terminal_source_event_record(job_id)
        record = self.get_job(job_id)
        if record is not None:
            self._emit_job_outbox_event(
                record=record,
                event_type="job_completed",
                payload={
                    **event_payload,
                    "progress": dict(progress or record.progress),
                },
            )
        if n4_advisory_memory_retention_profile is not None and record is not None:
            self._enqueue_n4_advisory_memory_retention_delivery(
                profile=n4_advisory_memory_retention_profile,
                completed_event=completed_event,
                record=record,
                fence=fence,
            )
        if selection_payload is not None:
            from polisyos.core.contracts.runtime import (
                DirectMethodExecutionSelection,
                MethodExecutionSelection,
                RuntimeSearchHTECompletionDeliveryV1,
                _validate_method_execution_selection_wire_payload,
            )

            try:
                selected = _validate_method_execution_selection_wire_payload(selection_payload)
            except (TypeError, ValueError) as exc:
                raise ValueError("runtime_search_hte_completion_selection_invalid") from exc
            if (
                type(selected) is DirectMethodExecutionSelection
                and selected.method_version == "2.0.0"
                and selected.hte is not None
                and selected.hte.search_uncertainty_task_binding_ref is not None
            ):
                delivery = RuntimeSearchHTECompletionDeliveryV1(
                    job_id=selected.job_id,
                    run_id=selected.run_id,
                    attempt=selected.attempt,
                    completed_event_id=completed_event.event_id,
                    completed_event_payload_sha256=completed_event.payload_sha256,
                    search_uncertainty_task_binding_ref=(
                        selected.hte.search_uncertainty_task_binding_ref
                    ),
                )
                self.enqueue_outbox_event(
                    topic="control.search.hte_completed",
                    event_key=f"{job_id}:job_completed:{completed_event.event_id}",
                    job_id=job_id,
                    run_id=selected.run_id,
                    payload=delivery.model_dump(mode="json"),
                )
            if (
                type(selected) is DirectMethodExecutionSelection
                and selected.method_version == "2.0.0"
                and selected.hte is not None
            ):
                from polisyos.core.contracts.control import DecisionValidityEventRequest
                from polisyos.core.contracts.decision_validity import (
                    DecisionTriggerType,
                    DecisionValidityStatus,
                )

                source_run_id = selected.run_id
                source_job_id = selected.job_id
                source_attempt = selected.attempt
                completed_event_id = completed_event.event_id
                completed_event_payload_sha256 = completed_event.payload_sha256
                dedupe_key = _completed_hte_source_invalidation_dedupe_key(
                    source_run_id=source_run_id,
                    source_job_id=source_job_id,
                    source_attempt=source_attempt,
                    completed_event_id=completed_event_id,
                    completed_event_payload_sha256=completed_event_payload_sha256,
                )
                dependency_key = f"hte_completed_source_run:{source_run_id}"
                request = DecisionValidityEventRequest(
                    trigger_type=DecisionTriggerType.METRIC_INVALIDATION,
                    status=DecisionValidityStatus.STALE,
                    reason="completed_hte_source_owner_selection_updated",
                    dependency_keys=[dependency_key],
                    source_ref=(
                        f"control-job-event:{source_job_id}:{completed_event_id}:"
                        f"{completed_event_payload_sha256}"
                    ),
                    dedupe_key=dedupe_key,
                    occurred_at=completed_event.created_at,
                    payload={
                        "source_run_id": source_run_id,
                        "source_job_id": source_job_id,
                        "source_attempt": source_attempt,
                        "completed_event_id": completed_event_id,
                        "completed_event_payload_sha256": completed_event_payload_sha256,
                    },
                )
                self.enqueue_outbox_event(
                    topic=_COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC,
                    event_key=f"{source_job_id}:job_completed:{completed_event_id}",
                    job_id=source_job_id,
                    run_id=source_run_id,
                    payload=request.model_dump(mode="json"),
                )

        if generic_model_input_frontier_cas is not None:
            self._commit_generic_model_input_frontier_in_transaction(
                generic_model_input_frontier_cas,
                job_id=job_id,
                run_id=run_id,
                fence=fence,
            )
        for initial in generic_model_input_initial_frontiers:
            self._commit_generic_initial_frontier_in_transaction(
                initial,
                job_id=job_id,
                run_id=run_id,
                fence=fence,
            )
        if selected_evaluation_frontier_cas is None:
            return None
        cas = selected_evaluation_frontier_cas
        if fence is None or self._job_execution_fence.get() != (job_id, fence[0], fence[1]):
            raise ControlJobLeaseLostError(
                "acquisition_evaluation_frontier_requires_current_job_fence"
            )
        proof = self._require_current_job_completion_proof()
        completed = proof.record
        if (
            proof.proof_phase != "completed"
            or proof.source_event.event_type != "job_completed"
            or completed.job_id != job_id
            or completed.kind != "natural_language_run"
            or completed.state != "completed"
            or completed.run_id != run_id
            or run_id is None
        ):
            raise ControlJobExecutionAdmissionError(
                "acquisition_evaluation_frontier_completion_source_not_verified"
            )
        scope = self.historical_completed_job_execution_scope(
            job_id=job_id,
            expected_run_id=run_id,
        )
        if (
            scope.status != "established"
            or scope.tenant_id != cas.key.tenant_id
            or scope.cell_id != cas.key.cell_id
        ):
            raise ControlJobExecutionAdmissionError(
                "acquisition_evaluation_frontier_completion_scope_mismatch"
            )
        compiled_id = completed.progress.get("compiled_recursive_generation_cycle_ref")
        try:
            compiled_ref = ArtifactRef.model_validate(
                completed.progress.get("compiled_recursive_generation_cycle_artifact_ref")
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "acquisition_evaluation_frontier_completed_output_not_selected"
            ) from exc
        selected_value = cas.replacement
        if (
            selected_value is None
            or compiled_ref.kind != "runtime.compiled_recursive_generation_cycle"
            or str(compiled_ref.artifact_id) != compiled_id
            or selected_value.selected_evaluation_witness_ref != str(compiled_ref.artifact_id)
        ):
            raise ValueError("acquisition_evaluation_frontier_completed_output_mismatch")
        return self._advance_acquisition_evaluation_frontier_in_transaction(
            cas,
            require_replacement=True,
        )

    def _nl_pause_event(
        self,
        job: ControlJobRecord,
        *,
        event_type: _NLContinuationEvent,
        attempt: int | None = None,
    ) -> dict[str, Any] | None:
        """Reconcile one attempt's immutable lifecycle event and outbox copy."""
        selected_attempt = job.attempt if attempt is None else attempt
        topic = _job_event_topic(event_type)
        event_key = f"{job.job_id}:{event_type}:attempt:{selected_attempt}"
        outbox = self._get_outbox_event_by_key(topic=topic, event_key=event_key)
        rows = self._fetchall(
            "SELECT event_id, job_id, event_type, payload_json, created_at "
            "FROM control_job_events WHERE job_id = ? AND event_type = ? ORDER BY event_id",
            (job.job_id, event_type),
        )
        matches: list[dict[str, Any]] = []
        for row in rows:
            event = self._control_job_lifecycle_event_record_from_row(
                row, expected_job_id=job.job_id, expected_event_type=event_type
            )
            number = event.payload.get("attempt")
            if type(number) is not int or number < 1 or number > job.attempt:
                raise ControlJobExecutionAdmissionError("nl_pause_event_attempt_invalid")
            if number == selected_attempt:
                matches.append(event.payload)
        if outbox is None and not matches:
            return None
        if (
            len(matches) != 1
            or outbox is None
            or (outbox.job_id, outbox.run_id) != (job.job_id, job.run_id)
            or not _json_values_equal_strict(outbox.payload, matches[0])
        ):
            raise ControlJobExecutionAdmissionError("nl_pause_event_not_reconciled")
        return matches[0]

    @staticmethod
    def _nl_pause_binding(job: ControlJobRecord, scope: ControlJobExecutionScope) -> dict[str, Any]:
        if (
            job.kind != "natural_language_run"
            or not job.run_id
            or not job.payload_ref
            or scope.status != "established"
            or not scope.actor_authenticated
            or not scope.actor_subject
            or not scope.tenant_id
            or not scope.cell_id
        ):
            raise ControlJobExecutionAdmissionError("nl_pause_scope_not_established")
        return {
            "job_id": job.job_id,
            "run_id": job.run_id,
            "tenant_id": scope.tenant_id,
            "cell_id": scope.cell_id,
            "actor_sha256": hashlib.sha256(scope.actor_subject.encode("utf-8")).hexdigest(),
            "payload_ref": job.payload_ref,
            "attempt": job.attempt,
        }

    def _append_nl_pause_event(
        self,
        job: ControlJobRecord,
        *,
        event_type: _NLContinuationEvent,
        payload: dict[str, Any],
    ) -> None:
        self.append_event(job_id=job.job_id, event_type=event_type, payload=payload)
        self.enqueue_outbox_event(
            topic=_job_event_topic(event_type),
            event_key=f"{job.job_id}:{event_type}:attempt:{job.attempt}",
            job_id=job.job_id,
            run_id=job.run_id,
            payload=payload,
            require_new=True,
        )

    def _nl_continuation_actor(
        self,
        *,
        job_id: str,
        request: ControlJobPauseRequest | ControlJobResumeRequest,
        authorization_proof: object,
        action: Literal["pause", "resume"],
    ) -> AccessScope:
        from polisyos.core.security import get_current_access_scope_or_none
        from polisyos.runtime.http.authorization import BoundActionPermissionVerification
        from polisyos.runtime.http.permissions import RuntimePermission
        from polisyos.runtime.http.resource_binding import (
            BindingAuthority,
            BoundAuthorizationResource,
        )

        access = get_current_access_scope_or_none()
        model = ControlJobPauseRequest if action == "pause" else ControlJobResumeRequest
        if (
            type(request) is not model
            or type(authorization_proof) is not BoundActionPermissionVerification
            or access is None
            or self._job_execution_fence.get() is not None
        ):
            raise ControlJobExecutionAdmissionError("nl_job_continuation_request_not_admitted")
        verification = authorization_proof.verification
        bound = authorization_proof.bound_resource
        if (
            verification.requirement.permission is not RuntimePermission.RUNS_LAUNCH
            or verification.subject != access.user_sub
            or verification.tenant_id != access.tenant_id
            or verification.jwt_id != (access.delegation_jti or access.jwt_jti or access.spiffe_id)
            or type(bound) is not BoundAuthorizationResource
            or bound.requirement is not verification.requirement
            or bound.authority is not BindingAuthority.OWNERSHIP_VERIFIED
            or bound.requirement.resource_binding.resource_kind != f"runtime.control_job.{action}"
            or bound.tenant_id != access.tenant_id
            or bound.resolved_context_kind != f"polisyos.runtime.control_job_{action}_request.v1"
            or bound.resolved_context is None
            or dict(bound.canonical_selectors).get("job_id") != json.dumps(job_id)
            or dict(bound.canonical_selectors).get("cell_id") != json.dumps(access.cell_id)
        ):
            raise ControlJobExecutionAdmissionError("nl_job_continuation_request_not_admitted")
        if model.model_validate_json(bound.resolved_context) != request:
            raise ControlJobExecutionAdmissionError("nl_job_continuation_request_not_admitted")
        return access

    def _require_nl_continuation_scope(
        self, job: ControlJobRecord, access: AccessScope
    ) -> ControlJobExecutionScope:
        scope, _ = self._reconcile_control_job_creation_envelope(job)
        if (access.tenant_id, access.cell_id, access.user_sub) != (
            scope.tenant_id,
            scope.cell_id,
            scope.actor_subject,
        ):
            raise ControlJobExecutionAdmissionError("nl_job_continuation_request_not_admitted")
        return scope

    def _nl_job_accepts_pause(self, job: ControlJobRecord) -> bool:
        """Use the durable owned intent and exclude already re-entering work."""
        creation = self.get_job_created_event_payload(job.job_id).get("execution_intent_binding")
        return (
            isinstance(creation, dict)
            and creation.get("intent_band") == "simulate_only_attempt"
            and (
                job.attempt <= 1
                or self._nl_pause_event(
                    job, event_type="job_resume_requested", attempt=job.attempt - 1
                )
                is None
            )
        )

    def request_nl_job_pause(
        self, *, job_id: str, request: ControlJobPauseRequest, authorization_proof: object
    ) -> ControlJobRecord:
        """Select one cooperative pause request from the job's current authorized actor."""
        access = self._nl_continuation_actor(
            job_id=job_id, request=request, authorization_proof=authorization_proof, action="pause"
        )
        with self._job_transaction():
            self._lock_job_state(job_id)
            job = self.get_job(job_id)
            if job is None:
                raise ControlJobExecutionAdmissionError("nl_job_continuation_request_not_admitted")
            scope = self._require_nl_continuation_scope(job, access)
            if job.attempt != request.expected_attempt:
                raise ControlJobExecutionAdmissionError("nl_pause_attempt_not_current")
            binding = self._nl_pause_binding(job, scope)
            if not self._nl_job_accepts_pause(job):
                raise ControlJobExecutionAdmissionError("nl_pause_candidate_profile_required")
            operation_sha = hashlib.sha256(request.operation_id.encode("utf-8")).hexdigest()
            prior = self._nl_pause_event(job, event_type="job_pause_requested")
            if prior is not None:
                if any(prior.get(key) != value for key, value in binding.items()) or (
                    prior.get("operation_sha256") != operation_sha
                ):
                    raise ControlJobExecutionAdmissionError("nl_pause_request_conflict")
                return job
            if (
                job.state != "running"
                or not job.lease_owner
                or job.lease_expires_at is None
                or job.lease_expires_at <= _utc_now()
            ):
                raise ControlJobExecutionAdmissionError("nl_pause_attempt_not_current")
            self._append_nl_pause_event(
                job,
                event_type="job_pause_requested",
                payload={
                    **binding,
                    "lease_owner": job.lease_owner,
                    "operation_sha256": operation_sha,
                },
            )
            return job

    def current_nl_job_pause_request(self) -> str | None:
        """Read the exact pause request under the live producing lease."""
        admission = self.current_execution_job_admission()
        return self._selected_nl_job_pause_operation(admission.job, admission.scope)

    def read_running_nl_job_pause(
        self, job: ControlJobRecord, scope: ControlJobExecutionScope
    ) -> Literal["pause_available", "pause_requested"] | None:
        """Select the same live pause request for the already verified job owner."""
        if job.state != "running" or not job.lease_owner:
            return None
        current = self._require_current_job_execution_record(
            job_id=job.job_id, worker_id=job.lease_owner, attempt=job.attempt
        )
        if current.run_id != job.run_id or not self._nl_job_accepts_pause(current):
            return None
        operation = self._selected_nl_job_pause_operation(current, scope)
        return "pause_available" if operation is None else "pause_requested"

    def _selected_nl_job_pause_operation(
        self, job: ControlJobRecord, scope: ControlJobExecutionScope
    ) -> str | None:
        binding = self._nl_pause_binding(job, scope)
        prior = self._nl_pause_event(job, event_type="job_pause_requested")
        if prior is None:
            return None
        operation_sha = prior.get("operation_sha256")
        if (
            any(prior.get(key) != value for key, value in binding.items())
            or prior.get("lease_owner") != job.lease_owner
            or not _is_sha256_ref(f"sha256:{operation_sha}")
        ):
            raise ControlJobExecutionAdmissionError("nl_pause_request_not_current")
        return cast(str, operation_sha)

    def pause_nl_job_at_n5_checkpoint(
        self, *, operation_sha256: str, checkpoint_ref: ArtifactRef
    ) -> ControlJobRecord:
        """Park the live owner and atomically select its verified candidate checkpoint."""
        if (
            type(checkpoint_ref) is not ArtifactRef
            or checkpoint_ref.kind != _NL_N5_CHECKPOINT_KIND
            or checkpoint_ref.media_type != "application/json"
            or checkpoint_ref.manifest_profile_sha256 is None
        ):
            raise ControlJobExecutionAdmissionError("nl_pause_checkpoint_ref_invalid")
        with self._job_transaction():
            admission = self.current_execution_job_admission()
            job = admission.job
            binding = self._nl_pause_binding(job, admission.scope)
            if self.current_nl_job_pause_request() != operation_sha256:
                raise ControlJobExecutionAdmissionError("nl_pause_request_not_current")
            transaction = getattr(self._human_decision_transaction, "job_admission", None)
            fence = self._job_execution_fence.get()
            if transaction is None or fence != transaction.identity or not job.lease_owner:
                raise ControlJobLeaseLostError("nl_pause_checkpoint_lease_required")
            checkpoint = checkpoint_ref.model_dump(mode="json")
            projection = {
                "state": "paused",
                "checkpoint_ref": checkpoint,
                "originating_attempt": job.attempt,
            }
            self.upsert_progress(
                job_id=job.job_id,
                progress={**job.progress, "state": "paused", "nl_candidate_pause": projection},
            )
            self._append_nl_pause_event(
                job,
                event_type="job_paused",
                payload={
                    **binding,
                    "lease_owner": job.lease_owner,
                    "operation_sha256": operation_sha256,
                    "checkpoint_ref": checkpoint,
                },
            )
            owner = (job.lease_owner, job.attempt)
            where, params = self._job_fence_where(job_id=job.job_id, fence=owner, now=_utc_now())
            affected = self._execute(
                f"UPDATE control_jobs SET state = 'paused', lease_owner = NULL, "
                f"lease_expires_at = NULL WHERE {where}",
                params,
            )
            self._require_fenced_write(job_id=job.job_id, fence=owner, affected_rows=affected)
            transaction.paused_checkpoint_ref = checkpoint_ref
            record = self.get_job(job.job_id)
            if record is None or record.state != "paused":
                raise ControlJobLeaseLostError("nl_pause_checkpoint_commit_unverified")
            return record

    def read_paused_nl_job_checkpoint(self, job: ControlJobRecord) -> ArtifactRef:
        """Read the selected candidate checkpoint as evidence of a paused attempt."""
        return self.read_paused_nl_job_selection(job).checkpoint_ref

    def read_paused_nl_job_selection(self, job: ControlJobRecord) -> NLCandidatePauseSelection:
        """Read the current paused record and reconcile its selected predecessor."""
        current = self.get_job(job.job_id)
        if (
            current is None
            or current.state != "paused"
            or (current.run_id, current.attempt) != (job.run_id, job.attempt)
        ):
            raise ControlJobExecutionAdmissionError("nl_pause_attempt_not_current")
        scope, _ = self._reconcile_control_job_creation_envelope(current)
        return self._select_nl_pause_checkpoint(current, scope, originating_attempt=current.attempt)

    def _select_nl_pause_checkpoint(
        self,
        job: ControlJobRecord,
        scope: ControlJobExecutionScope,
        *,
        originating_attempt: int,
    ) -> NLCandidatePauseSelection:
        binding = {**self._nl_pause_binding(job, scope), "attempt": originating_attempt}
        request = self._nl_pause_event(
            job, event_type="job_pause_requested", attempt=originating_attempt
        )
        paused = self._nl_pause_event(job, event_type="job_paused", attempt=originating_attempt)
        if (
            request is None
            or paused is None
            or any(
                request.get(key) != value or paused.get(key) != value
                for key, value in binding.items()
            )
            or any(
                request.get(key) != paused.get(key) for key in ("operation_sha256", "lease_owner")
            )
            or not _is_sha256_ref(f"sha256:{paused.get('operation_sha256')}")
            or not isinstance(paused.get("lease_owner"), str)
            or not paused["lease_owner"]
        ):
            raise ControlJobExecutionAdmissionError("nl_pause_checkpoint_not_selected")
        checkpoint = ArtifactRef.model_validate(paused.get("checkpoint_ref"))
        if (
            checkpoint.kind != _NL_N5_CHECKPOINT_KIND
            or checkpoint.media_type != "application/json"
            or checkpoint.manifest_profile_sha256 is None
            or not _json_values_equal_strict(
                job.progress.get("nl_candidate_pause"),
                {
                    "state": "paused",
                    "checkpoint_ref": checkpoint.model_dump(mode="json"),
                    "originating_attempt": originating_attempt,
                },
            )
        ):
            raise ControlJobExecutionAdmissionError("nl_pause_checkpoint_not_selected")
        return NLCandidatePauseSelection(
            checkpoint_ref=checkpoint,
            originating_attempt=originating_attempt,
            lease_owner=paused["lease_owner"],
            pause_operation_sha256=paused["operation_sha256"],
        )

    def request_nl_job_resume(
        self,
        *,
        job_id: str,
        request: ControlJobResumeRequest,
        authorization_proof: object,
        verified_checkpoint: ArtifactRef | None,
    ) -> ControlJobRecord:
        """Queue the same job once on the actor's exact selected paused checkpoint."""
        access = self._nl_continuation_actor(
            job_id=job_id, request=request, authorization_proof=authorization_proof, action="resume"
        )
        with self._job_transaction():
            self._lock_job_state(job_id)
            job = self.get_job(job_id)
            if job is None:
                raise ControlJobExecutionAdmissionError("nl_job_continuation_request_not_admitted")
            scope = self._require_nl_continuation_scope(job, access)
            checkpoint = request.checkpoint_ref.model_dump(mode="json")
            operation = hashlib.sha256(request.operation_id.encode("utf-8")).hexdigest()
            binding = {**self._nl_pause_binding(job, scope), "attempt": request.expected_attempt}
            event_payload = {**binding, "checkpoint_ref": checkpoint, "operation_sha256": operation}
            prior = self._nl_pause_event(
                job, event_type="job_resume_requested", attempt=request.expected_attempt
            )
            if prior is not None:
                if not _json_values_equal_strict(prior, event_payload):
                    raise ControlJobExecutionAdmissionError("nl_resume_request_conflict")
                return job
            if (
                job.state != "paused"
                or job.attempt != request.expected_attempt
                or job.lease_owner is not None
                or job.lease_expires_at is not None
                or verified_checkpoint != request.checkpoint_ref
                or self.read_paused_nl_job_checkpoint(job) != request.checkpoint_ref
            ):
                raise ControlJobExecutionAdmissionError("nl_resume_checkpoint_not_current")
            self._append_nl_pause_event(
                job, event_type="job_resume_requested", payload=event_payload
            )
            self.upsert_progress(job_id=job_id, progress={**job.progress, "state": "pending"})
            affected = self._execute(
                "UPDATE control_jobs SET state = 'pending' WHERE job_id = ? AND state = 'paused' "
                "AND attempt = ? AND lease_owner IS NULL AND lease_expires_at IS NULL",
                (job_id, request.expected_attempt),
            )
            queued = self.get_job(job_id)
            if affected != 1 or queued is None or queued.state != "pending":
                raise ControlJobExecutionAdmissionError("nl_resume_queue_not_established")
            return queued

    def current_nl_job_resume_selection(self) -> NLCandidatePauseSelection | None:
        """Find the explicitly requeued predecessor of this exact active attempt."""
        admission = self.current_execution_job_admission()
        job = admission.job
        if job.kind != "natural_language_run" or job.attempt <= 1:
            return None
        origin = job.attempt - 1
        request = self._nl_pause_event(job, event_type="job_resume_requested", attempt=origin)
        if request is None:
            return None
        checkpoint = self._select_nl_pause_checkpoint(
            job, admission.scope, originating_attempt=origin
        )
        binding = {**self._nl_pause_binding(job, admission.scope), "attempt": origin}
        operation = request.get("operation_sha256")
        if not _is_sha256_ref(f"sha256:{operation}") or not _json_values_equal_strict(
            request,
            {
                **binding,
                "checkpoint_ref": checkpoint.checkpoint_ref.model_dump(mode="json"),
                "operation_sha256": operation,
            },
        ):
            raise ControlJobExecutionAdmissionError("nl_resume_request_not_reconciled")
        return checkpoint

    def claim_nl_job_resume(self, selection: NLCandidatePauseSelection) -> None:
        """Atomically claim the selected continuation and replace only its old owner."""
        from polisyos.runtime.quality.phase_barriers import (
            _execution_owner_binding_from_admission,
            _validated_execution_owner_binding,
        )

        with self._job_transaction():
            admission = self.current_execution_job_admission()
            job = admission.job
            if type(selection) is not NLCandidatePauseSelection or (
                self.current_nl_job_resume_selection() != selection
            ):
                raise ControlJobExecutionAdmissionError("nl_resume_selection_not_current")
            if self._nl_pause_event(job, event_type="job_resume_claimed") is not None:
                raise ControlJobExecutionAdmissionError("nl_resume_already_claimed")
            owner = _execution_owner_binding_from_admission(
                admission,
                expected_job_id=job.job_id,
                expected_run_id=str(job.run_id),
            )
            if (
                owner is None
                or _validated_execution_owner_binding(
                    job.progress.get("execution_owner_binding"),
                    expected={
                        **owner,
                        "attempt": selection.originating_attempt,
                        "lease_owner": selection.lease_owner,
                    },
                )
                is None
            ):
                raise ControlJobLeaseLostError("nl_resume_previous_owner_not_current")
            self.upsert_progress(
                job_id=job.job_id,
                progress={**job.progress, "state": "running", "execution_owner_binding": owner},
            )
            self._append_nl_pause_event(
                job,
                event_type="job_resume_claimed",
                payload={
                    **self._nl_pause_binding(job, admission.scope),
                    "originating_attempt": selection.originating_attempt,
                    "checkpoint_ref": selection.checkpoint_ref.model_dump(mode="json"),
                    "lease_owner": job.lease_owner,
                },
            )

    def cancel_job(
        self,
        *,
        job_id: str,
        authorization_proof: object,
        operation_id: str,
        expected_lease_owner: str | None = None,
        expected_attempt: int | None = None,
    ) -> ControlJobRecord:
        """Fence publication for one job using its verified immutable scope.

        Cancellation is a durable authority revocation.  It deliberately makes
        no claim that an executing thread, process, provider call, or external
        side effect has physically stopped.
        """
        from polisyos.runtime.http.authorization import BoundActionPermissionVerification
        from polisyos.runtime.http.cancellation_admission import is_current_cancellation_authority
        from polisyos.runtime.http.permissions import RuntimePermission
        from polisyos.runtime.http.resource_binding import (
            BindingAuthority,
            BoundAuthorizationResource,
        )

        if type(
            authorization_proof
        ) is not BoundActionPermissionVerification or not is_current_cancellation_authority(
            authorization_proof
        ):
            raise ControlJobExecutionAdmissionError("control_job_cancellation_proof_invalid")
        verification = authorization_proof.verification
        bound = authorization_proof.bound_resource
        if (
            verification.requirement.permission is not RuntimePermission.JOBS_CANCEL
            or type(bound) is not BoundAuthorizationResource
            or bound.authority is not BindingAuthority.OWNERSHIP_VERIFIED
            or bound.requirement is not verification.requirement
            or not operation_id.strip()
        ):
            raise ControlJobExecutionAdmissionError("control_job_cancellation_proof_invalid")
        from polisyos.core.contracts.control import ControlJobCancellationRequest

        try:
            if (
                bound.resolved_context_kind != "runtime.control_job.cancellation.v1"
                or bound.resolved_context is None
            ):
                raise ValueError("cancellation context missing")
            authorized_request = ControlJobCancellationRequest.model_validate_json(
                bound.resolved_context
            )
        except (TypeError, ValueError) as exc:
            raise ControlJobExecutionAdmissionError(
                "control_job_cancellation_body_not_established"
            ) from exc
        if (
            authorized_request.operation_id != operation_id
            or authorized_request.expected_lease_owner != expected_lease_owner
            or authorized_request.expected_attempt != expected_attempt
        ):
            raise ControlJobExecutionAdmissionError("control_job_cancellation_body_mismatch")

        authorized_actor = verification.subject
        authorized_tenant_id = verification.tenant_id
        bound_selectors = dict(bound.canonical_selectors)
        if bound_selectors.get("job_id") != json.dumps(job_id):
            raise ControlJobExecutionAdmissionError("control_job_cancellation_job_mismatch")
        if (expected_lease_owner is None) != (expected_attempt is None):
            raise ValueError("control_job_cancellation_precondition_incomplete")
        if (
            getattr(self._human_decision_transaction, "sqlite_connection", None) is not None
            or getattr(self._human_decision_transaction, "postgres_cursor", None) is not None
        ):
            raise ControlJobExecutionAdmissionError("control_job_cancellation_nested_transaction")

        def admit_cancellation_commit() -> None:
            if not is_current_cancellation_authority(authorization_proof):
                raise ControlJobExecutionAdmissionError("control_job_cancellation_scope_expired")

        with self._job_transaction(commit_admission=admit_cancellation_commit):
            # Progress and cancellation must serialize on the same authoritative row.
            # Taking it before reading progress also lets an identical retry observe
            # the winning transaction rather than racing a stale snapshot.
            self._lock_job_state(job_id)
            record = self.get_job(job_id)
            if record is None:
                raise KeyError(job_id)
            scope, _ = self._reconcile_control_job_creation_envelope(record)
            if (
                scope.status != "established"
                or scope.tenant_id != authorized_tenant_id
                or not scope.cell_id
                or bound_selectors.get("cell_id") != json.dumps(scope.cell_id)
                or not authorized_actor.strip()
            ):
                raise ControlJobExecutionAdmissionError(
                    "control_job_cancellation_scope_not_established"
                )
            if record.state == "cancelled":
                # Classify client conflict only against a fully established
                # durable receipt, including source event and outbox. Integrity
                # failures remain internal even when the new request differs.
                verified = self.get_cancelled_job_verified_record(job_id)
                cancellation = verified.progress["cancellation"]
                if (
                    cancellation.get("authorized_actor") != authorized_actor
                    or cancellation.get("tenant_id") != authorized_tenant_id
                    or cancellation.get("operation_id") != operation_id
                    or cancellation.get("body_sha256") != bound.body_sha256
                    or cancellation.get("expected_attempt") != expected_attempt
                    or cancellation.get("expected_lease_owner") != expected_lease_owner
                ):
                    raise ControlJobCancellationConflictError(
                        "control job cancellation identity changed"
                    )
                if not is_current_cancellation_authority(authorization_proof):
                    raise ControlJobExecutionAdmissionError(
                        "control_job_cancellation_scope_expired"
                    )
                return verified
            if record.state in {"completed", "failed"}:
                raise ControlJobCancellationConflictError(
                    "control job already has a terminal disposition"
                )
            if record.state == "running" and (
                expected_lease_owner != record.lease_owner or expected_attempt != record.attempt
            ):
                raise ControlJobCancellationConflictError(
                    "control job cancellation attempt is stale"
                )
            if record.state == "pending" and expected_lease_owner is not None:
                raise ControlJobCancellationConflictError(
                    "pending control job has no leased attempt"
                )
            if not is_current_cancellation_authority(authorization_proof):
                raise ControlJobExecutionAdmissionError("control_job_cancellation_scope_expired")
            now = _utc_now()
            affected = self._execute(
                """
                UPDATE control_jobs SET state = 'cancelled', finished_at = ?,
                    lease_owner = NULL, lease_expires_at = NULL
                WHERE job_id = ? AND state = ? AND attempt = ?
                  AND ((CAST(? AS TEXT) IS NULL AND lease_owner IS NULL) OR lease_owner = ?)
                """,
                (
                    _iso(now),
                    job_id,
                    record.state,
                    record.attempt,
                    record.lease_owner,
                    record.lease_owner,
                ),
            )
            if affected != 1:
                raise ControlJobCancellationConflictError("control job changed during cancellation")
            progress = dict(record.progress)
            if "llm_profile_queue" in progress:
                progress["llm_profile_queue"] = {
                    **progress["llm_profile_queue"],
                    "status": "cancelled",
                }
            progress["cancellation"] = {
                "authorized_actor": authorized_actor,
                "tenant_id": authorized_tenant_id,
                "cell_id": scope.cell_id,
                "operation_id": operation_id,
                "body_sha256": bound.body_sha256,
                "expected_attempt": expected_attempt,
                "expected_lease_owner": expected_lease_owner,
                "disposition": "publication_fenced",
                "physical_stop_status": "not_established",
                "cancelled_attempt": record.attempt,
                "cancelled_lease_owner": record.lease_owner,
            }
            self._upsert_progress_unchecked(job_id=job_id, progress=progress)
            payload = dict(progress["cancellation"])
            payload["state"] = "cancelled"
            self.append_event(job_id=job_id, event_type="job_cancelled", payload=payload)
            cancelled = self.get_job(job_id)
            if cancelled is None:
                raise ControlJobLeaseLostError("cancelled control job disappeared")
            self._emit_job_outbox_event(
                record=cancelled, event_type="job_cancelled", payload=payload
            )
            # The outbox owner deduplicates by key: validate its persisted
            # payload in this transaction before allowing the row to commit.
            verified = self.get_cancelled_job_verified_record(job_id)
            if not is_current_cancellation_authority(authorization_proof):
                raise ControlJobExecutionAdmissionError("control_job_cancellation_scope_expired")
            return verified

    def fail_job(
        self,
        *,
        job_id: str,
        error_message: str,
        capability_manifest_ref: str | None = None,
        progress: dict[str, Any] | None = None,
        expected_lease_owner: str | None = None,
        expected_attempt: int | None = None,
        owned_attempt_failure_disposition: Literal["input_refused"] | None = None,
        owned_attempt_anchor_ref: OwnedAttemptAnchorRef | None = None,
    ) -> None:
        """Mark one job failed, persist a truncated error message, and emit failure events."""
        fence = self._resolve_job_execution_fence(
            job_id=job_id,
            expected_lease_owner=expected_lease_owner,
            expected_attempt=expected_attempt,
        )
        with self._job_transaction():
            self._fail_job_in_transaction(
                job_id=job_id,
                error_message=error_message,
                capability_manifest_ref=capability_manifest_ref,
                progress=progress,
                fence=fence,
                owned_attempt_failure_disposition=owned_attempt_failure_disposition,
                owned_attempt_anchor_ref=owned_attempt_anchor_ref,
            )

    def _fail_job_in_transaction(
        self,
        *,
        job_id: str,
        error_message: str,
        capability_manifest_ref: str | None,
        progress: dict[str, Any] | None,
        fence: tuple[str, int] | None,
        owned_attempt_failure_disposition: Literal["input_refused"] | None = None,
        owned_attempt_anchor_ref: OwnedAttemptAnchorRef | None = None,
    ) -> None:
        """Apply one failure and its dead-letter/event rows in one transaction."""
        if (owned_attempt_failure_disposition is None) != (owned_attempt_anchor_ref is None):
            raise ValueError("control_job_owned_attempt_failure_binding_incomplete")
        if owned_attempt_failure_disposition is not None:
            from polisyos.core.contracts.owned_attempt_anchor import OwnedAttemptAnchorRef

            if (
                fence is None
                or owned_attempt_failure_disposition != "input_refused"
                or type(owned_attempt_anchor_ref) is not OwnedAttemptAnchorRef
                or owned_attempt_anchor_ref.kind != "runtime.owned_attempt_anchor"
                or owned_attempt_anchor_ref.media_type != "application/json"
                or owned_attempt_anchor_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("control_job_owned_attempt_failure_binding_invalid")
        now = _utc_now()
        if progress is not None:
            progress = _progress_with_quality_scorecard_summary(progress)
            progress = self._terminal_progress_with_current_source_projection(
                job_id=job_id,
                progress=progress,
                fence=fence,
            )
        where, where_params = self._job_fence_where(
            job_id=job_id,
            fence=fence,
            now=now,
        )
        affected_rows = self._execute(
            f"""
            UPDATE control_jobs
            SET state = ?, capability_manifest_ref = COALESCE(?, capability_manifest_ref),
                finished_at = ?, lease_owner = NULL, lease_expires_at = NULL, error_message = ?
            WHERE {where}
            """,
            (
                "failed",
                capability_manifest_ref,
                _iso(now),
                error_message[:2000],
                *where_params,
            ),
        )
        self._require_fenced_write(job_id=job_id, fence=fence, affected_rows=affected_rows)
        self._admit_terminal_publication(job_id=job_id, fence=fence, state="failed")
        if progress is not None:
            self.upsert_progress(job_id=job_id, progress=progress)
        event_payload: dict[str, Any] = {
            "state": "failed",
            "error_message": _job_failure_event_error_message(error_message),
        }
        if fence is not None:
            event_payload.update({"lease_owner": fence[0], "attempt": fence[1]})
        if owned_attempt_failure_disposition is not None:
            event_payload["owned_attempt_failure_disposition"] = owned_attempt_failure_disposition
            event_payload["owned_attempt_anchor_ref"] = owned_attempt_anchor_ref.model_dump(
                mode="json"
            )
        self.append_event(
            job_id=job_id,
            event_type="job_failed",
            payload=event_payload,
        )
        record = self.get_job(job_id)
        if record is not None:
            self._enqueue_dead_letter_job(record=record, failed_at=now)
            self._emit_job_outbox_event(
                record=record,
                event_type="job_failed",
                payload={
                    **event_payload,
                    "progress": dict(progress or record.progress),
                },
            )

    def list_dead_letter_jobs(
        self,
        *,
        acknowledged: bool | None = False,
        limit: int = 100,
    ) -> list[ControlDeadLetterRecord]:
        """List terminal failed jobs awaiting or already carrying operator acknowledgement."""
        limit = max(1, min(int(limit), 500))
        where = ""
        params: tuple[Any, ...] = (limit,)
        if acknowledged is True:
            where = "WHERE acknowledged_at IS NOT NULL"
        elif acknowledged is False:
            where = "WHERE acknowledged_at IS NULL"
        rows = self._fetchall(
            f"""
            SELECT job_id, job_kind, run_id, pipeline_id, attempt, error_message,
                   failed_at, acknowledged_at, acknowledged_by
            FROM control_dead_letter_jobs
            {where}
            ORDER BY failed_at ASC
            LIMIT ?
            """,
            params,
        )
        return [self._row_to_dead_letter_record(row) for row in rows]

    def _native_acquisition_custody_recovery_records(
        self, job_id: str
    ) -> tuple[NativeAcquisitionCustodyRecoveryRecord, ...]:
        """Replay the complete existing event denominator for one custody subject."""
        rows = self._fetchall(
            "SELECT event_id, job_id, event_type, payload_json, created_at "
            "FROM control_job_events WHERE job_id = ? AND event_type = ? ORDER BY event_id",
            (job_id, _NATIVE_CUSTODY_RECOVERY_EVENT),
        )
        records = []
        seen: set[int] = set()
        for row in rows:
            event = self._control_job_lifecycle_event_record_from_row(
                row, expected_job_id=job_id, expected_event_type=_NATIVE_CUSTODY_RECOVERY_EVENT
            )
            value = event.payload
            if value.get("schema_version") == "native_acquisition_custody_recovery.v3":
                record = self._read_interrupted_native_recovery_event(
                    event=event, previous=records[-1] if records else None
                )
                if record.interrupted_attempt in seen:
                    raise ValueError("native_custody_recovery_event_invalid")
                records.append(record)
                seen.add(cast("int", record.interrupted_attempt))
                continue
            failed_attempt = value.get("failed_attempt")
            recovery_attempt = value.get("recovery_attempt")
            head_value = value.get("head")
            draft_requested = value.get("authority_purpose") == _NATIVE_DRAFT_RECOVERY_PURPOSE
            if (
                (
                    value.get("schema_version"),
                    value.get("authority_purpose"),
                )
                not in (
                    ("native_acquisition_custody_recovery.v1", "historical_custody_only"),
                    ("native_acquisition_custody_recovery.v2", _NATIVE_DRAFT_RECOVERY_PURPOSE),
                )
                or value.get("state") != "pending"
                or value.get("job_id") != job_id
                or type(failed_attempt) is not int
                or failed_attempt < 1
                or failed_attempt in seen
                or type(recovery_attempt) is not int
                or recovery_attempt != failed_attempt + 1
                or not isinstance(head_value, dict)
                or not _is_sha256_ref(value.get("payload_ref"))
                or not all(
                    _is_sha256_ref(value.get(name))
                    for name in ("request_sha256", "permission_sha256", "resource_digest")
                )
            ):
                raise ValueError("native_custody_recovery_event_invalid")
            head = self._row_to_acquisition_action_head(head_value)
            selected = ArtifactRef.model_validate(value.get("head_ref"))
            if (
                head.job_id != job_id
                or head.receipt_phase not in {"outcome_selected", "world_committed_reentry_pending"}
                or selected.kind != "runtime_quality.acquisition_route_phase_receipt"
                or selected.media_type != "application/json"
                or selected.manifest_profile_sha256 is None
                or str(selected.artifact_id) != head.receipt_ref
                or selected.manifest_profile_sha256 != head.receipt_manifest_profile_sha256
                or head.receipt_sha256 != head.receipt_ref
                or self.get_acquisition_action_head_by_receipt(
                    tenant_id=head.tenant_id,
                    cell_id=head.cell_id,
                    run_id=head.run_id,
                    source_job_id=head.source_job_id,
                    route_id=head.route_id,
                    action_generation=head.action_generation,
                    receipt_ref=head.receipt_ref,
                )
                != head
            ):
                raise ValueError("native_custody_recovery_head_invalid")
            scope = _control_job_execution_scope_from_event(value)
            failed = value.get("failed_event")
            prior_job = value.get("failed_job")
            dlq = value.get("dead_letter")
            if (
                scope.status != "established"
                or (scope.tenant_id, scope.cell_id) != (head.tenant_id, head.cell_id)
                or not isinstance(failed, dict)
                or not isinstance(prior_job, dict)
                or not isinstance(dlq, dict)
                or prior_job.get("job_id") != job_id
                or prior_job.get("state") != "failed"
                or prior_job.get("attempt") != failed_attempt
                or prior_job.get("payload_ref") != value["payload_ref"]
                or prior_job.get("submitted_by") != scope.actor_subject
                or dlq.get("job_id") != job_id
                or dlq.get("attempt") != failed_attempt
            ):
                raise ValueError("native_custody_recovery_failed_subject_invalid")
            source_row = self._fetchone(
                "SELECT event_id, job_id, event_type, payload_json, created_at "
                "FROM control_job_events WHERE job_id = ? AND event_id = ?",
                (job_id, failed.get("event_id")),
            )
            if source_row is None:
                raise ValueError("native_custody_recovery_failure_missing")
            source = self._control_job_lifecycle_event_record_from_row(
                source_row, expected_job_id=job_id, expected_event_type="job_failed"
            )
            if (
                source.event_id >= event.event_id
                or source.payload.get("attempt") != failed_attempt
                or failed
                != {
                    "event_id": source.event_id,
                    "payload_sha256": source.payload_sha256,
                    "payload": source.payload,
                    "created_at": source.created_at.isoformat(),
                }
            ):
                raise ValueError("native_custody_recovery_failure_changed")
            draft = None
            draft_lease_started_at = None
            approval_expires_at = None
            if draft_requested:
                from polisyos.runtime.quality.native_settled_draft import NativeSettledDraftRecovery

                draft = NativeSettledDraftRecovery.model_validate(value.get("settled_draft"))
                approval_expires_at = value.get("approval_expires_at")
                running = self._native_draft_failed_lease(
                    job_id=job_id, failure=source, failed_attempt=failed_attempt
                )
                if (
                    head.receipt_phase != "world_committed_reentry_pending"
                    or type(approval_expires_at) is not int
                    or approval_expires_at <= event.created_at.timestamp()
                    or value.get("failed_lease_event_id") != running.event_id
                ):
                    raise ValueError("native_settled_draft_recovery_event_invalid")
                draft_lease_started_at = running.created_at
            elif any(
                field in value
                for field in ("settled_draft", "approval_expires_at", "failed_lease_event_id")
            ):
                raise ValueError("native_custody_recovery_unexpected_draft")
            outbox = self.get_outbox_topic_event(
                topic="control.job.custody_recovery_requested",
                event_key=f"{job_id}:custody_recovery:{failed_attempt}",
                job_id=job_id,
            )
            if (
                outbox is None
                or outbox.run_id != head.run_id
                or not _json_values_equal_strict(
                    outbox.payload,
                    self._native_recovery_outbox_payload(value, event.payload_sha256),
                )
            ):
                raise ValueError("native_custody_recovery_event_outbox_mismatch")
            records.append(
                NativeAcquisitionCustodyRecoveryRecord(
                    event=event,
                    failed_attempt=failed_attempt,
                    recovery_attempt=recovery_attempt,
                    head=head,
                    payload_ref=value["payload_ref"],
                    execution_scope=scope,
                    settled_draft=draft,
                    failed_lease_started_at=draft_lease_started_at,
                    approval_expires_at=approval_expires_at,
                )
            )
            seen.add(failed_attempt)
        return tuple(records)

    def _read_interrupted_native_recovery_event(
        self,
        *,
        event: _ControlJobLifecycleSourceEventRecord,
        previous: NativeAcquisitionCustodyRecoveryRecord | None,
    ) -> NativeAcquisitionCustodyRecoveryRecord:
        """Reopen an interrupted-lease request and its exact v2 predecessor."""
        from polisyos.runtime.quality.native_settled_draft import NativeSettledN4Recovery

        value = event.payload
        expected_fields = {
            "schema_version",
            "authority_purpose",
            "state",
            "job_id",
            "interrupted_attempt",
            "recovery_attempt",
            "payload_ref",
            "head",
            "head_ref",
            "execution_scope",
            "request_sha256",
            "permission_sha256",
            "resource_digest",
            "approval_expires_at",
            "interrupted_job",
            "interrupted_progress",
            "interrupted_running_event",
            "n4_recovery",
        }
        interrupted_attempt = value.get("interrupted_attempt")
        if (
            set(value) != expected_fields
            or value.get("schema_version") != "native_acquisition_custody_recovery.v3"
            or value.get("authority_purpose") != _NATIVE_N4_RECOVERY_PURPOSE
            or value.get("state") != "pending"
            or value.get("job_id") != event.job_id
            or type(interrupted_attempt) is not int
            or interrupted_attempt < 1
            or type(value.get("recovery_attempt")) is not int
            or value["recovery_attempt"] != interrupted_attempt + 1
            or type(value.get("approval_expires_at")) is not int
            or value["approval_expires_at"] <= event.created_at.timestamp()
            or not isinstance(value.get("head"), dict)
            or not _is_sha256_ref(value.get("payload_ref"))
            or not all(
                _is_sha256_ref(value.get(name))
                for name in ("request_sha256", "permission_sha256", "resource_digest")
            )
        ):
            raise ValueError("native_interrupted_custody_event_invalid")
        selected = NativeSettledN4Recovery.model_validate(value.get("n4_recovery"))
        head = self._row_to_acquisition_action_head(value["head"])
        head_ref = ArtifactRef.model_validate(value.get("head_ref"))
        scope = _control_job_execution_scope_from_event(value)
        expected_head = dict(vars(head))
        expected_head["created_at"] = _iso(head.created_at)
        if (
            head.job_id != event.job_id
            or head.receipt_phase != "world_committed_reentry_pending"
            or head.recovery_state != "reentry_recovery_required"
            or head_ref.kind != "runtime_quality.acquisition_route_phase_receipt"
            or head_ref.media_type != "application/json"
            or head_ref.manifest_profile_sha256 is None
            or str(head_ref.artifact_id) != head.receipt_ref
            or head_ref.manifest_profile_sha256 != head.receipt_manifest_profile_sha256
            or head.receipt_sha256 != head.receipt_ref
            or not _json_values_equal_strict(value["head"], expected_head)
            or self.get_acquisition_action_head_by_receipt(
                tenant_id=head.tenant_id,
                cell_id=head.cell_id,
                run_id=head.run_id,
                source_job_id=head.source_job_id,
                route_id=head.route_id,
                action_generation=head.action_generation,
                receipt_ref=head.receipt_ref,
            )
            != head
            or scope.status != "established"
            or not scope.actor_authenticated
            or (scope.tenant_id, scope.cell_id) != (head.tenant_id, head.cell_id)
            or previous is None
            or previous.event.event_id != selected.prior_recovery_event_id
            or previous.event.payload_sha256 != selected.prior_recovery_event_sha256
            or previous.event.payload.get("schema_version")
            != "native_acquisition_custody_recovery.v2"
            or previous.recovery_attempt != interrupted_attempt
            or previous.head != head
            or previous.payload_ref != value["payload_ref"]
            or previous.execution_scope != scope
            or previous.settled_draft != selected.draft
        ):
            raise ValueError("native_interrupted_custody_predecessor_changed")
        interrupted_job = value.get("interrupted_job")
        recorded_running = value.get("interrupted_running_event")
        if (
            not isinstance(interrupted_job, dict)
            or not isinstance(recorded_running, dict)
            or _native_interrupted_json_row(interrupted_job) != interrupted_job
            or (
                value.get("interrupted_progress") is not None
                and (
                    not isinstance(value["interrupted_progress"], dict)
                    or value["interrupted_progress"].get("job_id") != event.job_id
                    or _native_interrupted_json_row(value["interrupted_progress"])
                    != value["interrupted_progress"]
                )
            )
            or interrupted_job.get("job_id") != event.job_id
            or interrupted_job.get("job_kind") != "acquisition"
            or interrupted_job.get("state") != "running"
            or type(interrupted_job.get("attempt")) is not int
            or interrupted_job.get("attempt") != interrupted_attempt
            or interrupted_job.get("payload_ref") != value["payload_ref"]
            or interrupted_job.get("submitted_by") != scope.actor_subject
            or interrupted_job.get("run_id") != head.run_id
            or interrupted_job.get("finished_at") is not None
            or interrupted_job.get("error_message") is not None
            or not _native_interrupted_matches_prior_job(
                previous.event.payload.get("failed_job"), interrupted_job
            )
            or not isinstance(interrupted_job.get("lease_owner"), str)
            or not interrupted_job["lease_owner"]
        ):
            raise ValueError("native_interrupted_custody_job_invalid")
        expired_at = _parse_dt(interrupted_job.get("lease_expires_at"))
        if expired_at is None or expired_at.tzinfo is None or expired_at > event.created_at:
            raise ValueError("native_interrupted_custody_lease_not_expired")
        row = self._fetchone(
            "SELECT event_id, job_id, event_type, payload_json, created_at FROM control_job_events "
            "WHERE job_id = ? AND event_type = 'job_running' AND event_id < ? "
            "ORDER BY event_id DESC LIMIT 1",
            (event.job_id, event.event_id),
        )
        if row is None:
            raise ValueError("native_interrupted_custody_running_missing")
        running = self._control_job_lifecycle_event_record_from_row(
            row, expected_job_id=event.job_id, expected_event_type="job_running"
        )
        if (
            running.event_id <= previous.event.event_id
            or running.payload.get("state") != "running"
            or type(running.payload.get("attempt")) is not int
            or running.payload.get("attempt") != interrupted_attempt
            or running.payload.get("lease_owner") != interrupted_job["lease_owner"]
            or running.created_at > expired_at
            or previous.approval_expires_at is None
            or running.created_at.timestamp() >= previous.approval_expires_at
            or not _json_values_equal_strict(
                recorded_running,
                {
                    "event_id": running.event_id,
                    "payload_sha256": running.payload_sha256,
                    "payload": running.payload,
                    "created_at": running.created_at.isoformat(),
                },
            )
        ):
            raise ValueError("native_interrupted_custody_running_changed")
        self._require_exclusive_native_lease_interval(
            job_id=event.job_id, running_event=running, end_event_id=event.event_id
        )
        terminal = self._fetchone(
            "SELECT event_id FROM control_job_events WHERE job_id = ? "
            "AND event_type IN ('job_failed', 'job_completed', 'job_cancelled') "
            "AND event_id > ? AND event_id < ? LIMIT 1",
            (event.job_id, running.event_id, event.event_id),
        )
        if terminal is not None:
            raise ValueError("native_interrupted_custody_terminal_already_recorded")
        outbox = self.get_outbox_topic_event(
            topic="control.job.custody_recovery_requested",
            event_key=f"{event.job_id}:custody_interruption:{interrupted_attempt}",
            job_id=event.job_id,
        )
        if (
            outbox is None
            or outbox.run_id != head.run_id
            or not _json_values_equal_strict(
                outbox.payload, self._native_recovery_outbox_payload(value, event.payload_sha256)
            )
        ):
            raise ValueError("native_interrupted_custody_outbox_mismatch")
        return NativeAcquisitionCustodyRecoveryRecord(
            event=event,
            failed_attempt=None,
            recovery_attempt=value["recovery_attempt"],
            head=head,
            payload_ref=value["payload_ref"],
            execution_scope=scope,
            approval_expires_at=value["approval_expires_at"],
            interrupted_attempt=interrupted_attempt,
            n4_recovery=selected,
        )

    @staticmethod
    def _native_recovery_outbox_payload(
        value: dict[str, Any], event_payload_sha256: str | None = None
    ) -> dict[str, Any]:
        if value["authority_purpose"] == _NATIVE_N4_RECOVERY_PURPOSE:
            n4 = value["n4_recovery"]
            return {
                **{
                    name: value[name]
                    for name in (
                        "schema_version",
                        "authority_purpose",
                        "state",
                        "job_id",
                        "interrupted_attempt",
                        "recovery_attempt",
                        "head_ref",
                        "request_sha256",
                    )
                },
                "prior_recovery_event_id": n4["prior_recovery_event_id"],
                "prior_recovery_event_sha256": n4["prior_recovery_event_sha256"],
                "ledger_revision": n4["ledger_revision"],
                "draft_producer_event_id": n4["draft"]["producer_event_id"],
                "draft_response_sha256": hashlib.sha256(
                    n4["draft"]["response_text"].encode()
                ).hexdigest(),
                "occurrences": [
                    {
                        "producer_event_id": item["producer_event_id"],
                        "response_sha256": hashlib.sha256(
                            item["response_text"].encode()
                        ).hexdigest(),
                    }
                    for item in n4["occurrences"]
                ],
                "private_event_sha256": event_payload_sha256
                or (
                    "sha256:"
                    + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
                ),
            }
        if value["authority_purpose"] != _NATIVE_DRAFT_RECOVERY_PURPOSE:
            return value
        draft = value["settled_draft"]
        projection = {
            name: value[name]
            for name in (
                "schema_version",
                "authority_purpose",
                "state",
                "job_id",
                "failed_attempt",
                "recovery_attempt",
                "head_ref",
                "request_sha256",
            )
        }
        raw_event_hash = event_payload_sha256 or (
            "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        )
        return projection | {
            "producer_event_id": draft["producer_event_id"],
            "ledger_revision": draft["ledger_revision"],
            "response_sha256": hashlib.sha256(draft["response_text"].encode()).hexdigest(),
            "private_event_sha256": raw_event_hash,
        }

    def _native_draft_failed_lease(
        self, *, job_id: str, failure: _ControlJobLifecycleSourceEventRecord, failed_attempt: int
    ) -> _ControlJobLifecycleSourceEventRecord:
        row = self._fetchone(
            "SELECT event_id, job_id, event_type, payload_json, created_at "
            "FROM control_job_events WHERE job_id = ? AND event_type = 'job_running' "
            "AND event_id < ? ORDER BY event_id DESC LIMIT 1",
            (job_id, failure.event_id),
        )
        if row is None:
            raise ValueError("native_settled_draft_failed_lease_missing")
        running = self._control_job_lifecycle_event_record_from_row(
            row, expected_job_id=job_id, expected_event_type="job_running"
        )
        if (
            running.payload.get("attempt") != failed_attempt
            or running.payload.get("lease_owner") != failure.payload.get("lease_owner")
            or failure.payload.get("error_message") != "reentry_recovery_required"
            or running.created_at > failure.created_at
        ):
            raise ValueError("native_settled_draft_failed_lease_mismatch")
        self._require_exclusive_native_draft_lease(
            job_id=job_id,
            running_event=running,
            failure_event=failure,
        )
        return running

    def _require_exclusive_native_draft_lease(
        self,
        *,
        job_id: str,
        running_event: _ControlJobLifecycleSourceEventRecord,
        failure_event: _ControlJobLifecycleSourceEventRecord,
    ) -> None:
        """Exclude other admitted writers of the completed source run in the failed lease."""
        self._require_exclusive_native_lease_interval(
            job_id=job_id, running_event=running_event, end_event_id=failure_event.event_id
        )

    def _require_exclusive_native_lease_interval(
        self,
        *,
        job_id: str,
        running_event: _ControlJobLifecycleSourceEventRecord,
        end_event_id: int | None,
    ) -> None:
        """Reconcile sibling job lifecycles across one selected Native interval."""
        rows = self._fetchall(
            "SELECT e.event_id, j.job_id, e.event_type, e.payload_json, e.created_at, j.attempt "
            "FROM control_jobs j LEFT JOIN control_job_events e ON j.job_id = e.job_id "
            "AND e.event_type IN ('job_running', 'job_failed', 'job_completed', 'job_cancelled') "
            "WHERE j.run_id = (SELECT run_id FROM control_jobs WHERE job_id = ?) "
            "AND j.job_id <> ? ORDER BY e.event_id",
            (job_id, job_id),
        )
        active_prior_leases: dict[str, tuple[int, str]] = {}
        expected_attempts: dict[str, int] = {}
        observed_attempts: dict[str, int] = {}
        for row in rows:
            event_id, target_job_id, event_type, job_attempt = (
                (row["event_id"], row["job_id"], row["event_type"], row["attempt"])
                if isinstance(row, Mapping)
                else (row[0], row[1], row[2], row[5])
            )
            expected_attempts[target_job_id] = job_attempt
            if event_id is None:
                continue
            event = self._control_job_lifecycle_event_record_from_row(
                row, expected_job_id=target_job_id, expected_event_type=event_type
            )
            if event.payload.get("state") != event_type.removeprefix("job_"):
                raise ValueError("native_settled_draft_sibling_lifecycle_changed")
            attempt, lease_owner = event.payload.get("attempt"), event.payload.get("lease_owner")
            if event_type == "job_running":
                if (
                    type(attempt) is not int
                    or attempt != observed_attempts.get(target_job_id, 0) + 1
                    or not isinstance(lease_owner, str)
                    or not lease_owner
                ):
                    raise ValueError("native_settled_draft_sibling_lifecycle_changed")
                observed_attempts[target_job_id] = attempt
                if event.event_id < running_event.event_id:
                    active_prior_leases[target_job_id] = (attempt, lease_owner)
                elif end_event_id is None or event.event_id < end_event_id:
                    raise ValueError("native_settled_draft_concurrent_source_job")
            elif event.event_id < running_event.event_id and event_type != "job_cancelled":
                if active_prior_leases.get(target_job_id) != (attempt, lease_owner):
                    raise ValueError("native_settled_draft_sibling_lifecycle_changed")
                del active_prior_leases[target_job_id]
        if any(observed_attempts.get(job, 0) != count for job, count in expected_attempts.items()):
            raise ValueError("native_settled_draft_sibling_lifecycle_incomplete")
        if active_prior_leases:
            raise ValueError("native_settled_draft_concurrent_source_job")

    def settle_candidate_experiment_terminal_custody(
        self,
        *,
        expected_job: ControlJobRecord,
        expected_head: AcquisitionActionHeadRecord,
        terminal: AcquisitionCandidateExperimentTerminalReceipt,
        terminal_ref: ArtifactRef,
        terminal_event_id: str,
        frontier_cas: AcquisitionEvaluationFrontierCAS,
        actor_subject: str,
        resource_digest: str,
        authority_expires_at: int,
        step_up_sha256: str,
    ) -> AcquisitionActionHeadRecord:
        """Select a verified Scientific orphan and complete the same failed job.

        The trusted request owner supplies the verified terminal, its frontier
        replacement and the exact consumed Step-Up proof. SQL rechecks the
        failed attempt, current predecessor and deadline. The private lease
        and the custody, terminal and completion writes commit together.
        """
        from polisyos.core.canon import CanonSpec, to_canonical_bytes
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionCandidateExperimentTerminalReceipt,
        )

        if self._job_execution_fence.get() is not None:
            raise ControlJobExecutionAdmissionError("candidate_terminal_custody_request_required")
        _validate_acquisition_evaluation_frontier_cas(frontier_cas, require_replacement=True)
        replacement = frontier_cas.replacement
        if (
            type(expected_job) is not ControlJobRecord
            or type(expected_head) is not AcquisitionActionHeadRecord
            or type(terminal) is not AcquisitionCandidateExperimentTerminalReceipt
            or type(terminal_ref) is not ArtifactRef
            or terminal_ref.kind != "runtime_quality.acquisition_route_loop_receipt"
            or terminal_ref.media_type != "application/json"
            or not _is_sha256_ref(terminal_ref.manifest_profile_sha256)
            or expected_head.receipt_phase != "candidate_input_reentry_pending"
            or expected_head.recovery_state != "reentry_recovery_required"
            or not _is_sha256_ref(expected_head.receipt_manifest_profile_sha256)
            or expected_job.kind != "acquisition"
            or expected_job.state != "failed"
            or expected_job.attempt < 1
            or expected_job.payload_ref is None
            or expected_job.job_id != expected_head.job_id
            or expected_job.run_id != expected_head.run_id
            or type(actor_subject) is not str
            or not actor_subject.strip()
            or not _is_sha256_ref(resource_digest)
            or not _is_sha256_ref(step_up_sha256)
            or type(authority_expires_at) is not int
            or authority_expires_at <= 0
            or replacement is None
        ):
            raise ValueError("candidate_terminal_custody_subject_invalid")

        terminal_digest = hashlib.sha256(
            to_canonical_bytes(terminal.model_dump(mode="json"), CanonSpec(forbid_floats=False))
        ).hexdigest()
        if str(terminal_ref.artifact_id) != f"sha256:{terminal_digest}":
            raise ValueError("candidate_terminal_custody_terminal_content_mismatch")
        if (
            terminal.terminal_outcome != "candidate_reentry_completed"
            or terminal.predecessor_receipt_ref != expected_head.receipt_ref
            or any(
                getattr(terminal, name) != getattr(expected_head, name)
                for name in (
                    "tenant_id",
                    "cell_id",
                    "run_id",
                    "source_job_id",
                    "route_id",
                    "job_id",
                    "action_generation",
                )
            )
            or terminal.selected_evaluation is None
            or terminal.selected_evaluation.evaluation_job_id != expected_job.job_id
            or terminal.selected_evaluation_witness_ref is None
            or terminal.selected_basis_ref is None
            or terminal.evaluation_decision_ref is None
            or replacement.selected_evaluation_witness_ref
            != str(terminal.selected_evaluation_witness_ref.artifact_id)
            or replacement.basis_ref != str(terminal.selected_basis_ref.artifact_id)
            or replacement.decision_ref != str(terminal.evaluation_decision_ref.artifact_id)
        ):
            raise ValueError("candidate_terminal_custody_subject_invalid")
        if frontier_cas.key != AcquisitionEvaluationFrontierKey(
            tenant_id=terminal.tenant_id,
            cell_id=terminal.cell_id,
            source_job_id=terminal.source_job_id,
            design_problem_ref=terminal.policy_scope.design_problem_ref,
            candidate_id=terminal.policy_scope.candidate_id,
        ):
            raise ValueError("candidate_terminal_custody_frontier_subject_mismatch")

        return self._settle_terminal_custody_transaction(
            expected_job=expected_job,
            expected_head=expected_head,
            terminal_ref=terminal_ref,
            terminal_event_id=terminal_event_id,
            frontier_cas=frontier_cas,
            actor_subject=actor_subject,
            resource_digest=resource_digest,
            authority_expires_at=authority_expires_at,
            step_up_sha256=step_up_sha256,
            mode="candidate_experiment",
            prepared_event=None,
            terminal=terminal,
            reentry_ref=None,
            selected_n5_execution_ref=None,
        )

    def settle_candidate_model_revision_terminal_custody(
        self,
        *,
        expected_job: ControlJobRecord,
        expected_head: AcquisitionActionHeadRecord,
        terminal: AcquisitionRouteLoopReceiptV2,
        terminal_ref: ArtifactRef,
        frontier_cas: AcquisitionEvaluationFrontierCAS,
        prepared_event: _PreparedDiagnosticEvent,
        reentry_ref: ArtifactRef,
        selected_n5_execution_ref: ArtifactRef,
        actor_subject: str,
        resource_digest: str,
        authority_expires_at: int,
        step_up_sha256: str,
    ) -> AcquisitionActionHeadRecord:
        """Select one verified ordinary V2 terminal in the failed-job transaction.

        The route owner verifies the immutable terminal and its source evidence
        before this request. SQL binds its selected event, frontier replacement,
        failed attempt and current legacy head, then publishes all effects at
        one transaction boundary.
        """
        from polisyos.core.canon import CanonSpec, to_canonical_bytes
        from polisyos.runtime.http.services.control.artifacts import (
            authority_artifact_cas_write_dedupe_key,
        )
        from polisyos.runtime.http.services.control.run_lifecycle import (
            _acquisition_route_receipt_inputs,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionRouteLoopReceiptV2,
        )

        if self._job_execution_fence.get() is not None:
            raise ControlJobExecutionAdmissionError("ordinary_terminal_custody_request_required")
        _validate_acquisition_evaluation_frontier_cas(frontier_cas, require_replacement=True)
        replacement = frontier_cas.replacement
        if (
            type(expected_job) is not ControlJobRecord
            or type(expected_head) is not AcquisitionActionHeadRecord
            or type(terminal) is not AcquisitionRouteLoopReceiptV2
            or type(terminal_ref) is not ArtifactRef
            or terminal_ref.kind != "runtime_quality.acquisition_route_loop_receipt"
            or terminal_ref.media_type != "application/json"
            or not _is_sha256_ref(terminal_ref.manifest_profile_sha256)
            or type(prepared_event) is not _PreparedDiagnosticEvent
            or type(reentry_ref) is not ArtifactRef
            or reentry_ref.kind != "runtime_quality.acquisition_overlay_reentry_receipt"
            or reentry_ref.media_type != "application/json"
            or not _is_sha256_ref(reentry_ref.manifest_profile_sha256)
            or type(selected_n5_execution_ref) is not ArtifactRef
            or selected_n5_execution_ref.kind != "runtime.quality.candidate_simulation_execution"
            or selected_n5_execution_ref.media_type != "application/json"
            or not _is_sha256_ref(selected_n5_execution_ref.manifest_profile_sha256)
            or expected_head.receipt_phase != "world_committed_reentry_pending"
            or expected_head.recovery_state != "reentry_recovery_required"
            or expected_head.receipt_manifest_profile_sha256 is not None
            or expected_job.kind != "acquisition"
            or expected_job.state != "failed"
            or expected_job.attempt < 1
            or expected_job.payload_ref is None
            or expected_job.job_id != expected_head.job_id
            or expected_job.run_id != expected_head.run_id
            or type(actor_subject) is not str
            or not actor_subject.strip()
            or not _is_sha256_ref(resource_digest)
            or not _is_sha256_ref(step_up_sha256)
            or type(authority_expires_at) is not int
            or authority_expires_at <= 0
            or frontier_cas.expected_revision < 1
            or replacement is None
        ):
            raise ValueError("ordinary_terminal_custody_subject_invalid")

        selected = terminal.selected_evaluation
        terminal_digest = hashlib.sha256(
            to_canonical_bytes(terminal.model_dump(mode="json"), CanonSpec(forbid_floats=False))
        ).hexdigest()
        terminal_id = str(terminal_ref.artifact_id)
        expected_inputs = _acquisition_route_receipt_inputs(terminal)
        event, payload = prepared_event.publication_values()
        expected_event_id = (
            f"evt_acquisition_{expected_head.action_generation}_loop_terminal_{terminal_digest}"
        )
        if (
            terminal.terminal_outcome != "reentry_completed"
            or (terminal.tenant_id, terminal.cell_id, terminal.run_id, terminal.source_job_id)
            != (
                expected_head.tenant_id,
                expected_head.cell_id,
                expected_head.run_id,
                expected_head.source_job_id,
            )
            or (terminal.route_id, terminal.action_generation, terminal.job_id)
            != (
                expected_head.route_id,
                expected_head.action_generation,
                expected_head.job_id,
            )
            or terminal.predecessor_receipt_ref != expected_head.receipt_ref
            or terminal.reentry_receipt_ref != str(reentry_ref.artifact_id)
            or selected is None
            or selected.evaluation_job_id != expected_job.job_id
            or selected.n5_execution_ref != selected_n5_execution_ref
            or selected.basis_ref != terminal.selected_basis_ref
            or terminal.selected_evaluation_witness_ref != selected_n5_execution_ref
            or (
                frontier_cas.key.tenant_id,
                frontier_cas.key.cell_id,
                frontier_cas.key.source_job_id,
            )
            != (
                expected_head.tenant_id,
                expected_head.cell_id,
                expected_head.source_job_id,
            )
            or replacement.selected_evaluation_witness_ref
            != str(selected_n5_execution_ref.artifact_id)
            or replacement.basis_ref != str(terminal.selected_basis_ref.artifact_id)
            or replacement.decision_ref != str(terminal.evaluation_decision_ref.artifact_id)
            or frontier_cas.key.design_problem_ref != selected.design_problem_ref
            or frontier_cas.key.candidate_id != selected.candidate_id
            or terminal_id != f"sha256:{terminal_digest}"
            or event.event_id != expected_event_id
            or event.event_time != terminal.generated_at
            or event.event_source != "polisyos.runtime.quality.acquisition_route_loop"
            or event.event_type != "polisyos.runtime.acquisition.route_loop.v2"
            or event.event_subject
            != f"run/{expected_job.run_id}/job/{expected_job.job_id}/acquisition/terminal"
            or (event.tenant_id, event.cell_id, event.run_id, event.job_id)
            != (
                expected_head.tenant_id,
                expected_head.cell_id,
                expected_job.run_id,
                expected_job.job_id,
            )
            or event.producer_component != "polisyos.runtime.acquisition_route_loop"
            or event.producer_version != "2026.08.28+ds15-c02"
            or event.execution_profile != "governed"
            or event.phase != "acquisition_route_loop"
            or event.trace_id != f"trace-{expected_job.job_id}"
            or event.span_id != "span-terminal"
            or event.parent_span_id is not None
            or event.state_before != "world_committed_reentry_pending"
            or event.state_after != "terminal"
            or event.blocking_status != "non_blocking"
            or event.redaction_policy_ref is not None
            or event.duplicate_of is not None
            or event.dedupe_key
            != authority_artifact_cas_write_dedupe_key(
                job_id=expected_job.job_id,
                phase="acquisition_route_loop",
                evidence_id=terminal.receipt_id,
            )
            or event.payload_ref != terminal_id
            or prepared_event.payload_ref != terminal_id
            or prepared_event.payload_sha256 is not None
            or prepared_event.inline_payload
            or payload is not None
            or event.artifact_refs != (terminal_id,)
            or event.input_refs != expected_inputs
        ):
            raise ValueError("ordinary_terminal_custody_event_binding_invalid")

        return self._settle_terminal_custody_transaction(
            expected_job=expected_job,
            expected_head=expected_head,
            terminal_ref=terminal_ref,
            terminal_event_id=event.event_id,
            frontier_cas=frontier_cas,
            actor_subject=actor_subject,
            resource_digest=resource_digest,
            authority_expires_at=authority_expires_at,
            step_up_sha256=step_up_sha256,
            mode="ordinary_model_revision",
            prepared_event=prepared_event,
            terminal=terminal,
            reentry_ref=reentry_ref,
            selected_n5_execution_ref=selected_n5_execution_ref,
        )

    def settle_candidate_experiment_reentry_custody(
        self,
        *,
        expected_job: ControlJobRecord,
        expected_head: AcquisitionActionHeadRecord,
        prepared: PreparedCandidateExperimentReentryCustody,
        actor_subject: str,
        resource_digest: str,
        authority_expires_at: int,
        step_up_sha256: str,
        verify_precommit: Callable[[], None],
    ) -> AcquisitionActionHeadRecord:
        """Settle a held blocked experiment without a numerical frontier."""
        from polisyos.core.canon import CanonSpec, to_canonical_bytes
        from polisyos.runtime.quality.acquisition_evaluation_dispatch import (
            PreparedCandidateExperimentReentryCustody,
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionCandidateExperimentTerminalReceipt,
        )

        if self._job_execution_fence.get() is not None:
            raise ControlJobExecutionAdmissionError("candidate_terminal_custody_request_required")
        if type(prepared) is not PreparedCandidateExperimentReentryCustody:
            raise ValueError("candidate_reentry_custody_preparation_invalid")
        terminal = prepared.terminal
        frontier = prepared.frontier_cas
        _validate_acquisition_evaluation_frontier_cas(frontier, require_replacement=False)
        if (
            type(expected_job) is not ControlJobRecord
            or expected_job.kind != "acquisition"
            or expected_job.state != "failed"
            or expected_job.error_message != "candidate_experiment_evaluation_recovery_required"
            or expected_job.attempt < 1
            or expected_job.payload_ref is None
            or type(expected_head) is not AcquisitionActionHeadRecord
            or expected_head.job_id != expected_job.job_id
            or expected_head.run_id != expected_job.run_id
            or expected_head.action_generation != 1
            or expected_head.receipt_phase != "candidate_input_reentry_pending"
            or expected_head.recovery_state != "reentry_recovery_required"
            or not _is_sha256_ref(expected_head.receipt_manifest_profile_sha256)
            or type(terminal) is not AcquisitionCandidateExperimentTerminalReceipt
            or terminal.terminal_outcome != "candidate_reentry_completed"
            or terminal.predecessor_receipt_ref != expected_head.receipt_ref
            or terminal.selected_evaluation is not None
            or terminal.current_continuation_ref is not None
            or terminal.candidate_reentry_ref is None
            or terminal.selected_evaluation_witness_ref != terminal.candidate_reentry_ref
            or terminal.selected_basis_ref is None
            or terminal.evaluation_decision_ref is None
            or terminal.quota_interruption_witness_ref is None
            or any(
                getattr(terminal, name) != getattr(expected_head, name)
                for name in (
                    "tenant_id",
                    "cell_id",
                    "run_id",
                    "source_job_id",
                    "route_id",
                    "job_id",
                    "action_generation",
                )
            )
            or type(prepared.terminal_ref) is not ArtifactRef
            or prepared.terminal_ref.kind != "runtime_quality.acquisition_route_loop_receipt"
            or prepared.terminal_ref.media_type != "application/json"
            or not _is_sha256_ref(prepared.terminal_ref.manifest_profile_sha256)
            or type(prepared.terminal_event) is not _PreparedDiagnosticEvent
            or type(prepared.basis_event) is not _PreparedDiagnosticEvent
            or frontier.expected_revision != 0
            or frontier.expected_frontier_ref is not None
            or frontier.replacement is not None
            or frontier.key
            != AcquisitionEvaluationFrontierKey(
                tenant_id=terminal.tenant_id,
                cell_id=terminal.cell_id,
                source_job_id=terminal.source_job_id,
                design_problem_ref=terminal.policy_scope.design_problem_ref,
                candidate_id=terminal.policy_scope.candidate_id,
            )
            or type(actor_subject) is not str
            or not actor_subject.strip()
            or not _is_sha256_ref(resource_digest)
            or not _is_sha256_ref(step_up_sha256)
            or type(authority_expires_at) is not int
            or authority_expires_at <= 0
        ):
            raise ValueError("candidate_reentry_custody_subject_invalid")
        terminal_sha256 = hashlib.sha256(
            to_canonical_bytes(terminal.model_dump(mode="json"), CanonSpec(forbid_floats=False))
        ).hexdigest()
        if str(prepared.terminal_ref.artifact_id) != f"sha256:{terminal_sha256}":
            raise ValueError("candidate_reentry_custody_terminal_content_mismatch")
        terminal_event, _ = prepared.terminal_event.publication_values()
        return self._settle_terminal_custody_transaction(
            expected_job=expected_job,
            expected_head=expected_head,
            terminal_ref=prepared.terminal_ref,
            terminal_event_id=terminal_event.event_id,
            frontier_cas=frontier,
            actor_subject=actor_subject,
            resource_digest=resource_digest,
            authority_expires_at=authority_expires_at,
            step_up_sha256=step_up_sha256,
            mode="candidate_experiment_reentry",
            prepared_event=prepared.terminal_event,
            terminal=terminal,
            reentry_ref=terminal.candidate_reentry_ref,
            selected_n5_execution_ref=None,
            prepared_basis_event=prepared.basis_event,
            verify_precommit=verify_precommit,
        )

    def _settle_terminal_custody_transaction(
        self,
        *,
        expected_job: ControlJobRecord,
        expected_head: AcquisitionActionHeadRecord,
        terminal_ref: ArtifactRef,
        terminal_event_id: str,
        frontier_cas: AcquisitionEvaluationFrontierCAS,
        actor_subject: str,
        resource_digest: str,
        authority_expires_at: int,
        step_up_sha256: str,
        mode: Literal[
            "candidate_experiment", "candidate_experiment_reentry", "ordinary_model_revision"
        ],
        prepared_event: _PreparedDiagnosticEvent | None,
        terminal: AcquisitionRouteLoopReceiptV2
        | AcquisitionCandidateExperimentTerminalReceipt
        | None,
        reentry_ref: ArtifactRef | None,
        selected_n5_execution_ref: ArtifactRef | None,
        prepared_basis_event: _PreparedDiagnosticEvent | None = None,
        verify_precommit: Callable[[], None] | None = None,
    ) -> AcquisitionActionHeadRecord:
        """Share the locked failed-attempt transition while preserving both event contracts."""
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionCandidateExperimentTerminalReceipt,
        )

        reentry_custody = mode == "candidate_experiment_reentry"
        experiment = mode != "ordinary_model_revision"
        replacement = frontier_cas.replacement
        if (replacement is None) != reentry_custody:
            raise ValueError("candidate_terminal_custody_subject_invalid")

        def require_current_authority() -> None:
            _require_candidate_experiment_step_up_fresh(authority_expires_at)

        require_current_authority()
        job_id = expected_job.job_id
        terminal_id = str(terminal_ref.artifact_id)
        if experiment:
            receipt_id = f"{job_id}.candidate-experiment.terminal"
            event_suffix = hashlib.sha256(receipt_id.encode()).hexdigest()[:16]
            if terminal_event_id != (
                f"evt_acquisition_{expected_head.action_generation}_experiment_terminal_{event_suffix}"
            ):
                raise ValueError("candidate_terminal_custody_event_mismatch")
        elif terminal_event_id != (
            f"evt_acquisition_{expected_head.action_generation}_loop_terminal_"
            f"{terminal_id.removeprefix('sha256:')}"
        ):
            raise ValueError("ordinary_terminal_custody_event_binding_invalid")
        with self._job_transaction(commit_admission=require_current_authority):
            self._lock_job_state(job_id)
            job = self.get_job(job_id)
            if (
                job is None
                or job != expected_job
                or job.lease_owner is not None
                or job.lease_expires_at is not None
                or job.finished_at is None
            ):
                raise ControlJobLeaseLostError("candidate_terminal_custody_failed_attempt_changed")
            scope, _ = self._reconcile_control_job_creation_envelope(job)
            if (
                not scope.actor_authenticated
                or scope.status != "established"
                or scope.actor_subject != actor_subject
                or job.submitted_by != actor_subject
                or (scope.tenant_id, scope.cell_id)
                != (expected_head.tenant_id, expected_head.cell_id)
            ):
                raise ControlJobExecutionAdmissionError("candidate_terminal_custody_actor_refused")
            step_up_digest = step_up_sha256.removeprefix("sha256:")
            consumed = self._fetchone(
                "SELECT consumed_at, expires_at FROM runtime_step_up_replays WHERE assertion_digest = ?",
                (step_up_digest,),
            )
            if (
                consumed is None
                or not 0 < int(consumed["consumed_at"]) <= int(_utc_now().timestamp())
                or authority_expires_at > int(consumed["expires_at"])
            ):
                raise ControlJobExecutionAdmissionError(
                    "candidate_terminal_custody_step_up_unbound"
                )

            if mode == "candidate_experiment":
                if replacement is None:
                    raise ValueError("candidate_terminal_custody_new_evaluation_missing")
                events = self.list_diagnostic_events(
                    event_id=terminal_event_id,
                    run_id=expected_head.run_id,
                    job_id=job_id,
                    limit=2,
                )
                if len(events) != 1:
                    raise ValueError("candidate_terminal_custody_event_missing")
                event = events[0].event
                if (
                    event.event_id != terminal_event_id
                    or event.event_source != "polisyos.runtime.quality.acquisition_route_loop"
                    or event.event_type
                    != "polisyos.runtime.acquisition.candidate_experiment_terminal.v1"
                    or event.event_subject != f"run/{job.run_id}/job/{job_id}/acquisition/terminal"
                    or (event.job_id, event.run_id) != (job_id, job.run_id)
                    or event.phase != "acquisition_route_loop"
                    or event.state_before != "candidate_input_reentry_pending"
                    or event.state_after != "terminal"
                    or (event.tenant_id, event.cell_id) != (scope.tenant_id, scope.cell_id)
                    or events[0].payload_ref != terminal_id
                    or event.payload_ref != terminal_id
                    or event.artifact_refs != (terminal_id,)
                    or not {
                        expected_head.receipt_ref,
                        replacement.basis_ref,
                        replacement.decision_ref,
                        replacement.selected_evaluation_witness_ref,
                    }.issubset(event.input_refs)
                ):
                    raise ValueError("candidate_terminal_custody_event_mismatch")

            # Preserve stock lock order: job, candidate frontier, then route
            # source. The check-only frontier CAS takes the shared SQL lock.
            previous = self._advance_acquisition_evaluation_frontier_in_transaction(
                replace(frontier_cas, replacement=None)
            )
            if reentry_custody:
                if previous is not None:
                    raise ValueError("candidate_reentry_custody_frontier_not_absent")
            elif previous is None:
                if mode != "candidate_experiment" or frontier_cas.expected_revision != 0:
                    raise ValueError("candidate_terminal_custody_new_evaluation_missing")
            elif (
                replacement is None
                or previous.selected_evaluation_witness_ref
                == replacement.selected_evaluation_witness_ref
            ):
                raise ValueError("candidate_terminal_custody_new_evaluation_missing")
            self._lock_acquisition_route_source(expected_head.source_job_id)
            heads = self.list_acquisition_action_heads(
                tenant_id=expected_head.tenant_id,
                cell_id=expected_head.cell_id,
                run_id=expected_head.run_id,
                source_job_id=expected_head.source_job_id,
                route_id=expected_head.route_id,
            )
            if not heads or heads[-1] != expected_head:
                raise ValueError("candidate_terminal_custody_head_changed")
            basis_event = None
            basis_id = None
            if reentry_custody:
                from polisyos.runtime.http.services.control.run_lifecycle import (
                    _acquisition_route_receipt_inputs,
                )
                from polisyos.runtime.quality.acquisition_evaluation import (
                    PRODUCER,
                    _candidate_evaluation_role_event_id,
                )

                if (
                    type(terminal) is not AcquisitionCandidateExperimentTerminalReceipt
                    or terminal.selected_basis_ref is None
                    or prepared_event is None
                    or prepared_basis_event is None
                    or verify_precommit is None
                    or reentry_ref is None
                    or self.list_diagnostic_events(event_id=terminal_event_id, limit=1)
                ):
                    raise ValueError("candidate_reentry_custody_event_identity_changed")
                event, payload = prepared_event.publication_values()
                basis_event, basis_payload = prepared_basis_event.publication_values()
                basis_id = str(terminal.selected_basis_ref.artifact_id)
                if (
                    payload is not None
                    or prepared_event.payload_ref != terminal_id
                    or prepared_event.payload_sha256 is not None
                    or prepared_event.inline_payload
                    or event.event_id != terminal_event_id
                    or event.event_source != "polisyos.runtime.quality.acquisition_route_loop"
                    or event.event_type
                    != "polisyos.runtime.acquisition.candidate_experiment_terminal.v1"
                    or event.event_subject != f"run/{job.run_id}/job/{job_id}/acquisition/terminal"
                    or (event.tenant_id, event.cell_id, event.run_id, event.job_id)
                    != (scope.tenant_id, scope.cell_id, job.run_id, job_id)
                    or event.phase != "acquisition_route_loop"
                    or event.state_before != expected_head.receipt_phase
                    or event.state_after != "terminal"
                    or event.event_time != terminal.generated_at
                    or event.payload_ref != terminal_id
                    or event.artifact_refs != (terminal_id,)
                    or event.input_refs != _acquisition_route_receipt_inputs(terminal)
                    or basis_payload is not None
                    or prepared_basis_event.payload_ref != basis_id
                    or prepared_basis_event.payload_sha256 is not None
                    or prepared_basis_event.inline_payload
                    or basis_event.event_id
                    != _candidate_evaluation_role_event_id(
                        terminal.candidate_action_ref, "outcome_basis"
                    )
                    or basis_event.event_source != PRODUCER
                    or basis_event.event_type != "polisyos.runtime.acquisition.evaluation.v1"
                    or (
                        basis_event.tenant_id,
                        basis_event.cell_id,
                        basis_event.run_id,
                        basis_event.job_id,
                    )
                    != (scope.tenant_id, scope.cell_id, job.run_id, expected_head.source_job_id)
                    or basis_event.payload_ref != basis_id
                    or basis_event.artifact_refs != (basis_id,)
                    or basis_event.state_after != "not_established"
                ):
                    raise ValueError("candidate_reentry_custody_event_binding_invalid")
            elif not experiment:
                if (
                    prepared_event is None
                    or terminal is None
                    or reentry_ref is None
                    or selected_n5_execution_ref is None
                    or self.list_diagnostic_events(event_id=terminal_event_id, limit=1)
                ):
                    raise ValueError("ordinary_terminal_custody_event_identity_changed")
                event, payload = prepared_event.publication_values()
                from polisyos.runtime.http.services.control.artifacts import (
                    authority_artifact_cas_write_dedupe_key,
                )
                from polisyos.runtime.http.services.control.run_lifecycle import (
                    _acquisition_route_receipt_inputs,
                )

                if (
                    payload is not None
                    or prepared_event.payload_ref != terminal_id
                    or prepared_event.payload_sha256 is not None
                    or prepared_event.inline_payload
                    or event.event_id != terminal_event_id
                    or event.event_time != terminal.generated_at
                    or event.event_source != "polisyos.runtime.quality.acquisition_route_loop"
                    or event.event_type != "polisyos.runtime.acquisition.route_loop.v2"
                    or event.schema_name != "polisyos.runtime.quality.diagnostic_event"
                    or event.schema_version != "1.0"
                    or event.event_subject != f"run/{job.run_id}/job/{job_id}/acquisition/terminal"
                    or (
                        event.tenant_id,
                        event.cell_id,
                        event.run_id,
                        event.job_id,
                    )
                    != (scope.tenant_id, scope.cell_id, job.run_id, job_id)
                    or event.producer_component != "polisyos.runtime.acquisition_route_loop"
                    or event.producer_version != "2026.08.28+ds15-c02"
                    or event.execution_profile != "governed"
                    or event.trace_id != f"trace-{job_id}"
                    or event.span_id != "span-terminal"
                    or event.parent_span_id is not None
                    or event.phase != "acquisition_route_loop"
                    or event.state_before != expected_head.receipt_phase
                    or event.state_after != "terminal"
                    or event.blocking_status != "non_blocking"
                    or event.redaction_policy_ref is not None
                    or event.duplicate_of is not None
                    or event.dedupe_key
                    != authority_artifact_cas_write_dedupe_key(
                        job_id=job_id,
                        phase="acquisition_route_loop",
                        evidence_id=terminal.receipt_id,
                    )
                    or event.payload_ref != terminal_id
                    or event.artifact_refs != (terminal_id,)
                    or event.input_refs != _acquisition_route_receipt_inputs(terminal)
                    or str(reentry_ref.artifact_id) not in event.input_refs
                    or str(selected_n5_execution_ref.artifact_id) not in event.input_refs
                ):
                    raise ValueError("ordinary_terminal_custody_event_identity_changed")

            failure = self.get_job_terminal_source_event_record(job_id)
            if (
                job.error_message is None
                or failure.event_type != "job_failed"
                or failure.payload.get("state") != "failed"
                or not _json_values_equal_strict(failure.payload.get("attempt"), job.attempt)
                or failure.payload.get("error_message")
                != _job_failure_event_error_message(job.error_message)
            ):
                raise ValueError("candidate_terminal_custody_failure_not_established")
            failure_outbox = self._get_outbox_event_by_key(
                topic=_job_event_topic("job_failed"),
                event_key=f"{job_id}:job_failed:attempt:{job.attempt}",
            ) or self._get_outbox_event_by_key(
                topic=_job_event_topic("job_failed"), event_key=f"{job_id}:job_failed"
            )
            # The independent acknowledgement path can write this row without
            # taking the job lock. Bind its custody snapshot under a row lock.
            lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
            dead_letter = self._fetchone(
                "SELECT * FROM control_dead_letter_jobs WHERE job_id = ?" + lock_suffix,
                (job_id,),
            )
            expected_outbox_identity = _control_job_outbox_identity_envelope(job)
            if (
                failure_outbox is None
                or failure_outbox.job_id != job_id
                or failure_outbox.run_id != job.run_id
                or not _json_values_equal_strict(failure_outbox.payload.get("attempt"), job.attempt)
                or failure_outbox.payload.get("error_message") != failure.payload["error_message"]
                or failure_outbox.payload.get("state") != "failed"
                or not _json_values_equal_strict(
                    {
                        field: failure_outbox.payload[field]
                        for field in expected_outbox_identity
                        if field in failure_outbox.payload
                    },
                    expected_outbox_identity,
                )
                or dead_letter is None
                or dead_letter["attempt"] != job.attempt
                or dead_letter["job_kind"] != job.kind
                or dead_letter["run_id"] != job.run_id
                or dead_letter["pipeline_id"] != job.pipeline_id
                or dead_letter["error_message"] != _job_dead_letter_error_message(job.error_message)
            ):
                raise ValueError("candidate_terminal_custody_failure_history_missing")
            if not _json_values_equal_strict(job.progress, failure_outbox.payload.get("progress")):
                raise ValueError("candidate_terminal_custody_failed_progress_changed")

            require_current_authority()
            if (
                basis_event is not None
                and self.append_diagnostic_event(event=basis_event, payload_ref=basis_id).event
                != basis_event
            ):
                raise ValueError("candidate_reentry_custody_basis_event_changed")
            if mode != "candidate_experiment":
                record = self.append_diagnostic_event(event=event, payload_ref=terminal_id)
                if record.event != event:
                    raise DiagnosticEventContractError(
                        "authority_event_collision",
                        "A terminal retry must match the exact prepared event.",
                        details={"event_id": event.event_id},
                    )
            if verify_precommit is not None:
                verify_precommit()
            attempt = job.attempt + 1
            prior_dead_letter = self._row_to_dead_letter_record(dead_letter)
            custody_event = (
                _CANDIDATE_REENTRY_CUSTODY_EVENT
                if reentry_custody
                else _CANDIDATE_TERMINAL_CUSTODY_EVENT
                if experiment
                else _ORDINARY_TERMINAL_CUSTODY_EVENT
            )
            custody = {
                "schema_version": (
                    "candidate_experiment_reentry_custody.v1"
                    if reentry_custody
                    else "candidate_experiment_terminal_custody.v1"
                    if experiment
                    else "ordinary_acquisition_terminal_custody.v1"
                ),
                "authority_purpose": "historical_terminal_custody_only",
                "job_id": job_id,
                "tenant_id": scope.tenant_id,
                "cell_id": scope.cell_id,
                "actor_subject": actor_subject,
                "failed_attempt": job.attempt,
                "settlement_attempt": attempt,
                "created_payload_ref": job.payload_ref,
                "failed_event_id": failure.event_id,
                "failed_event_payload_sha256": failure.payload_sha256,
                "failed_outbox_event_id": failure_outbox.event_id,
                "failed_progress": job.progress,
                "dead_letter": {
                    "job_id": prior_dead_letter.job_id,
                    "job_kind": prior_dead_letter.kind,
                    "run_id": prior_dead_letter.run_id,
                    "pipeline_id": prior_dead_letter.pipeline_id,
                    "attempt": prior_dead_letter.attempt,
                    "error_message": prior_dead_letter.error_message,
                    "failed_at": _iso(prior_dead_letter.failed_at),
                    "acknowledged_at": (
                        _iso(prior_dead_letter.acknowledged_at)
                        if prior_dead_letter.acknowledged_at is not None
                        else None
                    ),
                    "acknowledged_by": prior_dead_letter.acknowledged_by,
                },
                "pending_receipt_ref": expected_head.receipt_ref,
                "pending_manifest_profile_sha256": expected_head.receipt_manifest_profile_sha256,
                "terminal_ref": terminal_ref.model_dump(mode="json"),
                "terminal_event_id": terminal_event_id,
                "frontier_before_ref": previous.frontier_ref if previous is not None else None,
                "resource_digest": resource_digest,
                "step_up_sha256": step_up_sha256,
                "authority_expires_at": authority_expires_at,
            }
            if reentry_custody and reentry_ref is not None:
                custody["reentry_ref"] = reentry_ref.model_dump(mode="json")
            # This operation-specific outbox key preserves its at-most-once audit record.
            self.enqueue_outbox_event(
                topic=_job_event_topic(custody_event),
                event_key=step_up_sha256,
                job_id=job_id,
                run_id=job.run_id,
                payload=custody,
                require_new=True,
            )
            self.append_event(job_id=job_id, event_type=custody_event, payload=custody)
            if prior_dead_letter.acknowledged_at is None:
                self.acknowledge_dead_letter_job(job_id=job_id, acknowledged_by=actor_subject)
            changed = self._execute(
                "UPDATE control_jobs SET state = 'pending', finished_at = NULL, error_message = NULL "
                "WHERE job_id = ? AND state = 'failed' AND attempt = ? AND payload_ref = ?",
                (job_id, job.attempt, job.payload_ref),
            )
            if changed != 1:
                raise ControlJobLeaseLostError("candidate_terminal_custody_failed_attempt_changed")
            # The complete failed snapshot is retained above. The private lease
            # starts with fresh progress so completion derives its own owner and
            # cannot inherit any attempt-scoped projection from the failure.
            self._upsert_progress_unchecked(
                job_id=job_id,
                progress={
                    "state": "pending",
                    "phase": (
                        "candidate_experiment_terminal_custody"
                        if experiment
                        else "acquisition_model_revision_terminal_custody"
                    ),
                    "authority_purpose": "historical_terminal_custody_only",
                    "failed_attempt": job.attempt,
                },
            )
            worker_id = f"terminal-custody-{uuid.uuid4().hex}"
            self.mark_running(job_id=job_id, worker_id=worker_id)
            with self.job_execution_fence(job_id=job_id, worker_id=worker_id, attempt=attempt):
                head = self.advance_acquisition_action_head(
                    tenant_id=expected_head.tenant_id,
                    cell_id=expected_head.cell_id,
                    run_id=expected_head.run_id,
                    source_job_id=expected_head.source_job_id,
                    route_id=expected_head.route_id,
                    action_generation=expected_head.action_generation,
                    expected_head_generation=expected_head.head_generation,
                    receipt_ref=terminal_id,
                    receipt_sha256=terminal_id,
                    durable_event_id=terminal_event_id,
                    coarse_phase="terminal",
                    receipt_phase="terminal",
                    recovery_state="complete",
                    job_id=job_id,
                    predecessor_receipt_ref=expected_head.receipt_ref,
                    frontier_cas=frontier_cas,
                    receipt_manifest_profile_sha256=terminal_ref.manifest_profile_sha256,
                )
                self.complete_job(
                    job_id=job_id,
                    run_id=job.run_id,
                    progress={
                        "state": "completed",
                        "phase": (
                            "candidate_experiment" if experiment else "acquisition_model_revision"
                        ),
                        "receipt_phase": "terminal",
                        "terminal_outcome": (
                            "candidate_reentry_completed" if experiment else "reentry_completed"
                        ),
                        "terminal_receipt_ref": terminal_id,
                    },
                )
            return head

    def settle_native_model_input_use_result_custody(
        self,
        *,
        expected_job: ControlJobRecord,
        checkpoint: ModelInputUseActionCheckpoint,
        original_running_event_id: int,
        original_failed_event_id: int,
        actor_subject: str,
        resource_digest: str,
        request_body_sha256: str,
        authority_expires_at: int,
        step_up_sha256: str,
        verify_precommit: Callable[[], int],
    ) -> ControlJobRecord:
        """Select a verified Native result without issuing a lease or a new attempt."""
        if self._job_execution_fence.get() is not None:
            raise ControlJobExecutionAdmissionError(
                "native_model_input_use_custody_request_required"
            )
        progress, stage = self._native_model_input_use_custody_progress(checkpoint)
        if (
            type(expected_job) is not ControlJobRecord
            or expected_job.kind != "acquisition"
            or expected_job.state != "failed"
            or expected_job.error_message != _NATIVE_MODEL_INPUT_RESULT_CUSTODY_FAILURE
            or expected_job.attempt < 1
            or expected_job.finished_at is None
            or not _is_sha256_ref(expected_job.payload_ref)
            or not expected_job.run_id
            or type(actor_subject) is not str
            or not actor_subject.strip()
            or not _is_sha256_ref(resource_digest)
            or not _is_sha256_ref(request_body_sha256)
            or not _is_sha256_ref(step_up_sha256)
            or not callable(verify_precommit)
        ):
            raise ValueError("native_model_input_use_custody_subject_invalid")

        def require_current_authority() -> None:
            _require_native_model_input_use_step_up_fresh(authority_expires_at)

        require_current_authority()
        job_id = expected_job.job_id
        with self._job_transaction(commit_admission=require_current_authority):
            self._lock_job_state(job_id)
            job = self.get_job(job_id)
            if (
                job is None
                or job != expected_job
                or job.lease_owner is not None
                or job.lease_expires_at is not None
                or not _json_values_equal_strict(job.progress.get("model_input_use"), stage)
                or {"terminal_receipt_ref", "receipt_phase"} & job.progress.keys()
            ):
                raise ControlJobLeaseLostError("native_model_input_use_custody_failed_cut_changed")
            scope, _ = self._reconcile_control_job_creation_envelope(job)
            if (
                scope.status != "established"
                or not scope.actor_authenticated
                or scope.actor_subject != actor_subject
                or job.submitted_by != actor_subject
            ):
                raise ControlJobExecutionAdmissionError(
                    "native_model_input_use_custody_actor_refused"
                )
            if (
                self._native_model_input_use_custody_resource_digest(
                    job, checkpoint, request_body_sha256
                )
                != resource_digest
            ):
                raise ControlJobExecutionAdmissionError(
                    "native_model_input_use_custody_resource_mismatch"
                )
            running, failure, failed_outbox = self._native_model_input_use_custody_failure_source(
                job=job,
                running_event_id=original_running_event_id,
                failed_event_id=original_failed_event_id,
                original_progress=job.progress,
            )
            if self.get_job_terminal_source_event_record(job_id) != failure:
                raise ControlJobLeaseLostError("native_model_input_use_custody_failed_cut_changed")
            if (
                self._fetchone(
                    "SELECT 1 FROM control_job_events WHERE job_id = ? AND event_type IN (?, ?)",
                    (job_id, "job_completed", _NATIVE_MODEL_INPUT_RESULT_CUSTODY_EVENT),
                )
                is not None
                or self._fetchone(
                    "SELECT 1 FROM control_outbox_events WHERE job_id = ? AND topic IN (?, ?)",
                    (
                        job_id,
                        "control.job.completed",
                        _job_event_topic(_NATIVE_MODEL_INPUT_RESULT_CUSTODY_EVENT),
                    ),
                )
                is not None
                or self._fetchone(
                    "SELECT 1 FROM runtime_acquisition_action_heads WHERE job_id = ?", (job_id,)
                )
                is not None
                or self._fetchone(
                    "SELECT 1 FROM runtime_generic_model_input_evaluation_uses "
                    "WHERE action_job_id = ?",
                    (job_id,),
                )
                is not None
            ):
                raise ValueError("native_model_input_use_custody_terminal_already_selected")
            dead_letter = self._fetchone(
                "SELECT * FROM control_dead_letter_jobs WHERE job_id = ?", (job_id,)
            )
            if (
                dead_letter is None
                or dead_letter["attempt"] != job.attempt
                or dead_letter["job_kind"] != job.kind
                or dead_letter["run_id"] != job.run_id
                or dead_letter["error_message"] != job.error_message
            ):
                raise ValueError("native_model_input_use_custody_failure_history_missing")
            consumed = self._fetchone(
                "SELECT consumed_at, expires_at FROM runtime_step_up_replays "
                "WHERE assertion_digest = ?",
                (step_up_sha256.removeprefix("sha256:"),),
            )
            if (
                consumed is None
                or not int(failure.created_at.timestamp())
                <= int(consumed["consumed_at"])
                <= int(_utc_now().timestamp())
                or authority_expires_at > int(consumed["expires_at"])
            ):
                raise ControlJobExecutionAdmissionError(
                    "native_model_input_use_custody_step_up_unbound"
                )

            original_work_cut_revision = verify_precommit()
            if type(original_work_cut_revision) is not int or original_work_cut_revision <= 0:
                raise ValueError("native_model_input_use_custody_work_cut_invalid")
            require_current_authority()
            marker = self._native_model_input_use_custody_payload(
                job=job,
                scope=scope,
                running=running,
                failure=failure,
                failed_outbox=failed_outbox,
                original_progress=job.progress,
                checkpoint=checkpoint,
                original_work_cut_revision=original_work_cut_revision,
                resource_digest=resource_digest,
                request_body_sha256=request_body_sha256,
                step_up_sha256=step_up_sha256,
                authority_expires_at=authority_expires_at,
            )
            self.enqueue_outbox_event(
                topic=_job_event_topic(_NATIVE_MODEL_INPUT_RESULT_CUSTODY_EVENT),
                event_key=step_up_sha256,
                job_id=job_id,
                run_id=job.run_id,
                payload=marker,
                require_new=True,
            )
            self.append_event(
                job_id=job_id, event_type=_NATIVE_MODEL_INPUT_RESULT_CUSTODY_EVENT, payload=marker
            )
            marker_event = self._read_native_model_input_use_result_custody_marker(job_id)
            if marker_event is None or not _json_values_equal_strict(marker_event.payload, marker):
                raise ValueError("native_model_input_use_custody_marker_changed")
            changed = self._execute(
                "UPDATE control_jobs SET state = 'completed', finished_at = ?, error_message = NULL "
                "WHERE job_id = ? AND state = 'failed' AND attempt = ? AND payload_ref = ? "
                "AND lease_owner IS NULL AND lease_expires_at IS NULL",
                (_iso(_utc_now()), job_id, job.attempt, job.payload_ref),
            )
            self._require_fenced_write(job_id=job_id, fence=None, affected_rows=changed)
            self._upsert_progress_unchecked(job_id=job_id, progress=progress)
            completed = self.get_job(job_id)
            if (
                completed is None
                or completed.state != "completed"
                or completed.attempt != job.attempt
            ):
                raise ControlJobLeaseLostError("native_model_input_use_custody_completion_changed")
            completion_payload = {
                "state": "completed",
                "attempt": job.attempt,
                "lease_owner": running.payload["lease_owner"],
                "native_result_custody_event_id": marker_event.event_id,
            }
            self.append_event(job_id=job_id, event_type="job_completed", payload=completion_payload)
            self._emit_job_outbox_event(
                record=completed,
                event_type="job_completed",
                payload={**completion_payload, "progress": progress},
            )
            if self.get_native_model_input_use_result_custody_event(job_id) != marker_event:
                raise ValueError("native_model_input_use_custody_marker_changed")
            return completed

    @staticmethod
    def _native_model_input_use_custody_progress(
        checkpoint: ModelInputUseActionCheckpoint,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        from .model_input_successor_action import (
            ModelInputUseActionCheckpoint,
            model_input_use_terminal_progress,
        )

        if (
            type(checkpoint) is not ModelInputUseActionCheckpoint
            or ModelInputUseActionCheckpoint.model_validate_json(checkpoint.model_dump_json())
            != checkpoint
            or checkpoint.schema_version is not None
            or checkpoint.execution_ref is None
            or checkpoint.result_ref is None
            or checkpoint.result_ref.kind != "polisyos.runtime.joint_simulation_result"
            or checkpoint.result_ref.media_type != "application/json"
        ):
            raise ValueError("native_model_input_use_custody_checkpoint_invalid")
        stage = ModelInputUseActionCheckpoint(
            phase_ref=checkpoint.phase_ref, semantic_successor_ref=checkpoint.semantic_successor_ref
        )
        return (
            {"state": "completed", **model_input_use_terminal_progress(checkpoint)},
            stage.model_dump(mode="json", exclude_none=True),
        )

    def _native_model_input_use_custody_failure_source(
        self,
        *,
        job: ControlJobRecord,
        running_event_id: int,
        failed_event_id: int,
        original_progress: dict[str, Any],
    ) -> tuple[
        _ControlJobLifecycleSourceEventRecord,
        _ControlJobLifecycleSourceEventRecord,
        ControlOutboxRecord,
    ]:
        running = self._latest_control_job_lifecycle_event_record(
            job_id=job.job_id, event_type="job_running"
        )
        failure = self._latest_control_job_lifecycle_event_record(
            job_id=job.job_id, event_type="job_failed"
        )
        worker = running.payload.get("lease_owner")
        if (
            type(running_event_id) is not int
            or type(failed_event_id) is not int
            or running.event_id != running_event_id
            or failure.event_id != failed_event_id
            or running.event_id >= failure.event_id
            or running.created_at > failure.created_at
            or type(worker) is not str
            or not worker
            or running.payload.get("state") != "running"
            or not _json_values_equal_strict(running.payload.get("attempt"), job.attempt)
            or not _json_values_equal_strict(
                failure.payload,
                {
                    "state": "failed",
                    "lease_owner": worker,
                    "attempt": job.attempt,
                    "error_message": _NATIVE_MODEL_INPUT_RESULT_CUSTODY_FAILURE,
                },
            )
        ):
            raise ValueError("native_model_input_use_custody_lifecycle_mismatch")
        running_outbox = self._get_outbox_event_by_key(
            topic="control.job.running", event_key=f"{job.job_id}:job_running:attempt:{job.attempt}"
        ) or self._get_outbox_event_by_key(
            topic="control.job.running", event_key=f"{job.job_id}:job_running"
        )
        if (
            running_outbox is None
            or (running_outbox.job_id, running_outbox.run_id) != (job.job_id, job.run_id)
            or not _json_values_equal_strict(
                running_outbox.payload,
                {**_control_job_outbox_identity_envelope(job), **running.payload},
            )
        ):
            raise ValueError("native_model_input_use_custody_running_outbox_mismatch")
        outbox = self._get_outbox_event_by_key(
            topic="control.job.failed", event_key=f"{job.job_id}:job_failed:attempt:{job.attempt}"
        ) or self._get_outbox_event_by_key(
            topic="control.job.failed", event_key=f"{job.job_id}:job_failed"
        )
        if (
            outbox is None
            or (outbox.job_id, outbox.run_id) != (job.job_id, job.run_id)
            or not _json_values_equal_strict(
                outbox.payload,
                {
                    **_control_job_outbox_identity_envelope(job),
                    **failure.payload,
                    "progress": original_progress,
                },
            )
        ):
            raise ValueError("native_model_input_use_custody_failure_outbox_mismatch")
        return running, failure, outbox

    @staticmethod
    def _native_model_input_use_custody_resource_digest(
        job: ControlJobRecord, checkpoint: ModelInputUseActionCheckpoint, body_sha256: str
    ) -> str:
        from .acquisition_action_service import NativeModelInputUseTerminalCustodyRequest
        from .acquisition_admission_bundle import (
            native_model_input_use_terminal_custody_resource_digest,
        )

        if not job.run_id or checkpoint.execution_ref is None:
            raise ValueError("native_model_input_use_custody_resource_missing")
        request = NativeModelInputUseTerminalCustodyRequest(
            run_id=job.run_id,
            job_id=job.job_id,
            failed_attempt=job.attempt,
            phase_ref=checkpoint.phase_ref,
            semantic_successor_ref=checkpoint.semantic_successor_ref,
            execution_ref=checkpoint.execution_ref,
        )
        return native_model_input_use_terminal_custody_resource_digest(
            request, body_sha256=body_sha256
        )

    @staticmethod
    def _native_model_input_use_custody_payload(
        *,
        job: ControlJobRecord,
        scope: ControlJobExecutionScope,
        running: _ControlJobLifecycleSourceEventRecord,
        failure: _ControlJobLifecycleSourceEventRecord,
        failed_outbox: ControlOutboxRecord,
        original_progress: dict[str, Any],
        checkpoint: ModelInputUseActionCheckpoint,
        original_work_cut_revision: int,
        resource_digest: str,
        request_body_sha256: str,
        step_up_sha256: str,
        authority_expires_at: int,
    ) -> dict[str, Any]:
        return {
            "schema_version": "native_model_input_use_result_custody.v1",
            "authority_purpose": "historical_terminal_custody_only",
            "job_id": job.job_id,
            "run_id": job.run_id,
            "tenant_id": scope.tenant_id,
            "cell_id": scope.cell_id,
            "actor_subject": scope.actor_subject,
            "failed_attempt": job.attempt,
            "original_worker_id": running.payload["lease_owner"],
            "created_payload_ref": job.payload_ref,
            "original_running_event_id": running.event_id,
            "original_running_event_payload_sha256": running.payload_sha256,
            "original_running_at": running.created_at.isoformat(),
            "original_failed_event_id": failure.event_id,
            "original_failed_event_payload_sha256": failure.payload_sha256,
            "original_failed_at": failure.created_at.isoformat(),
            "original_failed_outbox_event_id": failed_outbox.event_id,
            "original_failed_progress": original_progress,
            "original_work_cut_revision": original_work_cut_revision,
            "checkpoint": checkpoint.model_dump(mode="json", exclude_none=True),
            "resource_digest": resource_digest,
            "request_body_sha256": request_body_sha256,
            "step_up_sha256": step_up_sha256,
            "authority_expires_at": authority_expires_at,
        }

    def _read_native_model_input_use_result_custody_marker(
        self, job_id: str
    ) -> _ControlJobLifecycleSourceEventRecord | None:
        rows = self._fetchall(
            "SELECT event_id, job_id, event_type, payload_json, created_at "
            "FROM control_job_events WHERE job_id = ? AND event_type = ? LIMIT 2",
            (job_id, _NATIVE_MODEL_INPUT_RESULT_CUSTODY_EVENT),
        )
        if len(rows) > 1:
            raise ValueError("native_model_input_use_custody_marker_not_unique")
        if not rows:
            return None
        return self._control_job_lifecycle_event_record_from_row(
            rows[0],
            expected_job_id=job_id,
            expected_event_type=_NATIVE_MODEL_INPUT_RESULT_CUSTODY_EVENT,
        )

    def get_native_model_input_use_result_custody_event(
        self, job_id: str
    ) -> _ControlJobLifecycleSourceEventRecord | None:
        """Reconcile the custody marker, original failed attempt and selected completion."""
        from .model_input_successor_action import ModelInputUseActionCheckpoint

        marker = self._read_native_model_input_use_result_custody_marker(job_id)
        if marker is None:
            return None
        job = self.get_job(job_id)
        payload = marker.payload
        original_work_cut_revision = payload.get("original_work_cut_revision")
        resource_digest, request_body_sha256, step_up_sha256, expires_at, original_progress = (
            payload.get("resource_digest"),
            payload.get("request_body_sha256"),
            payload.get("step_up_sha256"),
            payload.get("authority_expires_at"),
            payload.get("original_failed_progress"),
        )
        if (
            job is None
            or job.kind != "acquisition"
            or job.state != "completed"
            or job.finished_at is None
            or job.lease_owner is not None
            or job.lease_expires_at is not None
            or type(original_work_cut_revision) is not int
            or original_work_cut_revision <= 0
            or not isinstance(resource_digest, str)
            or not _is_sha256_ref(resource_digest)
            or not isinstance(request_body_sha256, str)
            or not _is_sha256_ref(request_body_sha256)
            or not isinstance(step_up_sha256, str)
            or not _is_sha256_ref(step_up_sha256)
            or type(expires_at) is not int
            or expires_at <= int(marker.created_at.timestamp())
            or type(original_progress) is not dict
        ):
            raise ValueError("native_model_input_use_custody_marker_invalid")
        scope, _ = self._reconcile_control_job_creation_envelope(job)
        if scope.status != "established" or not scope.actor_authenticated:
            raise ValueError("native_model_input_use_custody_marker_invalid")
        checkpoint = ModelInputUseActionCheckpoint.model_validate(payload.get("checkpoint"))
        progress, stage = self._native_model_input_use_custody_progress(checkpoint)
        if (
            self._native_model_input_use_custody_resource_digest(
                job, checkpoint, request_body_sha256
            )
            != resource_digest
        ):
            raise ValueError("native_model_input_use_custody_resource_mismatch")
        running, failure, failed_outbox = self._native_model_input_use_custody_failure_source(
            job=job,
            running_event_id=payload.get("original_running_event_id"),
            failed_event_id=payload.get("original_failed_event_id"),
            original_progress=original_progress,
        )
        expected_marker = self._native_model_input_use_custody_payload(
            job=job,
            scope=scope,
            running=running,
            failure=failure,
            failed_outbox=failed_outbox,
            original_progress=original_progress,
            checkpoint=checkpoint,
            original_work_cut_revision=original_work_cut_revision,
            resource_digest=resource_digest,
            request_body_sha256=request_body_sha256,
            step_up_sha256=step_up_sha256,
            authority_expires_at=expires_at,
        )
        marker_outbox = self._get_outbox_event_by_key(
            topic=_job_event_topic(marker.event_type), event_key=step_up_sha256
        )
        terminal = self.get_job_terminal_source_event_record(job_id)
        completion_outbox = self.get_job_completed_outbox_event(job_id)
        expected_terminal = {
            "state": "completed",
            "attempt": job.attempt,
            "lease_owner": running.payload["lease_owner"],
            "native_result_custody_event_id": marker.event_id,
        }
        if (
            not _json_values_equal_strict(payload, expected_marker)
            or not _json_values_equal_strict(original_progress.get("model_input_use"), stage)
            or not _json_values_equal_strict(job.progress, progress)
            or marker_outbox is None
            or (marker_outbox.job_id, marker_outbox.run_id) != (job_id, job.run_id)
            or not _json_values_equal_strict(marker_outbox.payload, payload)
            or terminal.event_type != "job_completed"
            or not failure.event_id < marker.event_id < terminal.event_id
            or not failure.created_at <= marker.created_at <= terminal.created_at
            or not int(marker.created_at.timestamp())
            <= int(job.finished_at.timestamp())
            <= int(terminal.created_at.timestamp())
            or int(terminal.created_at.timestamp()) >= expires_at
            or not _json_values_equal_strict(terminal.payload, expected_terminal)
            or completion_outbox is None
            or (completion_outbox.job_id, completion_outbox.run_id) != (job_id, job.run_id)
            or not _json_values_equal_strict(
                completion_outbox.payload,
                {
                    **_control_job_outbox_identity_envelope(job),
                    **expected_terminal,
                    "progress": progress,
                },
            )
        ):
            raise ValueError("native_model_input_use_custody_marker_mismatch")
        return marker

    def request_native_acquisition_custody_recovery(
        self,
        *,
        expected_job: ControlJobRecord,
        failed_attempt: int,
        head: AcquisitionActionHeadRecord,
        execution_scope: ControlJobExecutionScope,
        request_sha256: str,
        permission_sha256: str,
        resource_digest: str,
        settled_draft: NativeSettledDraftRecovery | None = None,
        approval_expires_at: int | None = None,
    ) -> ControlJobRecord:
        """Atomically queue an explicitly requested recovery of one failed custody attempt.

        The caller first verifies the selected Native phase and current request
        permission. This owner locks the job, compares the route-current head,
        preserves the failure/DLQ snapshots in an append-only event, and only
        then changes the aggregate queue projection. The creation payload stays
        unchanged and the ordinary lease owner supplies the next attempt.
        """
        from polisyos.runtime.quality.native_settled_draft import NativeSettledDraftRecovery

        if self._job_execution_fence.get() is not None:
            raise ControlJobExecutionAdmissionError(
                "native_custody_recovery_requires_request_owner"
            )
        if (
            type(expected_job) is not ControlJobRecord
            or type(head) is not AcquisitionActionHeadRecord
            or type(execution_scope) is not ControlJobExecutionScope
            or type(failed_attempt) is not int
            or failed_attempt < 1
            or expected_job.kind != "acquisition"
            or expected_job.run_id != head.run_id
            or expected_job.job_id != head.job_id
            or expected_job.payload_ref is None
            or head.receipt_phase not in {"outcome_selected", "world_committed_reentry_pending"}
            or (
                settled_draft is not None
                and (
                    type(settled_draft) is not NativeSettledDraftRecovery
                    or type(approval_expires_at) is not int
                    or head.receipt_phase != "world_committed_reentry_pending"
                )
            )
            or (settled_draft is None and approval_expires_at is not None)
            or not _is_sha256_ref(head.receipt_manifest_profile_sha256)
            or not all(
                _is_sha256_ref(v) for v in (request_sha256, permission_sha256, resource_digest)
            )
        ):
            raise ValueError("native_custody_recovery_subject_invalid")
        with self._job_transaction():
            self._lock_job_state(expected_job.job_id)
            job = self.get_job(expected_job.job_id)
            if job is None or (
                job.kind,
                job.run_id,
                job.payload_ref,
                job.submitted_by,
                job.created_at,
            ) != (
                expected_job.kind,
                expected_job.run_id,
                expected_job.payload_ref,
                expected_job.submitted_by,
                expected_job.created_at,
            ):
                raise ValueError("native_custody_recovery_job_changed")
            scope, _ = self._reconcile_control_job_creation_envelope(job)
            if (
                scope.status != "established"
                or scope != execution_scope
                or scope.actor_subject != job.submitted_by
                or (scope.tenant_id, scope.cell_id) != (head.tenant_id, head.cell_id)
            ):
                raise ValueError("native_custody_recovery_scope_refused")
            recoveries = self._native_acquisition_custody_recovery_records(job.job_id)
            previous = tuple(r for r in recoveries if r.failed_attempt == failed_attempt)
            if previous:
                record = previous[0]
                if (
                    recoveries[-1] != record
                    or record.head != head
                    or record.settled_draft != settled_draft
                    or record.execution_scope != scope
                    or record.event.payload["request_sha256"] != request_sha256
                    or record.event.payload["resource_digest"] != resource_digest
                    or job.state not in {"pending", "running", "completed"}
                    or job.attempt < failed_attempt
                ):
                    raise ValueError("native_custody_recovery_request_stale")
                return job
            if (
                job.state != "failed"
                or job.attempt != failed_attempt
                or job.lease_owner is not None
                or job.lease_expires_at is not None
                or job.finished_at is None
            ):
                raise ValueError("native_custody_recovery_failed_attempt_changed")
            self._lock_acquisition_route_source(head.source_job_id)
            heads = self.list_acquisition_action_heads(
                tenant_id=head.tenant_id,
                cell_id=head.cell_id,
                run_id=head.run_id,
                source_job_id=head.source_job_id,
                route_id=head.route_id,
            )
            if not heads or heads[-1] != head:
                raise ValueError("native_custody_recovery_route_head_changed")
            failure = self.get_job_terminal_source_event_record(job.job_id)
            if (
                failure.event_type != "job_failed"
                or failure.payload.get("attempt") != failed_attempt
            ):
                raise ValueError("native_custody_recovery_failure_not_established")
            draft_fields: dict[str, Any] = {}
            if settled_draft is not None:
                if (
                    approval_expires_at is None
                    or approval_expires_at <= _utc_now().timestamp()
                    or any(
                        record.head == head and record.settled_draft is not None
                        for record in recoveries
                    )
                ):
                    raise ValueError("native_settled_draft_approval_unavailable")
                running = self._native_draft_failed_lease(
                    job_id=job.job_id, failure=failure, failed_attempt=failed_attempt
                )
                draft_fields = {
                    "schema_version": "native_acquisition_custody_recovery.v2",
                    "authority_purpose": _NATIVE_DRAFT_RECOVERY_PURPOSE,
                    "approval_expires_at": approval_expires_at,
                    "failed_lease_event_id": running.event_id,
                    "settled_draft": settled_draft.model_dump(mode="json"),
                }
            failed_row = self._fetchone(
                "SELECT * FROM control_jobs WHERE job_id = ?", (job.job_id,)
            )
            dlq_row = self._fetchone(
                "SELECT * FROM control_dead_letter_jobs WHERE job_id = ?", (job.job_id,)
            )
            progress_row = self._fetchone(
                "SELECT * FROM control_job_progress WHERE job_id = ?", (job.job_id,)
            )
            if dlq_row is None or dict(dlq_row)["attempt"] != failed_attempt:
                raise ValueError("native_custody_recovery_dead_letter_missing")
            head_value = dict(vars(head))
            head_value["created_at"] = _iso(head.created_at)
            value = {
                "schema_version": "native_acquisition_custody_recovery.v1",
                "authority_purpose": "historical_custody_only",
                "state": "pending",
                "job_id": job.job_id,
                "failed_attempt": failed_attempt,
                "recovery_attempt": failed_attempt + 1,
                "payload_ref": job.payload_ref,
                "head": head_value,
                "head_ref": ArtifactRef(
                    artifact_id=ArtifactID(head.receipt_ref),
                    kind="runtime_quality.acquisition_route_phase_receipt",
                    media_type="application/json",
                    manifest_profile_sha256=head.receipt_manifest_profile_sha256,
                ).model_dump(mode="json"),
                "execution_scope": {
                    "schema_version": _CONTROL_EXECUTION_SCOPE_SCHEMA_VERSION,
                    "status": scope.status,
                    "tenant_id": scope.tenant_id,
                    "cell_id": scope.cell_id,
                    "actor_subject": scope.actor_subject,
                    "actor_authenticated": scope.actor_authenticated,
                    "actor_roles": list(scope.actor_roles),
                },
                "request_sha256": request_sha256,
                "permission_sha256": permission_sha256,
                "resource_digest": resource_digest,
                "failed_job": dict(failed_row),
                "dead_letter": dict(dlq_row),
                "failed_progress": dict(progress_row) if progress_row is not None else None,
                "failed_event": {
                    "event_id": failure.event_id,
                    "payload_sha256": failure.payload_sha256,
                    "payload": failure.payload,
                    "created_at": failure.created_at.isoformat(),
                },
            }
            value.update(draft_fields)
            self.append_event(
                job_id=job.job_id, event_type=_NATIVE_CUSTODY_RECOVERY_EVENT, payload=value
            )
            self.acknowledge_dead_letter_job(job_id=job.job_id, acknowledged_by=scope.actor_subject)
            changed = self._execute(
                "UPDATE control_jobs SET state = 'pending', finished_at = NULL, error_message = NULL, "
                "lease_owner = NULL, lease_expires_at = NULL WHERE job_id = ? AND state = 'failed' "
                "AND attempt = ? AND payload_ref = ?",
                (job.job_id, failed_attempt, job.payload_ref),
            )
            if changed != 1:
                raise ValueError("native_custody_recovery_job_changed")
            self._upsert_progress_unchecked(
                job_id=job.job_id,
                progress={
                    "state": "pending",
                    "phase": "acquisition_custody_recovery",
                    "authority_purpose": value["authority_purpose"],
                    "failed_attempt": failed_attempt,
                },
            )
            self.enqueue_outbox_event(
                topic="control.job.custody_recovery_requested",
                job_id=job.job_id,
                run_id=job.run_id,
                event_key=f"{job.job_id}:custody_recovery:{failed_attempt}",
                payload=self._native_recovery_outbox_payload(value),
                require_matching_payload=True,
            )
            recovered = self.get_job(job.job_id)
            if recovered is None:
                raise RuntimeError("native_custody_recovery_job_missing")
            return recovered

    def request_expired_native_acquisition_custody_recovery(
        self,
        *,
        expected_job: ControlJobRecord,
        interrupted_attempt: int,
        head: AcquisitionActionHeadRecord,
        execution_scope: ControlJobExecutionScope,
        request_sha256: str,
        permission_sha256: str,
        resource_digest: str,
        n4_recovery: NativeSettledN4Recovery,
        approval_expires_at: int,
    ) -> ControlJobRecord:
        """Queue a new grant over an exact expired Native lease without inventing failure.

        The request owner supplies current authorization and later owns the
        ledger/physical-work verifier. SQL preserves and reopens the prior v2
        event, expired job and running event; it does not authorize N4 or N5.
        """
        from polisyos.runtime.quality.native_settled_draft import NativeSettledN4Recovery

        if self._job_execution_fence.get() is not None:
            raise ControlJobExecutionAdmissionError(
                "native_custody_recovery_requires_request_owner"
            )
        if (
            type(expected_job) is not ControlJobRecord
            or type(interrupted_attempt) is not int
            or interrupted_attempt < 1
            or expected_job.kind != "acquisition"
            or expected_job.payload_ref is None
            or type(head) is not AcquisitionActionHeadRecord
            or head.job_id != expected_job.job_id
            or head.run_id != expected_job.run_id
            or head.receipt_phase != "world_committed_reentry_pending"
            or head.recovery_state != "reentry_recovery_required"
            or not _is_sha256_ref(head.receipt_manifest_profile_sha256)
            or type(execution_scope) is not ControlJobExecutionScope
            or type(n4_recovery) is not NativeSettledN4Recovery
            or type(approval_expires_at) is not int
            or not all(
                _is_sha256_ref(item)
                for item in (request_sha256, permission_sha256, resource_digest)
            )
        ):
            raise ValueError("native_interrupted_custody_subject_invalid")
        try:
            selected = NativeSettledN4Recovery.model_validate(
                n4_recovery.model_dump(mode="python"), strict=True
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("native_interrupted_custody_subject_invalid") from exc
        if selected != n4_recovery:
            raise ValueError("native_interrupted_custody_subject_invalid")

        def require_current_approval() -> None:
            if approval_expires_at <= _utc_now().timestamp():
                raise ValueError("native_interrupted_custody_approval_expired")

        require_current_approval()
        with self._job_transaction(commit_admission=require_current_approval):
            self._lock_job_state(expected_job.job_id)
            job = self.get_job(expected_job.job_id)
            if job is None:
                raise ValueError("native_interrupted_custody_job_changed")
            scope, _ = self._reconcile_control_job_creation_envelope(job)
            if (
                scope.status != "established"
                or not scope.actor_authenticated
                or scope != execution_scope
                or scope.actor_subject != expected_job.submitted_by
                or (scope.tenant_id, scope.cell_id) != (head.tenant_id, head.cell_id)
            ):
                raise ValueError("native_interrupted_custody_scope_refused")
            recoveries = self._native_acquisition_custody_recovery_records(job.job_id)
            existing = tuple(r for r in recoveries if r.interrupted_attempt == interrupted_attempt)
            if existing:
                record = existing[0]
                interrupted = record.event.payload["interrupted_job"]
                expected_is_interrupted = (
                    expected_job.state == "running"
                    and expected_job.attempt == interrupted_attempt
                    and interrupted.get("lease_owner") == expected_job.lease_owner
                    and _parse_dt(interrupted.get("lease_expires_at"))
                    == expected_job.lease_expires_at
                    and interrupted.get("payload_ref") == expected_job.payload_ref
                )
                if (
                    len(existing) != 1
                    or recoveries[-1] != record
                    or record.head != head
                    or record.n4_recovery != n4_recovery
                    or record.execution_scope != scope
                    or record.event.payload["request_sha256"] != request_sha256
                    or record.event.payload["resource_digest"] != resource_digest
                    or not (job == expected_job or expected_is_interrupted)
                    or (job.state == "pending" and job.attempt != interrupted_attempt)
                    or (
                        job.state in {"running", "completed"}
                        and job.attempt != record.recovery_attempt
                    )
                    or job.state not in {"pending", "running", "completed"}
                    or (
                        job.state == "pending"
                        and (
                            record.approval_expires_at is None
                            or record.approval_expires_at <= _utc_now().timestamp()
                        )
                    )
                ):
                    raise ValueError("native_interrupted_custody_request_stale")
                return job
            now = _utc_now()
            if (
                job != expected_job
                or job.state != "running"
                or job.attempt != interrupted_attempt
                or job.lease_owner is None
                or job.lease_expires_at is None
                or job.finished_at is not None
                or job.lease_expires_at > now
                or approval_expires_at <= now.timestamp()
            ):
                raise ValueError("native_interrupted_custody_job_or_expiry_changed")
            if not recoveries:
                raise ValueError("native_interrupted_custody_predecessor_missing")
            prior = recoveries[-1]
            if (
                prior.event.event_id != n4_recovery.prior_recovery_event_id
                or prior.event.payload_sha256 != n4_recovery.prior_recovery_event_sha256
                or prior.event.payload.get("schema_version")
                != "native_acquisition_custody_recovery.v2"
                or prior.recovery_attempt != interrupted_attempt
                or prior.head != head
                or prior.payload_ref != job.payload_ref
                or prior.execution_scope != scope
                or prior.settled_draft != n4_recovery.draft
            ):
                raise ValueError("native_interrupted_custody_predecessor_changed")
            self._lock_acquisition_route_source(head.source_job_id)
            heads = self.list_acquisition_action_heads(
                tenant_id=head.tenant_id,
                cell_id=head.cell_id,
                run_id=head.run_id,
                source_job_id=head.source_job_id,
                route_id=head.route_id,
            )
            if not heads or heads[-1] != head:
                raise ValueError("native_interrupted_custody_head_changed")
            running = self._latest_control_job_lifecycle_event_record(
                job_id=job.job_id, event_type="job_running"
            )
            if (
                running.event_id <= prior.event.event_id
                or running.payload.get("state") != "running"
                or type(running.payload.get("attempt")) is not int
                or running.payload.get("attempt") != interrupted_attempt
                or running.payload.get("lease_owner") != job.lease_owner
                or running.created_at > job.lease_expires_at
                or prior.approval_expires_at is None
                or running.created_at.timestamp() >= prior.approval_expires_at
            ):
                raise ValueError("native_interrupted_custody_running_changed")
            self._require_exclusive_native_lease_interval(
                job_id=job.job_id, running_event=running, end_event_id=None
            )
            terminal = self._fetchone(
                "SELECT event_id FROM control_job_events WHERE job_id = ? "
                "AND event_type IN ('job_failed', 'job_completed', 'job_cancelled') "
                "AND event_id > ? LIMIT 1",
                (job.job_id, running.event_id),
            )
            if terminal is not None:
                raise ValueError("native_interrupted_custody_terminal_already_recorded")
            interrupted_row = self._fetchone(
                "SELECT * FROM control_jobs WHERE job_id = ?", (job.job_id,)
            )
            progress_row = self._fetchone(
                "SELECT * FROM control_job_progress WHERE job_id = ?", (job.job_id,)
            )
            if interrupted_row is None:
                raise ValueError("native_interrupted_custody_job_changed")
            head_value = dict(vars(head))
            head_value["created_at"] = _iso(head.created_at)
            value = {
                "schema_version": "native_acquisition_custody_recovery.v3",
                "authority_purpose": _NATIVE_N4_RECOVERY_PURPOSE,
                "state": "pending",
                "job_id": job.job_id,
                "interrupted_attempt": interrupted_attempt,
                "recovery_attempt": interrupted_attempt + 1,
                "payload_ref": job.payload_ref,
                "head": head_value,
                "head_ref": ArtifactRef(
                    artifact_id=ArtifactID(head.receipt_ref),
                    kind="runtime_quality.acquisition_route_phase_receipt",
                    media_type="application/json",
                    manifest_profile_sha256=head.receipt_manifest_profile_sha256,
                ).model_dump(mode="json"),
                "execution_scope": {
                    "schema_version": _CONTROL_EXECUTION_SCOPE_SCHEMA_VERSION,
                    "status": scope.status,
                    "tenant_id": scope.tenant_id,
                    "cell_id": scope.cell_id,
                    "actor_subject": scope.actor_subject,
                    "actor_authenticated": scope.actor_authenticated,
                    "actor_roles": list(scope.actor_roles),
                },
                "request_sha256": request_sha256,
                "permission_sha256": permission_sha256,
                "resource_digest": resource_digest,
                "approval_expires_at": approval_expires_at,
                "interrupted_job": _native_interrupted_json_row(interrupted_row),
                "interrupted_progress": (
                    _native_interrupted_json_row(progress_row) if progress_row is not None else None
                ),
                "interrupted_running_event": {
                    "event_id": running.event_id,
                    "payload_sha256": running.payload_sha256,
                    "payload": running.payload,
                    "created_at": running.created_at.isoformat(),
                },
                "n4_recovery": n4_recovery.model_dump(mode="json"),
            }
            now = _utc_now()
            if approval_expires_at <= now.timestamp():
                raise ValueError("native_interrupted_custody_approval_expired")
            self.append_event(
                job_id=job.job_id, event_type=_NATIVE_CUSTODY_RECOVERY_EVENT, payload=value
            )
            changed = self._execute(
                "UPDATE control_jobs SET state = 'pending', finished_at = NULL, error_message = NULL, "
                "lease_owner = NULL, lease_expires_at = NULL "
                "WHERE job_id = ? AND state = 'running' AND attempt = ? AND payload_ref = ? "
                "AND lease_owner = ? AND lease_expires_at = ? AND lease_expires_at <= ?",
                (
                    job.job_id,
                    interrupted_attempt,
                    job.payload_ref,
                    job.lease_owner,
                    _iso(job.lease_expires_at),
                    _iso(now),
                ),
            )
            if changed != 1:
                raise ValueError("native_interrupted_custody_job_or_expiry_changed")
            self._upsert_progress_unchecked(
                job_id=job.job_id,
                progress={
                    "state": "pending",
                    "phase": "acquisition_custody_recovery",
                    "authority_purpose": _NATIVE_N4_RECOVERY_PURPOSE,
                    "interrupted_attempt": interrupted_attempt,
                },
            )
            self.enqueue_outbox_event(
                topic="control.job.custody_recovery_requested",
                job_id=job.job_id,
                run_id=job.run_id,
                event_key=f"{job.job_id}:custody_interruption:{interrupted_attempt}",
                payload=self._native_recovery_outbox_payload(value),
                require_matching_payload=True,
            )
            reopened = self._native_acquisition_custody_recovery_records(job.job_id)
            recovered = self.get_job(job.job_id)
            if (
                not reopened
                or reopened[-1].n4_recovery != n4_recovery
                or recovered is None
                or recovered.state != "pending"
                or recovered.attempt != interrupted_attempt
            ):
                raise RuntimeError("native_interrupted_custody_readback_failed")
            return recovered

    def current_native_acquisition_custody_recovery(
        self,
    ) -> NativeAcquisitionCustodyRecoveryRecord | None:
        """Replay the custody restriction for the actual running lease, fail closed."""
        job = self.current_execution_job_record()
        records = self._native_acquisition_custody_recovery_records(job.job_id)
        if records and records[-1].n4_recovery is not None:
            record = records[-1]
            scope, _ = self._reconcile_control_job_creation_envelope(job)
            running = self._latest_control_job_lifecycle_event_record(
                job_id=job.job_id, event_type="job_running"
            )
            terminal = self._fetchone(
                "SELECT event_id FROM control_job_events WHERE job_id = ? "
                "AND event_type IN ('job_failed', 'job_completed', 'job_cancelled') "
                "AND event_id > ? LIMIT 1",
                (job.job_id, record.event.event_id),
            )
            if (
                job.kind != "acquisition"
                or job.attempt != record.recovery_attempt
                or job.payload_ref != record.payload_ref
                or scope != record.execution_scope
                or running.payload.get("attempt") != record.recovery_attempt
                or running.payload.get("lease_owner") != job.lease_owner
                or running.event_id <= record.event.event_id
                or record.approval_expires_at is None
                or running.created_at.timestamp() >= record.approval_expires_at
                or terminal is not None
            ):
                raise ValueError("native_interrupted_custody_recovery_lease_mismatch")
            return record
        failures = self._fetchall(
            "SELECT event_id, job_id, event_type, payload_json, created_at FROM control_job_events "
            "WHERE job_id = ? AND event_type = 'job_failed' ORDER BY event_id DESC LIMIT 1",
            (job.job_id,),
        )
        if not failures:
            if records:
                raise ValueError("native_custody_recovery_failure_missing")
            return None
        failure = self._control_job_lifecycle_event_record_from_row(
            failures[0], expected_job_id=job.job_id, expected_event_type="job_failed"
        )
        matching = tuple(r for r in records if r.failed_attempt == failure.payload.get("attempt"))
        if len(matching) != 1:
            raise ValueError("native_custody_recovery_request_missing")
        record = matching[0]
        scope, _ = self._reconcile_control_job_creation_envelope(job)
        if (
            job.kind != "acquisition"
            or job.attempt < record.recovery_attempt
            or job.payload_ref != record.payload_ref
            or scope != record.execution_scope
            or record.event.payload["failed_event"]["event_id"] != failure.event_id
        ):
            raise ValueError("native_custody_recovery_lease_mismatch")
        if record.settled_draft is not None:
            running = self._latest_control_job_lifecycle_event_record(
                job_id=job.job_id, event_type="job_running"
            )
            if (
                job.attempt != record.recovery_attempt
                or running.payload.get("attempt") != record.recovery_attempt
                or running.payload.get("lease_owner") != job.lease_owner
                or running.event_id <= record.event.event_id
                or record.approval_expires_at is None
                or running.created_at.timestamp() >= record.approval_expires_at
            ):
                raise ValueError("native_settled_draft_recovery_lease_mismatch")
        return record

    def acknowledge_dead_letter_job(self, *, job_id: str, acknowledged_by: str) -> None:
        """Mark a dead-lettered job as operator-acknowledged."""
        now = _utc_now()
        self._execute(
            """
            UPDATE control_dead_letter_jobs
            SET acknowledged_at = ?, acknowledged_by = ?
            WHERE job_id = ?
            """,
            (_iso(now), acknowledged_by[:256], job_id),
        )

    def update_manifest_ref(self, *, job_id: str, capability_manifest_ref: str) -> None:
        """Update a job manifest ref only while its bound lease remains current."""
        fence = self._resolve_job_execution_fence(
            job_id=job_id,
            expected_lease_owner=None,
            expected_attempt=None,
        )
        if fence is None:
            raise ControlJobLeaseLostError(
                "control job manifest update requires an active execution fence"
            )
        with self._job_transaction():
            where, where_params = self._job_fence_where(
                job_id=job_id,
                fence=fence,
                now=_utc_now(),
            )
            affected_rows = self._execute(
                f"UPDATE control_jobs SET capability_manifest_ref = ? WHERE {where}",
                (capability_manifest_ref, *where_params),
            )
            self._require_fenced_write(
                job_id=job_id,
                fence=fence,
                affected_rows=affected_rows,
            )

    def update_progress_state(
        self,
        *,
        job_id: str,
        state: str,
        progress: dict[str, Any],
        error_message: str | None = None,
        expected_lease_owner: str | None = None,
        expected_attempt: int | None = None,
    ) -> None:
        """Update progress/error state and emit a `job_progress` event/outbox row."""
        fence = self._resolve_job_execution_fence(
            job_id=job_id,
            expected_lease_owner=expected_lease_owner,
            expected_attempt=expected_attempt,
        )
        with self._job_transaction():
            progress = _progress_with_quality_scorecard_summary(progress)
            existing = self.get_job(job_id)
            if existing is not None and "temporal_scope_request_binding" in existing.progress:
                source_binding = existing.progress["temporal_scope_request_binding"]
                if (
                    "temporal_scope_request_binding" in progress
                    and progress["temporal_scope_request_binding"] != source_binding
                ):
                    raise ControlJobLeaseLostError("nl_temporal_scope_progress_binding_conflict")
                progress = {**progress, "temporal_scope_request_binding": source_binding}
                source_refs = existing.progress.get("runtime_quality_artifact_refs")
                if not isinstance(source_refs, Mapping) or "time_context_ref" not in source_refs:
                    raise ControlJobLeaseLostError("nl_temporal_scope_progress_ref_missing")
                updated_refs = progress.get("runtime_quality_artifact_refs", {})
                if not isinstance(updated_refs, Mapping):
                    raise ControlJobLeaseLostError("nl_temporal_scope_progress_ref_invalid")
                if (
                    "time_context_ref" in updated_refs
                    and updated_refs["time_context_ref"] != source_refs["time_context_ref"]
                ):
                    raise ControlJobLeaseLostError("nl_temporal_scope_progress_ref_conflict")
                progress["runtime_quality_artifact_refs"] = {
                    **updated_refs,
                    "time_context_ref": source_refs["time_context_ref"],
                }
            binding_set_key = "temporal_scope_context_world_read_bindings"
            existing_bindings = existing.progress.get(binding_set_key, {}) if existing else {}
            incoming_bindings = progress.get(binding_set_key, {})
            if not isinstance(existing_bindings, Mapping) or not isinstance(
                incoming_bindings, Mapping
            ):
                raise ControlJobLeaseLostError("nl_temporal_scope_context_world_read_set_invalid")
            if existing_bindings or incoming_bindings:
                retained = dict(existing_bindings)
                for invocation_key, value in incoming_bindings.items():
                    if invocation_key in retained and retained[invocation_key] != value:
                        raise ControlJobLeaseLostError(
                            "nl_temporal_scope_context_world_read_progress_binding_conflict"
                        )
                    retained[invocation_key] = value
                source_refs = (
                    existing.progress.get("runtime_quality_artifact_refs", {}) if existing else {}
                )
                updated_refs = progress.get("runtime_quality_artifact_refs", {})
                if not isinstance(source_refs, Mapping) or not isinstance(updated_refs, Mapping):
                    raise ControlJobLeaseLostError(
                        "nl_temporal_scope_context_world_read_refs_invalid"
                    )
                retained_refs = dict(updated_refs)
                for invocation_key, value in retained.items():
                    if (
                        not isinstance(invocation_key, str)
                        or not isinstance(value, Mapping)
                        or value.get("invocation_key") != invocation_key
                        or not isinstance(value.get("context_job_ref"), Mapping)
                    ):
                        raise ControlJobLeaseLostError(
                            "nl_temporal_scope_context_world_read_entry_invalid"
                        )
                    ref_key = "temporal_context_candidate:" + invocation_key
                    declared_ref = value["context_job_ref"]
                    if invocation_key in existing_bindings:
                        if source_refs.get(ref_key) != declared_ref:
                            raise ControlJobLeaseLostError(
                                "nl_temporal_scope_context_world_read_ref_missing"
                            )
                        if ref_key in retained_refs and retained_refs[ref_key] != declared_ref:
                            raise ControlJobLeaseLostError(
                                "nl_temporal_scope_context_world_read_ref_conflict"
                            )
                    elif retained_refs.get(ref_key) != declared_ref:
                        raise ControlJobLeaseLostError(
                            "nl_temporal_scope_context_world_read_ref_missing"
                        )
                    retained_refs[ref_key] = declared_ref
                progress = {
                    **progress,
                    binding_set_key: retained,
                    "runtime_quality_artifact_refs": retained_refs,
                }
            progress = append_evidence_spine_handoff(
                progress,
                control_plane_handoff(
                    handoff_kind="workflow_state_persistence",
                    job_id=job_id,
                    producer_ref="runtime.control_plane_store",
                    consumer_ref="runtime.control_progress_readers",
                    input_refs=(f"control-job:{job_id}",),
                    output_refs=(f"control-job:{job_id}:progress",),
                    carrier_ref=_progress_carrier_ref(
                        progress=(existing.progress if existing is not None else progress),
                        job_id=job_id,
                        payload_ref=(existing.payload_ref if existing is not None else None),
                    ),
                ),
            )
            self.upsert_progress(job_id=job_id, progress=progress)
            where, where_params = self._job_fence_where(
                job_id=job_id,
                fence=fence,
                now=_utc_now(),
            )
            affected_rows = self._execute(
                f"UPDATE control_jobs SET error_message = COALESCE(?, error_message) WHERE {where}",
                (error_message, *where_params),
            )
            self._require_fenced_write(
                job_id=job_id,
                fence=fence,
                affected_rows=affected_rows,
            )
            event_payload: dict[str, Any] = {"state": state, **progress}
            if fence is not None:
                event_payload.update({"lease_owner": fence[0], "attempt": fence[1]})
            self.append_event(
                job_id=job_id,
                event_type="job_progress",
                payload=event_payload,
            )
            record = self.get_job(job_id)
            if record is not None:
                self._emit_job_outbox_event(
                    record=record,
                    event_type="job_progress",
                    payload=event_payload,
                )

    def renew_job_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int = 60,
        expected_attempt: int | None = None,
        still_active: Callable[[], bool] | None = None,
        renewal_deadline: datetime | None = None,
    ) -> bool:
        """Extend the exact live lease after acquiring write admission.

        An independent renewer may additionally fence the update on the owning
        process lifetime and cap the committed expiry at its dispatch deadline.
        """

        @contextmanager
        def transaction(commit_admission: Callable[[], None] | None) -> Iterator[_LeaseWrite]:
            with self._job_transaction(commit_admission=commit_admission):
                yield self._execute

        try:
            return _renew_control_job_lease(
                job_id=job_id,
                worker_id=worker_id,
                lease_seconds=lease_seconds,
                expected_attempt=expected_attempt,
                still_active=still_active,
                renewal_deadline=renewal_deadline,
                transaction=transaction,
                clock=_utc_now,
                lock_row=self._fetchone if self.backend == "postgres" else None,
            )
        except ControlJobLeaseLostError:
            return False

    def heartbeat_worker(
        self,
        *,
        worker_id: str,
        state: str,
        lease_seconds: int,
        backend: str | None = None,
        active_job_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Upsert the worker heartbeat row and lease expiration metadata."""
        now = _utc_now()
        lease_expires_at = now + timedelta(seconds=max(lease_seconds, 1))
        metadata_json = json.dumps(metadata or {}, sort_keys=True)
        if self.backend == "sqlite":
            self._execute(
                """
                INSERT INTO control_worker_leases (
                    worker_id, state, backend, active_job_id, metadata_json,
                    heartbeat_at, lease_expires_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    state = excluded.state,
                    backend = excluded.backend,
                    active_job_id = excluded.active_job_id,
                    metadata_json = excluded.metadata_json,
                    heartbeat_at = excluded.heartbeat_at,
                    lease_expires_at = excluded.lease_expires_at,
                    updated_at = excluded.updated_at
                """,
                (
                    worker_id,
                    state,
                    backend,
                    active_job_id,
                    metadata_json,
                    _iso(now),
                    _iso(lease_expires_at),
                    _iso(now),
                    _iso(now),
                ),
            )
            return
        self._execute(
            """
            INSERT INTO control_worker_leases (
                worker_id, state, backend, active_job_id, metadata_json,
                heartbeat_at, lease_expires_at, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (worker_id) DO UPDATE SET
                state = EXCLUDED.state,
                backend = EXCLUDED.backend,
                active_job_id = EXCLUDED.active_job_id,
                metadata_json = EXCLUDED.metadata_json,
                heartbeat_at = EXCLUDED.heartbeat_at,
                lease_expires_at = EXCLUDED.lease_expires_at,
                updated_at = EXCLUDED.updated_at
            """,
            (
                worker_id,
                state,
                backend,
                active_job_id,
                metadata_json,
                _iso(now),
                _iso(lease_expires_at),
                _iso(now),
                _iso(now),
            ),
        )

    def release_worker(self, *, worker_id: str, state: str = "stopped") -> None:
        """Mark a worker lease inactive and clear its active job binding."""
        now = _utc_now()
        self._execute(
            """
            UPDATE control_worker_leases
            SET state = ?, active_job_id = NULL, heartbeat_at = ?,
                lease_expires_at = ?, updated_at = ?
            WHERE worker_id = ?
            """,
            (state, _iso(now), _iso(now), _iso(now), worker_id),
        )

    def list_worker_leases(self, *, active_only: bool = True) -> list[ControlWorkerLeaseRecord]:
        """List worker leases, optionally filtering to non-expired active leases."""
        sql = """
            SELECT
                worker_id,
                state,
                backend,
                active_job_id,
                metadata_json,
                heartbeat_at,
                lease_expires_at,
                created_at,
                updated_at
            FROM control_worker_leases
        """
        params: tuple[Any, ...] = ()
        if active_only:
            sql += " WHERE lease_expires_at IS NOT NULL AND lease_expires_at > ?"
            params = (_iso(_utc_now()),)
        sql += " ORDER BY worker_id ASC"
        rows = self._fetchall(sql, params)
        return [self._row_to_worker_lease(row) for row in rows]

    def enqueue_outbox_event(
        self,
        *,
        topic: str,
        payload: dict[str, Any],
        job_id: str | None = None,
        run_id: str | None = None,
        event_key: str | None = None,
        require_new: bool = False,
        require_matching_payload: bool = False,
    ) -> ControlOutboxRecord:
        """Insert a keyed outbox event, optionally refusing any prior winner."""
        if require_new and not event_key:
            raise ValueError("control_job_outbox_new_requires_key")
        if topic == "control.search.hte_completed":
            resource = getattr(self._human_decision_transaction, "sqlite_connection", None)
            if resource is None:
                resource = getattr(self._human_decision_transaction, "postgres_cursor", None)
            if resource is None:
                with self._job_transaction():
                    return self.enqueue_outbox_event(
                        topic=topic,
                        payload=payload,
                        job_id=job_id,
                        run_id=run_id,
                        event_key=event_key,
                        require_new=require_new,
                    )
        if event_key:
            existing = self._get_outbox_event_by_key(topic=topic, event_key=event_key)
            if existing is not None:
                if require_new:
                    raise ControlJobLeaseLostError("control_job_outbox_already_exists")
                if (require_matching_payload or topic == _COMPLETED_HTE_VALIDITY_OUTBOX_TOPIC) and (
                    existing.job_id != job_id
                    or existing.run_id != run_id
                    or (
                        not _json_values_equal_strict(existing.payload, payload)
                        if require_matching_payload
                        else existing.payload != payload
                    )
                ):
                    raise ValueError(
                        "control_job_outbox_immutable_conflict"
                        if require_matching_payload
                        else "completed_hte_validity_outbox_immutable_conflict"
                    )
                if topic in _CONTROL_ORDERED_OUTBOX_TOPICS:
                    self._ensure_control_outbox_delivery_order(existing)
                return existing
        event_id = f"outbox_{uuid.uuid4().hex[:16]}"
        created_at = _utc_now()
        self._execute(
            """
            INSERT INTO control_outbox_events (
                event_id, topic, event_key, state, job_id, run_id,
                payload_json, created_at, published_at, attempt, error_message
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL)
            """,
            (
                event_id,
                topic,
                event_key,
                "pending",
                job_id,
                run_id,
                json.dumps(payload, sort_keys=True),
                _iso(created_at),
            ),
        )
        record = self.get_outbox_event(event_id)
        if record is None:
            raise RuntimeError(f"Failed to persist control outbox event {event_id}")
        if topic in _CONTROL_ORDERED_OUTBOX_TOPICS:
            self._ensure_control_outbox_delivery_order(record)
        return record

    def _ensure_control_outbox_delivery_order(self, record: ControlOutboxRecord) -> None:
        """Bind one selected outbox topic row to a monotonic order in its transaction."""
        parameters = (record.event_id, _iso(record.created_at))
        if self.backend == "sqlite":
            self._execute(
                "INSERT OR IGNORE INTO control_search_hte_delivery_order "
                "(event_id, created_at) VALUES (?, ?)",
                parameters,
            )
        else:
            self._execute(
                "INSERT INTO control_search_hte_delivery_order (event_id, created_at) "
                "VALUES (?, ?) ON CONFLICT (event_id) DO NOTHING",
                parameters,
            )

    def get_outbox_event(self, event_id: str) -> ControlOutboxRecord | None:
        """Return one outbox event row by ID."""
        row = self._fetchone(
            """
            SELECT
                event_id,
                topic,
                event_key,
                state,
                job_id,
                run_id,
                payload_json,
                created_at,
                published_at,
                attempt,
                error_message
            FROM control_outbox_events
            WHERE event_id = ?
            """,
            (event_id,),
        )
        if row is None:
            return None
        return self._row_to_outbox_record(row)

    def list_outbox_events(
        self,
        *,
        state: str | None = "pending",
        limit: int = 100,
    ) -> list[ControlOutboxRecord]:
        """List outbox events by state in creation order with a hard page-size cap."""
        page_size = max(1, min(int(limit), 500))
        sql = """
            SELECT
                event_id,
                topic,
                event_key,
                state,
                job_id,
                run_id,
                payload_json,
                created_at,
                published_at,
                attempt,
                error_message
            FROM control_outbox_events
        """
        params: tuple[Any, ...]
        if state is not None:
            sql += " WHERE state = ?"
            params = (state, page_size)
            sql += " ORDER BY created_at ASC LIMIT ?"
        else:
            params = (page_size,)
            sql += " ORDER BY created_at ASC LIMIT ?"
        rows = self._fetchall(sql, params)
        return [self._row_to_outbox_record(row) for row in rows]

    def mark_outbox_published(self, *, event_id: str) -> None:
        """Publish one pending outbox event and increment its counter only once."""
        now = _utc_now()
        self._execute(
            """
            UPDATE control_outbox_events
            SET state = ?, published_at = ?, attempt = attempt + 1, error_message = NULL
            WHERE event_id = ? AND state = ?
            """,
            ("published", _iso(now), event_id, "pending"),
        )

    def record_outbox_delivery_failure(self, *, event_id: str, reason_code: str) -> None:
        """Retain a typed delivery failure while keeping its outbox row retryable."""
        normalized = str(reason_code).strip()
        if not normalized or len(normalized) > 160:
            raise ValueError("control_outbox_delivery_failure_reason_invalid")
        self._execute(
            """
            UPDATE control_outbox_events
            SET attempt = attempt + 1, error_message = ?
            WHERE event_id = ? AND state = ?
            """,
            (normalized, event_id, "pending"),
        )

    def _get_outbox_event_by_key(self, *, topic: str, event_key: str) -> ControlOutboxRecord | None:
        row = self._fetchone(
            """
            SELECT
                event_id,
                topic,
                event_key,
                state,
                job_id,
                run_id,
                payload_json,
                created_at,
                published_at,
                attempt,
                error_message
            FROM control_outbox_events
            WHERE topic = ? AND event_key = ?
            """,
            (topic, event_key),
        )
        if row is None:
            return None
        return self._row_to_outbox_record(row)

    def begin_runtime_operation_intent(
        self,
        key: RuntimeOperationIntentKey,
    ) -> RuntimeOperationIntentClaim:
        """Atomically admit one owner for a purpose-scoped request intent."""

        if type(key) is not RuntimeOperationIntentKey:
            raise TypeError("key must be a RuntimeOperationIntentKey")
        owner_token = uuid.uuid4().hex
        now = _iso(_utc_now())
        with self._job_transaction():
            self._execute(
                """
                INSERT INTO runtime_operation_intents (
                    purpose, tenant_id, cell_id, actor_subject_sha256, scope_kind, scope_id, run_id, intent_id,
                    body_sha256, state, owner_token, result_ref_json, event_id,
                    reason_code, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL, NULL, NULL, ?, ?)
                ON CONFLICT (
                    purpose, tenant_id, cell_id, actor_subject_sha256, scope_kind, scope_id, intent_id
                ) DO NOTHING
                """,
                (
                    *key.scope_identity[:4],
                    key.scope_kind,
                    key.scope_id,
                    key.run_id,
                    key.intent_id,
                    key.body_sha256,
                    owner_token,
                    now,
                    now,
                ),
            )
            row = self._fetchone(
                self._runtime_operation_intent_select()
                + self._runtime_operation_intent_where()
                + self._runtime_operation_intent_lock_suffix(),
                key.scope_identity,
            )
        if row is None:
            raise RuntimeError("runtime operation intent insert/readback did not resolve")
        record = self._runtime_operation_intent_record(row)
        if record.body_sha256 != key.body_sha256:
            return RuntimeOperationIntentClaim("body_conflict", record)
        if record.status == "pending" and str(row["owner_token"]) == owner_token:
            return RuntimeOperationIntentClaim("owner", record, owner_token)
        return RuntimeOperationIntentClaim(record.status, record)

    def get_runtime_operation_intent(
        self,
        key: RuntimeOperationIntentKey,
    ) -> RuntimeOperationIntentSnapshot:
        """Read exact scoped intent state, returning unknown only for no row."""

        if type(key) is not RuntimeOperationIntentKey:
            raise TypeError("key must be a RuntimeOperationIntentKey")
        row = self._fetchone(
            self._runtime_operation_intent_select() + self._runtime_operation_intent_where(),
            key.scope_identity,
        )
        if row is None:
            return RuntimeOperationIntentSnapshot("unknown", None)
        record = self._runtime_operation_intent_record(row)
        return RuntimeOperationIntentSnapshot(record.status, record)

    def complete_runtime_operation_intent(
        self,
        *,
        key: RuntimeOperationIntentKey,
        owner_token: str,
        result_ref_json: str,
        event_id: str,
        publish: Callable[[], object],
    ) -> RuntimeOperationIntentRecord:
        """Commit the association event and completed intent in one store transaction.

        The writer and completed owner record share this store transaction, so a
        visible completed row always has the event that names its exact result.
        """

        if type(key) is not RuntimeOperationIntentKey:
            raise TypeError("key must be a RuntimeOperationIntentKey")
        if not isinstance(owner_token, str) or not owner_token:
            raise ValueError("owner_token is required")
        if not isinstance(result_ref_json, str) or not result_ref_json:
            raise ValueError("result_ref_json is required")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("event_id is required")
        with self._job_transaction():
            row = self._fetchone(
                self._runtime_operation_intent_select()
                + self._runtime_operation_intent_where()
                + self._runtime_operation_intent_lock_suffix(),
                key.scope_identity,
            )
            if row is None:
                raise RuntimeError("runtime operation intent is absent during completion")
            record = self._runtime_operation_intent_record(row)
            if record.body_sha256 != key.body_sha256:
                raise RuntimeError("runtime operation request body changed during completion")
            if record.status == "completed":
                if record.result_ref_json != result_ref_json or record.event_id != event_id:
                    raise RuntimeError("completed runtime operation intent changed its result")
                return record
            if record.status != "pending" or str(row["owner_token"]) != owner_token:
                raise RuntimeError("runtime operation intent is not owned by this producer")
            published = publish()
            published_event = getattr(getattr(published, "event", None), "event_id", None)
            if published_event != event_id:
                raise RuntimeError("published event does not match the operation intent")
            updated = _iso(_utc_now())
            count = self._execute(
                """
                UPDATE runtime_operation_intents
                SET state = 'completed', owner_token = NULL, result_ref_json = ?, event_id = ?,
                    reason_code = NULL, updated_at = ?
                WHERE purpose = ? AND tenant_id = ? AND cell_id = ?
                    AND actor_subject_sha256 = ? AND scope_kind = ? AND scope_id = ? AND intent_id = ?
                    AND body_sha256 = ? AND owner_token = ? AND state = 'pending'
                """,
                (
                    result_ref_json,
                    event_id,
                    updated,
                    *key.scope_identity,
                    key.body_sha256,
                    owner_token,
                ),
            )
            if count != 1:
                raise RuntimeError("runtime operation intent completion lost its owner row")
            final_row = self._fetchone(
                self._runtime_operation_intent_select() + self._runtime_operation_intent_where(),
                key.scope_identity,
            )
            if final_row is None:
                raise RuntimeError("completed runtime operation intent did not read back")
            return self._runtime_operation_intent_record(final_row)

    def complete_runtime_operation_intent_with_observation(
        self,
        *,
        key: RuntimeOperationIntentKey,
        owner_token: str,
        result_ref_json: str,
        event_id: str,
    ) -> RuntimeOperationIntentRecord:
        """Complete a shared owner after its domain event was inserted in this transaction."""

        if type(key) is not RuntimeOperationIntentKey:
            raise TypeError("key must be a RuntimeOperationIntentKey")
        if not owner_token or not result_ref_json or not event_id:
            raise ValueError("owner, result reference, and durable event are required")
        with self._job_transaction():
            row = self._fetchone(
                self._runtime_operation_intent_select()
                + self._runtime_operation_intent_where()
                + self._runtime_operation_intent_lock_suffix(),
                key.scope_identity,
            )
            if row is None:
                raise RuntimeError(
                    "runtime operation intent is absent during observation completion"
                )
            record = self._runtime_operation_intent_record(row)
            if record.body_sha256 != key.body_sha256:
                raise RuntimeError("runtime operation request body changed during completion")
            if record.status == "completed":
                if record.result_ref_json != result_ref_json or record.event_id != event_id:
                    raise RuntimeError("completed runtime operation intent changed its result")
                return record
            if record.status != "pending" or str(row["owner_token"]) != owner_token:
                raise RuntimeError("runtime operation intent is not owned by this observer")
            count = self._execute(
                """
                UPDATE runtime_operation_intents
                SET state = 'completed', owner_token = NULL, result_ref_json = ?, event_id = ?,
                    reason_code = NULL, updated_at = ?
                WHERE purpose = ? AND tenant_id = ? AND cell_id = ?
                    AND actor_subject_sha256 = ? AND scope_kind = ? AND scope_id = ? AND intent_id = ?
                    AND body_sha256 = ? AND owner_token = ? AND state = 'pending'
                """,
                (
                    result_ref_json,
                    event_id,
                    _iso(_utc_now()),
                    *key.scope_identity,
                    key.body_sha256,
                    owner_token,
                ),
            )
            if count != 1:
                raise RuntimeError("runtime operation intent completion lost its owner row")
            final_row = self._fetchone(
                self._runtime_operation_intent_select() + self._runtime_operation_intent_where(),
                key.scope_identity,
            )
            if final_row is None:
                raise RuntimeError("completed runtime operation intent did not read back")
            return self._runtime_operation_intent_record(final_row)

    def complete_runtime_operation_intent_with_outbox(
        self,
        *,
        key: RuntimeOperationIntentKey,
        owner_token: str,
        result_ref_json: str,
        topic: str,
        event_key: str,
        payload: dict[str, Any],
    ) -> RuntimeOperationIntentRecord:
        """Commit one exact keyed outbox event and its owning operation intent.

        The event insert and the pending-to-completed transition use the same
        SQLite or PostgreSQL transaction. A completed retry must reopen the
        exact prior event and association. An unowned pending event is never
        adopted as evidence for this operation.
        """

        if type(key) is not RuntimeOperationIntentKey:
            raise TypeError("key must be a RuntimeOperationIntentKey")
        if not isinstance(owner_token, str) or not owner_token:
            raise ValueError("owner_token is required")
        if not isinstance(result_ref_json, str) or not result_ref_json:
            raise ValueError("result_ref_json is required")
        if not isinstance(topic, str) or not topic:
            raise ValueError("topic is required")
        if not isinstance(event_key, str) or not event_key:
            raise ValueError("event_key is required")
        if not isinstance(payload, dict):
            raise TypeError("payload must be a dict")
        try:
            encoded_payload = json.dumps(payload, sort_keys=True, allow_nan=False)
            decoded_payload = json.loads(encoded_payload)
        except (TypeError, ValueError) as exc:
            raise ValueError("runtime operation outbox payload is not strict JSON") from exc
        if not _json_values_equal_strict(payload, decoded_payload):
            raise ValueError("runtime operation outbox payload changes during JSON storage")

        with self._job_transaction():
            row = self._fetchone(
                self._runtime_operation_intent_select()
                + self._runtime_operation_intent_where()
                + self._runtime_operation_intent_lock_suffix(),
                key.scope_identity,
            )
            if row is None:
                raise RuntimeError("runtime operation intent is absent during outbox completion")
            record = self._runtime_operation_intent_record(row)
            if record.body_sha256 != key.body_sha256 or record.run_id != key.run_id:
                raise RuntimeError("runtime operation request binding changed during completion")

            prior_event = self._get_outbox_event_by_key(topic=topic, event_key=event_key)
            if record.status == "completed":
                if (
                    record.result_ref_json != result_ref_json
                    or prior_event is None
                    or record.event_id != prior_event.event_id
                    or prior_event.topic != topic
                    or prior_event.event_key != event_key
                    or prior_event.job_id is not None
                    or prior_event.run_id != key.run_id
                    or not _json_values_equal_strict(prior_event.payload, payload)
                ):
                    raise RuntimeError("completed runtime operation outbox association changed")
                return record

            if record.status != "pending" or str(row["owner_token"]) != owner_token:
                raise RuntimeError("runtime operation intent is not owned by this outbox producer")
            if prior_event is not None:
                raise RuntimeError(
                    "runtime operation outbox event already exists without its owner"
                )

            event = self.enqueue_outbox_event(
                topic=topic,
                event_key=event_key,
                run_id=key.run_id,
                payload=payload,
                require_new=True,
                require_matching_payload=True,
            )
            return self.complete_runtime_operation_intent_with_observation(
                key=key,
                owner_token=owner_token,
                result_ref_json=result_ref_json,
                event_id=event.event_id,
            )

    def refuse_runtime_operation_intent(
        self,
        *,
        key: RuntimeOperationIntentKey,
        owner_token: str,
        reason_code: str,
    ) -> RuntimeOperationIntentRecord:
        """Record an owner refusal proven to precede all producer side effects."""

        return self._transition_runtime_operation_intent(
            key=key,
            owner_token=owner_token,
            target="refused",
            reason_code=reason_code,
        )

    def require_runtime_operation_recovery(
        self,
        *,
        key: RuntimeOperationIntentKey,
        owner_token: str,
        reason_code: str,
    ) -> RuntimeOperationIntentRecord:
        """Freeze an ambiguous partial attempt for reconciliation, never auto-replay."""

        return self._transition_runtime_operation_intent(
            key=key,
            owner_token=owner_token,
            target="recovery_required",
            reason_code=reason_code,
        )

    def _transition_runtime_operation_intent(
        self,
        *,
        key: RuntimeOperationIntentKey,
        owner_token: str,
        target: Literal["refused", "recovery_required"],
        reason_code: str,
    ) -> RuntimeOperationIntentRecord:
        if type(key) is not RuntimeOperationIntentKey:
            raise TypeError("key must be a RuntimeOperationIntentKey")
        if not isinstance(owner_token, str) or not owner_token:
            raise ValueError("owner_token is required")
        if (
            not isinstance(reason_code, str)
            or not reason_code
            or reason_code != reason_code.strip()
            or len(reason_code) > 120
        ):
            raise ValueError("reason_code must be a bounded typed code")
        with self._job_transaction():
            row = self._fetchone(
                self._runtime_operation_intent_select()
                + self._runtime_operation_intent_where()
                + self._runtime_operation_intent_lock_suffix(),
                key.scope_identity,
            )
            if row is None:
                raise RuntimeError("runtime operation intent is absent during transition")
            record = self._runtime_operation_intent_record(row)
            if record.body_sha256 != key.body_sha256:
                raise RuntimeError("runtime operation request body changed during transition")
            if record.status == target and record.reason_code == reason_code:
                return record
            if record.status != "pending" or str(row["owner_token"]) != owner_token:
                raise RuntimeError("runtime operation intent transition is not owned")
            count = self._execute(
                """
                UPDATE runtime_operation_intents
                SET state = ?, owner_token = NULL, reason_code = ?, updated_at = ?
                WHERE purpose = ? AND tenant_id = ? AND cell_id = ?
                    AND actor_subject_sha256 = ? AND scope_kind = ? AND scope_id = ? AND intent_id = ?
                    AND body_sha256 = ? AND owner_token = ? AND state = 'pending'
                """,
                (
                    target,
                    reason_code,
                    _iso(_utc_now()),
                    *key.scope_identity,
                    key.body_sha256,
                    owner_token,
                ),
            )
            if count != 1:
                raise RuntimeError("runtime operation intent transition lost its owner row")
            final_row = self._fetchone(
                self._runtime_operation_intent_select() + self._runtime_operation_intent_where(),
                key.scope_identity,
            )
            if final_row is None:
                raise RuntimeError("runtime operation intent did not read back after transition")
            return self._runtime_operation_intent_record(final_row)

    @staticmethod
    def _runtime_operation_intent_select() -> str:
        return (
            "SELECT purpose, tenant_id, cell_id, actor_subject_sha256, scope_kind, scope_id, run_id, intent_id, "
            "body_sha256, state, owner_token, result_ref_json, event_id, reason_code, "
            "created_at, updated_at FROM runtime_operation_intents"
        )

    @staticmethod
    def _runtime_operation_intent_where() -> str:
        return (
            " WHERE purpose = ? AND tenant_id = ? AND cell_id = ? "
            "AND actor_subject_sha256 = ? AND scope_kind = ? AND scope_id = ? AND intent_id = ?"
        )

    def _runtime_operation_intent_lock_suffix(self) -> str:
        return " FOR UPDATE" if self.backend == "postgres" else ""

    @staticmethod
    def _runtime_operation_intent_record(row: Any) -> RuntimeOperationIntentRecord:
        state = str(row["state"])
        if state not in {"pending", "completed", "refused", "recovery_required"}:
            raise RuntimeError("runtime operation intent has an unknown persisted state")
        return RuntimeOperationIntentRecord(
            purpose=str(row["purpose"]),
            tenant_id=str(row["tenant_id"]),
            cell_id=str(row["cell_id"]),
            actor_subject_sha256=str(row["actor_subject_sha256"]),
            run_id=str(row["run_id"]),
            intent_id=str(row["intent_id"]),
            body_sha256=str(row["body_sha256"]),
            status=cast(RuntimeOperationIntentStatus, state),
            result_ref_json=(
                str(row["result_ref_json"]) if row["result_ref_json"] is not None else None
            ),
            event_id=str(row["event_id"]) if row["event_id"] is not None else None,
            reason_code=(str(row["reason_code"]) if row["reason_code"] is not None else None),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            scope_kind=cast(Literal["run", "route"], str(row["scope_kind"])),
            scope_id=str(row["scope_id"]),
        )

    def append_candidate_experiment_n5_checkpoint(
        self,
        *,
        pending_head: AcquisitionActionHeadRecord,
        prepared_event: _PreparedDiagnosticEvent,
    ) -> ControlDiagnosticEventRecord:
        """Select one prepared N5 checkpoint while its action lease and head are current.

        The bridge verifies the typed CAS artifact before preparing this event.
        This transaction fences the event selection without advancing the head.
        """
        if type(pending_head) is not AcquisitionActionHeadRecord or (
            pending_head.receipt_phase != "candidate_input_reentry_pending"
            or not _is_sha256_ref(pending_head.receipt_manifest_profile_sha256)
        ):
            raise ValueError("candidate_experiment_n5_checkpoint_pending_head_invalid")
        if type(prepared_event) is not _PreparedDiagnosticEvent:
            raise TypeError("candidate_experiment_n5_checkpoint_prepared_event_untyped")
        event, payload = prepared_event.publication_values()
        expected_scope = (
            pending_head.tenant_id,
            pending_head.cell_id,
            pending_head.run_id,
            pending_head.job_id,
        )
        if (
            payload is not None
            or prepared_event.inline_payload
            or event.event_type != "polisyos.runtime.diagnostic.producer_execution.v1"
            or event.phase != "candidate_source_reentry_n5_checkpoint"
            or (event.tenant_id, event.cell_id, event.run_id, event.job_id) != expected_scope
            or not _is_sha256_ref(event.payload_ref)
            or event.artifact_refs != (event.payload_ref,)
            or pending_head.receipt_ref not in event.input_refs
        ):
            raise ValueError("candidate_experiment_n5_checkpoint_event_binding_invalid")

        return self._append_current_action_checkpoint(
            pending_head=pending_head,
            event=event,
            reason_prefix="candidate_experiment_n5_checkpoint",
        )

    def append_native_source_reentry_checkpoint(
        self,
        *,
        pending_head: AcquisitionActionHeadRecord,
        prepared_event: _PreparedDiagnosticEvent,
    ) -> ControlDiagnosticEventRecord:
        """Select one Native continuation member under its exact live action head.

        The Native artifact owner verifies the selected CAS body before this
        transaction. A diagnostic member does not advance or renew the action.
        """
        if type(pending_head) is not AcquisitionActionHeadRecord or (
            pending_head.receipt_phase != "world_committed_reentry_pending"
            or not _is_sha256_ref(pending_head.receipt_manifest_profile_sha256)
        ):
            raise ValueError("native_source_reentry_checkpoint_pending_head_invalid")
        if type(prepared_event) is not _PreparedDiagnosticEvent:
            raise TypeError("native_source_reentry_checkpoint_prepared_event_untyped")
        event, payload = prepared_event.publication_values()
        if (
            payload is not None
            or prepared_event.inline_payload
            or event.event_type != "polisyos.runtime.diagnostic.producer_execution.v1"
            or event.phase
            not in {
                "native_source_reentry_prepared",
                "native_source_reentry_n5_claimed",
                "native_source_reentry_n5_completed",
                "native_source_reentry_tail_claimed",
                "native_source_reentry_cycle_completed",
            }
            or (event.tenant_id, event.cell_id, event.run_id, event.job_id)
            != (
                pending_head.tenant_id,
                pending_head.cell_id,
                pending_head.run_id,
                pending_head.job_id,
            )
            or not _is_sha256_ref(event.payload_ref)
            or event.artifact_refs != (event.payload_ref,)
            or pending_head.receipt_ref not in event.input_refs
        ):
            raise ValueError("native_source_reentry_checkpoint_event_binding_invalid")
        return self._append_current_action_checkpoint(
            pending_head=pending_head,
            event=event,
            reason_prefix="native_source_reentry_checkpoint",
        )

    def _append_current_action_checkpoint(
        self,
        *,
        pending_head: AcquisitionActionHeadRecord,
        event: DiagnosticEvent,
        reason_prefix: Literal[
            "candidate_experiment_n5_checkpoint", "native_source_reentry_checkpoint"
        ],
    ) -> ControlDiagnosticEventRecord:
        """Commit a verified member while its current admission and head agree."""
        from polisyos.runtime.quality.acquisition_timing import require_candidate_acquisition_time

        expected_scope = (
            pending_head.tenant_id,
            pending_head.cell_id,
            pending_head.run_id,
            pending_head.job_id,
        )
        subject_prefix = (
            f"run/{pending_head.run_id}/job/{pending_head.job_id}/phase/{event.phase}"
            "/selected-manifest/"
        )
        if reason_prefix == "native_source_reentry_checkpoint" and (
            event.event_source != "polisyos.runtime.acquisition_world_growth"
            or event.producer_component != "polisyos.runtime.acquisition_world_growth"
            or event.producer_version != "1.0"
            or not event.event_subject.startswith(subject_prefix)
            or not _is_sha256_ref(event.event_subject.removeprefix(subject_prefix))
            or event.trace_id != f"trace-{pending_head.job_id}"
            or event.span_id != f"span-{event.phase}"
            or event.parent_span_id is not None
            or event.state_before != pending_head.receipt_phase
            or event.state_after != pending_head.receipt_phase
            or event.blocking_status is not None
            or event.redaction_policy_ref is not None
            or event.duplicate_of is not None
            or event.dedupe_key is not None
        ):
            raise ValueError(f"{reason_prefix}_event_binding_invalid")
        with self._job_transaction():
            admission = self.current_execution_job_admission()
            job, scope = admission.job, admission.scope
            if (
                job.kind != "acquisition"
                or (
                    reason_prefix == "native_source_reentry_checkpoint"
                    and event.execution_profile != job.effective_execution_profile
                )
                or scope.status != "established"
                or not scope.actor_authenticated
                or (scope.tenant_id, scope.cell_id, job.run_id, job.job_id) != expected_scope
            ):
                raise ControlJobExecutionAdmissionError(f"{reason_prefix}_job_scope_mismatch")
            current = self.get_acquisition_action_head(
                tenant_id=pending_head.tenant_id,
                cell_id=pending_head.cell_id,
                run_id=pending_head.run_id,
                source_job_id=pending_head.source_job_id,
                route_id=pending_head.route_id,
                action_generation=pending_head.action_generation,
            )
            if current != pending_head:
                raise ValueError(f"{reason_prefix}_pending_head_changed")
            if (
                reason_prefix == "native_source_reentry_checkpoint"
                and event.phase
                in {"native_source_reentry_n5_claimed", "native_source_reentry_tail_claimed"}
                and self.list_diagnostic_events(event_id=event.event_id, limit=1)
            ):
                # Claim selection, unlike completed-result readback, is create-only.
                # The absence test and append share this lease/head SQL transaction.
                raise ValueError("native_source_reentry_checkpoint_claim_already_selected")
            if reason_prefix == "candidate_experiment_n5_checkpoint":
                require_candidate_acquisition_time(job_id=pending_head.job_id)
            record = self.append_diagnostic_event(event=event, payload_ref=event.payload_ref)
            if record.event != event:
                raise DiagnosticEventContractError(
                    "authority_event_collision",
                    "A checkpoint retry must match the exact selected event.",
                    details={"event_id": event.event_id},
                )
            if reason_prefix == "candidate_experiment_n5_checkpoint":
                require_candidate_acquisition_time(job_id=pending_head.job_id)
            return record

    def append_diagnostic_event(
        self,
        *,
        event: DiagnosticEvent | Mapping[str, Any],
        payload_ref: str | None = None,
        payload_inline: dict[str, Any] | None = None,
        payload_sha256: str | None = None,
    ) -> ControlDiagnosticEventRecord:
        """Append one durable runtime diagnostic authority event."""

        diagnostic_event = (
            event if isinstance(event, DiagnosticEvent) else DiagnosticEvent.model_validate(event)
        )
        if (
            payload_ref
            and diagnostic_event.payload_ref
            and payload_ref != diagnostic_event.payload_ref
        ):
            raise DiagnosticEventContractError(
                "authority_payload_mismatch",
                "Diagnostic event payload_ref does not match stored payload_ref.",
                details={
                    "event_id": diagnostic_event.event_id,
                    "event_payload_ref": diagnostic_event.payload_ref,
                    "record_payload_ref": payload_ref,
                },
            )
        stored_payload_ref = payload_ref or diagnostic_event.payload_ref
        existing = self.list_diagnostic_events(
            event_id=diagnostic_event.event_id,
            limit=100,
        )
        duplicate = classify_duplicate_event(
            [record.event for record in existing],
            diagnostic_event,
        )
        if duplicate.status == "idempotent_duplicate":
            existing_payload_sha256 = existing[0].payload_sha256
            if existing_payload_sha256 != payload_sha256:
                raise DiagnosticEventContractError(
                    "authority_event_collision",
                    "Same diagnostic event id points at different payload hashes.",
                    details={
                        "event_id": diagnostic_event.event_id,
                        "existing_payload_sha256": existing_payload_sha256,
                        "incoming_payload_sha256": payload_sha256,
                    },
                )
            return existing[0]

        created_at = _utc_now()
        self._execute(
            """
            INSERT INTO control_diagnostic_events (
                event_id, event_type, run_id, job_id, trace_id, span_id,
                event_json, payload_ref, payload_inline_json, payload_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                diagnostic_event.event_id,
                diagnostic_event.event_type,
                diagnostic_event.run_id,
                diagnostic_event.job_id,
                diagnostic_event.trace_id,
                diagnostic_event.span_id,
                json.dumps(diagnostic_event.model_dump(mode="json"), sort_keys=True),
                stored_payload_ref,
                (
                    json.dumps(payload_inline, sort_keys=True)
                    if payload_inline is not None
                    else None
                ),
                payload_sha256,
                _iso(created_at),
            ),
        )
        record = self.list_diagnostic_events(
            event_id=diagnostic_event.event_id,
            limit=1,
        )
        if not record:
            raise RuntimeError(f"Failed to persist diagnostic event {diagnostic_event.event_id}")
        return record[0]

    def list_diagnostic_events(
        self,
        *,
        event_id: str | None = None,
        run_id: str | None = None,
        job_id: str | None = None,
        limit: int = 500,
    ) -> list[ControlDiagnosticEventRecord]:
        """List durable diagnostic events in append order."""

        page_size = max(1, min(int(limit), 1000))
        clauses: list[str] = []
        params_list: list[Any] = []
        if event_id is not None:
            clauses.append("event_id = ?")
            params_list.append(event_id)
        if run_id is not None:
            clauses.append("run_id = ?")
            params_list.append(run_id)
        if job_id is not None:
            clauses.append("job_id = ?")
            params_list.append(job_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._fetchall(
            f"""
            SELECT
                row_id,
                event_json,
                payload_ref,
                payload_inline_json,
                payload_sha256,
                created_at
            FROM control_diagnostic_events
            {where}
            ORDER BY row_id ASC
            LIMIT ?
            """,
            (*params_list, page_size),
        )
        return [self._row_to_diagnostic_event_record(row) for row in rows]

    def _row_to_record(self, row: Any) -> ControlJobRecord:
        progress_json = row["progress_json"] if "progress_json" in row.keys() else "{}"
        selection_json = (
            row["method_execution_selection_json"]
            if "method_execution_selection_json" in row.keys()
            else None
        )
        policy_flags_json = row["policy_flags_json"] if "policy_flags_json" in row.keys() else "{}"
        return ControlJobRecord(
            job_id=str(row["job_id"]),
            kind=_coerce_control_job_kind(row["job_kind"]),
            state=_coerce_control_job_state(row["state"]),
            run_id=row["run_id"],
            pipeline_id=row["pipeline_id"],
            requested_execution_profile=_coerce_optional_execution_profile(
                row["requested_profile"]
            ),
            effective_execution_profile=_coerce_execution_profile(row["effective_profile"]),
            policy_flags=json.loads(policy_flags_json or "{}"),
            capability_manifest_ref=row["capability_manifest_ref"],
            payload_ref=row["payload_ref"],
            submitted_by=row["submitted_by"],
            created_at=_parse_dt(row["created_at"]) or _utc_now(),
            started_at=_parse_dt(row["started_at"]),
            finished_at=_parse_dt(row["finished_at"]),
            lease_owner=row["lease_owner"],
            lease_expires_at=_parse_dt(row["lease_expires_at"]),
            attempt=int(row["attempt"] or 0),
            error_message=row["error_message"],
            progress=json.loads(progress_json or "{}"),
            method_execution_selection=(
                json.loads(selection_json) if selection_json is not None else None
            ),
        )

    def _row_to_acquisition_action_head(self, row: Any) -> AcquisitionActionHeadRecord:
        receipt_profile = row["receipt_manifest_profile_sha256"]
        if receipt_profile is not None and not _is_sha256_ref(receipt_profile):
            raise RuntimeError("acquisition_action_receipt_manifest_profile_corrupt")
        return AcquisitionActionHeadRecord(
            tenant_id=str(row["tenant_id"]),
            cell_id=str(row["cell_id"]),
            run_id=str(row["run_id"]),
            source_job_id=str(row["source_job_id"]),
            route_id=str(row["route_id"]),
            action_generation=int(row["action_generation"]),
            head_generation=int(row["head_generation"]),
            receipt_ref=str(row["receipt_ref"]),
            receipt_sha256=str(row["receipt_sha256"]),
            durable_event_id=str(row["durable_event_id"]),
            coarse_phase=str(row["coarse_phase"]),
            receipt_phase=str(row["receipt_phase"]),
            recovery_state=str(row["recovery_state"]),
            job_id=str(row["job_id"]),
            predecessor_receipt_ref=(
                str(row["predecessor_receipt_ref"])
                if row["predecessor_receipt_ref"] is not None
                else None
            ),
            created_at=_parse_dt(row["created_at"]) or _utc_now(),
            evaluation_frontier_before_ref=(
                str(row["evaluation_frontier_before_ref"])
                if row["evaluation_frontier_before_ref"] is not None
                else None
            ),
            evaluation_frontier_ref=(
                str(row["evaluation_frontier_ref"])
                if row["evaluation_frontier_ref"] is not None
                else None
            ),
            receipt_manifest_profile_sha256=receipt_profile,
        )

    def _row_to_worker_lease(self, row: Any) -> ControlWorkerLeaseRecord:
        metadata_json = row["metadata_json"] if "metadata_json" in row.keys() else "{}"
        return ControlWorkerLeaseRecord(
            worker_id=str(row["worker_id"]),
            state=str(row["state"] or "unknown"),
            backend=row["backend"],
            active_job_id=row["active_job_id"],
            metadata=json.loads(metadata_json or "{}"),
            heartbeat_at=_parse_dt(row["heartbeat_at"]) or _utc_now(),
            lease_expires_at=_parse_dt(row["lease_expires_at"]) or _utc_now(),
            created_at=_parse_dt(row["created_at"]) or _utc_now(),
            updated_at=_parse_dt(row["updated_at"]) or _utc_now(),
        )

    def _row_to_scenario_head(self, row: Any) -> ScenarioHeadRecord:
        updated_at = _parse_dt(row["updated_at"])
        if updated_at is None:
            raise RuntimeError("Scenario head has no valid updated_at authority timestamp")
        return ScenarioHeadRecord(
            scenario_id=str(row["scenario_id"]),
            baseline_run_id=str(row["baseline_run_id"]),
            revision=int(row["revision"]),
            artifact_ref=str(row["artifact_ref"]),
            manifest_hash=str(row["manifest_hash"]),
            updated_at=updated_at,
        )

    def _row_to_pre_admission_attempt(
        self,
        row: Any,
        event_rows: list[Any],
        shared_owner: RuntimeOperationIntentRecord,
    ) -> ControlPreAdmissionAttemptRecord:
        history: list[ControlPreAdmissionAttemptEventRecord] = []

        def parse_bound_timestamp(value: Any) -> datetime:
            if isinstance(value, datetime):
                if value.tzinfo is None or value.utcoffset() is None:
                    raise RuntimeError("pre-admission event timestamp is not timezone-bound")
                return value.astimezone(timezone.utc)
            if isinstance(value, str) and value:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    raise RuntimeError("pre-admission event timestamp is not timezone-bound")
                return parsed.astimezone(timezone.utc)
            raise RuntimeError("pre-admission event timestamp is missing")

        attempt_id = row["attempt_id"]
        if not isinstance(attempt_id, str) or not attempt_id:
            raise RuntimeError("pre-admission attempt identity is missing")
        for event_row in event_rows:
            raw_payload = event_row["payload_json"]
            if not isinstance(raw_payload, str) or not raw_payload:
                raise RuntimeError("pre-admission event payload is missing")
            payload = json.loads(raw_payload)
            legacy_payload_keys = {
                "attempt_id",
                "event_id",
                "sequence",
                "event_type",
                "producer_event_ids",
                "producer_event_observation",
                "failure_code",
                "job_id",
            }
            canonical_payload_keys = legacy_payload_keys | {"producer_no_call_reason"}
            if not isinstance(payload, dict) or frozenset(payload) not in {
                frozenset(legacy_payload_keys),
                frozenset(canonical_payload_keys),
            }:
                raise RuntimeError("pre-admission event payload shape is malformed")
            event_id = event_row["event_id"]
            sequence = event_row["sequence_no"]
            event_type = event_row["event_type"]
            if (
                not isinstance(event_id, str)
                or not event_id
                or type(sequence) is not int
                or not isinstance(event_type, str)
                or payload["attempt_id"] != attempt_id
                or payload["event_id"] != event_id
                or type(payload["sequence"]) is not int
                or payload["sequence"] != sequence
                or payload["event_type"] != event_type
            ):
                raise RuntimeError("pre-admission event payload identity diverged from its row")
            refs = payload["producer_event_ids"]
            observation = payload["producer_event_observation"]
            failure_code = payload["failure_code"]
            no_call_reason = payload.get("producer_no_call_reason")
            job_id = payload["job_id"]
            try:
                validate_producer_call_observation(observation, no_call_reason)
            except (TypeError, ValueError) as exc:
                raise RuntimeError("pre-admission event call-state evidence is malformed") from exc
            if no_call_reason is not None and failure_code != no_call_reason:
                raise RuntimeError("pre-admission no-call reason diverges from its failure code")
            if (
                not isinstance(refs, list)
                or any(not isinstance(ref, str) or not ref or ref != ref.strip() for ref in refs)
                or refs != sorted(set(refs))
                or observation not in PRODUCER_CALL_STATE_VALUES
                or (
                    failure_code is not None
                    and (
                        not isinstance(failure_code, str)
                        or not failure_code
                        or len(failure_code) > 96
                        or any(
                            character
                            not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
                            for character in failure_code
                        )
                    )
                )
                or (
                    job_id is not None
                    and (not isinstance(job_id, str) or not job_id or job_id != job_id.strip())
                )
            ):
                raise RuntimeError("pre-admission event payload evidence is malformed")
            observed_at = parse_bound_timestamp(event_row["created_at"])
            history.append(
                ControlPreAdmissionAttemptEventRecord(
                    event_id=event_id,
                    sequence=int(sequence),
                    event_type=event_type,
                    observed_at=observed_at,
                    producer_event_ids=tuple(refs),
                    producer_event_observation=observation,
                    producer_no_call_reason=no_call_reason,
                    failure_code=failure_code,
                    job_id=job_id,
                )
            )
        raw_intent = row["intent_binding_json"]
        if not isinstance(raw_intent, str) or not raw_intent:
            raise RuntimeError("pre-admission request binding is missing")
        intent = json.loads(raw_intent)
        if not isinstance(intent, dict):
            raise RuntimeError("pre-admission request binding is malformed")
        producer_binding_json = row["producer_run_binding_json"]
        if producer_binding_json is None:
            producer_binding = None
        elif isinstance(producer_binding_json, str) and producer_binding_json:
            producer_binding = json.loads(producer_binding_json)
            if (
                not isinstance(producer_binding, dict)
                or set(producer_binding)
                != {
                    "schema_version",
                    "run_id",
                    "tenant_id",
                    "cell_id",
                    "profile_id",
                    "control_job_id",
                }
                or producer_binding.get("schema_version")
                != "polisyos.scientist.budget_ledger.producer_run_binding.v1"
                or producer_binding.get("run_id") != row["run_id"]
                or producer_binding.get("control_job_id") != row["candidate_job_id"]
                or producer_binding.get("tenant_id") != row["tenant_id"]
                or producer_binding.get("cell_id") != row["cell_id"]
                or producer_binding.get("profile_id") != row["effective_execution_profile"]
            ):
                raise RuntimeError("pre-admission producer binding is malformed")
        else:
            raise RuntimeError("pre-admission producer binding is malformed")
        raw_refs = row["producer_event_ids_json"]
        if not isinstance(raw_refs, str) or not raw_refs:
            raise RuntimeError("pre-admission aggregate producer refs are missing")
        aggregate_refs = json.loads(raw_refs)
        if (
            not isinstance(aggregate_refs, list)
            or any(
                not isinstance(ref, str) or not ref or ref != ref.strip() for ref in aggregate_refs
            )
            or aggregate_refs != sorted(set(aggregate_refs))
        ):
            raise RuntimeError("pre-admission aggregate producer refs are malformed")
        aggregate_observation = row["producer_event_observation"]
        if aggregate_observation not in PRODUCER_CALL_STATE_VALUES:
            raise RuntimeError("pre-admission aggregate observation is missing or malformed")
        status = row["status"]
        required_text = {
            "intent_sha256": row["intent_sha256"],
            "request_id": row["request_id"],
            "run_id": row["run_id"],
            "candidate_job_id": row["candidate_job_id"],
            "tenant_id": row["tenant_id"],
            "cell_id": row["cell_id"],
            "actor_subject": row["actor_subject"],
            "effective_execution_profile": row["effective_execution_profile"],
        }
        if any(
            not isinstance(value, str) or not value or value != value.strip()
            for value in required_text.values()
        ) or not isinstance(status, str):
            raise RuntimeError("pre-admission owner identity or status is missing")
        if (
            len(required_text["intent_sha256"]) != 64
            or any(
                character not in "0123456789abcdef" for character in required_text["intent_sha256"]
            )
            or required_text["effective_execution_profile"] not in _EXECUTION_PROFILES
        ):
            raise RuntimeError("pre-admission owner identity is malformed")
        row_job_id = row["job_id"]
        if row_job_id is not None and (
            not isinstance(row_job_id, str)
            or not row_job_id
            or row_job_id != row_job_id.strip()
            or row_job_id != required_text["candidate_job_id"]
        ):
            raise RuntimeError("pre-admission job binding is malformed")
        row_failure_code = row["failure_code"]
        aggregate_no_call_reason = row_failure_code if aggregate_observation == "no_call" else None
        try:
            validate_producer_call_observation(aggregate_observation, aggregate_no_call_reason)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("pre-admission aggregate call-state evidence is malformed") from exc
        if row_failure_code is not None and (
            not isinstance(row_failure_code, str)
            or not row_failure_code
            or len(row_failure_code) > 96
            or any(
                character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
                for character in row_failure_code
            )
        ):
            raise RuntimeError("pre-admission failure code is malformed")
        created_at = parse_bound_timestamp(row["created_at"])
        updated_at = parse_bound_timestamp(row["updated_at"])
        return ControlPreAdmissionAttemptRecord(
            attempt_id=attempt_id,
            intent_sha256=str(row["intent_sha256"]),
            intent_binding=intent,
            producer_run_binding=producer_binding,
            idempotency_key_sha256=row["idempotency_key_sha256"],
            request_id=str(row["request_id"]),
            run_id=str(row["run_id"]),
            candidate_job_id=str(row["candidate_job_id"]),
            job_id=row["job_id"],
            tenant_id=row["tenant_id"],
            cell_id=row["cell_id"],
            actor_subject=row["actor_subject"],
            effective_execution_profile=str(row["effective_execution_profile"]),
            status=status,
            producer_event_ids=tuple(aggregate_refs),
            producer_event_observation=aggregate_observation,
            producer_no_call_reason=aggregate_no_call_reason,
            failure_code=row["failure_code"],
            created_at=created_at,
            updated_at=updated_at,
            history=tuple(history),
            shared_owner=shared_owner,
        )

    def _row_to_outbox_record(self, row: Any) -> ControlOutboxRecord:
        payload_json = row["payload_json"] if "payload_json" in row.keys() else "{}"
        return ControlOutboxRecord(
            event_id=str(row["event_id"]),
            topic=str(row["topic"]),
            event_key=row["event_key"],
            state=str(row["state"] or "pending"),
            job_id=row["job_id"],
            run_id=row["run_id"],
            payload=json.loads(payload_json or "{}"),
            created_at=_parse_dt(row["created_at"]) or _utc_now(),
            published_at=_parse_dt(row["published_at"]),
            attempt=int(row["attempt"] or 0),
            error_message=row["error_message"],
        )

    def _row_to_diagnostic_event_record(self, row: Any) -> ControlDiagnosticEventRecord:
        payload_inline_json = (
            row["payload_inline_json"] if "payload_inline_json" in row.keys() else None
        )
        return ControlDiagnosticEventRecord(
            row_id=int(row["row_id"]),
            event=DiagnosticEvent.model_validate_json(row["event_json"]),
            payload_ref=row["payload_ref"],
            payload_inline=(
                json.loads(payload_inline_json)
                if isinstance(payload_inline_json, str) and payload_inline_json
                else None
            ),
            payload_sha256=row["payload_sha256"],
            created_at=_parse_dt(row["created_at"]) or _utc_now(),
        )

    def _row_to_dead_letter_record(self, row: Any) -> ControlDeadLetterRecord:
        return ControlDeadLetterRecord(
            job_id=str(row["job_id"]),
            kind=_coerce_control_job_kind(row["job_kind"]),
            run_id=row["run_id"],
            pipeline_id=row["pipeline_id"],
            attempt=int(row["attempt"] or 0),
            error_message=str(row["error_message"] or ""),
            failed_at=_parse_dt(row["failed_at"]) or _utc_now(),
            acknowledged_at=_parse_dt(row["acknowledged_at"]),
            acknowledged_by=row["acknowledged_by"],
        )

    def _enqueue_dead_letter_job(
        self,
        *,
        record: ControlJobRecord,
        failed_at: datetime,
    ) -> None:
        params = (
            record.job_id,
            record.kind,
            record.run_id,
            record.pipeline_id,
            record.attempt,
            _job_dead_letter_error_message(record.error_message),
            _iso(failed_at),
        )
        if self.backend == "sqlite":
            self._execute(
                """
                INSERT INTO control_dead_letter_jobs (
                    job_id, job_kind, run_id, pipeline_id, attempt, error_message, failed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    job_kind = excluded.job_kind,
                    run_id = excluded.run_id,
                    pipeline_id = excluded.pipeline_id,
                    attempt = excluded.attempt,
                    error_message = excluded.error_message,
                    failed_at = excluded.failed_at,
                    acknowledged_at = NULL,
                    acknowledged_by = NULL
                """,
                params,
            )
            return
        self._execute(
            """
            INSERT INTO control_dead_letter_jobs (
                job_id, job_kind, run_id, pipeline_id, attempt, error_message, failed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (job_id) DO UPDATE SET
                job_kind = EXCLUDED.job_kind,
                run_id = EXCLUDED.run_id,
                pipeline_id = EXCLUDED.pipeline_id,
                attempt = EXCLUDED.attempt,
                error_message = EXCLUDED.error_message,
                failed_at = EXCLUDED.failed_at,
                acknowledged_at = NULL,
                acknowledged_by = NULL
            """,
            params,
        )

    def _emit_job_outbox_event(
        self,
        *,
        record: ControlJobRecord,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        topic = _job_event_topic(event_type)
        event_key = None if event_type == "job_progress" else f"{record.job_id}:{event_type}"
        recovery_scoped = False
        if record.kind == "acquisition" and event_type in {"job_running", "job_failed"}:
            failures = self._fetchall(
                "SELECT event_id, job_id, event_type, payload_json, created_at "
                "FROM control_job_events WHERE job_id = ? AND event_type = 'job_failed'",
                (record.job_id,),
            )
            recovery_scoped = any(
                type(event.payload.get("attempt")) is int
                and 0 < event.payload["attempt"] < record.attempt
                for row in failures
                for event in (
                    self._control_job_lifecycle_event_record_from_row(
                        row, expected_job_id=record.job_id, expected_event_type="job_failed"
                    ),
                )
            )
        if recovery_scoped:
            event_key = f"{record.job_id}:{event_type}:attempt:{record.attempt}"
        outbox_payload = {
            **_control_job_outbox_identity_envelope(record),
            **payload,
        }
        self.enqueue_outbox_event(
            topic=topic,
            event_key=event_key,
            job_id=record.job_id,
            run_id=record.run_id,
            payload=outbox_payload,
            **({"require_new": True} if event_type == "job_cancelled" else {}),
            **({"require_matching_payload": True} if recovery_scoped else {}),
        )

    def _profile_queue_entries(self, now: datetime) -> list[QueueEntry]:
        """Read capacity and expire pending jobs atomically with admission or lease.

        SQLite already owns the immediate writer. On Postgres the transaction
        lock serializes the short count-and-claim step across worker processes.
        Neither lock survives until a handler or provider is invoked.
        """
        if self.backend == "postgres":
            self._fetchone("SELECT pg_advisory_xact_lock(?)", (0x504F534C4C4D,))

        rows = self._fetchall(
            """
            SELECT j.job_id, j.run_id, j.state, j.created_at, e.payload_json
            FROM control_jobs j JOIN control_job_events e ON j.job_id = e.job_id
            WHERE j.job_kind = 'natural_language_run' AND j.state IN ('pending','running')
              AND e.event_type = 'job_created' AND e.payload_json LIKE ?
            """,
            (f'%"{PROFILE_KEY}"%',),
        )
        entries: list[QueueEntry] = []
        for row in rows:
            created = _parse_dt(row["created_at"])
            if created is None:
                raise ValueError("nl_queue_creation_time_invalid")
            entry = QueueEntry.read(row, created)
            if not entry.running and now >= entry.deadline:
                self._record_profile_wait(entry, "nl_profile_queue_expired")
            else:
                entries.append(entry)
        return entries

    def _record_profile_wait(self, entry: QueueEntry, reason: str | None) -> ControlJobRecord:
        job = self.get_job(entry.job_id)
        if job is None or job.state != "pending":
            raise RuntimeError("nl_queue_pending_job_missing")
        observation = entry.observation(status="refused" if reason else "queued", reason=reason)
        progress = {**job.progress, "llm_profile_queue": observation}
        if reason:
            self._fail_job_in_transaction(
                job_id=job.job_id,
                error_message=reason,
                capability_manifest_ref=None,
                progress=progress,
                fence=None,
            )
        else:
            self.upsert_progress(job_id=job.job_id, progress=progress)
        self.append_event(job_id=job.job_id, event_type="llm_profile_queue", payload=observation)
        updated = self.get_job(job.job_id)
        if updated is None:
            raise RuntimeError("nl_queue_pending_job_missing")
        return updated

    def _profile_lease_eligibility(
        self, now: datetime, execution_profile: ExecutionProfile | None
    ) -> tuple[str, tuple[Any, ...]]:
        predicate, parameters = _lease_eligibility(now, execution_profile)
        entries = self._profile_queue_entries(now)
        occupancy = Occupancy(entries)
        blocked = [entry.job_id for entry in entries if occupancy.blocked(entry)]
        if not blocked:
            return predicate, parameters
        if self.backend == "sqlite":
            return (
                f"({predicate}) AND job_id NOT IN (SELECT value FROM json_each(?))",
                (*parameters, json.dumps(blocked)),
            )
        return f"({predicate}) AND NOT (job_id = ANY(?))", (*parameters, blocked)

    def _lease_next_sqlite(
        self, *, worker_id: str, lease_seconds: int, execution_profile: ExecutionProfile | None
    ) -> ControlJobRecord | None:
        now = _utc_now()
        predicate, parameters = self._profile_lease_eligibility(now, execution_profile)
        lease_expires_at = now + timedelta(seconds=max(lease_seconds, 1))
        with self._lock:
            with self._sqlite_mutation_connection() as conn:
                try:
                    row = conn.execute(
                        f"""
                        SELECT job_id
                        FROM control_jobs
                        WHERE {predicate}
                        ORDER BY created_at ASC
                        LIMIT 1
                        """,
                        parameters,
                    ).fetchone()
                    if row is None:
                        return None
                    job_id = str(row["job_id"])
                    conn.execute(
                        """
                        UPDATE control_jobs
                        SET state = 'running',
                            started_at = COALESCE(started_at, ?),
                            lease_owner = ?,
                            lease_expires_at = ?,
                            attempt = attempt + 1
                        WHERE job_id = ?
                        """,
                        (_iso(now), worker_id, _iso(lease_expires_at), job_id),
                    )
                except Exception:
                    raise
        return self.get_job(job_id)

    def _lease_next_postgres(
        self, *, worker_id: str, lease_seconds: int, execution_profile: ExecutionProfile | None
    ) -> ControlJobRecord | None:
        now = _utc_now()
        predicate, parameters = self._profile_lease_eligibility(now, execution_profile)
        lease_expires_at = now + timedelta(seconds=max(lease_seconds, 1))
        with self._postgres_mutation_cursor() as cur:
            cur.execute(
                self._translate_sql(f"""
                WITH candidate AS (
                    SELECT job_id
                    FROM control_jobs
                    WHERE {predicate}
                    ORDER BY created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE control_jobs j
                SET state = 'running',
                    started_at = COALESCE(started_at, %s),
                    lease_owner = %s,
                    lease_expires_at = %s,
                    attempt = attempt + 1
                FROM candidate
                WHERE j.job_id = candidate.job_id
                RETURNING j.job_id
                """),
                (*parameters, _iso(now), worker_id, _iso(lease_expires_at)),
            )
            row = cur.fetchone()
            if row is None:
                return None
            job_id = row[0]
        return self.get_job(str(job_id))

    def _ensure_sqlite_schema(self) -> None:
        with self._lock:
            with self._sqlite_connection() as conn:
                conn.executescript(
                    """
                    PRAGMA journal_mode=WAL;
                    PRAGMA synchronous=NORMAL;
                    PRAGMA temp_store=MEMORY;
                    PRAGMA busy_timeout=5000;
                    PRAGMA foreign_keys=ON;
                    CREATE TABLE IF NOT EXISTS control_jobs (
                        job_id TEXT PRIMARY KEY,
                        job_kind TEXT NOT NULL,
                        state TEXT NOT NULL,
                        run_id TEXT,
                        pipeline_id TEXT,
                        requested_profile TEXT,
                        effective_profile TEXT NOT NULL,
                        policy_flags_json TEXT NOT NULL,
                        capability_manifest_ref TEXT,
                        payload_ref TEXT,
                        submitted_by TEXT,
                        created_at TEXT NOT NULL,
                        started_at TEXT,
                        finished_at TEXT,
                        lease_owner TEXT,
                        lease_expires_at TEXT,
                        attempt INTEGER NOT NULL DEFAULT 0,
                        error_message TEXT,
                        method_execution_selection_json TEXT
                    );
                    CREATE TABLE IF NOT EXISTS control_job_events (
                        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        job_id TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS control_pre_admission_attempts (
                        attempt_id TEXT PRIMARY KEY, intent_sha256 TEXT NOT NULL,
                        intent_binding_json TEXT NOT NULL, producer_run_binding_json TEXT,
                        idempotency_key_sha256 TEXT, owner_token TEXT, request_id TEXT NOT NULL,
                        run_id TEXT NOT NULL, candidate_job_id TEXT NOT NULL, job_id TEXT,
                        tenant_id TEXT, cell_id TEXT, actor_subject TEXT,
                        effective_execution_profile TEXT NOT NULL, status TEXT NOT NULL,
                        producer_event_ids_json TEXT NOT NULL,
                        producer_event_observation TEXT NOT NULL, failure_code TEXT,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS control_pre_admission_attempt_events (
                        event_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL,
                        sequence_no INTEGER NOT NULL, event_type TEXT NOT NULL,
                        payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
                        FOREIGN KEY(attempt_id) REFERENCES control_pre_admission_attempts(attempt_id),
                        UNIQUE(attempt_id, sequence_no)
                    );
                    CREATE TABLE IF NOT EXISTS control_job_progress (
                        job_id TEXT PRIMARY KEY,
                        progress_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS runtime_acquisition_action_heads (
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        source_job_id TEXT NOT NULL,
                        route_id TEXT NOT NULL,
                        action_generation INTEGER NOT NULL,
                        head_generation INTEGER NOT NULL,
                        receipt_ref TEXT NOT NULL,
                        receipt_sha256 TEXT NOT NULL,
                        durable_event_id TEXT NOT NULL,
                        coarse_phase TEXT NOT NULL,
                        receipt_phase TEXT NOT NULL,
                        recovery_state TEXT NOT NULL,
                        job_id TEXT NOT NULL,
                        predecessor_receipt_ref TEXT,
                        evaluation_frontier_before_ref TEXT,
                        evaluation_frontier_ref TEXT,
                        receipt_manifest_profile_sha256 TEXT,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (
                            tenant_id, cell_id, run_id, source_job_id, route_id,
                            action_generation, head_generation
                        )
                    );
                    CREATE TABLE IF NOT EXISTS runtime_acquisition_evaluation_frontier_heads (
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        source_job_id TEXT NOT NULL,
                        design_problem_ref TEXT NOT NULL,
                        candidate_id TEXT NOT NULL,
                        revision INTEGER NOT NULL,
                        frontier_ref TEXT,
                        PRIMARY KEY (
                            tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id
                        )
                    );
                    CREATE TABLE IF NOT EXISTS runtime_acquisition_evaluation_frontier_versions (
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        source_job_id TEXT NOT NULL,
                        design_problem_ref TEXT NOT NULL,
                        candidate_id TEXT NOT NULL,
                        revision INTEGER NOT NULL,
                        frontier_ref TEXT NOT NULL UNIQUE,
                        selected_evaluation_witness_ref TEXT NOT NULL,
                        selected_evaluation_content_hash TEXT NOT NULL,
                        basis_ref TEXT,
                        basis_content_hash TEXT,
                        decision_ref TEXT,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (
                            tenant_id, cell_id, source_job_id, design_problem_ref,
                            candidate_id, revision
                        )
                    );
                    CREATE TABLE IF NOT EXISTS runtime_generic_model_input_evaluation_frontier_heads (
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        source_job_id TEXT NOT NULL,
                        design_problem_ref TEXT NOT NULL,
                        candidate_id TEXT NOT NULL,
                        family TEXT NOT NULL CHECK (family = 'generic_program_graph'),
                        revision INTEGER NOT NULL,
                        frontier_ref TEXT,
                        PRIMARY KEY (
                            tenant_id, cell_id, source_job_id, design_problem_ref,
                            candidate_id, family
                        )
                    );
                    CREATE TABLE IF NOT EXISTS runtime_generic_model_input_evaluation_frontier_versions (
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        source_job_id TEXT NOT NULL,
                        design_problem_ref TEXT NOT NULL,
                        candidate_id TEXT NOT NULL,
                        family TEXT NOT NULL CHECK (family = 'generic_program_graph'),
                        revision INTEGER NOT NULL,
                        frontier_ref TEXT NOT NULL UNIQUE,
                        basis_ref_json TEXT NOT NULL,
                        basis_content_hash TEXT NOT NULL,
                        selected_evaluation_json TEXT NOT NULL,
                        selected_evaluation_content_hash TEXT NOT NULL,
                        selection_decision_ref_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (
                            tenant_id, cell_id, source_job_id, design_problem_ref,
                            candidate_id, family, revision
                        )
                    );
                    CREATE INDEX IF NOT EXISTS idx_generic_model_input_frontier_candidate
                        ON runtime_generic_model_input_evaluation_frontier_versions(
                            tenant_id, cell_id, source_job_id, family, revision, candidate_id
                        );
                    CREATE TABLE IF NOT EXISTS runtime_generic_model_input_evaluation_uses (
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        source_job_id TEXT NOT NULL,
                        design_problem_ref TEXT NOT NULL,
                        candidate_id TEXT NOT NULL,
                        family TEXT NOT NULL CHECK (family = 'generic_program_graph'),
                        action_job_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        attempt INTEGER NOT NULL CHECK (attempt > 0),
                        decision_ref_json TEXT NOT NULL,
                        decision_content_hash TEXT NOT NULL,
                        current_basis_ref_json TEXT NOT NULL,
                        comparison_result TEXT NOT NULL CHECK (
                            comparison_result IN ('initial', 'equivalent', 'different', 'not_established')
                        ),
                        predicate_provenance TEXT NOT NULL CHECK (
                            predicate_provenance IN ('recomputed', 'not_established')
                        ),
                        frontier_revision INTEGER NOT NULL,
                        frontier_ref TEXT,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (
                            tenant_id, cell_id, source_job_id, design_problem_ref,
                            candidate_id, family, action_job_id
                        )
                    );
                    CREATE TABLE IF NOT EXISTS control_worker_leases (
                        worker_id TEXT PRIMARY KEY,
                        state TEXT NOT NULL,
                        backend TEXT,
                        active_job_id TEXT,
                        metadata_json TEXT NOT NULL,
                        heartbeat_at TEXT NOT NULL,
                        lease_expires_at TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS control_outbox_events (
                        event_id TEXT PRIMARY KEY,
                        topic TEXT NOT NULL,
                        event_key TEXT,
                        state TEXT NOT NULL,
                        job_id TEXT,
                        run_id TEXT,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        published_at TEXT,
                        attempt INTEGER NOT NULL DEFAULT 0,
                        error_message TEXT
                    );
                    CREATE TABLE IF NOT EXISTS control_search_hte_delivery_order (
                        sequence_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS control_diagnostic_events (
                        row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        job_id TEXT NOT NULL,
                        trace_id TEXT NOT NULL,
                        span_id TEXT NOT NULL,
                        event_json TEXT NOT NULL,
                        payload_ref TEXT,
                        payload_inline_json TEXT,
                        payload_sha256 TEXT,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS runtime_operation_intents (
                        purpose TEXT NOT NULL,
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        actor_subject_sha256 TEXT NOT NULL,
                        scope_kind TEXT NOT NULL DEFAULT 'run',
                        scope_id TEXT NOT NULL DEFAULT '',
                        run_id TEXT NOT NULL,
                        intent_id TEXT NOT NULL,
                        body_sha256 TEXT NOT NULL,
                        state TEXT NOT NULL CHECK (
                            state IN ('pending', 'completed', 'refused', 'recovery_required')
                        ),
                        owner_token TEXT,
                        result_ref_json TEXT,
                        event_id TEXT UNIQUE,
                        reason_code TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (
                            purpose, tenant_id, cell_id, actor_subject_sha256,
                            scope_kind, scope_id, intent_id
                        ),
                        CHECK (
                            (state IN ('pending', 'completed') AND reason_code IS NULL)
                            OR (state IN ('refused', 'recovery_required') AND reason_code IS NOT NULL)
                        ),
                        CHECK (
                            (state = 'completed' AND result_ref_json IS NOT NULL AND event_id IS NOT NULL)
                            OR (state <> 'completed' AND result_ref_json IS NULL AND event_id IS NULL)
                        ),
                        CHECK ((state = 'pending') = (owner_token IS NOT NULL))
                    );
                    CREATE INDEX IF NOT EXISTS idx_runtime_operation_intents_run_state
                        ON runtime_operation_intents(run_id, purpose, state);
                    CREATE TABLE IF NOT EXISTS control_dead_letter_jobs (
                        job_id TEXT PRIMARY KEY,
                        job_kind TEXT NOT NULL,
                        run_id TEXT,
                        pipeline_id TEXT,
                        attempt INTEGER NOT NULL DEFAULT 0,
                        error_message TEXT NOT NULL,
                        failed_at TEXT NOT NULL,
                        acknowledged_at TEXT,
                        acknowledged_by TEXT
                    );
                    CREATE TABLE IF NOT EXISTS runtime_scenario_heads (
                        scenario_id TEXT PRIMARY KEY,
                        baseline_run_id TEXT NOT NULL,
                        revision INTEGER NOT NULL CHECK (revision > 0),
                        artifact_ref TEXT NOT NULL,
                        manifest_hash TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS runtime_framing_proposal_heads (
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        actor_subject TEXT NOT NULL,
                        case_id TEXT NOT NULL,
                        revision INTEGER NOT NULL CHECK (revision >= 0),
                        proposal_ref_json TEXT,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, cell_id, actor_subject, case_id),
                        CHECK (
                            (revision = 0 AND proposal_ref_json IS NULL)
                            OR (revision > 0 AND proposal_ref_json IS NOT NULL)
                        )
                    );
                    CREATE TABLE IF NOT EXISTS runtime_framing_proposal_reservations (
                        reservation_id TEXT NOT NULL UNIQUE,
                        tenant_id TEXT NOT NULL,
                        cell_id TEXT NOT NULL,
                        actor_subject TEXT NOT NULL,
                        case_id TEXT NOT NULL,
                        request_key TEXT NOT NULL,
                        request_digest TEXT NOT NULL,
                        previous_revision_ref_json TEXT,
                        state TEXT NOT NULL CHECK (
                            state IN ('reserved', 'indeterminate', 'committed')
                        ),
                        lease_token TEXT,
                        lease_expires_at TEXT NOT NULL,
                        proposal_ref_json TEXT,
                        committed_revision INTEGER,
                        committed_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (
                            tenant_id, cell_id, actor_subject, case_id, request_key
                        ),
                        CHECK (
                            (state = 'reserved' AND lease_token IS NOT NULL
                                AND proposal_ref_json IS NULL AND committed_revision IS NULL
                                AND committed_at IS NULL)
                            OR (state = 'indeterminate' AND lease_token IS NULL
                                AND proposal_ref_json IS NULL AND committed_revision IS NULL
                                AND committed_at IS NULL)
                            OR (state = 'committed' AND lease_token IS NULL
                                AND proposal_ref_json IS NOT NULL
                                AND committed_revision IS NOT NULL AND committed_revision > 0
                                AND committed_at IS NOT NULL)
                        )
                    );
                    CREATE INDEX IF NOT EXISTS idx_runtime_framing_proposal_scope_state
                        ON runtime_framing_proposal_reservations (
                            tenant_id, cell_id, actor_subject, case_id, state
                        );
                    CREATE TABLE IF NOT EXISTS runtime_step_up_replays (
                        assertion_digest TEXT PRIMARY KEY,
                        expires_at INTEGER NOT NULL,
                        consumed_at INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS runtime_human_decision_reservations (
                        tenant_id TEXT NOT NULL,
                        governed_action_key TEXT NOT NULL,
                        reservation_id TEXT NOT NULL UNIQUE,
                        reservation_version INTEGER NOT NULL CHECK (reservation_version > 0),
                        binding_sha256 TEXT NOT NULL,
                        state TEXT NOT NULL CHECK (
                            state IN (
                                'reserved', 'committed',
                                'recovery_required', 'reconciled_empty',
                                'reconciled_orphan', 'expired'
                            )
                        ),
                        reserved_at TEXT NOT NULL,
                        lease_expires_at TEXT NOT NULL,
                        record_valid_until TEXT NOT NULL,
                        record_ref TEXT,
                        record_sha256 TEXT,
                        durable_event_id TEXT,
                        committed_at TEXT,
                        reconciled_at TEXT,
                        PRIMARY KEY (
                            tenant_id, governed_action_key, reservation_version
                        )
                    );
                    CREATE INDEX IF NOT EXISTS idx_control_jobs_state_created_at
                        ON control_jobs(state, created_at);
                    CREATE INDEX IF NOT EXISTS idx_control_jobs_run_kind_job
                        ON control_jobs(run_id, job_kind, job_id);
                    CREATE INDEX IF NOT EXISTS idx_control_job_events_job_type_event_id
                        ON control_job_events(job_id, event_type, event_id);
                    CREATE INDEX IF NOT EXISTS idx_control_jobs_pipeline_id
                        ON control_jobs(pipeline_id);
                    CREATE INDEX IF NOT EXISTS idx_control_worker_leases_expires_at
                        ON control_worker_leases(lease_expires_at);
                    CREATE INDEX IF NOT EXISTS idx_control_outbox_state_created_at
                        ON control_outbox_events(state, created_at);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_control_outbox_topic_event_key
                        ON control_outbox_events(topic, event_key)
                        WHERE event_key IS NOT NULL;
                    CREATE INDEX IF NOT EXISTS idx_control_pre_admission_events_attempt_sequence
                        ON control_pre_admission_attempt_events(attempt_id, sequence_no);
                    CREATE INDEX IF NOT EXISTS idx_control_diagnostic_events_event_id
                        ON control_diagnostic_events(event_id);
                    CREATE INDEX IF NOT EXISTS idx_control_diagnostic_events_run_job
                        ON control_diagnostic_events(run_id, job_id, row_id);
                    CREATE INDEX IF NOT EXISTS idx_control_dead_letter_ack_failed_at
                        ON control_dead_letter_jobs(acknowledged_at, failed_at);
                    CREATE INDEX IF NOT EXISTS idx_runtime_scenario_heads_baseline_run
                        ON runtime_scenario_heads(baseline_run_id, scenario_id);
                    CREATE INDEX IF NOT EXISTS idx_runtime_step_up_replays_expires_at
                        ON runtime_step_up_replays(expires_at);
                    CREATE INDEX IF NOT EXISTS idx_runtime_human_decision_reservation_state
                        ON runtime_human_decision_reservations(state, lease_expires_at);
                    CREATE UNIQUE INDEX IF NOT EXISTS
                        uq_runtime_human_decision_live_action
                        ON runtime_human_decision_reservations(
                            tenant_id, governed_action_key
                        )
                        WHERE state IN ('reserved', 'recovery_required', 'committed');
                    """
                )
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(_PROTECTED_PROMOTION_HEAD_DDL)
                    conn.execute(_PROTECTED_PROMOTION_EFFECT_DDL)
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO control_search_hte_delivery_order (
                            event_id, created_at
                        )
                        SELECT event_id, created_at
                        FROM control_outbox_events
                        WHERE topic = 'control.search.hte_completed'
                        ORDER BY created_at ASC, event_id ASC
                        """
                    )
                    action_head_columns = {
                        str(row[1])
                        for row in conn.execute(
                            "PRAGMA table_info(runtime_acquisition_action_heads)"
                        )
                    }
                    for column in (
                        "evaluation_frontier_before_ref",
                        "evaluation_frontier_ref",
                        "receipt_manifest_profile_sha256",
                    ):
                        if column not in action_head_columns:
                            conn.execute(
                                "ALTER TABLE runtime_acquisition_action_heads ADD COLUMN "
                                + column
                                + " TEXT"
                            )
                    operation_columns = {
                        str(row[1])
                        for row in conn.execute("PRAGMA table_info(runtime_operation_intents)")
                    }
                    if "scope_kind" not in operation_columns:
                        conn.execute(
                            "ALTER TABLE runtime_operation_intents ADD COLUMN scope_kind TEXT"
                        )
                    if "scope_id" not in operation_columns:
                        conn.execute(
                            "ALTER TABLE runtime_operation_intents ADD COLUMN scope_id TEXT"
                        )
                    conn.execute(
                        "UPDATE runtime_operation_intents SET scope_kind = 'run', scope_id = run_id "
                        "WHERE purpose = 'run.predictive_calibration.v1' "
                        "AND scope_id IS NULL AND scope_kind IS NULL"
                    )
                    conn.execute(
                        "UPDATE runtime_operation_intents SET scope_kind = 'route', scope_id = 'control.runs.nl' "
                        "WHERE purpose = 'control.nl_pre_admission.v1' "
                        "AND scope_id IS NULL AND scope_kind IS NULL"
                    )
                    invalid_scope = conn.execute(
                        "SELECT COUNT(*) FROM runtime_operation_intents WHERE "
                        "scope_id IS NULL OR scope_kind IS NULL OR scope_id = '' "
                        "OR scope_kind NOT IN ('run', 'route') "
                        "OR (scope_kind = 'run' AND scope_id <> run_id) "
                        "OR (purpose = 'run.predictive_calibration.v1' AND scope_kind <> 'run') "
                        "OR (purpose = 'control.nl_pre_admission.v1' AND "
                        "(scope_kind <> 'route' OR scope_id <> 'control.runs.nl'))"
                    ).fetchone()[0]
                    if int(invalid_scope):
                        raise RuntimeError(
                            "runtime_operation_scope_migration_has_unclassified_rows"
                        )
                    control_job_columns = {
                        str(row[1]) for row in conn.execute("PRAGMA table_info(control_jobs)")
                    }
                    if "method_execution_selection_json" not in control_job_columns:
                        conn.execute(
                            "ALTER TABLE control_jobs ADD COLUMN method_execution_selection_json TEXT"
                        )
                    attempt_columns = {
                        str(row[1])
                        for row in conn.execute("PRAGMA table_info(control_pre_admission_attempts)")
                    }
                    if "owner_token" not in attempt_columns:
                        conn.execute(
                            "ALTER TABLE control_pre_admission_attempts ADD COLUMN owner_token TEXT"
                        )
                    conn.execute("DROP INDEX IF EXISTS idx_control_pre_admission_idempotency_scope")
                    conn.execute(
                        "DROP INDEX IF EXISTS idx_runtime_operation_intents_scope_identity"
                    )
                    operation_pk = tuple(
                        str(row[1])
                        for row in sorted(
                            (
                                row
                                for row in conn.execute(
                                    "PRAGMA table_info(runtime_operation_intents)"
                                )
                                if int(row[5])
                            ),
                            key=lambda row: int(row[5]),
                        )
                    )
                    expected_operation_pk = (
                        "purpose",
                        "tenant_id",
                        "cell_id",
                        "actor_subject_sha256",
                        "scope_kind",
                        "scope_id",
                        "intent_id",
                    )
                    if operation_pk != expected_operation_pk:
                        conn.execute(
                            """CREATE TABLE runtime_operation_intents_scope_migrating (
                                purpose TEXT NOT NULL,
                                tenant_id TEXT NOT NULL,
                                cell_id TEXT NOT NULL,
                                actor_subject_sha256 TEXT NOT NULL,
                                scope_kind TEXT NOT NULL,
                                scope_id TEXT NOT NULL,
                                run_id TEXT NOT NULL,
                                intent_id TEXT NOT NULL,
                                body_sha256 TEXT NOT NULL,
                                state TEXT NOT NULL CHECK (
                                    state IN ('pending', 'completed', 'refused', 'recovery_required')
                                ),
                                owner_token TEXT,
                                result_ref_json TEXT,
                                event_id TEXT UNIQUE,
                                reason_code TEXT,
                                created_at TEXT NOT NULL,
                                updated_at TEXT NOT NULL,
                                PRIMARY KEY (
                                    purpose, tenant_id, cell_id, actor_subject_sha256,
                                    scope_kind, scope_id, intent_id
                                ),
                                CHECK (
                                    (state IN ('pending', 'completed') AND reason_code IS NULL)
                                    OR (state IN ('refused', 'recovery_required') AND reason_code IS NOT NULL)
                                ),
                                CHECK (
                                    (state = 'completed' AND result_ref_json IS NOT NULL AND event_id IS NOT NULL)
                                    OR (state <> 'completed' AND result_ref_json IS NULL AND event_id IS NULL)
                                ),
                                CHECK ((state = 'pending') = (owner_token IS NOT NULL))
                            )"""
                        )
                        conn.execute(
                            """INSERT INTO runtime_operation_intents_scope_migrating (
                                purpose, tenant_id, cell_id, actor_subject_sha256, scope_kind, scope_id,
                                run_id, intent_id, body_sha256, state, owner_token, result_ref_json,
                                event_id, reason_code, created_at, updated_at
                            ) SELECT purpose, tenant_id, cell_id, actor_subject_sha256, scope_kind, scope_id,
                                run_id, intent_id, body_sha256, state, owner_token, result_ref_json,
                                event_id, reason_code, created_at, updated_at
                              FROM runtime_operation_intents"""
                        )
                        conn.execute("DROP TABLE runtime_operation_intents")
                        conn.execute(
                            "ALTER TABLE runtime_operation_intents_scope_migrating "
                            "RENAME TO runtime_operation_intents"
                        )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_runtime_operation_intents_run_state "
                        "ON runtime_operation_intents(run_id, purpose, state)"
                    )
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

    def _ensure_postgres_schema(self) -> None:
        with self._postgres_cursor() as cur:
            cur.execute(_PROTECTED_PROMOTION_HEAD_DDL)
            cur.execute(_PROTECTED_PROMOTION_EFFECT_DDL)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_jobs (
                    job_id TEXT PRIMARY KEY,
                    job_kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    run_id TEXT,
                    pipeline_id TEXT,
                    requested_profile TEXT,
                    effective_profile TEXT NOT NULL,
                    policy_flags_json TEXT NOT NULL,
                    capability_manifest_ref TEXT,
                    payload_ref TEXT,
                    submitted_by TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    started_at TIMESTAMPTZ,
                    finished_at TIMESTAMPTZ,
                    lease_owner TEXT,
                    lease_expires_at TIMESTAMPTZ,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    method_execution_selection_json TEXT
                )
                """
            )
            cur.execute(
                "ALTER TABLE control_jobs ADD COLUMN IF NOT EXISTS method_execution_selection_json TEXT"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_job_events (
                    event_id BIGSERIAL PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_pre_admission_attempts (
                    attempt_id TEXT PRIMARY KEY, intent_sha256 TEXT NOT NULL,
                    intent_binding_json TEXT NOT NULL, producer_run_binding_json TEXT,
                    idempotency_key_sha256 TEXT, owner_token TEXT, request_id TEXT NOT NULL,
                    run_id TEXT NOT NULL, candidate_job_id TEXT NOT NULL, job_id TEXT,
                    tenant_id TEXT, cell_id TEXT, actor_subject TEXT,
                    effective_execution_profile TEXT NOT NULL, status TEXT NOT NULL,
                    producer_event_ids_json TEXT NOT NULL,
                    producer_event_observation TEXT NOT NULL, failure_code TEXT,
                    created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_pre_admission_attempt_events (
                    event_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL,
                    sequence_no INTEGER NOT NULL, event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL,
                    FOREIGN KEY(attempt_id) REFERENCES control_pre_admission_attempts(attempt_id),
                    UNIQUE(attempt_id, sequence_no)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_job_progress (
                    job_id TEXT PRIMARY KEY,
                    progress_json TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_acquisition_action_heads (
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    source_job_id TEXT NOT NULL,
                    route_id TEXT NOT NULL,
                    action_generation INTEGER NOT NULL,
                    head_generation INTEGER NOT NULL,
                    receipt_ref TEXT NOT NULL,
                    receipt_sha256 TEXT NOT NULL,
                    durable_event_id TEXT NOT NULL,
                    coarse_phase TEXT NOT NULL,
                    receipt_phase TEXT NOT NULL,
                    recovery_state TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    predecessor_receipt_ref TEXT,
                    evaluation_frontier_before_ref TEXT,
                    evaluation_frontier_ref TEXT,
                    receipt_manifest_profile_sha256 TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (
                        tenant_id, cell_id, run_id, source_job_id, route_id,
                        action_generation, head_generation
                    )
                )
                """
            )
            cur.execute(
                "ALTER TABLE runtime_acquisition_action_heads "
                "ADD COLUMN IF NOT EXISTS evaluation_frontier_before_ref TEXT"
            )
            cur.execute(
                "ALTER TABLE runtime_acquisition_action_heads "
                "ADD COLUMN IF NOT EXISTS evaluation_frontier_ref TEXT"
            )
            cur.execute(
                "ALTER TABLE runtime_acquisition_action_heads "
                "ADD COLUMN IF NOT EXISTS receipt_manifest_profile_sha256 TEXT"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_acquisition_evaluation_frontier_heads (
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    source_job_id TEXT NOT NULL,
                    design_problem_ref TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    frontier_ref TEXT,
                    PRIMARY KEY (
                        tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id
                    )
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_acquisition_evaluation_frontier_versions (
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    source_job_id TEXT NOT NULL,
                    design_problem_ref TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    frontier_ref TEXT NOT NULL UNIQUE,
                    selected_evaluation_witness_ref TEXT NOT NULL,
                    selected_evaluation_content_hash TEXT NOT NULL,
                    basis_ref TEXT,
                    basis_content_hash TEXT,
                    decision_ref TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (
                        tenant_id, cell_id, source_job_id, design_problem_ref,
                        candidate_id, revision
                    )
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_generic_model_input_evaluation_frontier_heads (
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    source_job_id TEXT NOT NULL,
                    design_problem_ref TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    family TEXT NOT NULL CHECK (family = 'generic_program_graph'),
                    revision INTEGER NOT NULL,
                    frontier_ref TEXT,
                    PRIMARY KEY (
                        tenant_id, cell_id, source_job_id, design_problem_ref,
                        candidate_id, family
                    )
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_generic_model_input_evaluation_frontier_versions (
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    source_job_id TEXT NOT NULL,
                    design_problem_ref TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    family TEXT NOT NULL CHECK (family = 'generic_program_graph'),
                    revision INTEGER NOT NULL,
                    frontier_ref TEXT NOT NULL UNIQUE,
                    basis_ref_json TEXT NOT NULL,
                    basis_content_hash TEXT NOT NULL,
                    selected_evaluation_json TEXT NOT NULL,
                    selected_evaluation_content_hash TEXT NOT NULL,
                    selection_decision_ref_json TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (
                        tenant_id, cell_id, source_job_id, design_problem_ref,
                        candidate_id, family, revision
                    )
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_generic_model_input_frontier_candidate
                ON runtime_generic_model_input_evaluation_frontier_versions(
                    tenant_id, cell_id, source_job_id, family, revision, candidate_id
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_generic_model_input_evaluation_uses (
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    source_job_id TEXT NOT NULL,
                    design_problem_ref TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    family TEXT NOT NULL CHECK (family = 'generic_program_graph'),
                    action_job_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL CHECK (attempt > 0),
                    decision_ref_json TEXT NOT NULL,
                    decision_content_hash TEXT NOT NULL,
                    current_basis_ref_json TEXT NOT NULL,
                    comparison_result TEXT NOT NULL CHECK (
                        comparison_result IN ('initial', 'equivalent', 'different', 'not_established')
                    ),
                    predicate_provenance TEXT NOT NULL CHECK (
                        predicate_provenance IN ('recomputed', 'not_established')
                    ),
                    frontier_revision INTEGER NOT NULL,
                    frontier_ref TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (
                        tenant_id, cell_id, source_job_id, design_problem_ref,
                        candidate_id, family, action_job_id
                    )
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_worker_leases (
                    worker_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    backend TEXT,
                    active_job_id TEXT,
                    metadata_json TEXT NOT NULL,
                    heartbeat_at TIMESTAMPTZ NOT NULL,
                    lease_expires_at TIMESTAMPTZ NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_outbox_events (
                    event_id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    event_key TEXT,
                    state TEXT NOT NULL,
                    job_id TEXT,
                    run_id TEXT,
                    payload_json TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    published_at TIMESTAMPTZ,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_search_hte_delivery_order (
                    sequence_id BIGSERIAL PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                INSERT INTO control_search_hte_delivery_order (event_id, created_at)
                SELECT event_id, created_at
                FROM control_outbox_events
                WHERE topic = 'control.search.hte_completed'
                ORDER BY created_at ASC, event_id ASC
                ON CONFLICT (event_id) DO NOTHING
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_diagnostic_events (
                    row_id BIGSERIAL PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    span_id TEXT NOT NULL,
                    event_json TEXT NOT NULL,
                    payload_ref TEXT,
                    payload_inline_json TEXT,
                    payload_sha256 TEXT,
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_operation_intents (
                    purpose TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    actor_subject_sha256 TEXT NOT NULL,
                    scope_kind TEXT NOT NULL DEFAULT 'run',
                    scope_id TEXT NOT NULL DEFAULT '',
                    run_id TEXT NOT NULL,
                    intent_id TEXT NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('pending', 'completed', 'refused', 'recovery_required')
                    ),
                    owner_token TEXT,
                    result_ref_json TEXT,
                    event_id TEXT UNIQUE,
                    reason_code TEXT,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (
                        purpose, tenant_id, cell_id, actor_subject_sha256,
                        scope_kind, scope_id, intent_id
                    ),
                    CHECK (
                        (state IN ('pending', 'completed') AND reason_code IS NULL)
                        OR (state IN ('refused', 'recovery_required') AND reason_code IS NOT NULL)
                    ),
                    CHECK (
                        (state = 'completed' AND result_ref_json IS NOT NULL AND event_id IS NOT NULL)
                        OR (state <> 'completed' AND result_ref_json IS NULL AND event_id IS NULL)
                    ),
                    CHECK ((state = 'pending') = (owner_token IS NOT NULL))
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS control_dead_letter_jobs (
                    job_id TEXT PRIMARY KEY,
                    job_kind TEXT NOT NULL,
                    run_id TEXT,
                    pipeline_id TEXT,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT NOT NULL,
                    failed_at TIMESTAMPTZ NOT NULL,
                    acknowledged_at TIMESTAMPTZ,
                    acknowledged_by TEXT
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_scenario_heads (
                    scenario_id TEXT PRIMARY KEY,
                    baseline_run_id TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK (revision > 0),
                    artifact_ref TEXT NOT NULL,
                    manifest_hash TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_framing_proposal_heads (
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    actor_subject TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK (revision >= 0),
                    proposal_ref_json TEXT,
                    updated_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (tenant_id, cell_id, actor_subject, case_id),
                    CHECK (
                        (revision = 0 AND proposal_ref_json IS NULL)
                        OR (revision > 0 AND proposal_ref_json IS NOT NULL)
                    )
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_framing_proposal_reservations (
                    reservation_id TEXT NOT NULL UNIQUE,
                    tenant_id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    actor_subject TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    request_key TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    previous_revision_ref_json TEXT,
                    state TEXT NOT NULL CHECK (
                        state IN ('reserved', 'indeterminate', 'committed')
                    ),
                    lease_token TEXT,
                    lease_expires_at TIMESTAMPTZ NOT NULL,
                    proposal_ref_json TEXT,
                    committed_revision INTEGER,
                    committed_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (
                        tenant_id, cell_id, actor_subject, case_id, request_key
                    ),
                    CHECK (
                        (state = 'reserved' AND lease_token IS NOT NULL
                            AND proposal_ref_json IS NULL AND committed_revision IS NULL
                            AND committed_at IS NULL)
                        OR (state = 'indeterminate' AND lease_token IS NULL
                            AND proposal_ref_json IS NULL AND committed_revision IS NULL
                            AND committed_at IS NULL)
                        OR (state = 'committed' AND lease_token IS NULL
                            AND proposal_ref_json IS NOT NULL
                            AND committed_revision IS NOT NULL AND committed_revision > 0
                            AND committed_at IS NOT NULL)
                    )
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_runtime_framing_proposal_scope_state
                ON runtime_framing_proposal_reservations (
                    tenant_id, cell_id, actor_subject, case_id, state
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_step_up_replays (
                    assertion_digest TEXT PRIMARY KEY,
                    expires_at BIGINT NOT NULL,
                    consumed_at BIGINT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_human_decision_reservations (
                    tenant_id TEXT NOT NULL,
                    governed_action_key TEXT NOT NULL,
                    reservation_id TEXT NOT NULL UNIQUE,
                    reservation_version INTEGER NOT NULL CHECK (reservation_version > 0),
                    binding_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN (
                            'reserved', 'committed',
                            'recovery_required', 'reconciled_empty',
                            'reconciled_orphan', 'expired'
                        )
                    ),
                    reserved_at TIMESTAMPTZ NOT NULL,
                    lease_expires_at TIMESTAMPTZ NOT NULL,
                    record_valid_until TIMESTAMPTZ NOT NULL,
                    record_ref TEXT,
                    record_sha256 TEXT,
                    durable_event_id TEXT,
                    committed_at TIMESTAMPTZ,
                    reconciled_at TIMESTAMPTZ,
                    PRIMARY KEY (
                        tenant_id, governed_action_key, reservation_version
                    )
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_jobs_run_kind_job
                ON control_jobs(run_id, job_kind, job_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_job_events_job_type_event_id
                ON control_job_events(job_id, event_type, event_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_worker_leases_expires_at
                ON control_worker_leases(lease_expires_at)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_outbox_state_created_at
                ON control_outbox_events(state, created_at)
                """
            )
            cur.execute(
                "ALTER TABLE runtime_operation_intents ADD COLUMN IF NOT EXISTS scope_kind TEXT"
            )
            cur.execute(
                "ALTER TABLE runtime_operation_intents ADD COLUMN IF NOT EXISTS scope_id TEXT"
            )
            cur.execute(
                "UPDATE runtime_operation_intents SET scope_kind = 'run', scope_id = run_id "
                "WHERE purpose = 'run.predictive_calibration.v1' "
                "AND scope_id IS NULL AND scope_kind IS NULL"
            )
            cur.execute(
                "UPDATE runtime_operation_intents SET scope_kind = 'route', scope_id = 'control.runs.nl' "
                "WHERE purpose = 'control.nl_pre_admission.v1' "
                "AND scope_id IS NULL AND scope_kind IS NULL"
            )
            cur.execute(
                "SELECT COUNT(*) FROM runtime_operation_intents WHERE "
                "scope_id IS NULL OR scope_kind IS NULL OR scope_id = '' "
                "OR scope_kind NOT IN ('run', 'route') "
                "OR (scope_kind = 'run' AND scope_id <> run_id) "
                "OR (purpose = 'run.predictive_calibration.v1' AND scope_kind <> 'run') "
                "OR (purpose = 'control.nl_pre_admission.v1' AND "
                "(scope_kind <> 'route' OR scope_id <> 'control.runs.nl'))"
            )
            invalid_scope = cur.fetchone()[0]
            if int(invalid_scope):
                raise RuntimeError("runtime_operation_scope_migration_has_unclassified_rows")
            cur.execute(
                "ALTER TABLE runtime_operation_intents ALTER COLUMN scope_kind SET NOT NULL"
            )
            cur.execute("ALTER TABLE runtime_operation_intents ALTER COLUMN scope_id SET NOT NULL")
            cur.execute(
                """DO $runtime_operation_intent_scope_pkey$
                DECLARE existing_pkey_name TEXT;
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1
                        FROM pg_constraint AS constraint_row
                        WHERE constraint_row.conrelid = 'runtime_operation_intents'::regclass
                          AND constraint_row.contype = 'p'
                          AND (
                              SELECT array_agg(
                                  attribute_row.attname::TEXT ORDER BY key_column.ordinality
                              )
                              FROM unnest(constraint_row.conkey) WITH ORDINALITY
                                   AS key_column(attnum, ordinality)
                              JOIN pg_attribute AS attribute_row
                                ON attribute_row.attrelid = constraint_row.conrelid
                               AND attribute_row.attnum = key_column.attnum
                          ) = ARRAY[
                              'purpose', 'tenant_id', 'cell_id', 'actor_subject_sha256',
                              'scope_kind', 'scope_id', 'intent_id'
                          ]::TEXT[]
                    ) THEN
                        FOR existing_pkey_name IN
                            SELECT conname FROM pg_constraint
                            WHERE conrelid = 'runtime_operation_intents'::regclass AND contype = 'p'
                        LOOP
                            EXECUTE format(
                                'ALTER TABLE runtime_operation_intents DROP CONSTRAINT %I',
                                existing_pkey_name
                            );
                        END LOOP;
                        ALTER TABLE runtime_operation_intents
                            ADD CONSTRAINT runtime_operation_intents_pkey PRIMARY KEY (
                                purpose, tenant_id, cell_id, actor_subject_sha256,
                                scope_kind, scope_id, intent_id
                            );
                    END IF;
                END
                $runtime_operation_intent_scope_pkey$"""
            )
            cur.execute("DROP INDEX IF EXISTS idx_runtime_operation_intents_scope_identity")
            cur.execute(
                "ALTER TABLE control_pre_admission_attempts ADD COLUMN IF NOT EXISTS owner_token TEXT"
            )
            cur.execute("DROP INDEX IF EXISTS idx_control_pre_admission_idempotency_scope")
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_control_outbox_topic_event_key
                ON control_outbox_events(topic, event_key)
                WHERE event_key IS NOT NULL
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_pre_admission_events_attempt_sequence
                ON control_pre_admission_attempt_events(attempt_id, sequence_no)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_diagnostic_events_event_id
                ON control_diagnostic_events(event_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_diagnostic_events_run_job
                ON control_diagnostic_events(run_id, job_id, row_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_dead_letter_ack_failed_at
                ON control_dead_letter_jobs(acknowledged_at, failed_at)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_runtime_scenario_heads_baseline_run
                ON runtime_scenario_heads(baseline_run_id, scenario_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_runtime_step_up_replays_expires_at
                ON runtime_step_up_replays(expires_at)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_runtime_human_decision_reservation_state
                ON runtime_human_decision_reservations(state, lease_expires_at)
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS
                    uq_runtime_human_decision_live_action
                ON runtime_human_decision_reservations(
                    tenant_id, governed_action_key
                )
                WHERE state IN ('reserved', 'recovery_required', 'committed')
                """
            )

    def _admit_terminal_publication(
        self,
        *,
        job_id: str,
        fence: tuple[str, int] | None,
        state: Literal["completed", "failed"],
    ) -> None:
        """Carry an already affected-row-checked terminal write within its transaction."""
        admission = getattr(self._human_decision_transaction, "job_admission", None)
        if admission is None:
            return
        if admission.identity != (job_id, *(fence or (None, None))):
            raise ControlJobLeaseLostError("terminal publication does not bind admitted owner")
        record = self.get_job(job_id)
        if (
            record is None
            or record.state != state
            or record.attempt != admission.identity[2]
            or record.lease_owner is not None
            or record.lease_expires_at is not None
        ):
            raise ControlJobLeaseLostError("terminal publication row is not the admitted attempt")
        admission.terminal_state = state

    def _validate_transaction_admission(self, admission: _ControlJobTransactionAdmission) -> None:
        """Re-read the locked source lease, including a legitimate same-attempt renewal."""
        if admission.lease_expires_at is None:
            return
        job_id, worker_id, attempt = admission.identity
        record = self.get_job(job_id)
        if record is None or record.attempt != attempt:
            raise ControlJobLeaseLostError("control job transaction generation changed")
        if record.state == "running" and record.lease_owner == worker_id:
            expires_at = record.lease_expires_at
        elif (
            record.lease_owner is None
            and record.lease_expires_at is None
            and (
                (admission.terminal_state is not None and record.state == admission.terminal_state)
                or (
                    admission.paused_checkpoint_ref is not None
                    and record.state == "paused"
                    and self.read_paused_nl_job_checkpoint(record)
                    == admission.paused_checkpoint_ref
                )
            )
        ):
            expires_at = admission.lease_expires_at
        else:
            raise ControlJobLeaseLostError("control job transaction owner changed")
        if expires_at is None or expires_at <= _utc_now():
            raise ControlJobLeaseLostError("control job lease expired during publication")
        self._require_active_job_execution_lifetime()

    @contextmanager
    def _bound_transaction_admission(
        self,
        resource: Any,
        *,
        purpose: Literal["execution", "completed_proof", "failed_proof"],
    ) -> Iterator[None]:
        """Resolve the bound source job while holding the publication transaction.

        The admission belongs to this exact connection/cursor and handler identity.
        Its internal terminal writes may clear the lease and still publish their
        progress, event and outbox rows atomically. A later public call admits
        again; completed proof has its existing, narrower completion-owner law.
        """
        bound = self._job_execution_fence.get()
        prior = getattr(self._human_decision_transaction, "job_admission", None)
        if prior is not None:
            if prior.resource is not resource or prior.identity != bound:
                raise ControlJobLeaseLostError("control job transaction identity changed")
            self._validate_transaction_admission(prior)
            yield
            return
        if bound is None:
            yield
            return
        job_id, worker_id, attempt = bound
        if purpose in {"completed_proof", "failed_proof"}:
            state: Literal["completed", "failed"] = (
                "completed" if purpose == "completed_proof" else "failed"
            )
            self._require_current_job_terminal_record(state=state)
            expires_at = None
        else:
            where, params = self._job_fence_where(
                job_id=job_id, fence=(worker_id, attempt), now=_utc_now()
            )
            lock_suffix = " FOR UPDATE" if self.backend == "postgres" else ""
            row = self._fetchone(
                f"SELECT job_id FROM control_jobs WHERE {where}{lock_suffix}", params
            )
            if row is None:
                raise ControlJobLeaseLostError(f"control job lease is not current for {job_id}")
            expires_at = self._require_current_job_execution_record(
                job_id=job_id, worker_id=worker_id, attempt=attempt
            ).lease_expires_at
        admission = _ControlJobTransactionAdmission(resource, bound, expires_at)
        self._human_decision_transaction.job_admission = admission
        try:
            yield
            self._validate_transaction_admission(admission)
        finally:
            self._human_decision_transaction.job_admission = prior

    @contextmanager
    def _job_transaction(
        self,
        *,
        purpose: Literal["execution", "completed_proof", "failed_proof"] = "execution",
        commit_admission: Callable[[], None] | None = None,
    ) -> Iterator[None]:
        """Admit bound-source effects and publish all SQL rows atomically."""
        from polisyos.core.security import hold_action_commit

        existing_sqlite = getattr(self._human_decision_transaction, "sqlite_connection", None)
        existing_postgres = getattr(self._human_decision_transaction, "postgres_cursor", None)
        resource = existing_sqlite if existing_sqlite is not None else existing_postgres
        if resource is not None:
            if commit_admission is not None:
                raise ControlJobExecutionAdmissionError(
                    "control_job_cancellation_nested_transaction"
                )
            with self._bound_transaction_admission(resource, purpose=purpose):
                yield
            return
        if self.backend == "sqlite":
            with ExitStack() as committing, self._lock, self._sqlite_connection() as conn:
                try:
                    with _control_sqlite_write(conn, commit_admission=commit_admission):
                        self._human_decision_transaction.sqlite_connection = conn
                        with self._bound_transaction_admission(conn, purpose=purpose):
                            yield
                        committing.enter_context(hold_action_commit())
                finally:
                    self._human_decision_transaction.sqlite_connection = None
            return
        with ExitStack() as committing, self._postgres_cursor() as cur:
            self._human_decision_transaction.postgres_cursor = cur
            try:
                with self._bound_transaction_admission(cur, purpose=purpose):
                    yield
                if commit_admission is not None:
                    commit_admission()
                committing.enter_context(hold_action_commit())
            finally:
                self._human_decision_transaction.postgres_cursor = None

    @contextmanager
    def _sqlite_mutation_connection(self) -> Iterator[sqlite3.Connection]:
        """Join the canonical admitted transaction for direct SQLite mutations."""
        with self._job_transaction():
            yield self._human_decision_transaction.sqlite_connection

    @contextmanager
    def _postgres_mutation_cursor(self) -> Iterator[Any]:
        """Join the canonical admitted transaction for direct PostgreSQL mutations."""
        with self._job_transaction():
            yield self._human_decision_transaction.postgres_cursor

    def _execute(self, sql: str, params: tuple[Any, ...]) -> int:
        """Write only through the actual transaction-bound publication admission."""
        with self._job_transaction():
            if self.backend == "sqlite":
                conn = self._human_decision_transaction.sqlite_connection
                return int(conn.execute(sql, params).rowcount)
            cur = self._human_decision_transaction.postgres_cursor
            cur.execute(self._translate_sql(sql), params)
            return int(cur.rowcount)

    def _fetchone(self, sql: str, params: tuple[Any, ...]) -> Any:
        if self.backend == "sqlite":
            lane = getattr(
                self._human_decision_transaction,
                "sqlite_connection",
                None,
            )
            if lane is not None:
                return lane.execute(sql, params).fetchone()
            with self._lock:
                with self._sqlite_connection() as conn:
                    return conn.execute(sql, params).fetchone()
        lane = getattr(self._human_decision_transaction, "postgres_cursor", None)
        if lane is not None:
            lane.execute(self._translate_sql(sql), params)
            row = lane.fetchone()
            if row is None:
                return None
            columns = [desc[0] for desc in (lane.description or ())]
            return {column: value for column, value in zip(columns, row, strict=False)}
        with self._postgres_cursor() as cur:
            cur.execute(self._translate_sql(sql), params)
            row = cur.fetchone()
            if row is None:
                return None
            columns = [desc[0] for desc in (cur.description or ())]
            return {column: value for column, value in zip(columns, row, strict=False)}

    def _fetchall(self, sql: str, params: tuple[Any, ...]) -> list[Any]:
        if self.backend == "sqlite":
            lane = getattr(
                self._human_decision_transaction,
                "sqlite_connection",
                None,
            )
            if lane is not None:
                return list(lane.execute(sql, params).fetchall())
            with self._lock:
                with self._sqlite_connection() as conn:
                    return list(conn.execute(sql, params).fetchall())
        lane = getattr(self._human_decision_transaction, "postgres_cursor", None)
        if lane is not None:
            lane.execute(self._translate_sql(sql), params)
            rows = lane.fetchall()
            columns = [desc[0] for desc in (lane.description or ())]
            return [
                {column: value for column, value in zip(columns, row, strict=False)} for row in rows
            ]
        with self._postgres_cursor() as cur:
            cur.execute(self._translate_sql(sql), params)
            rows = cur.fetchall()
            columns = [desc[0] for desc in (cur.description or ())]
            return [
                {column: value for column, value in zip(columns, row, strict=False)} for row in rows
            ]

    @staticmethod
    def _translate_sql(sql: str) -> str:
        return sql.replace("?", "%s")

    @contextmanager
    def _postgres_cursor(self) -> Iterator[Any]:
        if not self._postgres_dsn:
            raise RuntimeError("PostgreSQL control-plane store requires a DSN")
        try:
            psycopg = importlib.import_module("psycopg")
        except ModuleNotFoundError as exc:  # pragma: no cover
            raise RuntimeError("psycopg is required for PostgreSQL control-plane store") from exc
        with psycopg.connect(self._postgres_dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                try:
                    yield cur
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

    @contextmanager
    def _sqlite_connection(self) -> Iterator[sqlite3.Connection]:
        with _control_sqlite_connection(
            self._sqlite_path,
            timeout=self._sqlite_timeout_seconds,
            existing_only=self._sqlite_existing_only,
        ) as conn:
            yield conn

    def close(self) -> None:
        """Release backend resources. SQLite uses short-lived connections, so this is a no-op."""
        return None


__all__ = [
    "ControlDeadLetterRecord",
    "ControlDiagnosticEventRecord",
    "ControlJobCancellationConflictError",
    "ControlJobExecutionAdmission",
    "ControlJobExecutionAdmissionError",
    "ControlJobExecutionScope",
    "ControlJobLeaseLostError",
    "ControlJobRecord",
    "ControlOutboxRecord",
    "ControlPlaneStore",
    "ControlPreAdmissionAttemptEventRecord",
    "ControlPreAdmissionAttemptRecord",
    "ControlPreAdmissionIdempotencyConflictError",
    "ControlWorkerLeaseRecord",
    "ExecutionScopeStatus",
    "FramingProposalAdmission",
    "FramingProposalHeadRecord",
    "HumanDecisionRecoveryFence",
    "HumanDecisionReservationRecord",
    "HumanDecisionReservationResult",
    "HumanDecisionReservationState",
    "HumanDecisionWriteFence",
    "ManifestPointerState",
]
