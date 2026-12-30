"""ControlJobAttemptPublicationMixin implementation for durable control-job lifecycle facets."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, get_args

from pydantic import BaseModel, ConfigDict, Field

from polisyos.common.exception_metadata import (
    _EXCEPTION_CAUSE_MAX_DEPTH,
    _bounded_exception_cause_nodes,
    _exception_instance_dict,
)
from polisyos.core import artifacts, registry, run
from polisyos.core.artifacts import ArtifactRef
from polisyos.core.canon import content_hash as canonical_content_hash
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.contracts import NaturalLanguageRunRequest
from polisyos.runtime.http.errors import RuntimeDependencyError
from polisyos.runtime.http.services.adapters.core_run import (
    derive_control_job_core_run_id,
    derive_core_run_dir,
    load_completed_control_job_core_run_source,
    load_terminal_core_run_source,
)
from polisyos.runtime.http.services.control.dispatch_settlement import (
    LLM_DISPATCH_SETTLEMENT_KEY,
    llm_dispatch_settlement_from_error,
    llm_dispatch_settlement_from_progress,
)
from polisyos.runtime.http.services.control.workspace_loop_transition import (
    _WorkflowExecutionNonAuthorityError,
)
from polisyos.runtime.quality.evaluation_modes import (
    EvaluationMode,
    resolve_evaluation_mode,
    resolve_execution_intent_band,
)
from polisyos.runtime.quality.evaluation_safety import EvaluationAttemptIntake

from ..control_plane_store import (
    ControlJobExecutionAdmission,
    ControlJobExecutionScope,
    ControlJobLeaseLostError,
    ControlJobRecord,
)

_NON_AUTHORITY_FAILURE_PROGRESS_ATTRIBUTE = "_polisyos_original_error_candidate_progress"
_ORIGINAL_ERROR_ATTRIBUTE = "_original_error"
_ORIGINAL_ERROR_PROGRESS_ISSUER = object()
_ORIGINAL_ERROR_PROGRESS_ISSUER_ATTRIBUTE = "_progress_issuer"
_ORIGINAL_ERROR_PROGRESS_BINDING_ATTRIBUTE = "_progress_owner_binding"
_RECOVERY_CAUSE_MAX_DEPTH = _EXCEPTION_CAUSE_MAX_DEPTH


def _acquisition_recovery_cause_diagnostic(error: Exception) -> dict[str, object]:
    """Project a bounded exception chain for recovery diagnostics only.

    This projection preserves typed failure clues while intentionally omitting
    exception messages, arguments, traceback frames, and local values. It does
    not establish whether recovery is safe or whether any work completed.
    """
    from polisyos.runtime.http.resilience import _BlockingDependencyWaitTimeoutError
    from polisyos.runtime.quality.acquisition_timing import AcquisitionDeadlineExceededError

    cause_nodes, termination = _bounded_exception_cause_nodes(error)
    nodes: list[dict[str, object]] = []
    for cause_node in cause_nodes:
        node: dict[str, object] = {
            "exception_type": cause_node.exception_type,
            "code": cause_node.code,
        }
        if type(cause_node.error) is _BlockingDependencyWaitTimeoutError:
            from polisyos.runtime.quality.joint_simulation_horizon import _safe_work_cause

            safe_code, safe_context = _safe_work_cause(cause_node.error)
            if safe_code is not None and safe_context is not None:
                node["code"] = safe_code
                node["blocking_wait"] = safe_context
        elif type(cause_node.error) is AcquisitionDeadlineExceededError:
            node["acquisition_timing"] = cause_node.error.diagnostic
        nodes.append(node)
    return {
        "classification": "diagnostic_only",
        "termination": termination,
        "nodes": nodes,
    }


def _candidate_progress_owner_binding(
    job: ControlJobRecord, scope: ControlJobExecutionScope
) -> tuple[object, ...]:
    return (
        job.job_id,
        job.run_id,
        job.attempt,
        job.lease_owner,
        job.effective_execution_profile,
        job.requested_execution_profile,
        scope.tenant_id,
        scope.cell_id,
    )


def _clear_original_error_candidate_progress(error: Exception) -> None:
    metadata = _exception_instance_dict(error)
    if metadata is not None:
        metadata.pop(_NON_AUTHORITY_FAILURE_PROGRESS_ATTRIBUTE, None)


def _attach_original_error_candidate_progress(
    error: Exception,
    *,
    progress: dict[str, Any],
    job: ControlJobRecord,
    execution_scope: ControlJobExecutionScope,
) -> bool:
    """Reuse issued progress as data, bound to this original error and attempt."""
    if (
        progress.get("job_id") != job.job_id
        or progress.get("run_id") != job.run_id
        or progress.get("attempt") != job.attempt
        or execution_scope.status != "established"
    ):
        raise ValueError("original_error_candidate_progress_scope_mismatch")
    metadata = _exception_instance_dict(error)
    if metadata is None:
        return False
    try:
        packet = _WorkflowExecutionNonAuthorityError(str(error), progress=progress)
        setattr(packet, _ORIGINAL_ERROR_ATTRIBUTE, error)
        setattr(packet, _ORIGINAL_ERROR_PROGRESS_ISSUER_ATTRIBUTE, _ORIGINAL_ERROR_PROGRESS_ISSUER)
        setattr(
            packet,
            _ORIGINAL_ERROR_PROGRESS_BINDING_ATTRIBUTE,
            _candidate_progress_owner_binding(job, execution_scope),
        )
        metadata[_NON_AUTHORITY_FAILURE_PROGRESS_ATTRIBUTE] = packet
    except Exception:
        return False
    return True


def _original_error_candidate_progress(
    error: Exception,
    *,
    job: ControlJobRecord,
    execution_scope: ControlJobExecutionScope,
) -> dict[str, Any] | None:
    if isinstance(error, _WorkflowExecutionNonAuthorityError):
        return dict(error.progress)
    metadata = _exception_instance_dict(error)
    packet = (
        metadata.get(_NON_AUTHORITY_FAILURE_PROGRESS_ATTRIBUTE) if metadata is not None else None
    )
    if (
        type(packet) is _WorkflowExecutionNonAuthorityError
        and getattr(packet, _ORIGINAL_ERROR_ATTRIBUTE, None) is error
        and getattr(packet, _ORIGINAL_ERROR_PROGRESS_ISSUER_ATTRIBUTE, None)
        is _ORIGINAL_ERROR_PROGRESS_ISSUER
        and getattr(packet, _ORIGINAL_ERROR_PROGRESS_BINDING_ATTRIBUTE, None)
        == _candidate_progress_owner_binding(job, execution_scope)
    ):
        return dict(packet.progress)
    return None


class _DebugLogger(Protocol):
    """Minimal debug call accepted by this failure-publication helper."""

    def debug(self, message: object, *args: object, **kwargs: object) -> object: ...


if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core import (
        AuditSinkCallObservation,
        AuditSinkObservationSnapshot,
        AuditSinkSelectionObservation,
    )
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.runtime.quality.agent_action_authority import AgentActionPermissionSnapshot

    from ..control_plane_store import ControlPlaneStore
_EXECUTION_INTENT_BINDING_SCHEMA = "polisyos.runtime.control_execution_intent.v2"
_NL_AUTHORIZATION_RECEIPT_KEY = "nl_authorization_receipt"
_NL_REQUEST_SNAPSHOT_KEY = "nl_request_snapshot"
_NL_REQUEST_SNAPSHOT_SCHEMA_V1 = "polisyos.runtime.control_nl_request_snapshot.v1"
_NL_REQUEST_SNAPSHOT_SCHEMA_V2 = "polisyos.runtime.control_nl_request_snapshot.v2"
_NL_REQUEST_SNAPSHOT_SCHEMA_V3 = "polisyos.runtime.control_nl_request_snapshot.v3"
_NL_REQUEST_SNAPSHOT_SCHEMA_V4 = "polisyos.runtime.control_nl_request_snapshot.v4"
_NL_REQUEST_SNAPSHOT_SCHEMA_V5 = "polisyos.runtime.control_nl_request_snapshot.v5"
_NL_REQUEST_SNAPSHOT_SCHEMA_V6 = "polisyos.runtime.control_nl_request_snapshot.v6"
_NL_REQUEST_SNAPSHOT_SCHEMA_V7 = "polisyos.runtime.control_nl_request_snapshot.v7"
_NL_REQUEST_SNAPSHOT_NEW_FIELDS = (
    "exploratory_question_selection",
    "value_data_profile_ref",
    "value_data_unit_id",
    "model_spec_ref",
    "policy_spec_ref",
    "calibration_rule_ref",
)
_NL_REQUEST_SNAPSHOT_DIGEST_PROFILE = (
    "polisyos.runtime.authorization.nl_request_snapshot.canonical_json.v1"
)

_EVALUATION_SAFETY_ATTEMPT_KEY = "evaluation_safety_attempt"

_EVALUATION_SAFETY_EXECUTION_CONTEXT_KEY = "_polisyos_eval_safety_execution_context"

_EXECUTION_INTENT_BINDING_KEY = "execution_intent_binding"

_NL_ROUTE_ID = "POST /api/v1/control/runs/nl"

_NL_ROUTE_ACTION = "control.launch_nl_run"


def _nl_request_snapshot_schema(request: NaturalLanguageRunRequest) -> str:
    """Choose the request snapshot version from executable intent and selected inputs."""
    if request.llm_profile_ids is not None:
        return _NL_REQUEST_SNAPSHOT_SCHEMA_V7
    if request.memory_use_intent is not None:
        return _NL_REQUEST_SNAPSHOT_SCHEMA_V6
    if "candidate_acquisition_intent" in request.model_fields_set:
        return _NL_REQUEST_SNAPSHOT_SCHEMA_V5
    if "run_budget_scope" in request.model_fields_set:
        return _NL_REQUEST_SNAPSHOT_SCHEMA_V4
    if "temporal_scope" in request.model_fields_set:
        return _NL_REQUEST_SNAPSHOT_SCHEMA_V3
    if request.joint_interaction_candidate_intent is not None or any(
        getattr(request, field_name) is not None for field_name in _NL_REQUEST_SNAPSHOT_NEW_FIELDS
    ):
        return _NL_REQUEST_SNAPSHOT_SCHEMA_V2
    return _NL_REQUEST_SNAPSHOT_SCHEMA_V1


def _nl_request_snapshot_request_values(
    request: NaturalLanguageRunRequest,
    *,
    schema_version: str | None = None,
) -> dict[str, Any]:
    """Preserve v1 request bytes while binding newly selected values in v2."""
    values = request.model_dump(mode="json")
    selected_schema = schema_version or _nl_request_snapshot_schema(request)
    if selected_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V7:
        if request.llm_profile_ids is None or len(request.llm_profile_ids) != 1:
            raise ValueError("nl_authorized_request_profile_selection_required")
    elif request.llm_profile_ids is not None:
        raise ValueError("nl_authorized_request_profile_selection_downgrade")
    else:
        values.pop("llm_profile_ids", None)
    if selected_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V1:
        for field_name in _NL_REQUEST_SNAPSHOT_NEW_FIELDS:
            values.pop(field_name, None)
    else:
        for field_name in _NL_REQUEST_SNAPSHOT_NEW_FIELDS:
            if field_name not in request.model_fields_set:
                values.pop(field_name, None)
    if (
        selected_schema
        not in {
            _NL_REQUEST_SNAPSHOT_SCHEMA_V3,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V4,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V5,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
        }
        or "temporal_scope" not in request.model_fields_set
    ):
        values.pop("temporal_scope", None)
    if (
        selected_schema
        not in {
            _NL_REQUEST_SNAPSHOT_SCHEMA_V4,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V5,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
        }
        or "run_budget_scope" not in request.model_fields_set
    ):
        values.pop("run_budget_scope", None)
    if selected_schema not in {
        _NL_REQUEST_SNAPSHOT_SCHEMA_V5,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
    }:
        values.pop("candidate_acquisition_intent", None)
    if (
        selected_schema
        not in {
            _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
        }
        or "memory_use_intent" not in request.model_fields_set
    ):
        values.pop("memory_use_intent", None)
    return values


def _nl_request_body_bytes(request: NaturalLanguageRunRequest) -> bytes:
    """Serialize a typed request deterministically for non-HTTP owner tests."""
    return json.dumps(
        _nl_request_snapshot_request_values(request),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _nl_annotation_projection_owner(
    annotation: object,
    *,
    visited_models: frozenset[type[BaseModel]] = frozenset(),
) -> tuple[bool, bool]:
    """Identify declared model ownership and open candidate leaves in its contract."""
    if annotation is Any or annotation is object:
        return False, True
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation in visited_models:
            return True, False
        nested_models = visited_models | {annotation}
        traits = [
            _nl_annotation_projection_owner(field.annotation, visited_models=nested_models)
            for field in annotation.model_fields.values()
        ]
        return True, annotation.model_config.get("extra") == "allow" or any(
            open_leaf for _, open_leaf in traits
        )
    traits = [
        _nl_annotation_projection_owner(argument, visited_models=visited_models)
        for argument in get_args(annotation)
    ]
    return any(model_owner for model_owner, _ in traits), any(open_leaf for _, open_leaf in traits)


def _nl_request_json_admission_values(request: NaturalLanguageRunRequest) -> dict[str, Any]:
    """Validate raw candidate JSON before projecting closed typed request subtrees.

    Open candidate fields retain their previous Python-mode JSON law. Only closed
    nested DTOs use the canonical request serializer for native wire values; this
    permits typed cursor instants without converting raw Any datetimes/bytes into
    strings or silently replacing unsupported/non-finite candidate values.
    """
    from polisyos.runtime.http.resource_binding import _digest_payload

    typed_fields = {
        name
        for name, field in NaturalLanguageRunRequest.model_fields.items()
        if _nl_annotation_projection_owner(field.annotation) == (True, False)
    }
    candidate_values = request.model_dump(mode="python", exclude=typed_fields)
    _digest_payload(candidate_values)
    typed_values = request.model_dump(mode="json", include=typed_fields)
    values = {**candidate_values, **typed_values}
    _digest_payload(values)
    return values


def _validate_nl_request_json_values(request: NaturalLanguageRunRequest) -> None:
    """Reject unsupported raw JSON while admitting declared typed wire projections."""
    _nl_request_json_admission_values(request)


def _nl_request_snapshot_content_hash(snapshot: Mapping[str, Any]) -> str:
    """Hash the pinned JSON request snapshot profile, including finite numbers."""
    if (
        snapshot.get("schema_version")
        not in {
            _NL_REQUEST_SNAPSHOT_SCHEMA_V1,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V2,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V3,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V4,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V5,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
            _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
        }
        or snapshot.get("digest_profile") != _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE
    ):
        raise ValueError("nl_authorized_request_snapshot_digest_profile_invalid")
    from polisyos.runtime.http.resource_binding import _digest_payload

    return _digest_payload(dict(snapshot))


class _ControlExecutionIntentBinding(BaseModel):
    """Strict durable binding between an NL request, its route, and its owner."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.runtime.control_execution_intent.v2"]
    intent_band: Literal[
        "candidate_only",
        "simulate_only_attempt",
        "data_trust_required",
        "eval_safety_required",
        "not_established",
    ]
    admission_status: Literal["established", "not_established"]
    canonical_mode: EvaluationMode | None
    mode_token_hash: str | None
    attempt_id: str | None
    attempt_content_hash: str | None
    route_id: Literal["POST /api/v1/control/runs/nl"]
    route_action: Literal["control.launch_nl_run"]
    actor_subject: str = Field(min_length=1)
    actor_authenticated: bool
    actor_roles: tuple[str, ...]
    authorization_receipt: dict[str, Any] | None
    admission_surface: Literal["served_route"]
    tenant_id: str | None
    cell_id: str | None
    job_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    intent_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


def _build_nl_authorization_receipt(
    bound_permission: object,
    *,
    request_id: str | None,
    request: NaturalLanguageRunRequest,
    request_body_bytes: bytes,
    request_query_bytes: bytes,
    normalized_llm_models: list[str],
) -> dict[str, Any]:
    """Project the sealed route proof into a replayable owner-derived receipt."""
    from polisyos.runtime.http.authorization import (
        ActionPermissionVerification,
        BoundActionPermissionVerification,
        ResourceBindingSource,
    )
    from polisyos.runtime.http.permissions import RuntimePermission
    from polisyos.runtime.http.resource_binding import (
        BindingAuthority,
        BoundAuthorizationResource,
        _canonical_json,
        _digest_payload,
        _parse_json_object,
    )
    from polisyos.runtime.quality.agent_action_authority import (
        AgentActionPermissionSnapshot,
        agent_action_content_hash,
        agent_action_permission_hash,
    )

    if type(bound_permission) is not BoundActionPermissionVerification:
        raise ValueError("nl_route_authorization_proof_not_established")
    verification = bound_permission.verification
    resource = bound_permission.bound_resource
    requirement = verification.requirement
    spec = requirement.resource_binding
    if (
        type(verification) is not ActionPermissionVerification
        or type(resource) is not BoundAuthorizationResource
        or resource.requirement is not requirement
        or requirement.permission is not RuntimePermission.RUNS_LAUNCH
        or spec.source is not ResourceBindingSource.TENANT_COLLECTION
        or spec.resource_kind != "runtime.run_collection.nl"
        or any(
            getattr(spec, field_name) not in (None, (), False)
            for field_name in (
                "path_parameter",
                "path_selector_parameters",
                "query_selector_parameters",
                "body_field",
                "parent_field",
                "selector_fields",
                "required_selector_fields",
                "required_selector_alternatives",
                "parent_required",
                "allow_empty_body",
            )
        )
        or resource.authority is not BindingAuthority.TENANT_COLLECTION
        or resource.tenant_id != verification.tenant_id
        or not verification.tenant_id.strip()
        or requirement.permission not in verification.granted_permissions
        or resource.resolved_context is not None
        or resource.canonical_selectors != (("tenant_id", _canonical_json(verification.tenant_id)),)
    ):
        raise ValueError("nl_route_authorization_proof_binding_mismatch")

    expected_resource_digest = _digest_payload(
        {
            "binding_version": "runtime.authorization.resource.v1",
            "permission": requirement.permission.value,
            "resource_kind": spec.resource_kind,
            "authority": resource.authority.value,
            "tenant_id": resource.tenant_id,
            "body_sha256": resource.body_sha256,
            "query_sha256": resource.query_sha256,
            "selectors": resource.canonical_selectors,
            "resolved_context_sha256": None,
        }
    )
    if (
        resource.resource_digest != expected_resource_digest
        or resource.body_sha256 != "sha256:" + hashlib.sha256(request_body_bytes).hexdigest()
        or resource.query_sha256 != "sha256:" + hashlib.sha256(request_query_bytes).hexdigest()
    ):
        raise ValueError("nl_route_authorization_resource_digest_mismatch")
    _parse_json_object(request_body_bytes)
    try:
        parsed_request = NaturalLanguageRunRequest.model_validate_json(request_body_bytes)
    except (TypeError, ValueError) as exc:
        raise ValueError("nl_route_authorization_request_body_invalid") from exc
    parsed_values = parsed_request.model_dump(mode="json")
    request_values = request.model_dump(mode="json")
    if parsed_request.memory_use_intent is None:
        parsed_values.pop("memory_use_intent", None)
    if request.memory_use_intent is None:
        request_values.pop("memory_use_intent", None)
    if parsed_values != request_values:
        raise ValueError("nl_route_authorization_request_body_mismatch")
    request_snapshot = {
        "schema_version": _nl_request_snapshot_schema(request),
        "digest_profile": _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
        "request": _nl_request_snapshot_request_values(request),
        "normalized_llm_models": list(normalized_llm_models),
    }
    snapshot = AgentActionPermissionSnapshot(
        subject=verification.subject,
        tenant_id=verification.tenant_id,
        jwt_id=verification.jwt_id,
        roles=tuple(sorted(role.value for role in verification.roles)),
        authorization_source=verification.authorization_source,
        required_permission=requirement.permission.value,
        granted_permissions=tuple(
            sorted(permission.value for permission in verification.granted_permissions)
        ),
        resource_digest=resource.resource_digest,
        resource_kind=resource.resource_kind,
        resource_authority=resource.authority.value,
        body_sha256=resource.body_sha256,
        query_sha256=resource.query_sha256,
    )
    permission_hash = agent_action_permission_hash(bound_permission)
    if agent_action_content_hash(snapshot) != permission_hash:
        raise ValueError("nl_route_authorization_snapshot_mismatch")
    receipt_payload: dict[str, Any] = {
        "schema_version": "polisyos.runtime.nl_route_authorization_receipt.v1",
        "route_id": _NL_ROUTE_ID,
        "request_id": request_id,
        "permission_snapshot": snapshot.model_dump(mode="json"),
        "permission_proof_hash": permission_hash,
        "request_content_hash": _nl_request_snapshot_content_hash(request_snapshot),
        "resource": {
            "resource_id": resource.resource_id,
            "resource_digest": resource.resource_digest,
            "resource_kind": resource.resource_kind,
            "authority": resource.authority.value,
            "tenant_id": resource.tenant_id,
            "body_sha256": resource.body_sha256,
            "query_sha256": resource.query_sha256,
            "selectors": [list(pair) for pair in resource.canonical_selectors],
        },
    }
    receipt_payload["receipt_digest"] = canonical_content_hash(
        to_canonical_bytes(receipt_payload),
        prefix=True,
    )
    return receipt_payload


def _build_control_execution_intent_binding(
    payload: Mapping[str, Any],
    *,
    job_id: str,
    run_id: str,
    actor: Mapping[str, Any],
) -> dict[str, Any]:
    """Build a replayable, typed binding for the served NL launch intent."""
    raw_context = payload.get("context")
    context_is_valid = raw_context is None or isinstance(raw_context, Mapping)
    context = raw_context if isinstance(raw_context, Mapping) else {}
    has_attempt = not context_is_valid or _EVALUATION_SAFETY_ATTEMPT_KEY in context
    raw_attempt = context.get(_EVALUATION_SAFETY_ATTEMPT_KEY) if context_is_valid else raw_context
    raw_mode = (
        raw_attempt.get("requested_mode_token")
        if isinstance(raw_attempt, Mapping)
        and isinstance(raw_attempt.get("requested_mode_token"), str)
        else None
    )
    mode_resolution = resolve_evaluation_mode(raw_mode)
    canonical_mode = mode_resolution.canonical_mode
    intent_band = resolve_execution_intent_band(
        attempt_present=has_attempt,
        mode_resolution=mode_resolution,
    ).value
    raw_authorization_receipt = payload.get(_NL_AUTHORIZATION_RECEIPT_KEY)
    authorization_receipt = (
        _validate_nl_authorization_receipt(raw_authorization_receipt)
        if raw_authorization_receipt is not None
        else None
    )
    _validate_nl_request_snapshot(
        payload,
        authorization_receipt if isinstance(authorization_receipt, Mapping) else None,
    )
    admission_status = (
        "established" if isinstance(authorization_receipt, Mapping) else "not_established"
    )

    attempt_content_hash = (
        canonical_content_hash(to_canonical_bytes(raw_attempt), prefix=True)
        if has_attempt
        else None
    )
    attempt_id = (
        raw_attempt.get("attempt_id")
        if isinstance(raw_attempt, Mapping) and isinstance(raw_attempt.get("attempt_id"), str)
        else None
    )
    if has_attempt:
        # The caller's derived resolution is not an authority source. Recompute it
        # from the exact requested token, then require the full typed intake shape.
        if not isinstance(raw_attempt, Mapping) or mode_resolution.status != "accepted":
            admission_status = "not_established"
        else:
            intake_payload = dict(raw_attempt)
            intake_payload["mode_resolution"] = mode_resolution.model_dump(mode="json")
            try:
                parsed_attempt = EvaluationAttemptIntake.model_validate(intake_payload)
            except Exception:
                admission_status = "not_established"
            else:
                attempt_id = parsed_attempt.attempt_id
                if (
                    not bool(actor.get("authenticated"))
                    or not isinstance(actor.get("subject"), str)
                    or not str(actor.get("subject")).strip()
                    or not isinstance(actor.get("tenant_id"), str)
                    or not str(actor.get("tenant_id")).strip()
                    or not isinstance(actor.get("cell_id"), str)
                    or not str(actor.get("cell_id")).strip()
                ):
                    admission_status = "not_established"
                if not isinstance(authorization_receipt, Mapping):
                    admission_status = "not_established"

    actor_roles = actor.get("roles")
    normalized_roles = tuple(
        sorted(role for role in actor_roles if isinstance(role, str))
        if isinstance(actor_roles, (list, tuple, set, frozenset))
        else ()
    )
    digest_payload: dict[str, Any] = {
        "schema_version": _EXECUTION_INTENT_BINDING_SCHEMA,
        "intent_band": intent_band,
        "admission_status": admission_status,
        "canonical_mode": canonical_mode,
        "mode_token_hash": mode_resolution.source_token_hash if has_attempt else None,
        "attempt_id": attempt_id,
        "attempt_content_hash": attempt_content_hash,
        "route_id": _NL_ROUTE_ID,
        "route_action": _NL_ROUTE_ACTION,
        "actor_subject": str(actor.get("subject") or "anonymous"),
        "actor_authenticated": bool(actor.get("authenticated")),
        "actor_roles": normalized_roles,
        "tenant_id": (
            actor.get("tenant_id")
            if isinstance(actor.get("tenant_id"), str)
            and actor["tenant_id"].strip()
            and actor["tenant_id"].casefold() != "tenant-unknown"
            else None
        ),
        "cell_id": (
            actor.get("cell_id")
            if isinstance(actor.get("cell_id"), str)
            and actor["cell_id"].strip()
            and actor["cell_id"].casefold() != "cell-unknown"
            else None
        ),
        "job_id": job_id,
        "run_id": run_id,
        "authorization_receipt": (
            dict(authorization_receipt) if isinstance(authorization_receipt, Mapping) else None
        ),
        "admission_surface": "served_route",
    }
    digest = canonical_content_hash(to_canonical_bytes(digest_payload), prefix=True)
    return _ControlExecutionIntentBinding(
        **digest_payload,
        intent_digest=digest,
    ).model_dump(mode="json")


def _validate_nl_authorization_resource(
    resource: object, snapshot: AgentActionPermissionSnapshot
) -> None:
    from polisyos.runtime.http.permissions import RuntimePermission
    from polisyos.runtime.http.resource_binding import _canonical_json, _digest_payload

    if not isinstance(resource, Mapping):
        raise ValueError("nl_route_authorization_resource_missing")
    if set(resource) != {
        "resource_id",
        "resource_digest",
        "resource_kind",
        "authority",
        "tenant_id",
        "body_sha256",
        "query_sha256",
        "selectors",
    }:
        raise ValueError("nl_route_authorization_resource_shape_invalid")
    expected_selectors = [["tenant_id", _canonical_json(snapshot.tenant_id)]]
    resource_id = resource.get("resource_id")
    if (
        snapshot.required_permission != RuntimePermission.RUNS_LAUNCH.value
        or RuntimePermission.RUNS_LAUNCH.value not in snapshot.granted_permissions
        or snapshot.resource_kind != "runtime.run_collection.nl.tenant_collection"
        or snapshot.resource_authority != "tenant_collection"
        or resource.get("resource_kind") != snapshot.resource_kind
        or resource.get("authority") != snapshot.resource_authority
        or resource.get("tenant_id") != snapshot.tenant_id
        or resource.get("body_sha256") != snapshot.body_sha256
        or resource.get("query_sha256") != snapshot.query_sha256
        or resource.get("selectors") != expected_selectors
        or not isinstance(resource_id, str)
        or not resource_id.startswith("urn:polisyos:runtime-authorization-resource:v1:")
    ):
        raise ValueError("nl_route_authorization_resource_binding_mismatch")
    resource_digest = _digest_payload(
        {
            "binding_version": "runtime.authorization.resource.v1",
            "permission": RuntimePermission.RUNS_LAUNCH.value,
            "resource_kind": "runtime.run_collection.nl",
            "authority": "tenant_collection",
            "tenant_id": snapshot.tenant_id,
            "body_sha256": snapshot.body_sha256,
            "query_sha256": snapshot.query_sha256,
            "selectors": (tuple(expected_selectors[0]),),
            "resolved_context_sha256": None,
        }
    )
    if (
        resource.get("resource_digest") != resource_digest
        or not resource_id.endswith(resource_digest)
        or snapshot.resource_digest != resource_digest
    ):
        raise ValueError("nl_route_authorization_resource_digest_mismatch")


def _validate_nl_authorization_receipt(receipt: object) -> dict[str, Any]:
    """Recompute the NL route's permission snapshot and tenant binding receipt."""
    from polisyos.runtime.quality.agent_action_authority import (
        AgentActionPermissionSnapshot,
        agent_action_content_hash,
    )

    if not isinstance(receipt, Mapping):
        raise ValueError("nl_route_authorization_receipt_missing")
    try:
        receipt_data = dict(receipt)
        if (
            set(receipt_data)
            != {
                "schema_version",
                "route_id",
                "request_id",
                "permission_snapshot",
                "permission_proof_hash",
                "request_content_hash",
                "resource",
                "receipt_digest",
            }
            or receipt_data.get("schema_version")
            != "polisyos.runtime.nl_route_authorization_receipt.v1"
            or receipt_data.get("route_id") != _NL_ROUTE_ID
            or not isinstance(receipt_data.get("request_id"), str)
            or not str(receipt_data["request_id"]).strip()
        ):
            raise ValueError("nl_route_authorization_receipt_identity_mismatch")
        snapshot = AgentActionPermissionSnapshot.model_validate(
            receipt_data.get("permission_snapshot")
        )
        request_content_hash = receipt_data.get("request_content_hash")
        if (
            not isinstance(request_content_hash, str)
            or len(request_content_hash) != 71
            or not request_content_hash.startswith("sha256:")
            or any(char not in "0123456789abcdef" for char in request_content_hash[7:])
        ):
            raise ValueError("nl_route_authorization_request_hash_invalid")
        _validate_nl_authorization_resource(receipt_data.get("resource"), snapshot)
        permission_hash = agent_action_content_hash(snapshot)
        if receipt_data.get("permission_proof_hash") != permission_hash:
            raise ValueError("nl_route_authorization_permission_hash_mismatch")
        digest_payload = {
            key: value for key, value in receipt_data.items() if key != "receipt_digest"
        }
        expected_receipt_digest = canonical_content_hash(
            to_canonical_bytes(digest_payload),
            prefix=True,
        )
        if receipt_data.get("receipt_digest") != expected_receipt_digest:
            raise ValueError("nl_route_authorization_receipt_digest_mismatch")
        return receipt_data
    except (TypeError, ValueError, KeyError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("nl_route_authorization_"):
            raise
        raise ValueError("nl_route_authorization_receipt_invalid") from exc


def _validate_nl_request_snapshot(
    payload: Mapping[str, Any],
    authorization_receipt: Mapping[str, Any] | None,
) -> None:
    """Reconcile the authorized typed request snapshot with the executable payload."""
    raw_snapshot = payload.get(_NL_REQUEST_SNAPSHOT_KEY)
    if not isinstance(raw_snapshot, Mapping) or set(raw_snapshot) != {
        "schema_version",
        "digest_profile",
        "request",
        "normalized_llm_models",
    }:
        raise ValueError("nl_authorized_request_snapshot_missing")
    snapshot_schema = raw_snapshot.get("schema_version")
    if snapshot_schema not in {
        _NL_REQUEST_SNAPSHOT_SCHEMA_V1,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V2,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V3,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V4,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V5,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
    }:
        raise ValueError("nl_authorized_request_snapshot_schema_invalid")
    if raw_snapshot.get("digest_profile") != _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE:
        raise ValueError("nl_authorized_request_snapshot_digest_profile_invalid")
    raw_request = raw_snapshot.get("request")
    normalized_models = raw_snapshot.get("normalized_llm_models")
    if (
        not isinstance(raw_request, Mapping)
        or not isinstance(normalized_models, list)
        or not normalized_models
        or any(not isinstance(model, str) or not model.strip() for model in normalized_models)
    ):
        raise ValueError("nl_authorized_request_snapshot_shape_invalid")
    profile_selection_present = "llm_profile_ids" in raw_request
    selected_profile_payload_present = "selected_llm_profile" in payload
    if snapshot_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V7:
        profile_ids = raw_request.get("llm_profile_ids")
        selected_profile_payload = payload.get("selected_llm_profile")
        selected_profile_id = (
            selected_profile_payload.get("profile_id")
            if isinstance(selected_profile_payload, Mapping)
            else None
        )
        selected_model_id = (
            selected_profile_payload.get("model_id")
            if isinstance(selected_profile_payload, Mapping)
            else None
        )
        if (
            not isinstance(profile_ids, list)
            or len(profile_ids) != 1
            or not isinstance(profile_ids[0], str)
            or profile_ids[0] != selected_profile_id
            or not isinstance(selected_model_id, str)
            or normalized_models != [selected_model_id]
        ):
            raise ValueError("nl_authorized_request_profile_selection_snapshot_mismatch")
    elif profile_selection_present or selected_profile_payload_present:
        raise ValueError("nl_authorized_request_profile_selection_downgrade")
    try:
        request = NaturalLanguageRunRequest.model_validate(dict(raw_request))
    except (TypeError, ValueError) as exc:
        raise ValueError("nl_authorized_request_snapshot_invalid") from exc
    request_values = _nl_request_snapshot_request_values(
        request,
        schema_version=str(snapshot_schema),
    )
    selection_in_request = request.exploratory_question_selection is not None
    selection_in_payload = "exploratory_question_selection" in payload
    if selection_in_request != selection_in_payload:
        raise ValueError("nl_authorized_request_payload_mismatch")
    snapshot = {
        "schema_version": snapshot_schema,
        "digest_profile": _NL_REQUEST_SNAPSHOT_DIGEST_PROFILE,
        "request": request_values,
        "normalized_llm_models": list(normalized_models),
    }
    if request_values != dict(raw_request):
        raise ValueError("nl_authorized_request_snapshot_not_canonical")
    if authorization_receipt is not None and authorization_receipt.get(
        "request_content_hash"
    ) != _nl_request_snapshot_content_hash(snapshot):
        raise ValueError("nl_authorized_request_snapshot_receipt_mismatch")
    expected_payload = {
        "request": request.request,
        "joint_interaction_candidate_intent": request.joint_interaction_candidate_intent,
        "context": dict(request.context),
        "domain_hint": request.domain_hint,
        "data_source": (
            request.data_source.model_dump(mode="json") if request.data_source is not None else None
        ),
        "target_world_scope_profile_id": request.target_world_scope_profile_id,
        "max_iterations": request.max_iterations,
        "llm_models": list(normalized_models),
        "max_parallel_models": request.max_parallel_models,
        "run_budget_usd": request.run_budget_usd,
        "per_model_budget_usd": request.per_model_budget_usd,
        "checkpoint_policy": request.checkpoint_policy,
        "execution_plan_ref": request.execution_plan_ref,
        "execution_plan": request.execution_plan,
        "stop_criteria": request.stop_criteria,
        "governance_constraints": request.governance_constraints,
        "expected_outputs": request.expected_outputs,
    }
    if selection_in_request:
        selected = request.exploratory_question_selection
        if selected is None:
            raise ValueError("nl_authorized_request_payload_mismatch")
        expected_payload["exploratory_question_selection"] = selected.model_dump(mode="json")
    if snapshot_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V1:
        if any(field_name in raw_request for field_name in _NL_REQUEST_SNAPSHOT_NEW_FIELDS):
            raise ValueError("nl_authorized_request_snapshot_v1_contains_v2_fields")
        if any(field_name in payload for field_name in _NL_REQUEST_SNAPSHOT_NEW_FIELDS):
            raise ValueError("nl_authorized_request_payload_mismatch")
        if "temporal_scope" in raw_request or "temporal_scope" in payload:
            raise ValueError("nl_authorized_request_payload_mismatch")
        # v1 launch payloads predate the explicit N4 intent bridge and must
        # remain replayable with their original profileless request bytes.
        expected_payload.pop("joint_interaction_candidate_intent")
    else:
        selected_request_fields = {
            field_name
            for field_name in _NL_REQUEST_SNAPSHOT_NEW_FIELDS
            if field_name in raw_request
        }
        selected_payload_fields = {
            field_name for field_name in _NL_REQUEST_SNAPSHOT_NEW_FIELDS if field_name in payload
        }
        if selected_payload_fields != selected_request_fields:
            raise ValueError("nl_authorized_request_payload_mismatch")
        for field_name in _NL_REQUEST_SNAPSHOT_NEW_FIELDS:
            if field_name not in raw_request:
                continue
            selected = getattr(request, field_name)
            if selected is None:
                raise ValueError("nl_authorized_request_predictive_input_explicit_null")
            expected_payload[field_name] = (
                selected.model_dump(mode="json") if isinstance(selected, BaseModel) else selected
            )
        scope_in_request = "temporal_scope" in raw_request
        scope_in_payload = "temporal_scope" in payload
        if snapshot_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V3 or (
            snapshot_schema
            in {
                _NL_REQUEST_SNAPSHOT_SCHEMA_V4,
                _NL_REQUEST_SNAPSHOT_SCHEMA_V5,
                _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
                _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
            }
            and scope_in_request
        ):
            if not scope_in_request or not scope_in_payload or request.temporal_scope is None:
                raise ValueError("nl_authorized_request_payload_mismatch")
            expected_payload["temporal_scope"] = request.model_dump(mode="json")["temporal_scope"]
        elif scope_in_request or scope_in_payload:
            raise ValueError("nl_authorized_request_payload_mismatch")
    budget_in_request = "run_budget_scope" in raw_request
    budget_in_payload = "run_budget_scope" in payload
    if snapshot_schema in {
        _NL_REQUEST_SNAPSHOT_SCHEMA_V4,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V5,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
    }:
        if budget_in_request != budget_in_payload or (
            snapshot_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V4 and not budget_in_request
        ):
            raise ValueError("nl_authorized_request_payload_mismatch")
        if budget_in_request:
            expected_payload["run_budget_scope"] = request.model_dump(mode="json")[
                "run_budget_scope"
            ]
    elif budget_in_request or budget_in_payload:
        raise ValueError("nl_authorized_request_payload_mismatch")
    experiment_in_request = "candidate_acquisition_intent" in raw_request
    experiment_in_payload = "candidate_acquisition_intent" in payload
    if snapshot_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V5:
        if not experiment_in_request or not experiment_in_payload:
            raise ValueError("nl_authorized_request_payload_mismatch")
        expected_payload["candidate_acquisition_intent"] = request.model_dump(mode="json")[
            "candidate_acquisition_intent"
        ]
    elif snapshot_schema in {
        _NL_REQUEST_SNAPSHOT_SCHEMA_V6,
        _NL_REQUEST_SNAPSHOT_SCHEMA_V7,
    }:
        if experiment_in_request != experiment_in_payload:
            raise ValueError("nl_authorized_request_payload_mismatch")
        if experiment_in_request:
            expected_payload["candidate_acquisition_intent"] = request.model_dump(mode="json")[
                "candidate_acquisition_intent"
            ]
    elif experiment_in_request or experiment_in_payload:
        raise ValueError("nl_authorized_request_payload_mismatch")
    memory_in_request = "memory_use_intent" in raw_request
    memory_in_payload = "memory_use_intent" in payload
    if snapshot_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V6:
        if not memory_in_request or not memory_in_payload:
            raise ValueError("nl_authorized_request_payload_mismatch")
        if request.memory_use_intent != "advisory_run_memory.v1":
            raise ValueError("nl_authorized_request_snapshot_memory_intent_not_affirmative")
        expected_payload["memory_use_intent"] = request.model_dump(mode="json")["memory_use_intent"]
    elif snapshot_schema == _NL_REQUEST_SNAPSHOT_SCHEMA_V7:
        if memory_in_request != memory_in_payload:
            raise ValueError("nl_authorized_request_payload_mismatch")
        if memory_in_request:
            if request.memory_use_intent != "advisory_run_memory.v1":
                raise ValueError("nl_authorized_request_snapshot_memory_intent_not_affirmative")
            expected_payload["memory_use_intent"] = request.model_dump(mode="json")[
                "memory_use_intent"
            ]
    elif memory_in_request or memory_in_payload:
        raise ValueError("nl_authorized_request_payload_mismatch")
    _validate_nl_snapshot_payload_fields(payload, expected_payload)


def _validate_nl_snapshot_payload_fields(
    payload: Mapping[str, Any], expected_payload: Mapping[str, Any]
) -> None:
    for field_name, expected_value in expected_payload.items():
        observed_value = payload.get(field_name)
        if field_name == "checkpoint_policy" and isinstance(observed_value, Mapping):
            observed_value = dict(observed_value)
        if observed_value != expected_value:
            raise ValueError("nl_authorized_request_payload_mismatch")


class _ControlJobAttemptPublicationHost(Protocol):
    """Typed receiver contract shared with the composed ControlPlaneService owner."""

    _artifact_store: ArtifactStore
    _control_store: ControlPlaneStore
    _core_runs_root: Path

    def _require_current_generation_job_attempt(self, job: ControlJobRecord) -> None: ...

    def _finish_generation_run_context(
        self,
        *,
        job: ControlJobRecord,
        execution_scope: ControlJobExecutionScope,
        core_run_id: str,
        context: run.RunContext,
        outputs: list[ArtifactRef],
        status: str,
        errors: list[dict[str, object]] | None = None,
    ) -> ArtifactRef: ...

    def _is_observational_method_job(self, payload: Mapping[str, Any]) -> bool: ...

    def _core_run_progress_fields(
        self, *, job: ControlJobRecord, core_run_id: str, manifest_ref: ArtifactRef
    ) -> dict[str, object]: ...

    def _execution_scope_payload(self, scope: ControlJobExecutionScope) -> dict[str, Any]: ...

    def _emit_runtime_diagnostic_event(
        self,
        *,
        job_id: str,
        run_id: str | None,
        execution_profile: str,
        phase: str,
        event_type: str,
        state_before: str | None = None,
        state_after: str | None = None,
        payload: Mapping[str, Any] | None = None,
        event_payload: Mapping[str, Any] | None = None,
        blocking_status: str | None = None,
        execution_scope: ControlJobExecutionScope,
    ) -> object: ...


class _ControlJobAuditSinkAttemptObserver:
    """Bind actual Core sink selection and use to one control attempt in memory."""

    def __init__(
        self,
        *,
        job_id: str,
        control_run_id: str,
        attempt: int,
        core_run_id: str,
        tenant_id: str,
        cell_id: str,
        run_dir: Path,
    ) -> None:
        self._job_id = job_id
        self._control_run_id = control_run_id
        self._attempt = attempt
        self._core_run_id = core_run_id
        self._tenant_id = tenant_id
        self._cell_id = cell_id
        self._run_dir = run_dir
        self._lock = threading.RLock()
        self._selection: AuditSinkSelectionObservation | None = None
        self._calls: list[AuditSinkCallObservation] = []

    @property
    def selection(self) -> AuditSinkSelectionObservation | None:
        """Return the observed Core selection without exposing mutable state."""
        with self._lock:
            return self._selection

    @property
    def calls(self) -> tuple[AuditSinkCallObservation, ...]:
        """Return the observed sink calls as an immutable snapshot."""
        with self._lock:
            return tuple(self._calls)

    def selected(self, observation: AuditSinkSelectionObservation) -> None:
        """Refuse a selection that is not the actual Core provider for this attempt."""
        expected_core_run_id = derive_control_job_core_run_id(
            job_id=self._job_id,
            control_run_id=self._control_run_id,
            attempt=self._attempt,
        )
        if observation.run_id != self._core_run_id or self._core_run_id != expected_core_run_id:
            raise ValueError("control_job_audit_sink_run_binding_mismatch")
        if (
            type(observation.config_sha256) is not str
            or len(observation.config_sha256) != 64
            or any(char not in "0123456789abcdef" for char in observation.config_sha256)
            or type(observation.config_after_sha256) is not str
            or len(observation.config_after_sha256) != 64
            or any(char not in "0123456789abcdef" for char in observation.config_after_sha256)
        ):
            raise ValueError("control_job_audit_sink_config_fingerprint_invalid")
        if observation.enabled:
            from polisyos.core.security import (
                ChainedAuditSink,
                build_default_audit_backends_from_env,
            )

            if (
                observation.status != "constructed"
                or observation.provider is not ChainedAuditSink
                or observation.backend_factory is not build_default_audit_backends_from_env
                or not observation.backend_factory_called
                or observation.consumer is None
                or observation.constructor_call is None
            ):
                raise ValueError("control_job_audit_sink_provider_not_established")
            expected_chain_id = (
                f"{self._tenant_id or 'global'}:{self._cell_id or 'default'}:{self._core_run_id}"
            )
            expected_local_path = (self._run_dir / "audit.jsonl").resolve(strict=False)
            constructor_backends = observation.constructor_call.backends
            consumer_backends = getattr(observation.consumer, "_replica_backends", None)
            local_backend = getattr(observation.consumer, "_local", None)
            if (
                observation.constructor_call.chain_id != expected_chain_id
                or observation.constructor_call.local_path.resolve(strict=False)
                != expected_local_path
                or getattr(observation.consumer, "_chain_id", None) != expected_chain_id
                or getattr(local_backend, "path", None) != expected_local_path
                or not isinstance(consumer_backends, list)
                or len(constructor_backends) != len(observation.backends)
                or any(
                    constructor is not selected
                    for constructor, selected in zip(
                        constructor_backends,
                        observation.backends,
                        strict=True,
                    )
                )
                or len(consumer_backends) != len(observation.backends)
                or any(
                    consumed is not selected
                    for consumed, selected in zip(
                        consumer_backends,
                        observation.backends,
                        strict=True,
                    )
                )
            ):
                raise ValueError("control_job_audit_sink_constructor_binding_mismatch")
        elif (
            observation.status != "disabled"
            or observation.provider is not None
            or observation.backend_factory is not None
            or observation.backend_factory_called
            or observation.consumer is not None
        ):
            raise ValueError("control_job_audit_sink_disabled_selection_mismatch")
        with self._lock:
            if self._selection is not None or self._calls:
                raise ValueError("control_job_audit_sink_selection_replayed")
            self._selection = observation

    def called(self, observation: AuditSinkCallObservation) -> None:
        """Retain only calls against the selected consumer and attempt run."""
        with self._lock:
            selection = self._selection
            if selection is None:
                raise ValueError("control_job_audit_sink_call_without_selection")
            if observation.consumer is not selection.consumer:
                raise ValueError("control_job_audit_sink_consumer_changed")
            if observation.record is not None and observation.record.run_id != self._core_run_id:
                raise ValueError("control_job_audit_sink_record_run_mismatch")
            self._calls.append(observation)

    def snapshot(self) -> AuditSinkObservationSnapshot:
        """Return an attempt-bound, read-only observation profile."""
        from polisyos.core import AuditSinkObservationSnapshot

        with self._lock:
            selection = self._selection
            if selection is None:
                raise ValueError("control_job_audit_sink_selection_not_established")
            if selection.run_id != self._core_run_id:
                raise ValueError("control_job_audit_sink_run_binding_mismatch")
            return AuditSinkObservationSnapshot(selection=selection, calls=tuple(self._calls))


class ControlJobAttemptPublicationMixin:
    """Own one control-job lifecycle facet without changing service entrypoints."""

    def _require_current_generation_job_attempt(
        self: _ControlJobAttemptPublicationHost, job: ControlJobRecord
    ) -> None:
        """Require the same live control-job lease immediately before Core writes."""
        current = self._control_store.current_execution_job_record()
        if (
            current.job_id != job.job_id
            or current.run_id != job.run_id
            or current.state != "running"
            or current.attempt != job.attempt
            or current.lease_owner != job.lease_owner
            or not isinstance(current.lease_owner, str)
            or not current.lease_owner.strip()
        ):
            raise ControlJobLeaseLostError("control_job_core_run_attempt_lease_lost")

    def _start_generation_run_context(
        self: _ControlJobAttemptPublicationHost,
        *,
        job: ControlJobRecord,
        execution_scope: ControlJobExecutionScope,
    ) -> tuple[str, run.RunContext]:
        """Start one Core trace for this admitted live lease before compute begins."""
        control_run_id = str(job.run_id or "")
        tenant_id = execution_scope.tenant_id
        cell_id = execution_scope.cell_id
        if (
            execution_scope.status != "established"
            or not control_run_id
            or not tenant_id
            or not cell_id
        ):
            raise ValueError("control_job_core_run_identity_unbound")
        self._require_current_generation_job_attempt(job)
        core_run_id = derive_control_job_core_run_id(
            job_id=job.job_id,
            control_run_id=control_run_id,
            attempt=job.attempt,
        )
        run_dir = derive_core_run_dir(self._core_runs_root, core_run_id)
        if run_dir.exists():
            # Never append another RUN_STARTED to a previous attempt's trace.
            raise ValueError("control_job_core_run_attempt_already_exists")
        tenant_artifact_store = self._artifact_store.for_tenant(tenant_id, cell_id)
        registry_bundle = registry.build_default_registry_bundle(
            tenant_artifact_store, return_selected_profile=True
        ).bundle_ref
        audit_observer = _ControlJobAuditSinkAttemptObserver(
            job_id=job.job_id,
            control_run_id=control_run_id,
            attempt=job.attempt,
            core_run_id=core_run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_dir=run_dir,
        )
        context = run.RunContext.start(
            self._artifact_store,
            registry_bundle,
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.http.control.candidate_generation",
                version="1.0.0",
            ),
            run_dir=run_dir,
            run_id=core_run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            access_scope=None,
            audit_sink_observer=audit_observer,
        )
        observation = context.audit_sink_observation
        observed_snapshot = audit_observer.snapshot()
        if (
            observation is None
            or observation.selection.run_id != core_run_id
            or observed_snapshot.selection is not observation.selection
            or observed_snapshot.calls != observation.calls
        ):
            cleanup_error_type: str | None = None
            try:
                context.suspend_for_resume()
            except Exception as exc:
                cleanup_error_type = type(exc).__name__
            error = ValueError("control_job_audit_sink_attempt_observation_not_bound")
            if cleanup_error_type is not None:
                error.add_note(f"audit_observation_cleanup_failed:{cleanup_error_type}")
            raise error
        # This is the explicit stable-control-job -> attempt-Core join. Do not
        # encode the stable run as parent_run_id: it is not a Core parent run.
        try:
            context.update_manifest(
                control_job_id=job.job_id,
                execution_profile=job.effective_execution_profile,
            )
        except BaseException as exc:
            try:
                context.suspend_for_resume()
            except BaseException as cleanup_exc:
                exc.add_note(f"control_job_core_run_suspend_failed:{type(cleanup_exc).__name__}")
            raise
        return core_run_id, context

    def _finish_generation_run_context(
        self: _ControlJobAttemptPublicationHost,
        *,
        job: ControlJobRecord,
        execution_scope: ControlJobExecutionScope,
        core_run_id: str,
        context: run.RunContext,
        outputs: list[ArtifactRef],
        status: str,
        errors: list[dict[str, object]] | None = None,
    ) -> ArtifactRef:
        """Finalize and strictly read back a supplied, pre-started attempt context."""
        control_run_id = str(job.run_id or "")
        if (
            core_run_id
            != derive_control_job_core_run_id(
                job_id=job.job_id,
                control_run_id=control_run_id,
                attempt=job.attempt,
            )
            or context.run_manifest.run_id != core_run_id
            or context.run_manifest.control_job_id != job.job_id
            or context.tenant_id != execution_scope.tenant_id
            or context.cell_id != execution_scope.cell_id
            or context.run_manifest.finished_at is not None
        ):
            raise ValueError("control_job_core_run_context_binding_mismatch")
        self._require_current_generation_job_attempt(job)
        existing_outputs = list(context.run_manifest.outputs)
        if existing_outputs != outputs[: len(existing_outputs)]:
            raise ValueError("control_job_core_run_output_prefix_mismatch")
        for output in outputs[len(existing_outputs) :]:
            context.add_output(output)
        manifest_ref = context.finalize(status=status, errors=errors)
        terminal = load_terminal_core_run_source(
            store=self._artifact_store,
            core_runs_root=self._core_runs_root,
            run_id=core_run_id,
        )
        if (
            terminal.manifest_ref != manifest_ref
            or terminal.manifest.status != status
            or terminal.manifest.control_job_id != job.job_id
            or terminal.manifest.outputs != outputs
            or terminal.manifest.tenant_id != execution_scope.tenant_id
            or terminal.manifest.cell_id != execution_scope.cell_id
        ):
            raise ValueError("control_job_core_run_terminal_readback_failed")
        return terminal.manifest_ref

    @staticmethod
    def _core_run_progress_fields(
        *, job: ControlJobRecord, core_run_id: str, manifest_ref: ArtifactRef
    ) -> dict[str, object]:
        """Return the attempt pointer that the same lease-fenced job write owns."""
        return {
            "core_run_id": core_run_id,
            "core_run_attempt": job.attempt,
            "core_manifest_artifact_ref": manifest_ref.model_dump(mode="json"),
            "manifest_ref": str(manifest_ref.artifact_id),
        }

    def _publish_generation_run(
        self: _ControlJobAttemptPublicationHost,
        *,
        job: ControlJobRecord,
        payload: Mapping[str, Any],
        execution_scope: ControlJobExecutionScope,
        core_run_id: str,
        run_context: run.RunContext | None,
        compiled_run_ref: ArtifactRef | None = None,
        normative_disposition_ref: ArtifactRef | None = None,
        proposal_ref: ArtifactRef | None = None,
        candidate_output_refs: tuple[ArtifactRef, ...] = (),
        capacity_handoff_ref: ArtifactRef | None = None,
    ) -> ArtifactRef:
        """Finalize a pre-started Core attempt or read back its owned terminal."""
        del payload  # Identity and ownership come from the admitted job record.
        if compiled_run_ref is not None and proposal_ref is not None:
            raise ValueError("control_job_core_run_output_shape_invalid")
        if normative_disposition_ref is not None and compiled_run_ref is None:
            raise ValueError("control_job_core_run_output_shape_invalid")
        outputs = (
            [compiled_run_ref, normative_disposition_ref]
            if compiled_run_ref is not None and normative_disposition_ref is not None
            else [compiled_run_ref]
            if compiled_run_ref is not None
            else [proposal_ref]
            if proposal_ref is not None
            else []
        )
        if not outputs or any(not isinstance(ref, ArtifactRef) for ref in outputs):
            raise ValueError("control_job_core_run_exact_outputs_not_established")
        if candidate_output_refs and (
            compiled_run_ref is None
            or normative_disposition_ref is not None
            or proposal_ref is not None
        ):
            raise ValueError("control_job_candidate_outputs_require_simulation_compiled_run")
        exact_outputs = [*outputs, *candidate_output_refs]
        if capacity_handoff_ref is not None:
            from polisyos.runtime.quality.capacity_candidate_handoff import (
                CAPACITY_CANDIDATE_HANDOFF_KIND,
            )

            if (
                proposal_ref is None
                or capacity_handoff_ref.kind != CAPACITY_CANDIDATE_HANDOFF_KIND
                or capacity_handoff_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("control_job_candidate_capacity_output_invalid")
            exact_outputs.append(capacity_handoff_ref)
        if any(not isinstance(ref, ArtifactRef) for ref in exact_outputs):
            raise ValueError("control_job_core_run_exact_outputs_not_established")
        if run_context is not None:
            return self._finish_generation_run_context(
                job=job,
                execution_scope=execution_scope,
                core_run_id=core_run_id,
                context=run_context,
                outputs=exact_outputs,
                status="ok",
            )
        terminal = load_completed_control_job_core_run_source(
            store=self._artifact_store,
            core_runs_root=self._core_runs_root,
            job=job,
            expected_control_run_id=str(job.run_id or ""),
            tenant_id=str(execution_scope.tenant_id or ""),
            cell_id=str(execution_scope.cell_id or ""),
        )
        if terminal.run_id != core_run_id or terminal.manifest.outputs != exact_outputs:
            raise ValueError("normative_generation_terminal_source_mismatch")
        return terminal.manifest_ref

    def _require_nl_job_execution_intent_binding(
        self: _ControlJobAttemptPublicationHost,
        *,
        job: ControlJobRecord,
        admission: ControlJobExecutionAdmission,
        execution_scope: ControlJobExecutionScope,
        payload: Mapping[str, Any],
        capability_manifest_ref: str,
        capability_manifest: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Reconcile route intent against immutable admission and current custody."""
        failure_code = "nl_job_execution_intent_not_established"
        try:
            if (
                execution_scope.status != "established"
                or not capability_manifest_ref
                or not job.payload_ref
                or not job.run_id
            ):
                raise ValueError(failure_code)
            event = self._control_store.get_job_created_event_payload(job.job_id)
            outbox = self._control_store.get_job_created_outbox_event(job.job_id)
            payload_binding = payload.get(_EXECUTION_INTENT_BINDING_KEY)
            event_binding = event.get(_EXECUTION_INTENT_BINDING_KEY)
            actor = capability_manifest.get("actor")
            if not isinstance(actor, Mapping):
                raise ValueError(failure_code)
            expected_binding = _build_control_execution_intent_binding(
                payload,
                job_id=job.job_id,
                run_id=job.run_id,
                actor=actor,
            )
            if not isinstance(payload_binding, Mapping):
                raise ValueError(failure_code)
            binding = _ControlExecutionIntentBinding.model_validate_json(
                json.dumps(payload_binding, sort_keys=True)
            )
            binding_payload = binding.model_dump(mode="json", exclude={"intent_digest"})
            recomputed_digest = canonical_content_hash(
                to_canonical_bytes(binding_payload),
                prefix=True,
            )
            payload_tenant_id = payload.get("tenant_id")
            payload_cell_id = payload.get("cell_id")
            expected_outbox_payload = {
                "job_id": job.job_id,
                "job_kind": job.kind,
                "run_id": job.run_id,
                "pipeline_id": job.pipeline_id,
                "effective_execution_profile": job.effective_execution_profile,
                **event,
            }
            manifest_actor_roles = actor.get("roles")
            normalized_manifest_roles = tuple(
                sorted(role for role in manifest_actor_roles if isinstance(role, str))
                if isinstance(manifest_actor_roles, (list, tuple, set, frozenset))
                else ()
            )
            authorization_receipt = binding.authorization_receipt
            authorization_snapshot = (
                authorization_receipt.get("permission_snapshot")
                if isinstance(authorization_receipt, Mapping)
                else None
            )
            if (
                outbox is None
                or outbox.topic != "control.job.created"
                or outbox.event_key != f"{job.job_id}:job_created"
                or outbox.job_id != job.job_id
                or outbox.run_id != job.run_id
                or outbox.state not in {"pending", "published"}
                or outbox.payload != expected_outbox_payload
                or not isinstance(event_binding, Mapping)
                or event.get("job_id") != job.job_id
                or event.get("run_id") != job.run_id
                or event.get("job_kind") != "natural_language_run"
                or event.get("payload_ref") != job.payload_ref
                or event.get("capability_manifest_ref")
                != admission.admission_capability_manifest_ref
                or event.get("execution_scope") != self._execution_scope_payload(execution_scope)
                or event.get("intent_digest") != binding.intent_digest
                or payload.get("run_id") != job.run_id
                or event_binding != dict(payload_binding)
                or dict(payload_binding) != expected_binding
                or binding.intent_digest != recomputed_digest
                or capability_manifest.get("job_id") != job.job_id
                or capability_manifest.get("run_id") != job.run_id
                or capability_manifest.get("pipeline_id") != job.pipeline_id
                or capability_manifest.get("payload_ref") != job.payload_ref
                or binding.actor_subject != job.submitted_by
                or binding.actor_subject != execution_scope.actor_subject
                or binding.actor_subject != actor.get("subject")
                or binding.actor_authenticated is not actor.get("authenticated")
                or binding.actor_authenticated is not execution_scope.actor_authenticated
                or binding.actor_roles != normalized_manifest_roles
                or binding.actor_roles != execution_scope.actor_roles
                or binding.tenant_id != actor.get("tenant_id")
                or binding.cell_id != actor.get("cell_id")
                or binding.tenant_id != execution_scope.tenant_id
                or binding.cell_id != execution_scope.cell_id
                or payload_tenant_id != execution_scope.tenant_id
                or payload_cell_id != execution_scope.cell_id
                or binding.route_id != _NL_ROUTE_ID
                or binding.route_action != _NL_ROUTE_ACTION
                or binding.admission_surface != "served_route"
                or (
                    isinstance(authorization_receipt, Mapping)
                    and (
                        not isinstance(authorization_snapshot, Mapping)
                        or authorization_snapshot.get("subject") != binding.actor_subject
                        or authorization_snapshot.get("tenant_id") != binding.tenant_id
                        or tuple(authorization_snapshot.get("roles", ())) != binding.actor_roles
                    )
                )
                or not isinstance(authorization_receipt, Mapping)
            ):
                raise ValueError(failure_code)
            replayed_binding = binding.model_dump(mode="json")
            if (
                binding.admission_status == "established"
                and binding.actor_authenticated is True
                and isinstance(binding.tenant_id, str)
                and binding.tenant_id.strip()
                and isinstance(binding.cell_id, str)
                and binding.cell_id.strip()
            ):
                from polisyos.runtime.quality.cycle_substrate import (
                    _VERIFIED_NL_BUDGET_OWNER_ISSUER,
                    _VERIFIED_NL_EXECUTION_OWNER_ISSUER,
                    VerifiedNLJobBudgetScope,
                    VerifiedNLJobScope,
                )

                current_job = self._control_store.current_execution_job_record()
                if (
                    current_job.job_id != job.job_id
                    or current_job.run_id != job.run_id
                    or current_job.state != "running"
                    or not isinstance(current_job.lease_owner, str)
                    or not current_job.lease_owner.strip()
                    or current_job.lease_owner != job.lease_owner
                    or current_job.attempt != job.attempt
                    or current_job.payload_ref != job.payload_ref
                ):
                    raise ValueError(failure_code)
                verified_budget = VerifiedNLJobBudgetScope.model_validate(
                    {
                        "job_id": current_job.job_id,
                        "run_id": str(current_job.run_id),
                        "tenant_id": binding.tenant_id,
                        "cell_id": binding.cell_id,
                        "worker_id": current_job.lease_owner,
                        "attempt": current_job.attempt,
                        "actor_subject": binding.actor_subject,
                        "effective_execution_profile": current_job.effective_execution_profile,
                        "intent_digest": binding.intent_digest,
                        "source_payload_ref": job.payload_ref,
                        "run_budget_usd": (
                            None
                            if payload.get("run_budget_usd") is None
                            else Decimal(str(payload["run_budget_usd"]))
                        ),
                        "run_budget_scope_present": "run_budget_scope" in payload,
                        "run_budget_scope": payload.get("run_budget_scope"),
                    }
                )
                object.__setattr__(verified_budget, "_budget_scope_owner", self)
                object.__setattr__(
                    verified_budget, "_budget_scope_seal", verified_budget._budget_scope_identity()
                )
                object.__setattr__(verified_budget, "_issuer", _VERIFIED_NL_BUDGET_OWNER_ISSUER)
                replayed_binding["_verified_nl_job_budget_scope"] = verified_budget
                if (
                    binding.intent_band == "simulate_only_attempt"
                    and binding.canonical_mode == "simulate_only"
                ):
                    verified_scope = VerifiedNLJobScope.model_validate(
                        {
                            "job_id": current_job.job_id,
                            "run_id": str(current_job.run_id),
                            "tenant_id": binding.tenant_id,
                            "cell_id": binding.cell_id,
                            "worker_id": current_job.lease_owner,
                            "attempt": current_job.attempt,
                            "admission_status": binding.admission_status,
                            "intent_band": binding.intent_band,
                            "canonical_mode": binding.canonical_mode,
                            "route_id": binding.route_id,
                            "route_action": binding.route_action,
                            "admission_surface": binding.admission_surface,
                            "actor_subject": binding.actor_subject,
                            "actor_authenticated": True,
                            "intent_digest": binding.intent_digest,
                        }
                    )
                    object.__setattr__(
                        verified_scope, "_issuer", _VERIFIED_NL_EXECUTION_OWNER_ISSUER
                    )
                    replayed_binding["_verified_nl_job_scope"] = verified_scope
            return replayed_binding
        except Exception as exc:
            if isinstance(exc, RuntimeError) and str(exc) == failure_code:
                raise
            raise RuntimeError(failure_code) from exc

    def _fail_control_job_attempt(
        self: _ControlJobAttemptPublicationHost,
        *,
        job: ControlJobRecord,
        execution_scope: ControlJobExecutionScope,
        payload: dict[str, Any],
        capability_manifest_ref: str | None,
        core_run_id: str | None,
        core_run_context: run.RunContext | None,
        exc: Exception,
        logger: _DebugLogger,
    ) -> None:
        """Finalize any open Core attempt and persist the job's failure state."""
        from polisyos.runtime.http.services.control.bounded_wait import (
            ControlProducerExecutionError,
            ControlProducerWaitTimeoutError,
        )

        failure_core_progress: dict[str, object] = {}
        if (
            core_run_context is not None
            and core_run_id is not None
            and core_run_context.run_manifest.finished_at is None
        ):
            try:
                failure_manifest_ref = self._finish_generation_run_context(
                    job=job,
                    execution_scope=execution_scope,
                    core_run_id=core_run_id,
                    context=core_run_context,
                    outputs=list(core_run_context.run_manifest.outputs),
                    status="error",
                    errors=[{"code": "control_job_generation_attempt_failed"}],
                )
                failure_core_progress = self._core_run_progress_fields(
                    job=job,
                    core_run_id=core_run_id,
                    manifest_ref=failure_manifest_ref,
                )
            except Exception as finalize_exc:
                logger.debug(
                    "Could not finalize failed Core attempt %s: %s",
                    core_run_id,
                    finalize_exc,
                )
        retained_candidate_progress = _original_error_candidate_progress(
            exc, job=job, execution_scope=execution_scope
        )
        from polisyos.runtime.quality.acquisition_route_loop import (
            AcquisitionRouteRecoveryRequired,
        )

        recovery_cause = (
            _acquisition_recovery_cause_diagnostic(exc)
            if type(exc) is AcquisitionRouteRecoveryRequired
            else None
        )
        recovery_nodes = (
            cast("list[dict[str, object]]", recovery_cause["nodes"])
            if recovery_cause is not None
            else []
        )
        deadline_node = next(
            (
                node
                for node in recovery_nodes
                if isinstance(timing := node.get("acquisition_timing"), dict)
                and timing.get("job_id") == job.job_id
                and timing.get("attempt") == job.attempt
            ),
            None,
        )
        recovery_root = deadline_node or (recovery_nodes[0] if recovery_nodes else None)
        failure_timing = deadline_node["acquisition_timing"] if deadline_node is not None else None
        if retained_candidate_progress is not None:
            progress = retained_candidate_progress
        elif recovery_cause is not None:
            failure_phase = (
                failure_timing["phase"] if isinstance(failure_timing, dict) else "job_execution"
            )
            progress = {
                "state": "failed",
                "phase": failure_phase,
                "run_id": job.run_id,
                "job_id": job.job_id,
                "attempt": job.attempt,
                "failure": {
                    "exception_type": (
                        recovery_root["exception_type"]
                        if recovery_root is not None
                        else "not_established"
                    ),
                    "code": (
                        recovery_root["code"] if recovery_root is not None else "not_established"
                    ),
                    "phase": failure_phase,
                    "recovery_cause": recovery_cause,
                    **(
                        {"acquisition_timing": failure_timing} if failure_timing is not None else {}
                    ),
                },
            }
        elif isinstance(exc, ControlProducerExecutionError):
            failure_phase = "direct_method_execution"
            diagnostic = exc.diagnostic()
            progress = {
                "state": "failed",
                "phase": failure_phase,
                "runtime_state": "candidate_only",
                "authority_path": "direct_method_candidate",
                "authority_result": "candidate_only",
                "run_id": job.run_id,
                "job_id": job.job_id,
                "attempt": job.attempt,
                "method_execution_failure": diagnostic,
                "failure": {
                    "code": exc.code,
                    "exception_type": exc.exception_type,
                    "layer": "runtime_method_execution",
                    "phase": failure_phase,
                    "retryable": exc.retryable,
                    "run_id": job.run_id,
                    "job_id": job.job_id,
                    "attempt": job.attempt,
                },
            }
        elif isinstance(exc, ControlProducerWaitTimeoutError):
            failure_phase = "direct_method_execution"
            progress = {
                "state": "failed",
                "phase": failure_phase,
                "runtime_state": "candidate_only",
                "authority_path": "direct_method_candidate",
                "authority_result": "candidate_only",
                "run_id": job.run_id,
                "job_id": job.job_id,
                "attempt": job.attempt,
                "method_execution_wait": exc.diagnostic(),
                "failure": {
                    "code": "bounded_producer_wait_deadline_exceeded",
                    "layer": "runtime_method_execution",
                    "phase": failure_phase,
                    "message": str(exc),
                    "retryable": exc.retryable,
                    "run_id": job.run_id,
                    "job_id": job.job_id,
                },
            }
        elif isinstance(exc, RuntimeDependencyError):
            from polisyos.runtime.http.resilience import _BlockingDependencyWaitTimeoutError

            failure_phase = "job_execution"
            progress = {
                "state": "failed",
                "phase": failure_phase,
                "failure": {
                    "code": exc.code,
                    "layer": exc.dependency,
                    "phase": failure_phase,
                    "message": exc.detail,
                    "retryable": exc.retry_state == "retryable",
                    "run_id": job.run_id,
                    "job_id": job.job_id,
                },
            }
            if type(exc) is _BlockingDependencyWaitTimeoutError:
                progress["failure"]["blocking_wait"] = (
                    _BlockingDependencyWaitTimeoutError.diagnostic(exc)
                )
        else:
            progress = None
        if (
            core_run_context is not None
            and core_run_id is not None
            and job.kind == "workflow_run"
            and self._is_observational_method_job(payload)
        ):
            progress = dict(progress or {})
            progress.update(
                {
                    "state": "failed",
                    "phase": "direct_method_execution",
                    "run_id": job.run_id,
                    "job_id": job.job_id,
                    "attempt": job.attempt,
                }
            )
        if failure_core_progress:
            progress = dict(progress or {})
            progress.update(
                {
                    "core_terminal_status": "error",
                    **failure_core_progress,
                }
            )
        dispatch_settlement = llm_dispatch_settlement_from_error(
            exc,
            job_attempt=job.attempt,
            worker_id=job.lease_owner,
        )
        if dispatch_settlement is not None:
            current = self._control_store.get_job(job.job_id)
            if current is None:
                raise ControlJobLeaseLostError("control_job_llm_dispatch_receipt_job_missing")
            if current.state == "cancelled":
                return
            if (
                current.state != "running"
                or current.lease_owner != job.lease_owner
                or current.attempt != job.attempt
            ):
                raise ControlJobLeaseLostError("control_job_llm_dispatch_receipt_attempt_changed")
            existing_receipt = llm_dispatch_settlement_from_progress(current.progress)
            if existing_receipt is not None:
                if (
                    existing_receipt.status != dispatch_settlement.status
                    or existing_receipt.reason_code != dispatch_settlement.reason_code
                ):
                    raise ControlJobLeaseLostError("control_job_llm_dispatch_receipt_conflict")
                dispatch_settlement = existing_receipt
            current_progress = dict(current.progress) if isinstance(current.progress, dict) else {}
            merged_progress = {**current_progress, **dict(progress or {})}
            current_details = current_progress.get("details")
            failure_details = (progress or {}).get("details")
            if isinstance(current_details, dict) or isinstance(failure_details, dict):
                merged_progress["details"] = {
                    **(current_details if isinstance(current_details, dict) else {}),
                    **(failure_details if isinstance(failure_details, dict) else {}),
                }
            merged_progress["state"] = "failed"
            details = merged_progress.get("details")
            details = dict(details) if isinstance(details, dict) else {}
            details[LLM_DISPATCH_SETTLEMENT_KEY] = dispatch_settlement.to_progress()
            merged_progress["details"] = details
            progress = merged_progress
        self._emit_runtime_diagnostic_event(
            execution_scope=execution_scope,
            job_id=job.job_id,
            run_id=job.run_id,
            execution_profile=job.effective_execution_profile,
            phase="job_execution",
            event_type="polisyos.runtime.diagnostic.blocker.v1",
            state_before=job.state,
            state_after="failed",
            payload=payload,
            event_payload={
                "job_kind": job.kind,
                "error": str(exc)[:500],
                **({"recovery_cause": recovery_cause} if recovery_cause is not None else {}),
                **(
                    {"llm_dispatch_settlement": dispatch_settlement.to_progress()}
                    if dispatch_settlement is not None
                    else {}
                ),
                "projection_authority": "runtime_event_only",
            },
            blocking_status="blocking",
        )
        failure_kwargs: dict[str, object] = {}
        if isinstance(exc, ControlProducerExecutionError):
            refusal_anchor_ref = exc.input_refusal_anchor_ref
            if refusal_anchor_ref is not None:
                from polisyos.core.contracts.owned_attempt_anchor import OwnedAttemptAnchorRef

                if (
                    type(refusal_anchor_ref) is not OwnedAttemptAnchorRef
                    or exc.code != "observational_input_refused"
                    or exc.retryable
                    or job.state != "running"
                ):
                    raise ValueError("control_job_input_refusal_publication_invalid")
                failure_kwargs = {
                    "owned_attempt_failure_disposition": "input_refused",
                    "owned_attempt_anchor_ref": refusal_anchor_ref,
                }
        self._control_store.fail_job(
            job_id=job.job_id,
            capability_manifest_ref=capability_manifest_ref,
            error_message=str(exc),
            progress=progress,
            **failure_kwargs,
        )
