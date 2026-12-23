"""Current-only candidate checks for the GY-N10 Depth-N validator."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from polisyos.pdc import gy_content_hash

if TYPE_CHECKING:
    from polisyos.pdc import GyComparisonProjectionPlan
    from tools.quality.validation.substrate_source_context import CandidateSubstrateSourceContext

COMPILER_RECORDING_SCHEMA_VERSION = "policyos.layer3.gy.n10.compiler_recording.v2"
DOMAIN_RECORDING_SCHEMA_VERSION = "policyos.layer3.gy.n10.domain_run_recording.v2"
_EXPECTED_ROLES = frozenset({"first_vertical", "education", "unseen"})


class CurrentDepthProofVerificationReport(TypedDict):
    """Result of replaying a current candidate in verification scope."""

    status: Literal["pass", "fail"]
    issues: list[dict[str, Any]]
    candidate_artifact_path: str
    candidate_artifact_sha256: str | None
    authority_provenance: Literal["verification"]
    consumer_promotable: Literal[False]
    historical_equivalence: Literal["not_established"]
    unresolved_by_construction: list[str]


def gateway_request_snapshot(request: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a complete model request body as its canonical JSON value."""

    try:
        snapshot = json.loads(
            json.dumps(request, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("compiler_request_snapshot_not_json") from exc
    if not isinstance(snapshot, dict):
        raise ValueError("compiler_request_snapshot_not_object")
    return snapshot


class RecordingGateway:
    """Capture exact compiler request bodies and their real responses."""

    def __init__(
        self,
        inner: object,
        *,
        journal_path: Path | None,
        journal_context: Mapping[str, Any] | None,
        source_context: Any,
        error_factory: Callable[[str], Exception],
        snapshot_request: Callable[[Mapping[str, Any]], dict[str, Any]],
        semantic_hash: Callable[[object], str],
        normalize_response: Callable[[object], dict[str, Any]],
        append_jsonl: Callable[..., object],
    ) -> None:
        self._inner = inner
        self.calls: list[dict[str, Any]] = []
        self.model_ids: list[str] = []
        self._journal_path = journal_path
        self._journal_context = dict(journal_context or {})
        self._source_context = source_context
        self._error = error_factory
        self._snapshot_request = snapshot_request
        self._semantic_hash = semantic_hash
        self._normalize_response = normalize_response
        self._append_jsonl = append_jsonl

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        method = getattr(self._inner, "list_model_ids", None)
        if not callable(method):
            raise self._error("compiler_gateway_models_endpoint_missing")
        self.model_ids = [str(item) for item in await method(timeout=timeout)]
        return list(self.model_ids)

    async def generate(self, **kwargs: Any) -> object:
        method = getattr(self._inner, "generate", None)
        if not callable(method):
            raise self._error("compiler_gateway_generate_missing")
        request = self._snapshot_request(kwargs)
        request_hash = self._semantic_hash(request)
        response = await method(**kwargs)
        response_payload = self._normalize_response(response)
        row = {
            "call_index": len(self.calls),
            "request": request,
            "request_content_hash": request_hash,
            "response": response_payload,
            "response_content_hash": self._semantic_hash(response_payload),
        }
        self.calls.append(row)
        if self._journal_path is not None:
            self._append_jsonl(
                self._journal_path,
                {
                    **self._journal_context,
                    "event": "compiler_gateway_response_captured",
                    "call": row,
                },
                source_context=self._source_context,
            )
        return response


class FreshRecordingSpanGateway:
    """Capture one span request using a fresh, closed gateway client."""

    def __init__(
        self,
        *,
        model_id: str,
        journal_path: Path | None,
        journal_context: Mapping[str, Any] | None,
        source_context: Any,
        error_factory: Callable[[str], Exception],
        snapshot_request: Callable[[Mapping[str, Any]], dict[str, Any]],
        semantic_hash: Callable[[object], str],
        normalize_response: Callable[[object], dict[str, Any]],
        append_jsonl: Callable[..., object],
    ) -> None:
        self.model_id = model_id
        self.calls: list[dict[str, Any]] = []
        self._journal_path = journal_path
        self._journal_context = dict(journal_context or {})
        self._source_context = source_context
        self._error = error_factory
        self._snapshot_request = snapshot_request
        self._semantic_hash = semantic_hash
        self._normalize_response = normalize_response
        self._append_jsonl = append_jsonl

    async def generate(self, **kwargs: Any) -> object:
        from polisyos.scientist.orchestration.llm.factory import (
            create_traced_gateway_client,
        )

        inner = create_traced_gateway_client(
            model_name=self.model_id,
            run_id="gy_n10_stage4_span_support",
            model_variant_id="gy-n10-stage4-span",
        )
        if inner is None:
            raise self._error("span_support_gateway_unavailable")
        try:
            request = self._snapshot_request(kwargs)
            response = await inner.generate(**kwargs)
        finally:
            close = getattr(inner, "aclose", None)
            if callable(close):
                await close()
        response_payload = self._normalize_response(response)
        row = {
            "call_index": len(self.calls),
            "request": request,
            "request_content_hash": self._semantic_hash(request),
            "response": response_payload,
            "response_content_hash": self._semantic_hash(response_payload),
        }
        self.calls.append(row)
        if self._journal_path is not None:
            self._append_jsonl(
                self._journal_path,
                {**self._journal_context, "event": "span_gateway_response_captured", "call": row},
                source_context=self._source_context,
            )
        return response


def normalized_gateway_response(
    response: object,
    *,
    error_factory: Callable[[str], Exception],
) -> dict[str, Any]:
    """Project provider output without clocks or transport identifiers."""

    usage = getattr(response, "usage", None)
    tool_calls: list[dict[str, Any]] = []
    for call in getattr(response, "tool_calls", None) or ():
        arguments = getattr(call, "arguments", None)
        error_envelope = getattr(call, "error_envelope", None)
        if not isinstance(arguments, Mapping):
            raise error_factory("compiler_gateway_tool_arguments_invalid")
        tool_calls.append(
            {
                "name": str(getattr(call, "name", "") or ""),
                "arguments": dict(arguments),
                "error_envelope": (
                    dict(error_envelope) if isinstance(error_envelope, Mapping) else None
                ),
            }
        )
    return {
        "content": str(getattr(response, "content", "") or ""),
        "finish_reason": gateway_finish_reason(response),
        "model": str(getattr(response, "model", "") or ""),
        "provider": str(getattr(response, "provider", "") or "") or None,
        "usage": {
            "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
            "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
            "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
        },
        "tool_calls": tool_calls,
    }


def gateway_response_from_payload(payload: Mapping[str, Any]) -> object:
    """Build the gateway response carrier consumed by the canonical compiler."""

    from polisyos.scientist.orchestration.llm.gateway_client import (
        GatewayLLMResponse,
        GatewayToolCall,
        GatewayUsage,
    )

    usage = _mapping(payload.get("usage"))
    return GatewayLLMResponse(
        content=str(payload.get("content") or ""),
        usage=GatewayUsage(
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
        ),
        model=str(payload.get("model") or ""),
        provider=str(payload.get("provider") or "") or None,
        raw=(
            {"choices": [{"finish_reason": str(payload.get("finish_reason"))}]}
            if payload.get("finish_reason")
            else None
        ),
        tool_calls=[
            GatewayToolCall(
                id=f"replay-call-{index}",
                name=str(row.get("name") or ""),
                arguments=_mapping(row.get("arguments")),
                error_envelope=_mapping(row.get("error_envelope")) or None,
            )
            for index, row in enumerate(_mappings(payload.get("tool_calls")))
        ],
    )


def gateway_finish_reason(response: object) -> str | None:
    """Project provider-owned stop evidence without retaining raw response bytes."""

    raw = getattr(response, "raw", None)
    if not isinstance(raw, Mapping):
        return None
    choices = raw.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        value = choices[0].get("finish_reason") or choices[0].get("stop_reason")
        if isinstance(value, str) and value.strip():
            return value.strip().casefold()
    value = raw.get("finish_reason") or raw.get("stop_reason")
    if isinstance(value, str) and value.strip():
        return value.strip().casefold()
    return None


class ReplayGateway:
    """Replay one bound response denominator through a caller's gateway owner."""

    def __init__(
        self,
        recording: Mapping[str, Any],
        *,
        error_factory: Callable[[str], Exception],
        snapshot_request: Callable[[Mapping[str, Any]], dict[str, Any]],
        semantic_hash: Callable[[object], str],
        response_from_payload: Callable[[Mapping[str, Any]], object],
    ) -> None:
        self._recording = dict(recording)
        self._calls = _mappings(recording.get("calls"))
        self._request_snapshot_required = (
            recording.get("schema_version") == COMPILER_RECORDING_SCHEMA_VERSION
        )
        self._cursor = 0
        self._error = error_factory
        self._snapshot_request = snapshot_request
        self._semantic_hash = semantic_hash
        self._response_from_payload = response_from_payload

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        del timeout
        return _strings(self._recording.get("model_ids"))

    async def generate(self, **kwargs: Any) -> object:
        if self._cursor >= len(self._calls):
            raise self._error("compiler_recording_response_exhausted")
        recorded = self._calls[self._cursor]
        request = self._snapshot_request(kwargs)
        if self._semantic_hash(request) != recorded.get("request_content_hash"):
            raise self._error("compiler_recording_request_drift")
        recorded_snapshot = recorded.get("request")
        if self._request_snapshot_required and not isinstance(recorded_snapshot, Mapping):
            raise self._error("compiler_recording_request_snapshot_missing")
        if isinstance(recorded_snapshot, Mapping) and dict(recorded_snapshot) != request:
            raise self._error("compiler_recording_request_snapshot_mismatch")
        response_payload = _mapping(recorded.get("response"))
        if recorded.get("response_content_hash") != self._semantic_hash(response_payload):
            raise self._error("compiler_recording_response_tampered")
        self._cursor += 1
        return self._response_from_payload(response_payload)

    def assert_exhausted(self) -> None:
        """Reject recordings whose denominator was not consumed by the owner."""

        if self._cursor != len(self._calls):
            raise self._error("compiler_recording_denominator_not_consumed")


def current_compiler_recording_header_issues(
    recording: Mapping[str, Any],
    *,
    expected_requests: Mapping[str, str],
    expected_context: Mapping[str, Any] | None,
) -> list[str]:
    """Check current request, context and advertised model bindings."""

    role = recording.get("role")
    if recording.get("schema_version") != COMPILER_RECORDING_SCHEMA_VERSION:
        return ["compiler_recording_current_schema_mismatch"]
    if not isinstance(role, str) or role not in expected_requests:
        return ["compiler_recording_current_role_invalid"]
    if recording.get("recording_source") != "live_gateway_canonical_design_problem_compiler":
        return ["compiler_recording_current_source_invalid"]
    raw_request = expected_requests[role]
    if recording.get("raw_request") != raw_request:
        return ["compiler_recording_current_raw_request_mismatch"]
    if recording.get("raw_request_content_hash") != gy_content_hash({"raw_request": raw_request}):
        return ["compiler_recording_current_raw_request_hash_mismatch"]
    context = recording.get("context")
    if (
        not isinstance(context, Mapping)
        or expected_context is None
        or dict(context) != dict(expected_context)
    ):
        return ["compiler_recording_current_context_mismatch"]
    if recording.get("context_content_hash") != gy_content_hash({"context": dict(context)}):
        return ["compiler_recording_current_context_hash_mismatch"]
    model_id = recording.get("model_id")
    model_ids = recording.get("model_ids")
    if (
        not isinstance(model_id, str)
        or not model_id
        or not isinstance(model_ids, list)
        or model_id not in model_ids
    ):
        return ["compiler_recording_current_model_unlisted"]
    return []


def current_compiler_recording_issues(
    recording: Mapping[str, Any],
    *,
    role: str,
    expected_requests: Mapping[str, str],
    expected_context: Mapping[str, Any] | None,
) -> list[str]:
    """Verify saved compiler and span request bodies against their bound hashes."""

    issues = current_compiler_recording_header_issues(
        recording,
        expected_requests=expected_requests,
        expected_context=expected_context,
    )
    if recording.get("role") != role and "compiler_recording_current_role_invalid" not in issues:
        issues.append("compiler_recording_current_role_mismatch")
    calls = _mappings(recording.get("calls"))
    if not calls:
        issues.append("compiler_recording_current_call_denominator_empty")
    for lane, rows in (("compiler", calls), ("span", _mappings(recording.get("span_calls")))):
        for index, row in enumerate(rows):
            request = row.get("request")
            if not isinstance(request, Mapping):
                issues.append(f"compiler_recording_current_{lane}_request_missing:{index}")
                continue
            if not request:
                issues.append(f"compiler_recording_current_{lane}_request_empty:{index}")
            if row.get("request_content_hash") != gy_content_hash(dict(request)):
                issues.append(f"compiler_recording_current_{lane}_request_hash_mismatch:{index}")
            response = row.get("response")
            if not isinstance(response, Mapping):
                issues.append(f"compiler_recording_current_{lane}_response_missing:{index}")
            else:
                if not response:
                    issues.append(f"compiler_recording_current_{lane}_response_empty:{index}")
                if row.get("response_content_hash") != gy_content_hash(dict(response)):
                    issues.append(
                        f"compiler_recording_current_{lane}_response_hash_mismatch:{index}"
                    )
    return sorted(set(issues))


def current_depth_candidate_admission_issues(
    payload: Mapping[str, Any],
    *,
    compiler_issues: Callable[[Mapping[str, Any], str], list[str]],
) -> list[dict[str, Any]]:
    """Require complete v2 controlled-capture evidence with no promotion authority."""

    issues: list[dict[str, Any]] = []
    recordings = _mapping(payload.get("proof_recordings"))
    domain_runs = _mapping(payload.get("domain_runs"))
    if set(recordings) != _EXPECTED_ROLES or set(domain_runs) != _EXPECTED_ROLES:
        return [{"code": "current_proof_recording_domain_denominator_invalid"}]
    for role in sorted(_EXPECTED_ROLES):
        recording = _mapping(recordings.get(role))
        compiler = _mapping(recording.get("compiler_recording"))
        if compiler.get("schema_version") != COMPILER_RECORDING_SCHEMA_VERSION:
            issues.append({"code": "compiler_recording_current_schema_mismatch", "role": role})
        for issue in compiler_issues(compiler, role):
            issues.append({"code": issue.partition(":")[0], "role": role})
        if recording.get("schema_version") != DOMAIN_RECORDING_SCHEMA_VERSION:
            issues.append({"code": "current_proof_domain_recording_schema_invalid", "role": role})
        if "authority_source_migration_receipt" in recording:
            issues.append({"code": "current_proof_legacy_authority_receipt_present", "role": role})
        if "historical_context_rebind_receipt" in recording:
            issues.append({"code": "current_proof_legacy_context_receipt_present", "role": role})
        admission = _mapping(recording.get("authority_source_admission"))
        if admission.get("admission_kind") != "controlled_at_capture":
            issues.append({"code": "current_proof_capture_admission_missing", "role": role})
        run = _mapping(domain_runs.get(role))
        promotion = _mapping(_mapping(run.get("stage_trace")).get("promotion"))
        if (
            run.get("promotion_reached") is not False
            or promotion.get("status") != "not_promoted"
            or promotion.get("reason") != "verification_n9_sequence_non_consumer"
            or promotion.get("all_receipts_non_consumer") is not True
            or promotion.get("authority_provenance") != ["verification"]
            or promotion.get("certified_candidate_ids") != []
        ):
            issues.append({"code": "current_proof_authority_not_confined", "role": role})
    return issues


def effective_compiler_model_plan(
    model_plan: Sequence[str] | None,
    *,
    default: Sequence[str],
) -> tuple[str, ...]:
    """Use the default unless the caller explicitly supplies model IDs."""

    if model_plan is None:
        return tuple(default)
    if isinstance(model_plan, str):
        raise ValueError("compiler_model_plan_sequence_required")
    selected = tuple(item.strip() for item in model_plan if isinstance(item, str))
    if (
        not selected
        or len(selected) != len(model_plan)
        or any(not item for item in selected)
        or len(selected) != len(set(selected))
    ):
        raise ValueError("compiler_model_plan_invalid")
    return selected


def replay_current_depth_candidate(
    repo_root: Path,
    *,
    candidate_path: Path,
    source_context: CandidateSubstrateSourceContext,
    retained_scratch_root: Path | None = None,
    expected_sha256: str | None = None,
) -> tuple[dict[str, Any], GyComparisonProjectionPlan]:
    """Recompute a complete current proof from a single snapshot and compare it in scope."""
    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as owner

    root = repo_root.resolve()
    path = owner._require_candidate_output_path(root, candidate_path, source_context)
    content = path.read_bytes()
    if expected_sha256 and _digest(content) != expected_sha256:
        raise owner.UniversalityContractError("current_proof_candidate_changed")
    stored = json.loads(content)
    if not isinstance(stored, dict):
        raise owner.UniversalityContractError("current_proof_candidate_object_required")
    issues = owner.current_depth_candidate_admission_issues(stored)
    if issues:
        raise owner.UniversalityContractError(issues[0]["code"])
    if owner.validate_payload(stored, source_context=source_context)["status"] != "pass":
        raise owner.UniversalityContractError("current_proof_candidate_invalid")
    if owner.check_provenance_stability(root, source_context=source_context)["status"] != "stable":
        raise owner.UniversalityContractError("current_proof_provenance_unstable")
    live, plan = asyncio.run(
        owner._complete_payload_from_recordings(
            root,
            recordings=stored["proof_recordings"],
            historical_domain_runs=stored["domain_runs"],
            source_context=source_context,
            retained_scratch_root=retained_scratch_root,
        )
    )
    if (
        owner._require_candidate_output_path(root, candidate_path, source_context) != path
        or path.read_bytes() != content
    ):
        raise owner.UniversalityContractError("current_proof_candidate_changed")
    if (
        owner.current_depth_candidate_admission_issues(live)
        or owner.validate_payload(live, source_context=source_context)["status"] != "pass"
        or owner._reconcile_artifact_records(stored, live, plan) != stored
    ):
        raise owner.UniversalityContractError("current_proof_candidate_rederive_drift")
    return live, plan


def _digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def verify_current_depth_proof_candidate(
    repo_root: Path,
    *,
    candidate_artifact_path: Path,
    source_context: CandidateSubstrateSourceContext,
) -> CurrentDepthProofVerificationReport:
    """Report independent verification without elevating a candidate to release status."""
    from tools.quality.validation import check_layer3_gy_depth_n_universality_contract as owner

    root = repo_root.resolve()
    path = owner._require_candidate_output_path(root, candidate_artifact_path, source_context)
    report: CurrentDepthProofVerificationReport = {
        "status": "fail",
        "issues": [],
        "candidate_artifact_path": str(path),
        "candidate_artifact_sha256": None,
        "authority_provenance": "verification",
        "consumer_promotable": False,
        "historical_equivalence": "not_established",
        "unresolved_by_construction": ["historical_equivalence"],
    }
    if not path.is_file():
        report["issues"].append({"code": "current_proof_candidate_missing"})
        return report
    try:
        content = path.read_bytes()
        report["candidate_artifact_sha256"] = _digest(content)
        payload = json.loads(content)
        if not isinstance(payload, dict):
            raise ValueError("current_proof_candidate_object_required")
        report["issues"].extend(owner.current_depth_candidate_admission_issues(payload))
        if not report["issues"]:
            replay_current_depth_candidate(
                root,
                candidate_path=path,
                source_context=source_context,
                expected_sha256=report["candidate_artifact_sha256"],
            )
            report["status"] = "pass"
    except owner.UniversalityContractError as exc:
        report["issues"].append({"code": str(exc).partition(":")[0]})
    except (OSError, ValueError, RuntimeError) as exc:
        report["issues"].append({"code": "current_proof_candidate_unreadable", "error": str(exc)})
    return report


def _mappings(value: object) -> list[dict[str, Any]]:
    return (
        [dict(item) for item in value if isinstance(item, Mapping)]
        if isinstance(value, list)
        else []
    )


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _strings(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []
